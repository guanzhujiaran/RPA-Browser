"""点击的墙钟护栏与「页面未产帧」识别（站点无关的通用机制）

背景
----
Playwright 的 actionability 轮询（元素是否 visible / stable / 可命中）依赖渲染线程的
``requestAnimationFrame``。有头 Chromium 跑在 Xvfb、页面被遮挡或退到后台时 rAF 可能
完全不触发，"等元素稳定" 就永远等不到结论——配置 ``timeout=5000ms`` 的 ``click``
实测会空转 100s 以上，日志里还看不出原因（看到的是"点击很慢"，不是"页面没渲染"）。

本模块只做三件**通用**的事，不含任何站点 / 选择器 / 业务分支：

1. **点击前**用不依赖 rAF 的帧探测（``setTimeout`` 收尾）判断页面是否产帧，
   结果按页缓存 TTL（首帧代价 300ms，之后一个 TTL 窗口内不再探测）；
2. 确认「未产帧」后按策略收口：``force``（跳过 actionability，rAF 无关）或
   ``fail``（直接判失败），并把 ``page_frame_stalled`` 写进日志与错误信息；
3. 给点击套上「配置 timeout × 倍率」的**墙钟上限**，超时即失败，绝不无限空转。

为什么是「点击前探测 + 直接 force」而不是「等 1.5s 再取消重试」：取消一个已经
发出鼠标事件的 click 无法保证撤回，重试会造成**重复点击**（点赞/评论这类操作
重复点击是不可接受的副作用）。点前探测把「页面没渲染」的判定与点击解耦，
既不重复点击，也不用为每次快点击付探测开销。

所有阈值、策略都由参数传入（见 ``ClickParams`` / ``WaitForResponseParams``）。
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import dataclass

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


def resolve_budget_seconds(timeout_ms: float | None) -> float | None:
    """元素解析的总预算（秒）；``timeout_ms`` 为空 / 非正数时不设上限。"""
    if timeout_ms is None or timeout_ms <= 0:
        return None
    return timeout_ms / 1000.0 + RESOLVE_GRACE_SECONDS

#: 帧探测快照挂在页面对象上的属性名（按页隔离，避免全局字典持有页面引用）
_FRAME_SNAPSHOT_ATTR = "_rpa_frame_progress_snapshot"


class ClickTimeoutError(RuntimeError):
    """点击超出墙钟上限（配置 timeout × 倍率）仍未返回。

    与 Playwright 自身的 ``TimeoutError`` 区分：这里描述的是**实际耗时**超限，
    附带帧探测结果，便于一眼看出「页面没渲染」还是「页面在渲染但操作没完成」。
    """

    def __init__(
        self,
        message: str,
        *,
        elapsed_seconds: float,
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
    """点击护栏配置（全部来自动作参数，默认值只保证「不会空转」）。

    Attributes:
        timeout_ms: 动作配置的 timeout（毫秒）；``<=0`` 表示不设超时。
        wall_time_factor: 墙钟上限倍率；``<=0`` 表示不设墙钟上限（旧行为）。
        frame_probe_window_ms: 帧探测窗口（毫秒）；``<=0`` 关闭帧探测。
        frame_probe_ttl_seconds: 帧探测结果的有效期（秒）：一个页面在一个 TTL
            窗口内只探测一次，避免给每次点击都加 300ms。
        stall_policy: 确认未产帧后的策略。
    """

    timeout_ms: float = 30000.0
    wall_time_factor: float = 1.5
    frame_probe_window_ms: float = 300.0
    frame_probe_ttl_seconds: float = 30.0
    stall_policy: FrameStallPolicyEnum = FrameStallPolicyEnum.FORCE

    @property
    def wall_timeout_seconds(self) -> float | None:
        """墙钟上限（秒）；``None`` 表示不设上限。"""
        if self.timeout_ms <= 0 or self.wall_time_factor <= 0:
            return None
        return self.timeout_ms / 1000.0 * self.wall_time_factor

    def describe_budget(self) -> str:
        wall = self.wall_timeout_seconds
        if wall is None:
            return f"timeout={self.timeout_ms:.0f}ms（未设墙钟上限）"
        return (
            f"timeout={self.timeout_ms:.0f}ms × {self.wall_time_factor:.2f}"
            f" = {wall:.2f}s 墙钟上限"
        )


@dataclass(frozen=True)
class ClickGuardOutcome:
    """护栏执行结果（供动作层写日志 / 做告警）。"""

    elapsed_seconds: float = 0.0
    forced: bool = False
    frame_progress: FrameProgress | None = None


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
    """丢弃页面的帧探测缓存（墙钟超限后强制下一次点击重新探测）。"""
    with contextlib.suppress(Exception):
        setattr(page, _FRAME_SNAPSHOT_ATTR, None)


async def guarded_click(
    page,
    locator: Locator,
    options: ClickOptions,
    config: ClickGuardConfig,
    *,
    double: bool = False,
    budget_seconds: float | None = None,
) -> ClickGuardOutcome:
    """带「未产帧识别 + 墙钟上限」的点击。

    Args:
        page: 执行点击的页面（用于帧探测）。
        locator: 已解析、已通过可操作性预校验的目标元素。
        options: 点击参数。
        config: 护栏配置。
        double: 是否双击。
        budget_seconds: 整次点击可用的**剩余**墙钟预算（秒）。动作层在解析元素前
            已经花掉一部分预算时传进来，保证「解析 + 点击」合计不超过 ``timeout ×
            倍率``；``None`` 表示用 ``config`` 自己的预算。

    Returns:
        :class:`ClickGuardOutcome`（是否因未产帧改走 ``force``、耗时、帧探测结果）。

    Raises:
        ClickTimeoutError: 超过墙钟上限。
        PageFrameStalledError: 确认未产帧且策略为 ``fail``。
        playwright TimeoutError / Error: 原样透传，由动作层按类型收纳。
    """
    started = time.monotonic()
    budget = config.wall_timeout_seconds if budget_seconds is None else budget_seconds
    if budget is not None and budget <= 0:
        raise ClickTimeoutError(
            "点击失败：解析元素已用尽全部墙钟预算",
            elapsed_seconds=0.0,
        )
    deadline = None if budget is None else started + budget

    progress: FrameProgress | None = None
    forced = False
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
                f"策略={config.stall_policy.value}（{config.describe_budget()}）"
            )
            if config.stall_policy is FrameStallPolicyEnum.FAIL:
                raise PageFrameStalledError(
                    f"点击失败（{FRAME_STALLED_MARKER}）：{progress.describe()}",
                    elapsed_seconds=time.monotonic() - started,
                    frame_progress=progress,
                )
            forced = True

    task = asyncio.ensure_future(
        options.run(
            locator,
            timeout_ms=config.timeout_ms or None,
            force=True if forced else None,
            double=double,
        )
    )
    remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
    if not await wait_bounded(task, remaining):
        # 缓存里的「在产帧」结论已经不可信了，下一次点击重新探测
        invalidate_frame_state(page)
        raise _timeout_error(config, started, progress, deadline)

    return ClickGuardOutcome(
        elapsed_seconds=time.monotonic() - started,
        forced=forced,
        frame_progress=progress,
    )


def _timeout_error(
    config: ClickGuardConfig,
    started: float,
    progress: FrameProgress | None,
    deadline: float | None,
) -> ClickTimeoutError:
    """构造「超出墙钟上限」的错误（含帧探测结论，便于区分页面冻结）。"""
    elapsed = time.monotonic() - started
    stall_note = ""
    if progress is not None and progress.renderer_frozen:
        stall_note = f"，且{FRAME_STALLED_MARKER}（{progress.describe()}）"
    elif progress is not None:
        stall_note = f"，帧探测={progress.describe()}"
    budget_note = (
        config.describe_budget() if deadline is not None else "未设墙钟上限"
    )
    return ClickTimeoutError(
        f"点击实际耗时 {elapsed:.2f}s 超过{budget_note}{stall_note}",
        elapsed_seconds=elapsed,
        frame_progress=progress,
    )


__all__ = [
    "FRAME_STALLED_MARKER",
    "RESOLVE_GRACE_SECONDS",
    "ClickGuardConfig",
    "ClickGuardOutcome",
    "ClickOptions",
    "ClickTimeoutError",
    "PageFrameStalledError",
    "guarded_click",
    "invalidate_frame_state",
    "resolve_budget_seconds",
    "wait_bounded",
]
