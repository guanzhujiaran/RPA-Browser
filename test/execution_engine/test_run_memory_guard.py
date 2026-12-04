"""长跑运行内存加固单测（离线）

对应 ``docs/长跑运行内存加固计划书.md``：debug 全量采集 + 长循环不再把主进程堆
顶到 GB 级。覆盖五个约束：

1. 任何单条日志 payload 都有硬上限，且不被 debug 开关放大成 0；
2. `variables` 结构瘦身（深度 / 项数 / 字符串长度），命中即标 `_truncated`；
3. 运行消息环形缓冲 / SSE 队列按**字节预算**限流；
4. `workflow_run_reporters` 在 run 结束后必定被清理（flush / 兜底 / 周期回收）；
5. 循环通用护栏（`max_iterations` / `max_duration_seconds`）超限即收口。
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from app.config import settings
from app.models.execution.action_params import (
    ActionLogOption,
    LoopParams,
    _ensure_action_type,
    workflow_step_adapter,
)
from app.models.runtime.workflow_progress import (
    WorkflowRunLogEvent,
    WorkflowRunProgressData,
)
from app.services.execution import action_logger, workflow_progress
from app.services.execution.action_logger import ActionLogContext, _dumps, _do_save
from app.services.execution.actions.base import ActionResult
from app.services.execution.loop_guard import LoopLimitGuard, build_loop_guard
from app.services.execution.pipeline import (
    AtomicStep,
    LoopStep,
    Pipeline,
    PipelineBuilder,
)
from app.services.execution.scope import Scope
from app.services.execution.workflow_progress import (
    _LOG_BUFFER_SIZE,
    WorkflowRunProgressReporter,
    build_step_detail,
    event_bytes,
    reap_finished_reporters,
    release_run_reporter,
    workflow_run_reporters,
)


# ───────────────────────── 工具 ─────────────────────────


def _progress_data(run_id: str) -> WorkflowRunProgressData:
    now = datetime.now()
    return WorkflowRunProgressData(
        run_id=run_id,
        workflow_id=1,
        workflow_name="内存单测",
        started_at=now,
        updated_at=now,
        total_steps=1,
    )


def _event(run_id: str, detail_size: int, seq: int = 1) -> WorkflowRunLogEvent:
    return WorkflowRunLogEvent(
        run_id=run_id,
        seq=seq,
        ts=datetime.now(),
        kind="body_step_finished",
        text="动作 1/1：测试",
        detail="z" * detail_size,
    )


def _ctx_with(variables: dict) -> ActionLogContext:
    """所有字段都开启、且显式 `max_payload_length=0`（旧「不裁剪」语义）。"""
    return ActionLogContext(
        mid="1",
        action_id="click",  # 非复合动作 id，避免解析 DB 配置
        action_name="点击",
        action_type="click",
        params={"selector": ".x"},
        variables=variables,
        log_config=ActionLogOption(
            enabled=True,
            record_params=True,
            record_result=True,
            record_variables=True,
            only_on_error=False,
            max_payload_length=0,
        ),
    )


def _result_with_big_screenshot() -> SimpleNamespace:
    """4MB base64 截图内联在 result.data 里（screenshot_max_inline_bytes 允许）。"""
    return SimpleNamespace(
        success=True,
        data={"screenshot": "A" * (4 * 1024 * 1024)},
        logs=[],
        error=None,
        execution_time=0.1,
    )


# ───────────────── 1/2. 操作日志：硬上限 + variables 瘦身 ─────────────────


class TestActionLogPayloadBounds:
    @pytest.mark.asyncio
    async def test_variables_and_result_are_bounded(self, monkeypatch):
        captured: list = []

        async def _fake_persist(record):
            captured.append(record)

        monkeypatch.setattr(action_logger, "_persist", _fake_persist)

        # ≈1.2MB 的变量池 + 200 项列表（模拟接口原始响应）
        variables = {f"k{i}": "x" * 20_000 for i in range(60)}
        variables["items"] = [{"text": "y" * 5_000} for _ in range(200)]

        await _do_save(_ctx_with(variables), _result_with_big_screenshot())

        record = captured[-1]
        hard_limit = settings.action_log_max_payload_hard_limit

        # variables：结构瘦身 + 顶层截断标记
        assert record.variables is not None
        assert record.variables.get("_truncated") is True
        max_str = settings.action_log_variables_max_str_length
        for key, value in record.variables.items():
            if isinstance(value, str) and key != "_truncated":
                assert len(value) <= max_str + len(action_logger._TRUNCATED_MARK)
        assert len(_dumps(record.variables)) <= hard_limit + 1024

        # result_data：4MB base64 被裁到硬上限以内，并带标记
        assert record.result_data is not None
        assert record.result_data.get("_truncated") is True
        assert len(_dumps(record.result_data)) <= hard_limit + 1024

    @pytest.mark.asyncio
    async def test_debug_mode_payload_is_capped_not_zero(self, monkeypatch):
        """debug 归一化不再把上限归零（0 = 无上限，正是生产堆爆的根因）。"""
        captured: list = []

        async def _fake_persist(record):
            captured.append(record)

        monkeypatch.setattr(action_logger, "_persist", _fake_persist)

        ctx = _ctx_with({"blob": "x" * (2 * 1024 * 1024)})
        ctx.log_config = ActionLogOption(enabled=True, debug=True)

        await _do_save(ctx, SimpleNamespace(success=True, data=None, logs=[], error=None))

        record = captured[-1]
        assert record.variables is not None
        # 用户配置被 debug 改写为独立上限，且最终仍受硬上限约束
        assert settings.action_log_debug_max_payload_length > 0
        assert len(_dumps(record.variables)) <= (
            settings.action_log_debug_max_payload_length + 1024
        )

    def test_max_payload_length_zero_still_bounded(self):
        # 直接验证裁剪函数：0 只表示「不按用户配置裁剪」，不等于无上限
        payload = {"value": "A" * (2 * 1024 * 1024)}
        shrunk = action_logger._truncate_payload(payload, 0)
        assert shrunk is not None
        assert shrunk.get("_truncated") is True
        assert len(_dumps(shrunk)) <= settings.action_log_max_payload_hard_limit + 1024


# ───────────────── 3. 运行消息：字节预算 ─────────────────


class TestRunLogByteBudget:
    def test_buffer_respects_byte_budget(self):
        reporter = WorkflowRunProgressReporter(_progress_data("run-budget"))
        try:
            detail = "z" * 50_000
            for _ in range(2000):
                reporter._emit_log(
                    kind="body_step_finished",
                    text="动作 1/1：测试",
                    detail=detail,
                )
            budget = settings.workflow_run_log_buffer_max_bytes
            history = reporter.history()
            assert reporter.log_buffer_bytes <= budget
            assert len(history) <= _LOG_BUFFER_SIZE
            # 计量口径一致：逐条累加 == 上报器记录的总字节
            assert sum(event_bytes(e) for e in history) == reporter.log_buffer_bytes
            # history 的副本同样受预算约束（不会把整份巨型缓冲复制给新连接）
            assert sum(event_bytes(e) for e in history) <= budget
        finally:
            reporter.release()
        assert "run-budget" not in workflow_run_reporters

    def test_queue_respects_byte_budget(self):
        queue = workflow_progress._LogEventQueue(
            maxsize=workflow_progress._QUEUE_MAX_SIZE, max_bytes=64 * 1024
        )
        for seq in range(100):
            queue.put_nowait(_event("run-queue", 20_000, seq=seq + 1))
        assert queue.queued_bytes <= 64 * 1024
        # 丢的是最旧帧，最新一帧必须还在（消息不能凭空消失）
        assert queue.qsize() >= 1
        seqs = []
        total_left = 0
        while queue.qsize():
            item = queue.get_nowait()
            seqs.append(item.seq)
            total_left += event_bytes(item)
        assert max(seqs) == 100
        assert seqs == sorted(seqs)
        # 出队同步扣减：全部取空后计量归零
        assert queue.queued_bytes == 0
        assert total_left <= 64 * 1024

    def test_detail_hard_cap_even_when_user_limit_zero(self):
        result = SimpleNamespace(
            replaced_params=None,
            data={"blob": "b" * (2 * 1024 * 1024)},
            logs=[],
        )
        detail = build_step_detail(result, max_length=0)
        assert detail is not None
        assert len(detail.encode("utf-8")) <= (
            settings.workflow_run_log_detail_max_bytes + 64
        )


# ───────────────── 4. reporter 生命周期 ─────────────────


class TestReporterLifecycle:
    @pytest.mark.asyncio
    async def test_flush_releases_reporter(self, monkeypatch):
        reporter = WorkflowRunProgressReporter(_progress_data("run-flush"))

        async def _no_persist(*, force: bool) -> None:
            return None

        monkeypatch.setattr(reporter, "_persist", _no_persist)

        data = await reporter.flush(status="success")

        assert data.is_terminal is True
        assert "run-flush" not in workflow_run_reporters
        assert reporter.history() == []
        assert reporter.log_buffer_bytes == 0

    def test_reap_finished_reporters_clears_terminal_keys(self):
        reporter = WorkflowRunProgressReporter(_progress_data("run-stale"))
        reporter.data.status = "success"
        assert "run-stale" in workflow_run_reporters

        assert reap_finished_reporters() >= 1
        assert "run-stale" not in workflow_run_reporters

    def test_release_run_reporter_is_idempotent(self):
        reporter = WorkflowRunProgressReporter(_progress_data("run-release"))
        assert release_run_reporter("run-release") is True
        assert release_run_reporter("run-release") is False
        assert reporter.log_buffer_bytes == 0


# ───────────────── 5. 循环通用护栏 ─────────────────


class TestLoopGuard:
    def test_guard_trips_on_iterations(self):
        guard = LoopLimitGuard(max_iterations=2, name="测试循环")
        assert guard.check(0) is None
        assert guard.check(1) is None
        reason = guard.check(2)
        assert reason is not None
        assert "max_iterations=2" in reason
        # 幂等：原因固定
        assert guard.check(3) == reason

    def test_build_guard_falls_back_to_settings(self, monkeypatch):
        monkeypatch.setattr(settings, "workflow_loop_default_max_iterations", 7)
        monkeypatch.setattr(settings, "workflow_loop_default_max_duration_seconds", 30)
        guard = build_loop_guard(max_iterations=None, max_duration_seconds=None)
        assert guard.max_iterations == 7
        assert guard.max_duration_seconds == 30.0
        # 动作参数优先
        explicit = build_loop_guard(max_iterations=3, max_duration_seconds=5)
        assert explicit.max_iterations == 3
        assert explicit.max_duration_seconds == 5.0

    def test_builder_reads_guard_params(self):
        step = {
            "action_id": "loop",
            "action_type": "loop",
            "params": {
                "loop_source": "fixed_count",
                "count": 5,
                "max_iterations": 2,
                "max_duration_seconds": 3.5,
            },
        }
        pipeline = PipelineBuilder.build(
            [workflow_step_adapter.validate_python(_ensure_action_type(step))]
        )
        loop_step = pipeline.steps[0]
        assert isinstance(loop_step, LoopStep)
        assert loop_step.max_iterations == 2
        assert loop_step.max_duration_seconds == 3.5

    def test_params_model_defaults_none(self):
        """存量动作 JSON 零改动：两个护栏字段默认 None。"""
        params = LoopParams()
        assert params.max_iterations is None
        assert params.max_duration_seconds is None

    @pytest.mark.asyncio
    async def test_infinite_loop_stopped_by_iteration_guard(self):
        """while 条件恒真也不会无限跑：达到上限即收口并返回失败。"""
        loop = LoopStep(
            action_id="loop",
            loop_condition="1 == 1",
            max_iterations=3,
            body=Pipeline([AtomicStep(action_id="print")]),
        )

        async def executor(action_id, params, scope, output_vars):
            return ActionResult(success=True, action_id=action_id)

        result = await loop.execute(Scope({}), executor)

        assert result.data is not None
        assert result.data["iterations"] == 3
        assert "max_iterations=3" in str(result.data.get("guard_stopped"))
        # 默认 on_error=stop：护栏收口视为失败，向上传播
        assert result.success is False
