"""BaseAction 耗时埋点单测（离线，不依赖浏览器）

校验「配置 timeout 与实际墙钟耗时」在统一出口被对齐：

- 动作自己上报的 ``execution_time`` 少于实际耗时时，用实际值兜底；
- 实际耗时超过 ``timeout × slow_factor`` 时产出一条 ``action_slow`` WARNING，
  并写进 ``ActionResult.logs``（能落到 actionlogrecord.logs 里被检索到）。
"""

from __future__ import annotations

import asyncio
import time

import pytest

from app.models.execution.action_params import ClickParams
from app.services.execution.actions.base import ActionResult
from app.services.execution.actions.interaction import ClickAction


def _action(timeout: int = 1000) -> ClickAction:
    """构造一个不会被真正执行的 ClickAction（只测耗时埋点）"""
    return ClickAction.new_action(
        mid=1,
        page=object(),  # type: ignore[arg-type] - 埋点不触碰页面
        variables={},
        params=ClickParams(locator={"value": "#go"}, timeout=timeout),
    )


def test_execution_time_is_raised_to_wall_clock():
    action = _action()
    result = ActionResult(success=True, execution_time=0.01)

    action._annotate_timing(result, elapsed=2.5)

    assert result.execution_time == pytest.approx(2.5)


def test_over_budget_records_action_slow():
    action = _action(timeout=1000)
    result = ActionResult(success=False, error="Timeout 1000ms exceeded", execution_time=0.1)

    action._annotate_timing(result, elapsed=5.0)

    assert any("action_slow" in line for line in result.logs)
    assert any("1000ms" in line for line in result.logs)


def test_within_budget_does_not_warn():
    action = _action(timeout=5000)
    result = ActionResult(success=True)

    action._annotate_timing(result, elapsed=1.0)

    assert result.logs == []


def test_zero_timeout_disables_budget():
    """timeout=0 表示禁用超时，也就没有「超预算」可谈"""
    action = _action(timeout=0)
    result = ActionResult(success=True)

    action._annotate_timing(result, elapsed=99.0)

    assert result.logs == []


@pytest.mark.asyncio
async def test_execute_uses_wall_clock_even_if_action_under_reports():
    action = _action()

    async def _slow_execute() -> ActionResult:
        await asyncio.sleep(0.05)
        return ActionResult(success=True, execution_time=0.0)

    action._execute = _slow_execute  # type: ignore[method-assign]

    result = await action.execute()

    assert result.execution_time >= 0.05


class _HangingAction(ClickAction):
    """``_execute`` 永不返回的动作替身（模拟渲染进程冻结 / 网络卡死）。"""

    async def _execute(self) -> ActionResult:  # type: ignore[override]
        await asyncio.sleep(3600)
        return ActionResult(success=True)


@pytest.mark.asyncio
async def test_wall_clock_ceiling_fails_hanging_action():
    """配置 timeout 的动作卡死时，必须在上限内收口并标记 action_timeout

    这是本轮实跑暴露的问题：Playwright 自身的 timeout 在渲染进程冻结时不生效，
    线上出现过 4 分钟零日志的静默挂死。
    """
    action = _HangingAction.new_action(
        mid=1,
        page=object(),  # type: ignore[arg-type]
        variables={},
        params=ClickParams(locator={"value": "#go"}, timeout=1000),
    )

    started = time.monotonic()
    result = await action.execute()
    elapsed = time.monotonic() - started

    assert result.success is False
    assert "action_timeout" in (result.error or "")
    assert elapsed < 3.0, f"应在上限（1.5s + 1s 宽限）内收口，实际 {elapsed:.2f}s"


def test_control_flow_actions_disable_wall_clock_ceiling():
    """loop / if_else / parallel / composite 不能被单动作上限掐死"""
    from app.services.execution.actions.control_flow import (
        CompositeAction,
        IfElseAction,
        LoopAction,
        ParallelAction,
    )

    for cls in (LoopAction, IfElseAction, ParallelAction, CompositeAction):
        assert cls.guard_wall_clock is False, f"{cls.__name__} 不应套墙钟上限"
    assert ClickAction.guard_wall_clock is True


class _CancellationSwallowingAction(ClickAction):
    """模拟 Playwright：``CancelledError`` 被吞掉后继续跑，永远不会按时返回。

    这是本轮实跑暴露的真实形态：超时后 ``asyncio.wait_for`` 会等「取消真正生效」，
    而取消被吞就等于继续无限等——动作看起来完好的，实际挂死 3.5 分钟。
    """

    async def _execute(self) -> ActionResult:  # type: ignore[override]
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            await asyncio.sleep(0.3)  # 吞掉取消后继续"跑"
            return ActionResult(success=True, execution_time=99.0)
        return ActionResult(success=True)


@pytest.mark.asyncio
async def test_wall_clock_ceiling_does_not_wait_for_cancellation():
    """取消被吞时也必须按时收口：超时后**弃管**，不 await 被取消的任务"""
    action = _CancellationSwallowingAction.new_action(
        mid=1,
        page=object(),  # type: ignore[arg-type]
        variables={},
        params=ClickParams(locator={"value": "#go"}, timeout=100),
    )

    started = time.monotonic()
    result = await action.execute()
    elapsed = time.monotonic() - started

    assert result.success is False
    assert "action_timeout" in (result.error or "")
    assert elapsed < 2.0, f"执行应在 1.15s 上限内返回，实际 {elapsed:.2f}s"
