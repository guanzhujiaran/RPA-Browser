"""点击前的「页面是否产帧」探测与策略收口（站点无关的通用机制）

背景
----
Playwright 的可操作性轮询（元素是否 visible / stable / 可命中）依赖渲染线程的
``requestAnimationFrame``。有头 Chromium 跑在 Xvfb、页面被遮挡或退到后台时 rAF
可能完全不触发，"等元素稳定" 就永远等不到结论——日志里还看不出原因（看到的是
"点击很慢"，不是"页面没渲染"）。

本模块只做四件**通用**的事，不含任何站点 / 选择器 / 业务分支：

1. **点击前**用不依赖 rAF 的帧探测（``setTimeout`` 收尾）判断页面是否产帧，
   结果按页缓存 TTL（首帧代价 300ms，之后一个 TTL 窗口内不再探测）；
2. 确认「未产帧」后按策略收口：``force``（跳过 actionability，rAF 无关）或
   ``fail``（直接判失败），并把 ``page_frame_stalled`` 写进日志与错误信息；
3. 给元素解析阶段一个「配置 timeout + 宽限」的预算（``resolve_budget_seconds``），
   避免页面冻结时 ``wait_for`` / ``is_visible`` 这类 in-page 调用静默挂死；
4. 可选地在点击前后统计 ``pointerdown`` / ``mousedown`` / ``click`` 事件，
   **纯诊断**：只写日志与动作结果，既不触发 ``force``，也不影响重试 / 失败判定。

**这里不设点击墙钟上限**：各点击步骤本身的耗时由动作配置的 ``timeout`` 与元素解析
预算约束，整条动作挂死由动作层（``BaseAction`` 的统一墙钟兜底）收口。原先再加一层
``timeout × 倍率`` 的点击预算只会把「页面慢」误判成「鼠标事件未派发」，与其衍生的
重试判定一起删除。
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import dataclass, replace
from typing import Any

from loguru import logger
from playwright.async_api import Locator

from app.models.execution.enums import FrameStallPolicyEnum
from app.services.RPA_browser.session.page_health import (
    FrameProgress,
    probe_frame_progress,
)

#: 错误信息里用于区分「页面未产帧」的稳定标记（告警 / 日志检索都靠它）
FRAME_STALLED_MARKER = "page_frame_stalled"

#: 元素解析阶段的宽限（秒）：解析 = ``wait_for(attached)`` + 即时状态探测，
#: 正常都远小于配置 timeout。超过 ``timeout + 宽限`` 仍未返回，只能是页面冻结 /
#: 无响应（实测可静默挂死数分钟），必须由外层截断。
RESOLVE_GRACE_SECONDS: float = 1.5

#: 帧探测快照挂在页面对象上的属性名（按页隔离，避免全局字典持有页面引用）
_FRAME_SNAPSHOT_ATTR = "_rpa_frame_progress_snapshot"


def resolve_budget_seconds(timeout_ms: float | None) -> float | None:
    """元素解析的总预算（秒）；``timeout_ms`` 为空 / 非正数时不设上限。"""
    if timeout_ms is None or timeout_ms <= 0:
        return None
    return timeout_ms / 1000.0 + RESOLVE_GRACE_SECONDS


#: 鼠标事件计数脚本：挂在目标 frame 的 ``window`` 捕获阶段（站点无关）。
#:
#: 每次点击前都重新注册监听：``document.open/write`` 会清空旧监听但保留 window
#: 自定义属性，只重装才能避免「属性还在、监听已没」的假零计数；同一函数 + 同一
#: 捕获标记重复 ``addEventListener`` 按 DOM 规范幂等。
_ARM_DISPATCH_PROBE_SCRIPT = """
() => {
  const win = window;
  if (!win.__rpaClickDispatch) {
    win.__rpaClickDispatch = { pointerdown: 0, mousedown: 0, click: 0 };
  }
  const state = win.__rpaClickDispatch;
  if (!state.handlers) {
    state.handlers = {
      pointerdown: () => { state.pointerdown += 1; },
      mousedown: () => { state.mousedown += 1; },
      click: () => { state.click += 1; },
    };
  }
  win.addEventListener("pointerdown", state.handlers.pointerdown, true);
  win.addEventListener("mousedown", state.handlers.mousedown, true);
  win.addEventListener("click", state.handlers.click, true);
  return {
    pointerdown: state.pointerdown,
    mousedown: state.mousedown,
    click: state.click,
  };
}
"""

#: 回读鼠标事件计数；计数状态丢失（新窗口）时返回 null，诊断结果为「未知」。
_READ_DISPATCH_PROBE_SCRIPT = """
() => {
  const state = window.__rpaClickDispatch;
  if (!state) return null;
  return {
    pointerdown: state.pointerdown,
    mousedown: state.mousedown,
    click: state.click,
  };
}
"""

#: 挂载 / 回读诊断脚本的墙钟上限（秒）：页面冻结时 ``evaluate`` 同样不会返回。
_DISPATCH_PROBE_TIMEOUT_SECONDS: float = 1.0

#: 挂到异常上、供动作层写入 ``ActionResult.logs`` 的诊断快照属性名。
_DISPATCH_PROBE_ATTR = "_rpa_dispatch_probe"


@dataclass(frozen=True, slots=True)
class MouseEventCounts:
    """一次点击前后的鼠标事件计数（纯诊断值对象）。"""

    pointerdown: int = 0
    mousedown: int = 0
    click: int = 0

    @classmethod
    def of(cls, raw: Any) -> MouseEventCounts | None:
        """边界转换：``locator.evaluate`` 返回的 JS 对象 → 值对象；无法解析返回 None。"""
        if not isinstance(raw, dict):  # 唯一边界转换点：JS → Python
            return None
        try:
            return cls(
                pointerdown=max(0, int(raw.get("pointerdown", 0))),
                mousedown=max(0, int(raw.get("mousedown", 0))),
                click=max(0, int(raw.get("click", 0))),
            )
        except (TypeError, ValueError):
            return None

    @property
    def total(self) -> int:
        """三类事件计数之和（仅用于判断本次点击有没有产生输入事件）。"""
        return self.pointerdown + self.mousedown + self.click

    def describe(self) -> str:
        return (
            f"pointerdown={self.pointerdown} mousedown={self.mousedown} "
            f"click={self.click} total={self.total}"
        )


@dataclass(frozen=True, slots=True)
class ClickDispatchProbe:
    """点击前后鼠标事件计数的诊断快照；不参与 force / 重试 / 失败判定。"""

    before: MouseEventCounts | None = None
    after: MouseEventCounts | None = None
    error: str | None = None

    @classmethod
    def empty(cls, error: str | None = None) -> ClickDispatchProbe:
        """计数不可用时的空快照（保留失败原因，便于排查诊断本身为何没工作）。"""
        return cls(error=error)

    @property
    def delta(self) -> MouseEventCounts | None:
        """点击前后计数差值；任一侧未采集到时为 None。"""
        if self.before is None or self.after is None:
            return None
        return MouseEventCounts(
            pointerdown=self.after.pointerdown - self.before.pointerdown,
            mousedown=self.after.mousedown - self.before.mousedown,
            click=self.after.click - self.before.click,
        )

    @property
    def dispatched(self) -> bool | None:
        """是否观察到鼠标事件：True=已派发，False=未派发，None=无法判定。"""
        delta = self.delta
        return None if delta is None else delta.total > 0

    def describe(self) -> str:
        before = self.before.describe() if self.before else "<未采集>"
        after = self.after.describe() if self.after else "<未采集>"
        delta = self.delta.describe() if self.delta else "<无法计算>"
        state = self.dispatched
        state_text = "未知" if state is None else ("已派发" if state else "未派发")
        suffix = f"; 诊断异常={self.error}" if self.error else ""
        return (
            f"鼠标事件诊断: 点击前[{before}] 点击后[{after}] 增量[{delta}] "
            f"派发状态={state_text}{suffix}"
        )


def dispatch_probe_of_error(exc: BaseException) -> ClickDispatchProbe | None:
    """读取异常上附着的诊断快照（动作层写 ``ActionResult.logs`` 用）。"""
    probe = getattr(exc, _DISPATCH_PROBE_ATTR, None)
    return probe if isinstance(probe, ClickDispatchProbe) else None


def _attach_dispatch_probe(exc: BaseException, probe: ClickDispatchProbe) -> None:
    """把诊断快照挂到异常上，绝不改变异常本身的类型与语义。"""
    with contextlib.suppress(Exception):
        setattr(exc, _DISPATCH_PROBE_ATTR, probe)


async def _read_dispatch_counts(target: Locator, script: str) -> MouseEventCounts | None:
    """执行诊断脚本并转成值对象；任何失败都降级为 None（不影响点击本身）。"""
    try:
        task = asyncio.ensure_future(target.evaluate(script))
        if not await wait_bounded(task, _DISPATCH_PROBE_TIMEOUT_SECONDS):
            logger.debug("[ClickGuard] 鼠标事件诊断 evaluate 超时（忽略）")
            return None
        return MouseEventCounts.of(await task)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 纯诊断，不能影响点击
        logger.debug(f"[ClickGuard] 鼠标事件诊断不可用（忽略）: {exc}")
        return None


class ClickTimeoutError(RuntimeError):
    """点击相关的可诊断失败（页面未产帧 / 元素解析超出预算）。"""

    def __init__(
        self,
        message: str,
        *,
        elapsed_seconds: float = 0.0,
        frame_progress: FrameProgress | None = None,
    ) -> None:
        super().__init__(message)
        self.elapsed_seconds = elapsed_seconds
        self.frame_progress = frame_progress


class PageFrameStalledError(ClickTimeoutError):
    """确认页面未产帧（rAF 不推进）导致点击无法完成。"""


@dataclass(frozen=True)
class ClickOptions:
    """一次点击的通用参数（对齐 Playwright ``locator.click`` 的关键字子集）。

    只放机制参数，不放业务语义：点哪个元素由定位器决定，点几次 / 用哪个键由这里决定。
    """

    button: str = "left"
    click_count: int = 1
    delay_ms: float = 0.0
    modifiers: tuple[str, ...] = ()
    x: float | None = None
    y: float | None = None
    trial: bool = False
    force: bool = False

    async def run(
        self,
        locator: Locator,
        *,
        timeout_ms: float,
        force: bool | None = None,
        double: bool = False,
    ) -> None:
        """执行一次点击（``double=True`` 走 dblclick）。"""
        effective_force = self.force if force is None else force
        position = (
            None if self.x is None or self.y is None else {"x": self.x, "y": self.y}
        )
        modifiers = list(self.modifiers) if self.modifiers else None
        if double:
            await locator.dblclick(
                button=self.button,
                delay=self.delay_ms,
                force=effective_force,
                modifiers=modifiers,
                position=position,
                timeout=timeout_ms,
            )
            return
        await locator.click(
            button=self.button,
            click_count=self.click_count,
            delay=self.delay_ms,
            force=effective_force,
            modifiers=modifiers,
            position=position,
            trial=self.trial,
            timeout=timeout_ms,
        )


@dataclass(frozen=True)
class ClickGuardConfig:
    """点击前的帧探测配置（全部来自动作参数）。

    Attributes:
        timeout_ms: 动作配置的 timeout（毫秒），原样交给 Playwright；``<=0`` 表示不设。
        frame_probe_window_ms: 帧探测窗口（毫秒）；``<=0`` 关闭帧探测。
        frame_probe_ttl_seconds: 帧探测结果的有效期（秒）：一个页面在一个 TTL
            窗口内只探测一次，避免给每次点击都加 300ms。
        stall_policy: 确认未产帧后的策略。
        dispatch_probe: 是否在点击前后采集鼠标事件计数。**纯诊断**，不参与
            force / 重试 / 失败判定；默认关闭，避免给所有点击都加两次 evaluate。
    """

    timeout_ms: float = 30000.0
    frame_probe_window_ms: float = 300.0
    frame_probe_ttl_seconds: float = 30.0
    stall_policy: FrameStallPolicyEnum = FrameStallPolicyEnum.FORCE
    dispatch_probe: bool = False

    def describe(self) -> str:
        return f"timeout={self.timeout_ms:.0f}ms"


@dataclass(frozen=True)
class ClickGuardOutcome:
    """护栏执行结果（供动作层写日志 / 做告警）。"""

    elapsed_seconds: float = 0.0
    forced: bool = False
    frame_progress: FrameProgress | None = None
    #: 鼠标事件计数诊断快照；``None`` 表示未开启 / 不可用（不影响点击结果）。
    dispatch: ClickDispatchProbe | None = None


@dataclass(frozen=True)
class _FrameSnapshot:
    """按页缓存的帧探测快照。"""

    progress: FrameProgress
    measured_at: float


async def wait_bounded(task: "asyncio.Task[Any]", timeout: float | None) -> bool:
    """等待任务完成，超时返回 False（**不 await 被取消的任务**）。

    为什么不能直接用 ``asyncio.wait_for`` / ``await task``：Playwright 调用（尤其
    经过 botright / undetected 封装后）对 ``CancelledError`` 的处理不可靠——取消
    请求可能被吞掉，``wait_for`` 于是进入「等待取消真正生效」的等待，最终表现为
    **动作永远不返回**（本轮实跑复现：点击卡在 21:42，3.5 分钟零日志）。

    所以这里只做三件事：``asyncio.wait`` 观察完成状态 → 超时就 ``cancel()`` →
    **立即返回**。被弃管的任务用 done-callback 吞掉后续异常，不让它污染事件循环
    或触发 "exception was never retrieved"。

    Returns:
        True=已完成（异常由调用方 ``await`` / ``task.result()`` 取回）；
        False=超时（任务已取消并弃管）。
    """
    if timeout is None:
        await task
        return True
    done, _pending = await asyncio.wait({task}, timeout=max(0.0, timeout))
    if done:
        return True
    _detach_task(task)
    return False


def _detach_task(task: "asyncio.Task[Any]") -> None:
    """取消并脱离任务：不等待、不抛错，仅记录后续异常。"""
    task.add_done_callback(_log_detached_exception)
    task.cancel()


def _log_detached_exception(task: "asyncio.Task[Any]") -> None:
    if task.cancelled():
        return
    with contextlib.suppress(BaseException):
        exc = task.exception()
        if exc is not None:
            logger.debug(f"[ClickGuard] 已超时操作的后置异常（忽略）: {exc}")


async def _cached_frame_progress(page, config: ClickGuardConfig) -> FrameProgress:
    """取（必要时探测）页面帧进度，结果按页缓存 ``frame_probe_ttl_seconds``。"""
    now = time.monotonic()
    snapshot = getattr(page, _FRAME_SNAPSHOT_ATTR, None)
    if isinstance(snapshot, _FrameSnapshot):
        if now - snapshot.measured_at < max(0.0, config.frame_probe_ttl_seconds):
            return snapshot.progress
    progress = await probe_frame_progress(page, window_ms=config.frame_probe_window_ms)
    # 探测失败（页面不可用）不缓存，下一次还得重新确认
    if progress.error is None:
        with contextlib.suppress(Exception):
            setattr(
                page,
                _FRAME_SNAPSHOT_ATTR,
                _FrameSnapshot(progress=progress, measured_at=now),
            )
    return progress


def invalidate_frame_state(page) -> None:
    """丢弃页面的帧探测缓存（下次点击强制重新探测）。"""
    with contextlib.suppress(Exception):
        setattr(page, _FRAME_SNAPSHOT_ATTR, None)


async def guarded_click(
    page,
    locator: Locator,
    options: ClickOptions,
    config: ClickGuardConfig,
    *,
    double: bool = False,
) -> ClickGuardOutcome:
    """带「未产帧识别 + 策略收口」的点击。

    Args:
        page: 执行点击的页面（用于帧探测）。
        locator: 已解析、已通过可操作性预校验的目标元素。
        options: 点击参数。
        config: 帧探测配置。
        double: 是否双击。

    Returns:
        :class:`ClickGuardOutcome`（是否因未产帧改走 ``force``、耗时、帧探测结果、
        可选的鼠标事件诊断快照）。诊断结果只供日志使用，不影响任何策略判定。

    Raises:
        PageFrameStalledError: 确认未产帧且策略为 ``fail``。
        playwright TimeoutError / Error: 原样透传，由动作层按类型收纳（异常上会
            附上鼠标事件诊断快照，供动作层写入 ``ActionResult.logs``）。
    """
    started = time.monotonic()

    progress: FrameProgress | None = None
    frame_stall_force = False
    probe_enabled = (
        config.stall_policy is not FrameStallPolicyEnum.IGNORE
        and config.frame_probe_window_ms > 0
        # trial 的语义就是只做 actionability 检查，强制 force 会让它变成空操作
        and not options.trial
    )
    if probe_enabled:
        progress = await _cached_frame_progress(page, config)
        if progress.renderer_frozen:
            logger.warning(
                f"[ClickGuard] {FRAME_STALLED_MARKER}：{progress.describe()}，"
                f"策略={config.stall_policy.value}（{config.describe()}）"
            )
            if config.stall_policy is FrameStallPolicyEnum.FAIL:
                raise PageFrameStalledError(
                    f"点击失败（{FRAME_STALLED_MARKER}）：{progress.describe()}",
                    elapsed_seconds=time.monotonic() - started,
                    frame_progress=progress,
                )
            frame_stall_force = True

    # 诊断计数：必须在点击之前挂基线；trial 只做检查，挂了也观察不到真实点击。
    dispatch: ClickDispatchProbe | None = None
    if config.dispatch_probe and not options.trial:
        dispatch = ClickDispatchProbe(
            before=await _read_dispatch_counts(locator, _ARM_DISPATCH_PROBE_SCRIPT)
        )

    try:
        await options.run(
            locator,
            timeout_ms=config.timeout_ms or None,
            force=True if frame_stall_force else None,
            double=double,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 只补诊断，异常原样透传
        if dispatch is not None:
            dispatch = replace(
                dispatch,
                after=await _read_dispatch_counts(locator, _READ_DISPATCH_PROBE_SCRIPT),
            )
            _log_dispatch(dispatch)
            _attach_dispatch_probe(exc, dispatch)
        raise

    if dispatch is not None:
        dispatch = replace(
            dispatch,
            after=await _read_dispatch_counts(locator, _READ_DISPATCH_PROBE_SCRIPT),
        )
        _log_dispatch(dispatch)
    return ClickGuardOutcome(
        elapsed_seconds=time.monotonic() - started,
        forced=frame_stall_force,
        frame_progress=progress,
        dispatch=dispatch,
    )


def _log_dispatch(probe: ClickDispatchProbe) -> None:
    """诊断快照统一落 logger；动作层可再把它写进 ``ActionResult.logs``。"""
    logger.info(f"[ClickGuard] {probe.describe()}")


__all__ = [
    "FRAME_STALLED_MARKER",
    "RESOLVE_GRACE_SECONDS",
    "ClickDispatchProbe",
    "ClickTimeoutError",
    "ClickGuardConfig",
    "ClickGuardOutcome",
    "ClickOptions",
    "MouseEventCounts",
    "PageFrameStalledError",
    "dispatch_probe_of_error",
    "guarded_click",
    "invalidate_frame_state",
    "resolve_budget_seconds",
    "wait_bounded",
]
