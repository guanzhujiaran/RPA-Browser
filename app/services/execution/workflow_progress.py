"""工作流运行进度上报与 SSE 事件总线

职责：
    1. 执行期埋点 → 单次运行的内存快照（步骤 / 循环轮次 / 计数 / 耗时）；
    2. 快照落库（步骤边界强制、循环轮次节流），作为重启断点恢复的检查点；
    3. 通过进程内事件总线广播 SSE 帧（无订阅者时不构造 JSON）。

范式与 `session_status_bus` 一致：单实例单循环，进程内订阅者表即可；
首帧全量快照 + 心跳注释行 + 终态后关闭，不做 Last-Event-ID 续传。

详见 docs/rpa-workflow-调度外壳计划书.md §10。
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime

from loguru import logger

from app.config import settings
from app.models.database.workflow.models import (
    WorkflowRunStatusEnum,
)
from app.models.runtime.workflow_progress import (
    WORKFLOW_RUN_LOG_SSE_EVENT_NAME,
    WORKFLOW_RUN_SSE_EVENT_NAME,
    LoopRunSummary,
    WorkflowRunLogEvent,
    WorkflowRunProgressData,
)
# 敏感字段脱敏与操作日志（action_logger）共用同一套黑名单，避免两处口径不一致。
# action_logger 不 import 本模块，无循环依赖。
from app.services.execution.action_logger import _redact_sensitive
from app.services.RPA_browser.session.session_status_bus import format_sse_frame
from app.utils.json_utils import (
    dumps_json,
    jsonify,
    shrink_json_payload,
    truncate_text,
)

#: 心跳注释行：不产生 data，不会触发前端事件回调
SSE_HEARTBEAT_COMMENT = ": keep-alive"
#: 单连接待发送队列上限：慢消费者只保留最新若干帧。
#: 纯内存队列（消息不落库），给足容量，避免循环体密集上报时丢消息。
_QUEUE_MAX_SIZE = 512
#: 运行消息环形缓冲：新订阅者补发最近 N 条（同样只在内存里，不写盘）
_LOG_BUFFER_SIZE = 1000

#: 单条事件的固定开销估算（run_id / kind / 字段容器等），只用于字节预算计量
_EVENT_OVERHEAD_BYTES = 256
#: 单条事件的文案 / 错误文本硬上限（UTF-8 字节）：
#: `error` 常是完整 traceback 或接口报文，还会被拼进 `text` 一起驻留内存与 SSE 帧。
_MAX_EVENT_TEXT_BYTES = 8 * 1024


def _log_buffer_max_bytes() -> int:
    """单 run 运行消息环形缓冲的字节预算（0 = 只看条数）。"""
    return max(0, int(settings.workflow_run_log_buffer_max_bytes or 0))


def _log_queue_max_bytes() -> int:
    """单个 SSE 订阅者运行消息队列的字节预算（0 = 只看条数）。"""
    return max(0, int(settings.workflow_run_log_queue_max_bytes or 0))


def _text_bytes(value: str | None) -> int:
    """字符串的 UTF-8 字节数（None / 空串为 0）。"""
    if not value:
        return 0
    return len(value.encode("utf-8", errors="ignore"))


def event_bytes(event: WorkflowRunLogEvent) -> int:
    """一条运行消息在内存里的近似体积（UTF-8 字节 + 固定开销）。

    用于环形缓冲与 SSE 队列的**字节预算**：只按条数限流时，一条数 MB 的
    detail 就能让 1000 条缓冲吃掉 GB 级内存（见《长跑运行内存加固计划书》§3.2）。
    计量必须对同一对象稳定（put/get 两侧一致），所以只依赖事件字段。
    """
    return (
        _text_bytes(event.text)
        + _text_bytes(event.detail)
        + _text_bytes(event.error)
        + _text_bytes(event.action_id)
        + _text_bytes(event.action_name)
        + _text_bytes(event.level)
        + _text_bytes(event.kind)
        + _EVENT_OVERHEAD_BYTES
    )


def truncate_utf8(text: str, max_bytes: int) -> str:
    """按 UTF-8 **字节**硬截断文本（0 / 负数 = 不限制）。

    不能用字符数代替：中文 1 字符 = 3 字节，按字符裁剪会让实际内存上限变成 3 倍。
    """
    if max_bytes <= 0:
        return text
    encoded = text.encode("utf-8", errors="ignore")
    if len(encoded) <= max_bytes:
        return text
    # 截断处可能落在多字节字符中间：ignore 丢弃残缺尾字节，不会产生非法字符
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


class _LogEventQueue(asyncio.Queue[WorkflowRunLogEvent]):
    """带字节预算的运行消息队列（单连接一个）。

    在 asyncio.Queue 的条数上限之外再加一层字节预算：慢消费者只保留最新若干帧，
    超预算丢最旧帧（与原先「队列满丢最旧」的策略一致，只是判据换成字节）。
    """

    def __init__(self, maxsize: int, max_bytes: int) -> None:
        super().__init__(maxsize=maxsize)
        self._max_bytes = max(0, int(max_bytes or 0))
        self._queued_bytes = 0

    @property
    def queued_bytes(self) -> int:
        """当前队列中待发送消息的字节总量。"""
        return self._queued_bytes

    def put_nowait(self, item: WorkflowRunLogEvent) -> None:  # type: ignore[override]
        super().put_nowait(item)
        self._queued_bytes += event_bytes(item)
        self._trim_bytes()

    def get_nowait(self) -> WorkflowRunLogEvent:  # type: ignore[override]
        item = super().get_nowait()
        self._queued_bytes = max(0, self._queued_bytes - event_bytes(item))
        return item

    def _trim_bytes(self) -> None:
        """超出字节预算时丢最旧帧（至少保留最新一条，消息不能凭空消失）。"""
        max_bytes = self._max_bytes or _log_queue_max_bytes()
        if max_bytes <= 0:
            return
        while self._queued_bytes > max_bytes and self.qsize() > 1:
            dropped = super().get_nowait()
            self._queued_bytes = max(0, self._queued_bytes - event_bytes(dropped))


@dataclass
class LoopLayer:
    """一层循环的运行时信息（嵌套循环按 depth 分层记录）。

    打印是全量的（每层都发消息），但**进度维度**（两条进度条）只跟踪最外层，
    所以这里按层独立记录轮次，避免内层把外层的 N/N 覆盖掉。
    """

    name: str = ""
    total: int = 0
    index: int = 0
    max_index: int = 0


#: 展示执行参数时要剔除的嵌套子步骤字段：复合 / 循环 / 分支动作的整棵子树
#: （loopBranch / TrueBranch / steps …）铺开没有意义，还会把消息撑爆
_NESTED_STEP_PARAM_KEYS: tuple[str, ...] = (
    "steps",
    "loopBranch",
    "TrueBranch",
    "FalseBranch",
    "branches",
)


def _display_params(result: object) -> dict | None:
    """取本次执行的**实际参数**（模板替换后）用于展示；无参数返回 None。

    取 `result.replaced_params`（`engine._run_action_core` 落的是替换后的参数，
    正是「这一步用什么跑的」），剔除嵌套子步骤字段；复合 / 循环动作通常没有
    `replaced_params`（其 result 不携带），天然不会泄露子树。
    """
    params = getattr(result, "replaced_params", None)
    if not isinstance(params, dict):
        return None
    display = {k: v for k, v in params.items() if k not in _NESTED_STEP_PARAM_KEYS}
    return display or None


def build_step_detail(result: object, *, max_length: int | None = None) -> str | None:
    """把一次动作执行结果渲染成可展示的明细文本（运行消息的 `detail`）。

    内容 = 执行参数（`replaced_params`，模板替换后的实际入参）
    + 动作返回数据（`ActionResult.data`，JSON 化）
    + 执行过程日志（`ActionResult.logs`，如去重统计），让「运行消息」栏既能看到
    「这一步用什么参数跑的」，也能看到「拿到了什么数据」（如 `fetch_external_data`
    的响应）。参数缺失 / 无内容时自动省略对应行。

    **打印与落库是两件事**：这里产出的 `detail` 只随 SSE 事件转发给前端，
    既不写运行记录表也不进操作日志，不占硬盘，所以默认**不按用户配置裁剪**
    （`workflow_run_log_detail_max_length=0`）。但**不等于无上限**：硬上限
    `workflow_run_log_detail_max_bytes`（默认 32KB）始终生效——长循环里一条数 MB
    的 detail 会被 1000 条环形缓冲 + SSE 队列同步放大成 GB 级内存
    （见《长跑运行内存加固计划书》§3.2）。

    敏感字段（`llm_api_key` / `token` 等）按操作日志同一套黑名单脱敏后再进 SSE——
    虽然不落库，也不该把密钥广播给前端。

    所有行都为空时返回 None（前端不渲染明细行）。
    """
    if result is None:
        return None
    configured = (
        settings.workflow_run_log_detail_max_length if max_length is None else max_length
    )
    hard_bytes = max(0, int(settings.workflow_run_log_detail_max_bytes or 0))
    # 结构裁剪与硬上限取更严者：硬上限按字节，配置按字符（中文 1 字 = 3 字节，
    # 因此用字节数当字符预算只是更严，不会超限）
    limit = min(
        [value for value in (int(configured or 0), hard_bytes) if value > 0] or [0]
    )
    lines: list[str] = []

    display_params = _display_params(result)
    if display_params is not None:
        lines.append(
            "参数: "
            + dumps_json(
                shrink_json_payload(
                    _redact_sensitive(jsonify(display_params)), limit
                )
            )
        )

    data = getattr(result, "data", None)
    if data is not None:
        lines.append(dumps_json(shrink_json_payload(jsonify(data), limit)))

    raw_logs = getattr(result, "logs", None)
    if isinstance(raw_logs, str):
        lines.append(raw_logs)
    elif isinstance(raw_logs, (list, tuple)):
        lines.extend(str(line) for line in raw_logs if line)

    if not lines:
        return None
    text = "\n".join(lines)
    if configured and int(configured) > 0:
        text = truncate_text(text, int(configured))
    # 最后再用字节预算兜底（配置按字符、硬上限按字节，两者可能同时生效）
    return truncate_utf8(text, hard_bytes)


class WorkflowRunProgressBus:
    """进程内运行进度广播（以 run_id 为键）"""

    def __init__(self) -> None:
        self._subscribers: dict[str, set[asyncio.Queue[WorkflowRunProgressData]]] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """绑定事件循环（lifespan 调用），供非循环线程发布时安全投递。"""
        self._loop = loop

    def subscribe(self, run_id: str) -> asyncio.Queue[WorkflowRunProgressData]:
        queue: asyncio.Queue[WorkflowRunProgressData] = asyncio.Queue(
            maxsize=_QUEUE_MAX_SIZE
        )
        self._subscribers.setdefault(run_id, set()).add(queue)
        return queue

    def unsubscribe(
        self, run_id: str, queue: asyncio.Queue[WorkflowRunProgressData]
    ) -> None:
        queues = self._subscribers.get(run_id)
        if queues is None:
            return
        queues.discard(queue)
        if not queues:
            self._subscribers.pop(run_id, None)

    def has_subscribers(self, run_id: str) -> bool:
        return run_id in self._subscribers

    def subscriber_count(self, run_id: str) -> int:
        return len(self._subscribers.get(run_id, ()))

    def publish(self, data: WorkflowRunProgressData) -> None:
        """发布进度快照（无订阅者时直接丢弃，不构造 JSON）。"""
        if not self.has_subscribers(data.run_id):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            if self._loop is None:
                logger.debug(f"运行进度事件无可用事件循环，已丢弃: {data.run_id}")
                return
            self._loop.call_soon_threadsafe(self._publish_now, data)
            return
        self._publish_now(data)

    def _publish_now(self, data: WorkflowRunProgressData) -> None:
        for queue in list(self._subscribers.get(data.run_id, ())):
            self._offer(queue, data)

    @staticmethod
    def _offer(
        queue: asyncio.Queue[WorkflowRunProgressData],
        data: WorkflowRunProgressData,
    ) -> None:
        """投递一帧；队列满则丢最旧帧，保证订阅者最终看到最新状态。"""
        try:
            queue.put_nowait(data)
            return
        except asyncio.QueueFull:
            pass
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
        try:
            queue.put_nowait(data)
        except asyncio.QueueFull:
            logger.warning("运行进度推送队列持续拥塞，已丢弃最新帧")


class WorkflowRunLogBus:
    """运行消息广播（按 run_id）

    与进度总线分开：进度是「全量快照」（后到者直接看最新状态即可），
    消息是「增量事件」（步骤开始/结束，需要逐条展示且不能被覆盖）。
    """

    def __init__(self) -> None:
        self._subscribers: dict[str, set[asyncio.Queue[WorkflowRunLogEvent]]] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self, run_id: str) -> asyncio.Queue[WorkflowRunLogEvent]:
        # 带字节预算的队列：慢消费者超预算时丢最旧帧，避免消息把连接内存撑爆
        queue: asyncio.Queue[WorkflowRunLogEvent] = _LogEventQueue(
            maxsize=_QUEUE_MAX_SIZE, max_bytes=_log_queue_max_bytes()
        )
        self._subscribers.setdefault(run_id, set()).add(queue)
        return queue

    def unsubscribe(
        self, run_id: str, queue: asyncio.Queue[WorkflowRunLogEvent]
    ) -> None:
        queues = self._subscribers.get(run_id)
        if queues is None:
            return
        queues.discard(queue)
        if not queues:
            self._subscribers.pop(run_id, None)

    def has_subscribers(self, run_id: str) -> bool:
        return run_id in self._subscribers

    def publish(self, event: WorkflowRunLogEvent) -> None:
        if not self.has_subscribers(event.run_id):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            if self._loop is None:
                return
            self._loop.call_soon_threadsafe(self._publish_now, event)
            return
        self._publish_now(event)

    def _publish_now(self, event: WorkflowRunLogEvent) -> None:
        for queue in list(self._subscribers.get(event.run_id, ())):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                # 消息可以丢最旧的（保留最新），但单条事件不阻塞执行
                try:
                    queue.get_nowait()
                    queue.put_nowait(event)
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    pass


workflow_run_progress_bus = WorkflowRunProgressBus()
workflow_run_log_bus = WorkflowRunLogBus()
#: 运行中的上报器（run_id -> reporter）：SSE 建连时补发最近消息
workflow_run_reporters: dict[str, "WorkflowRunProgressReporter"] = {}


def get_run_reporter(run_id: str) -> "WorkflowRunProgressReporter | None":
    return workflow_run_reporters.get(run_id)


def release_run_reporter(run_id: str) -> bool:
    """摘除一次运行的上报器（幂等；不存在时返回 False）。

    运行结束的**兜底摘除入口**：task 被取消 / 收口过程抛异常 / 根本没走到
    ``flush()`` 时，`workflow_run_reporters` 里会留下一条已终态的键，连带整份
    运行消息缓冲永久驻留（长循环下可达 GB 级）。调用点见
    ``finalize_run_after_task`` 与周期任务 ``reap_finished_reporters``。
    """
    reporter = workflow_run_reporters.get(run_id)
    if reporter is None:
        return False
    reporter.release()
    return True


def reap_finished_reporters() -> int:
    """周期兜底：清掉「状态非 RUNNING 但仍在表里」的上报器残留。

    Returns:
        本次清掉的键数量。
    """
    stale = [
        run_id
        for run_id, reporter in workflow_run_reporters.items()
        if reporter.data.is_terminal
    ]
    for run_id in stale:
        release_run_reporter(run_id)
    if stale:
        logger.warning(
            f"[WorkflowProgress] 清理已终态的运行上报器残留: {len(stale)} 个, "
            f"run_ids={stale[:20]}"
        )
    return len(stale)


class WorkflowRunProgressReporter:
    """单次运行的进度上报器

    由 `run_workflow` 在创建运行记录后构造，随执行链路透传到 `Scope.progress`：
    - `Pipeline.execute`（仅顶层）上报步骤开始/结束；
    - `LoopStep` 每轮上报循环轮次（只记录最外层循环，避免嵌套覆盖）。
    """

    def __init__(
        self,
        data: WorkflowRunProgressData,
        *,
        step_offset: int = 0,
        persist_interval: float | None = None,
    ) -> None:
        self._data = data
        # 断点恢复时从 checkpoint 之后执行，上报的步骤下标需叠加偏移量
        self._step_offset = step_offset
        self._persist_interval = (
            settings.workflow_run_progress_persist_interval
            if persist_interval is None
            else persist_interval
        )
        self._last_persist_at = 0.0
        self._loop_depth = 2**31 - 1
        # 嵌套循环：depth -> 该层状态（打印按层全量，进度维度只跟踪最外层）
        self._loop_layers: dict[int, LoopLayer] = {}
        self._persist_lock = asyncio.Lock()
        # ── 运行消息（步骤级明细）──
        self._log_seq = 0
        # 条数上限由 _LOG_BUFFER_SIZE 兜底，字节预算由 _log_buffer_max_bytes()
        # 在 append 时按「丢最旧」维护（见 _append_log）；两者与循环次数无关。
        self._log_buffer: deque[WorkflowRunLogEvent] = deque()
        self._log_buffer_bytes = 0
        self._step_started_at: float | None = None
        # ── 运行告警：被 on_error=continue 容忍的失败（= 降级执行）──
        # 这些失败不改变运行结论，但用户需要知道「哪些能力已经降级」，
        # 因此单独计数并在运行结束通知里汇总（见 docs/通知动作与运行告警计划书.md）。
        self._tolerated_count = 0
        self._tolerated_samples: list[str] = []
        # 不同错误「指纹」集合：同一个坏配置在 75 条数据上各失败一次，是 1 个问题
        # 而不是 75 个问题。熔断判定要用「不同问题的数量」，否则批量任务必然误判
        # （2026-11-06 run 4e7b37d：60 次 LLM 额度耗尽被判成运行失败）。
        self._tolerated_signatures: set[str] = set()
        # ── 循环中断计数：循环因体内步骤失败提前中断的次数 ──
        # 命中 >0 时整次运行直接判失败（不看容忍失败阈值/占比），见 run_workflow 汇总段。
        self._loop_abort_count = 0
        # ── 循环聚合：每层循环体内动作的成败计数（loop_finished 时固化）──
        # depth -> [成功数, 失败数]；body_step_* 归「上报时 ≤depth 的最近循环层」，
        # 分支体（if_else）动作没有自己的层，归外层循环（见计划书 §D4）。
        self._loop_body_counts: dict[int, list[int]] = {}
        #: 已结束循环的聚合（每个实例一条）；顶层步骤计数看不见循环体内成败，
        #: 熔断文案与结束通知需要这个维度（见计划书 §D4）。
        self._loop_summaries: list[LoopRunSummary] = []
        # 供 SSE 建连时补发最近消息
        workflow_run_reporters[self._data.run_id] = self

    def history(self) -> list[WorkflowRunLogEvent]:
        """最近的消息（新连接补发用）。

        受 `_LOG_BUFFER_SIZE`（条数）与 `workflow_run_log_buffer_max_bytes`
        （字节）双重约束：返回的副本因此也受限，不会把整份巨型缓冲复制给新连接。
        """
        return list(self._log_buffer)

    @property
    def log_buffer_bytes(self) -> int:
        """环形缓冲当前占用的字节量（监控 / 单测断言用）。"""
        return self._log_buffer_bytes

    def _append_log(self, event: WorkflowRunLogEvent) -> None:
        """写入环形缓冲并按字节预算丢最旧（至少保留最新一条）。"""
        size = event_bytes(event)
        self._log_buffer.append(event)
        self._log_buffer_bytes += size
        max_bytes = _log_buffer_max_bytes()
        while self._log_buffer and (
            len(self._log_buffer) > _LOG_BUFFER_SIZE
            or (max_bytes > 0 and self._log_buffer_bytes > max_bytes)
        ):
            if len(self._log_buffer) <= 1:
                # 单条消息本身就超预算：保留它（消息不能凭空消失），等下一轮再淘汰
                break
            dropped = self._log_buffer.popleft()
            self._log_buffer_bytes = max(
                0, self._log_buffer_bytes - event_bytes(dropped)
            )

    def release(self) -> None:
        """摘除上报器并释放运行消息缓冲（幂等）。

        **必定执行**：`flush()` 的 finally、`run_workflow` 收口段 finally、
        `finalize_run_after_task`（task 结束回调）、以及周期任务
        `reap_finished_reporters` 都会调用它。
        """
        workflow_run_reporters.pop(self._data.run_id, None)
        self._log_buffer.clear()
        self._log_buffer_bytes = 0

    # ─── 运行告警统计（被容忍的失败）───────────────────────

    @property
    def tolerated_count(self) -> int:
        """被 `on_error=continue` 容忍的失败步骤总数（= 降级次数）。"""
        return self._tolerated_count

    @property
    def tolerated_samples(self) -> list[str]:
        """前几条（去重、截断）容忍失败的错误摘要，供结束通知展示。"""
        return list(self._tolerated_samples)

    @property
    def tolerated_signature_count(self) -> int:
        """容忍失败的**不同错误类型**数量（同一错误反复发生只算 1）。

        用于容错熔断：批量循环里「同一个配置坏了」会重复失败上百次，
        按次数熔断会把正常运行打成失败；按「问题种类」才接近用户直觉。
        """
        return len(self._tolerated_signatures)

    @property
    def loop_abort_count(self) -> int:
        """循环因体内步骤失败而中断的次数（>0 = 本次运行结构性失败）。"""
        return self._loop_abort_count

    @property
    def loop_aborted_by_failure(self) -> bool:
        """是否发生过「循环中断失败」——是则运行结论直接判失败。"""
        return self._loop_abort_count > 0

    @property
    def loop_summaries(self) -> list[LoopRunSummary]:
        """已结束循环的聚合统计（每个实例一条，按结束顺序）。

        供熔断文案与结束通知展示循环维度（轮次 + 体内动作成败）；
        顶层 `success_count/failed_count` 只数步骤、循环整体算 1 步，
        看不见体内成败（见 docs/通知动作与运行告警计划书.md §D4）。
        """
        return list(self._loop_summaries)

    def record_tolerated(self, result: object, error: str | None = None) -> None:
        """对外入口：登记一次「被容忍的失败」（供 LoopStep 在标记 tolerated 后补登）。

        为什么需要公开方法：循环级 `on_error=continue` 的 tolerated 标记是在
        `body_step_finished` 上报**之后**才打上的，上报当刻还看不到该标记，
        只能由 LoopStep 事后补登，否则结束通知里的容错样本永远为空。
        """
        self._record_tolerated(result, error)

    def _record_tolerated(self, result: object, error: str | None) -> None:
        """记录一次「被容忍的失败」（幂等：同一条结果只记一次）。

        只做统计，不影响进度 / 成败结论：`on_error=continue` 的语义仍是「继续执行」。
        """
        if getattr(result, "tolerated", False) is not True:
            return
        self._tolerated_count += 1
        text = (error or getattr(result, "error", None) or "未知错误").strip()
        text = text[:200]
        if text:
            # 指纹取前 80 字符：错误里常带资源 id / 动态 id，截断后才能归到同一类问题
            self._tolerated_signatures.add(text[:80])
        if text and text not in self._tolerated_samples:
            if len(self._tolerated_samples) < 3:
                self._tolerated_samples.append(text)

    @property
    def data(self) -> WorkflowRunProgressData:
        return self._data

    # ── 埋点入口 ─────────────────────────────────────────

    def _emit_log(
        self,
        *,
        kind: str,
        text: str,
        level: str = "info",
        detail: str | None = None,
        action_id: str = "",
        action_name: str = "",
        success: bool | None = None,
        duration_ms: float | None = None,
        error: str | None = None,
        loop_index: int = 0,
        loop_total: int = 0,
        depth: int = 0,
    ) -> None:
        """构造并广播一条运行消息（同时写入环形缓冲，供新连接补发）。

        Args:
            depth: 嵌套层级（0=顶层步骤，1=最外层循环体内……），前端据此缩进。
        """
        self._log_seq += 1
        # 单条事件硬上限：文案 / 错误 / 明细都不能无限长（0 表示不限制的配置
        # 已被 build_step_detail 折算成硬上限，这里再兜一层，防止调用方直传大字符串）
        text = truncate_utf8(text, _MAX_EVENT_TEXT_BYTES)
        if error:
            error = truncate_utf8(error, _MAX_EVENT_TEXT_BYTES)
        if detail:
            # 明细按配置的硬上限收口（下限取文案上限，避免配置成 0 时反而更大）
            detail = truncate_utf8(
                detail,
                max(
                    _MAX_EVENT_TEXT_BYTES,
                    int(settings.workflow_run_log_detail_max_bytes or 0),
                ),
            )
        event = WorkflowRunLogEvent(
            run_id=self._data.run_id,
            seq=self._log_seq,
            ts=datetime.now(),
            kind=kind,
            level=level,
            text=text,
            detail=detail,
            action_id=action_id,
            action_name=action_name,
            step_index=self._data.current_step_index,
            total_steps=self._data.total_steps,
            success=success,
            duration_ms=duration_ms,
            error=error,
            loop_index=loop_index,
            loop_total=loop_total,
            depth=depth,
        )
        self._append_log(event)
        workflow_run_log_bus.publish(event)

    async def step_started(self, index: int, action_id: str, name: str = "") -> None:
        """顶层步骤开始：更新当前步骤并立即推送。

        同时清空循环维度：新步骤意味着上一轮循环已经结束，继续展示旧轮次会让
        进度条停在 100%（N/N）而实际仍在执行后续步骤。
        """
        self._data.current_step_index = self._step_offset + max(index, 0)
        self._data.current_step_name = name or action_id
        self._reset_loop()
        self._data.updated_at = datetime.now()
        self._refresh_duration()
        self._step_started_at = time.monotonic()

        display_index = self._data.current_step_index + 1
        total = self._data.total_steps
        position = f"{display_index}/{total}" if total else str(display_index)
        self._emit_log(
            kind="step_started",
            text=f"开始步骤 {position}：{self._data.current_step_name}",
            action_id=action_id,
            action_name=self._data.current_step_name,
        )

        await self._persist(force=False)
        self._publish()

    async def loop_finished(
        self, action_id: str, depth: int = 1, *, aborted_by_failure: bool = False
    ) -> None:
        """一层循环结束：发消息（每层都发）；结束的是跟踪层时清空循环维度。

        Args:
            depth: 结束的循环所在层级（1=最外层）。内层结束不动进度维度。
            aborted_by_failure: 该层循环是否**因体内步骤失败而中断**（区别于
                break_condition 的正常提前退出）。命中一次即视为运行级失败。
        """
        if aborted_by_failure:
            # 循环中断属于结构性失败：单独计数，run_workflow 据此直接判失败，
            # 不再走「容忍失败阈值 / 失败占比」判定。
            self._loop_abort_count += 1
        layer = self._loop_layers.pop(depth, None)
        if layer is None:
            return
        finished_name = layer.name or action_id
        # 用「实际执行到的最大轮次」：break/continue 提前退出时最后一轮小于总数
        finished_index = max(layer.index, layer.max_index)
        finished_total = layer.total
        # 固化本层聚合（轮次 + 体内动作成败）供熔断文案 / 结束通知使用
        body = self._loop_body_counts.pop(depth, None)
        self._loop_summaries.append(
            LoopRunSummary(
                name=finished_name,
                depth=depth,
                rounds=finished_index,
                rounds_planned=finished_total,
                body_success=body[0] if body else 0,
                body_failed=body[1] if body else 0,
                aborted_by_failure=aborted_by_failure,
            )
        )
        # 只有被跟踪的那层（最外层）结束才把进度维度回落，内层结束不影响进度条
        if depth <= self._loop_depth:
            self._reset_loop()
        self._data.updated_at = datetime.now()
        self._refresh_duration()
        if finished_total and finished_index < finished_total:
            # 没跑满：明确写实际轮次，避免界面显示「共 35 轮」而实际只处理了 2 条
            rounds = f"执行 {finished_index}/{finished_total} 轮，提前退出"
        elif finished_total:
            rounds = f"共 {finished_total} 轮"
        else:
            rounds = f"共 {finished_index} 轮"
        self._emit_log(
            kind="loop_finished",
            text=f"循环「{finished_name}」结束（{rounds}）",
            action_id=action_id,
            action_name=finished_name,
            loop_index=finished_index,
            loop_total=finished_total,
            depth=depth,
        )
        await self._persist(force=True)
        self._publish()

    def _reset_loop(self) -> None:
        self._data.loop_action_name = ""
        self._data.loop_index = 0
        self._data.loop_total = 0
        self._data.loop_total_known = True
        self._data.loop_body_completed = 0
        self._data.loop_body_total = 0
        self._data.loop_body_step_name = ""
        self._loop_depth = 2**31 - 1
        self._loop_layers.clear()
        # 循环层清空后，未结束循环的体内计数失去归属，一并清掉
        # （已固化的 _loop_summaries 不动，要在运行级保留）
        self._loop_body_counts.clear()

    async def step_finished(
        self,
        success: bool,
        error: str | None = None,
        *,
        result: object = None,
    ) -> None:
        """顶层步骤结束：完成数 / 成功失败计数递增，步骤边界强制落库。

        Args:
            success: 步骤是否成功。
            error: 失败原因。
            result: 步骤的 `ActionResult`；传入时把动作返回内容渲染成 `detail`
                一并推送（如 `fetch_external_data` 的接口响应）。
        """
        self._data.completed_steps += 1
        if success:
            self._data.success_count += 1
        else:
            self._data.failed_count += 1
            self._record_tolerated(result, error)
        self._data.updated_at = datetime.now()
        self._refresh_duration()

        duration_ms = (
            (time.monotonic() - self._step_started_at) * 1000
            if self._step_started_at is not None
            else None
        )
        self._step_started_at = None
        name = self._data.current_step_name
        total = self._data.total_steps
        position = f"{self._data.completed_steps}/{total}" if total else str(
            self._data.completed_steps
        )
        cost = f"，耗时 {duration_ms / 1000:.1f}s" if duration_ms is not None else ""
        if success:
            text = f"完成步骤 {position}：{name}{cost}"
        else:
            text = f"步骤 {position} 失败：{name}{cost}｜{error or '未知错误'}"
        self._emit_log(
            kind="step_finished",
            text=text,
            level="success" if success else "error",
            detail=build_step_detail(result),
            action_id=name,
            action_name=name,
            success=success,
            duration_ms=duration_ms,
            error=error,
        )

        await self._persist(force=True)
        self._publish()

    async def loop_iteration(
        self,
        *,
        action_id: str,
        name: str,
        index: int,
        total: int,
        depth: int,
        body_total: int = 0,
    ) -> None:
        """循环轮次开始（**每层都发消息**，进度维度只跟踪最外层）。

        Args:
            index: 当前轮次（1 基）。
            total: 总轮次；0 表示不可知（condition 循环 / 分母运行时才求出）。
            depth: 循环嵌套深度（1=最外层）。打印按层全量，进度条只跟踪最外层。
            body_total: 循环体内的动作总数（第二条进度条的分母）。
        """
        loop_name = name or action_id
        layer = self._loop_layers.setdefault(depth, LoopLayer(name=loop_name))
        layer.name = loop_name
        layer.total = total
        layer.index = index
        layer.max_index = max(layer.max_index, index)

        # 进度维度：只采纳更浅（更外层）的循环，避免内层把外层的 N/N 覆盖掉
        if depth <= self._loop_depth:
            self._loop_depth = depth
            self._data.loop_action_name = loop_name
            self._data.loop_index = index
            self._data.loop_total = total
            self._data.loop_total_known = total > 0
            # 新一轮：循环体内动作进度归零
            self._data.loop_body_completed = 0
            self._data.loop_body_total = body_total
            self._data.loop_body_step_name = ""
            self._data.updated_at = datetime.now()
            self._refresh_duration()

        text = (
            f"第 {index}/{total} 轮 · 循环「{loop_name}」"
            if total > 0
            else f"已执行 {index} 轮 · 循环「{loop_name}」"
        )
        self._emit_log(
            kind="loop_iteration",
            text=text,
            action_id=action_id,
            action_name=loop_name,
            loop_index=index,
            loop_total=total,
            depth=depth,
        )

        await self._persist(force=False)
        self._publish()

    def _layer_key_for(self, depth: int) -> int | None:
        """取 ≤ depth 的最近一层循环的 depth 键（体内动作计数归属用）。

        分支体 / 分支体里的分支体上报时 depth 会比实际循环层更深（用于缩进），
        它们本身不占用循环层，体内动作计数归外层循环。
        """
        if depth in self._loop_layers:
            return depth
        for known_depth in sorted(self._loop_layers, reverse=True):
            if known_depth <= depth:
                return known_depth
        return None

    def _layer_for(self, depth: int):
        """取 ≤ depth 的最近一层循环状态（嵌套分支体没有自己的层）。

        分支体 / 分支体里的分支体上报时 depth 会比实际循环层更深（用于缩进），
        它们本身不占用进度条，但消息里的「第 N 轮」要沿用外层循环的轮次，
        否则会显示成「第 0 轮」。
        """
        key = self._layer_key_for(depth)
        return self._loop_layers.get(key) if key is not None else None

    async def loop_body_step(
        self, completed: int, total: int, step_name: str = "", depth: int = 1
    ) -> None:
        """本轮循环体内的动作进度（第二条进度条）。

        只更新**被跟踪的那层**（最外层）的进度；嵌套内层的动作不参与进度条，
        但消息照发（打印与进度是两件事）。

        Args:
            completed: 本轮已完成的动作数。
            total: 本轮动作总数（0 表示未知/非循环体）。
            step_name: 当前动作名。
            depth: 所在层级。
        """
        if depth != self._loop_depth or not self._data.loop_action_name:
            return
        if total <= 0:
            return
        self._data.loop_body_completed = max(0, completed)
        self._data.loop_body_total = total
        self._data.loop_body_step_name = step_name
        self._data.updated_at = datetime.now()
        self._refresh_duration()
        await self._persist(force=False)
        self._publish()

    # ── 循环体内动作的运行消息 ─────────────────────────

    async def body_step_started(
        self, index: int, total: int, step_name: str = "", *, depth: int = 1
    ) -> None:
        """循环体内一个动作开始：更新「本轮动作」进度并发一条消息。

        只发消息，不进 `completed_steps` / 成功失败计数（循环整体才算一个顶层步骤）。
        嵌套多少层都发，前端按 `depth` 逐级缩进展示。
        """
        await self.loop_body_step(index, total, step_name, depth=depth)
        layer = self._layer_for(depth)
        position = f"{index + 1}/{total}" if total else str(index + 1)
        # 顶层 if_else 的分支体不在循环里（没有轮次），消息不要硬凑「第 0 轮」
        prefix = f"第 {layer.index} 轮 · " if layer else ""
        self._emit_log(
            kind="body_step_started",
            text=f"{prefix}动作 {position}：{step_name}",
            action_id=step_name,
            action_name=step_name,
            loop_index=layer.index if layer else 0,
            loop_total=layer.total if layer else 0,
            depth=depth,
        )

    async def body_step_finished(
        self,
        index: int,
        total: int,
        step_name: str = "",
        success: bool = True,
        error: str | None = None,
        *,
        result: object = None,
        duration_ms: float | None = None,
        depth: int = 1,
    ) -> None:
        """循环体内一个动作结束：更新进度并发一条消息。

        消息只走 SSE、不落库，因此**全量打印**（嵌套层也一样）：成功/失败都附
        `detail`（动作返回内容），由前端按轮次分批收拢、按层级嵌套展示。
        """
        await self.loop_body_step(index, total, step_name, depth=depth)
        if not success:
            self._record_tolerated(result, error)
        # 体内动作成败按层累计（loop_finished 时固化成 LoopRunSummary）：
        # 顶层步骤计数看不见循环体内成败，熔断/通知需要这个维度。
        layer_key = self._layer_key_for(depth)
        if layer_key is not None:
            counts = self._loop_body_counts.setdefault(layer_key, [0, 0])
            counts[0 if success else 1] += 1
        layer = self._layer_for(depth)
        round_index = layer.index if layer else 0
        round_total = layer.total if layer else 0
        position = f"{index}/{total}" if total else str(index)
        cost = f"，耗时 {duration_ms / 1000:.1f}s" if duration_ms is not None else ""
        # 顶层 if_else 的分支体不在循环里（没有轮次），消息不要硬凑「第 0 轮」
        prefix = f"第 {round_index} 轮 · " if layer else ""
        if success:
            text = f"{prefix}动作 {position}：{step_name}{cost}"
        else:
            text = (
                f"{prefix}动作 {position} 失败：{step_name}"
                f"{cost}｜{error or '未知错误'}"
            )
        detail = build_step_detail(result)
        self._emit_log(
            kind="body_step_finished",
            text=text,
            level="success" if success else "error",
            detail=detail,
            action_id=step_name,
            action_name=step_name,
            success=success,
            duration_ms=duration_ms,
            error=error,
            loop_index=round_index,
            loop_total=round_total,
            depth=depth,
        )

    async def flush(
        self,
        *,
        status: WorkflowRunStatusEnum | str,
        error_message: str | None = None,
        duration_ms: float | None = None,
    ) -> WorkflowRunProgressData:
        """运行收口：写入终态并推送终态帧（SSE 端收到后关闭连接）。

        `release()` 放在 `finally`：即使推送 / 落库抛异常，也必定摘除上报器并
        释放运行消息缓冲（否则已终态的键会连带 GB 级缓冲永久驻留）。
        重复调用是幂等的（release 内部 pop 不存在的键是空操作）。
        """
        try:
            return await self._flush_inner(
                status=status,
                error_message=error_message,
                duration_ms=duration_ms,
            )
        finally:
            self.release()

    async def _flush_inner(
        self,
        *,
        status: WorkflowRunStatusEnum | str,
        error_message: str | None = None,
        duration_ms: float | None = None,
    ) -> WorkflowRunProgressData:
        self._data.status = str(status)
        self._data.error_message = error_message
        if duration_ms is not None:
            self._data.duration_ms = duration_ms
        else:
            self._refresh_duration()
        self._data.updated_at = datetime.now()
        if self._data.is_terminal:
            self._data.finished_at = datetime.now()

        # 先发「运行结束」消息，再发终态进度（终态进度会让 SSE 关闭连接）
        # 文案只给可数结果，不下「成功/失败」结论：有资源记录时按资源成功数
        # 报成功循环轮次，纯步骤工作流按成功步骤数报步骤。
        status_value = self._data.status
        level = {
            "interrupted": "warn",
            "cancelled": "warn",
        }.get(status_value, "info")
        if self._data.resource_total > 0:
            summary = (
                f"运行结束：成功循环 {self._data.resource_success} 轮"
                f"（共 {self._data.resource_total} 条资源）"
            )
        else:
            success_steps = self._data.success_count
            total_steps = self._data.total_steps
            if total_steps <= 0:
                steps = f"成功 {success_steps} 步"
            elif success_steps == total_steps:
                steps = f"成功 {total_steps} 步"
            else:
                steps = f"成功 {success_steps}/{total_steps} 步"
            summary = f"运行结束：{steps}"
        if error_message:
            summary = f"{summary}｜{error_message}"
        self._emit_log(
            kind="run_finished",
            text=summary,
            level=level,
            success=status_value == "success",
            error=error_message,
        )

        await self._persist(force=True)
        self._publish()
        # 运行已结束：不再需要补发缓冲（晚到的订阅者看 DB 快照即可）。
        # 真正的摘除在 flush() 的 finally（这里不做，避免掩盖 release 的唯一入口）。
        return self._data

    # ── 内部：落库与推送 ─────────────────────────────────

    def _refresh_duration(self) -> None:
        elapsed = (datetime.now() - self._data.started_at).total_seconds() * 1000
        self._data.duration_ms = max(elapsed, 0.0)

    async def _persist(self, *, force: bool) -> None:
        """落库快照；循环轮次按最小间隔节流，步骤边界与终态强制写。"""
        now = time.monotonic()
        if not force and now - self._last_persist_at < self._persist_interval:
            return

        # 同一 run 的并发写合并：拿不到锁说明已有写在进行，直接跳过本次（最新快照仍会被后续写入）
        if self._persist_lock.locked():
            return
        async with self._persist_lock:
            self._last_persist_at = now
            try:
                from app.services.execution.crud_service.workflow_run_crud import (
                    workflow_run_crud_svr,
                )

                await workflow_run_crud_svr.update_progress(
                    run_id=self._data.run_id,
                    completed_steps=self._data.completed_steps,
                    current_step_index=self._data.current_step_index,
                    current_step_name=self._data.current_step_name,
                    loop_action_name=self._data.loop_action_name,
                    loop_index=self._data.loop_index,
                    loop_total=self._data.loop_total,
                    loop_body_completed=self._data.loop_body_completed,
                    loop_body_total=self._data.loop_body_total,
                    loop_body_step_name=self._data.loop_body_step_name,
                    success_count=self._data.success_count,
                    failed_count=self._data.failed_count,
                )
            except Exception as exc:  # noqa: BLE001 - 进度是旁路关注点，绝不打断执行
                logger.warning(
                    f"[WorkflowProgress] 进度落库失败（不阻断执行）: "
                    f"run={self._data.run_id}, error={exc}"
                )

    def _publish(self) -> None:
        workflow_run_progress_bus.publish(self._data)


async def iter_workflow_run_events(
    initial: WorkflowRunProgressData,
    *,
    heartbeat_interval: float,
    backlog: list[WorkflowRunLogEvent] | None = None,
) -> AsyncIterator[str]:
    """产出 SSE 文本帧：进度快照 + 运行消息 + 心跳；终态帧后结束。

    同一条连接承载两类事件：
      - `workflow_run_progress`：全量进度快照（覆盖式，看到最新即可）；
      - `workflow_run_log`：步骤级明细（增量，逐条展示在「运行消息」栏）。

    Args:
        backlog: 建连时补发的最近消息（上报器仍在内存时提供），避免半路打开
            只看到后续步骤。

    客户端断开时生成器被关闭，`finally` 中反订阅，订阅者表不会残留。
    """
    run_id = initial.run_id
    progress_queue = workflow_run_progress_bus.subscribe(run_id)
    log_queue = workflow_run_log_bus.subscribe(run_id)
    logger.info(
        f"工作流运行 SSE 已连接: run={run_id} "
        f"当前连接数={workflow_run_progress_bus.subscriber_count(run_id)}"
    )
    try:
        terminal_at_connect = initial.is_terminal
        yield format_sse_frame(
            WORKFLOW_RUN_SSE_EVENT_NAME, initial.model_dump_json()
        )
        for event in backlog or []:
            yield format_sse_frame(
                WORKFLOW_RUN_LOG_SSE_EVENT_NAME, event.model_dump_json()
            )
        # 建连时运行已结束：首帧即终态，无需继续占用连接。
        # 注意用建连瞬间的快照判断：`initial` 可能是与上报器共享的活对象，
        # 生成器挂起期间它的状态会被后续进度改写。
        if terminal_at_connect:
            return
        while True:
            progress_task = asyncio.create_task(progress_queue.get())
            log_task = asyncio.create_task(log_queue.get())
            done, pending = await asyncio.wait(
                {progress_task, log_task},
                timeout=heartbeat_interval,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if not done:
                yield f"{SSE_HEARTBEAT_COMMENT}\n\n"
                continue

            terminal = False
            if progress_task in done:
                data = progress_task.result()
                yield format_sse_frame(
                    WORKFLOW_RUN_SSE_EVENT_NAME, data.model_dump_json()
                )
                terminal = data.is_terminal
            if log_task in done:
                event = log_task.result()
                yield format_sse_frame(
                    WORKFLOW_RUN_LOG_SSE_EVENT_NAME, event.model_dump_json()
                )
            if terminal:
                # 终态帧之前可能还排着一条 run_finished 消息（先发消息、后发终态），
                # 这里排空剩余消息再关闭，保证「运行结束」一定可见。
                while True:
                    try:
                        pending_event = log_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    yield format_sse_frame(
                        WORKFLOW_RUN_LOG_SSE_EVENT_NAME,
                        pending_event.model_dump_json(),
                    )
                return
    finally:
        workflow_run_progress_bus.unsubscribe(run_id, progress_queue)
        workflow_run_log_bus.unsubscribe(run_id, log_queue)
        logger.info(
            f"工作流运行 SSE 已断开: run={run_id} "
            f"剩余连接数={workflow_run_progress_bus.subscriber_count(run_id)}"
        )