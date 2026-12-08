"""浏览器页面健康检查与崩溃自愈（通用机制，不含任何站点逻辑）。

Chrome 的 renderer 进程可能因内存压力 / 渲染异常直接崩溃，Playwright 侧表现为：

- 等待元素：``Locator.wait_for: Target crashed``
- 导航：``Page.goto: Page crashed``
- 求值 / 截图：``Page.xxx: Target crashed``

崩溃后 ``page.is_closed()`` **仍然返回 False**：Page 对象还在，只是它绑定的 renderer
已经没了，之后每次调用都会立刻抛 ``TargetClosedError``（Call log 里是 ``Page crashed``）。
所以「只判 ``is_closed``」的存活判断会把死页面当成活页面继续下发，一次崩溃会让整轮
运行的剩余步骤全部瞬间失败（实测：崩溃后每条 navigate 的耗时都是 0s）。

本模块只提供「机制」，供页面注册表 / 动作层复用：

- ``attach_crash_watcher``：页面创建处统一挂 ``crash`` 事件，崩溃即打标；
- ``is_crashed`` / ``is_usable``：健康判定（关闭 + 崩溃）；
- ``is_crash_error``：从异常文本识别崩溃（事件回调可能晚于异常到达，双保险）；
- ``recover_page``：在同一个 context 下重建页面（调用方负责重绑别名）；
- ``probe_page_visibility`` / ``restore_page_visibility``：探测并恢复页面可见性
  （有头 Chromium 在 Xvfb 下被遮挡 / 退到后台时 rAF 会停掉）。

判定「崩溃」一律用**页面对象上的标记 + 异常文本**，不引入任何站点相关的 URL /
选择器判断：任何页面都可能崩，任何页面都该能重建。可见性恢复同理：只操作窗口
层级 / CDP 焦点与文档生命周期，不依赖任何站点结构。
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from loguru import logger

if TYPE_CHECKING:  # pragma: no cover - 仅类型标注
    from botright.playwright_mock import Page

#: 页面崩溃标记属性名（挂在 Page 实例上，避免全局字典持有页面引用）
_CRASHED_FLAG: Final[str] = "_bili_page_crashed"

#: 崩溃监听是否已挂载（幂等标记：同一页面只挂一次，防止重复回调）
_WATCHER_FLAG: Final[str] = "_bili_crash_watcher_attached"

#: 无法对页面继续操作时的异常特征（小写包含匹配）
#:
#: 覆盖两类：
#: 1. renderer 崩溃 —— ``Page crashed`` / ``Target crashed``；
#: 2. 页面 / 上下文 / 浏览器已被关闭 —— 后续调用同样必然失败。
#: 二者在业务上等价：**这个 Page 对象已不可用**，需要换一个页面。
_UNUSABLE_HINTS: Final[tuple[str, ...]] = (
    "page crashed",
    "target crashed",
    "target page, context or browser has been closed",
    "target closed",
    "browser has been closed",
)


def attach_crash_watcher(page: "Page") -> None:
    """给页面挂 ``crash`` 事件监听（幂等）。

    必须在**页面创建后立刻**调用：崩溃事件是 Playwright 主动推送的唯一可靠信号，
    错过事件就只能靠异常文本兜底（那时页面已经死过一次了）。

    Args:
        page: 新建 / 已绑定的页面对象；None 或已挂过则直接返回。
    """
    if page is None or getattr(page, _WATCHER_FLAG, False):
        return

    def _on_crash(*_args: object) -> None:
        mark_crashed(page, reason="crash 事件")

    try:
        page.on("crash", _on_crash)
    except Exception as exc:  # noqa: BLE001 - 个别 mock / 旧版 driver 没有 crash 事件
        logger.debug(f"[PageHealth] 挂载 crash 监听失败: {exc}")
        return

    try:
        setattr(page, _WATCHER_FLAG, True)
    except Exception:  # noqa: BLE001 - 属性不可写时不阻塞业务，仅失去幂等标记
        logger.debug("[PageHealth] 无法写入监听标记，可能重复挂载")


def mark_crashed(page: "Page", *, reason: str = "") -> None:
    """把页面标记为已崩溃（幂等）。

    标记只影响**后续取用**：已经在进行的调用由调用方自己处理异常。
    """
    if page is None or getattr(page, _CRASHED_FLAG, False):
        return
    try:
        setattr(page, _CRASHED_FLAG, True)
    except Exception:  # noqa: BLE001 - 属性不可写时退化为「只能靠 is_usable 探测」
        logger.warning("[PageHealth] 无法写入崩溃标记（页面属性不可写）")
    logger.warning(f"[PageHealth] 页面已崩溃: {_describe(page)}{reason and f'，来源={reason}'}")


def is_crashed(page: "Page") -> bool:
    """页面是否已被标记为崩溃。"""
    if page is None:
        return True
    return bool(getattr(page, _CRASHED_FLAG, False))


def is_usable(page: "Page") -> bool:
    """页面是否还能安全下发（未崩溃、未关闭）。"""
    if page is None or is_crashed(page):
        return False
    try:
        return not page.is_closed()
    except Exception:  # noqa: BLE001 - 页面对象已失效
        return False


def is_crash_error(exc: BaseException | str | None) -> bool:
    """异常 / 错误文本是否代表「页面已不可用」（崩溃 / 已关闭）。

    同时接受异常对象与字符串：动作层有的把异常收敛成 ``ActionResult.error``，
    这里统一判定，避免两处各写一套特征表。
    """
    if exc is None:
        return False
    text = (exc if isinstance(exc, str) else str(exc)).lower()
    return any(hint in text for hint in _UNUSABLE_HINTS)


async def recover_page(
    page: "Page",
    *,
    restore_url: str | None = None,
) -> "Page | None":
    """在崩溃页面的同一个 context 下重建一个页面。

    Args:
        page: 已崩溃 / 已关闭的页面，用它的 ``context`` 新建页面。
        restore_url: 可选，重建后导航回该地址（失败不抛，交由后续步骤判定）。

    Returns:
        新页面；context 也不可用时返回 None。
    """
    context = None
    context_error: Exception | None = None
    try:
        context = page.context
    except Exception as exc:  # noqa: BLE001 - context 随浏览器一起没了
        context_error = exc

    if context is None:
        logger.error(f"[PageHealth] 无法重建页面：context 不可用（{context_error}）")
        return None

    try:
        new_page = await context.new_page()
    except Exception as exc:  # noqa: BLE001
        logger.error(f"[PageHealth] 重建页面失败: {exc}")
        return None

    attach_crash_watcher(new_page)

    try:
        await new_page.bring_to_front()
    except Exception as exc:  # noqa: BLE001 - 激活失败不影响使用
        logger.debug(f"[PageHealth] 重建后 bring_to_front 失败: {exc}")

    # 旧页面彻底作废：先打标（防止别处继续取用），再尽力关闭释放资源
    mark_crashed(page, reason="recover_page")
    try:
        if not page.is_closed():
            await page.close()
    except Exception as exc:  # noqa: BLE001 - 崩溃页关闭常常抛错，忽略
        logger.debug(f"[PageHealth] 关闭崩溃页面失败（忽略）: {exc}")

    if restore_url:
        try:
            await new_page.goto(restore_url, wait_until="domcontentloaded")
        except Exception as exc:  # noqa: BLE001 - 恢复导航失败由后续步骤处理
            logger.debug(f"[PageHealth] 重建后恢复导航失败（忽略）: {restore_url}, {exc}")

    logger.info(f"[PageHealth] 已重建页面: {_describe(new_page)}")
    return new_page


#: 可见性探测 / 恢复动作各自的墙钟上限（秒）：页面冻结时它们同样不返回，
#: 不能把「恢复」本身变成新的挂死点。
_VISIBILITY_PROBE_TIMEOUT_SECONDS: Final[float] = 1.0
_VISIBILITY_ACTION_TIMEOUT_SECONDS: Final[float] = 2.0

#: CDP 会话 / 焦点模拟标记挂在页面对象上（按页隔离，避免全局字典持有页面引用）
_CDP_SESSION_ATTR: Final[str] = "_rpa_visibility_cdp_session"
_FOCUS_EMULATED_FLAG: Final[str] = "_rpa_focus_emulation_enabled"

#: 可见性探测脚本（只读）：rAF 停掉时用它区分「页面被遮挡 / 退到后台」与「渲染进程冻结」。
_VISIBILITY_PROBE_JS: Final[str] = """
    () => {
      if (typeof document === "undefined") {
        return { visibilityState: null, hidden: null, hasFocus: null };
      }
      return {
        visibilityState: document.visibilityState || null,
        hidden: !!document.hidden,
        hasFocus:
          typeof document.hasFocus === "function" ? !!document.hasFocus() : null,
      };
    }
"""


@dataclass(frozen=True, slots=True)
class PageVisibility:
    """一次页面可见性探测（纯诊断值对象）。"""

    state: str | None = None
    hidden: bool | None = None
    has_focus: bool | None = None
    error: str | None = None

    @classmethod
    def of(cls, raw: Any) -> "PageVisibility":
        """唯一边界转换：JS 返回 → 值对象。"""
        if not isinstance(raw, dict):
            return cls(error="visibility 探测返回格式异常")
        state = raw.get("visibilityState")
        hidden = raw.get("hidden")
        focus = raw.get("hasFocus")
        return cls(
            state=str(state) if state is not None else None,
            hidden=hidden if isinstance(hidden, bool) else None,
            has_focus=focus if isinstance(focus, bool) else None,
        )

    @property
    def visible(self) -> bool | None:
        """是否可见：None 表示无法判定（探测失败）。"""
        return None if self.hidden is None else not self.hidden

    def describe(self) -> str:
        if self.error:
            return f"可见性探测失败（{self.error}）"
        hidden = "未知" if self.hidden is None else ("是" if self.hidden else "否")
        focus = (
            "未知"
            if self.has_focus is None
            else ("有焦点" if self.has_focus else "无焦点")
        )
        return (
            f"visibilityState={self.state or '<未知>'} hidden={hidden} {focus}"
        )


@dataclass(frozen=True, slots=True)
class VisibilityRecovery:
    """一次可见性恢复的前后快照 + 实际执行过的动作（全部有界）。"""

    before: PageVisibility = field(default_factory=PageVisibility)
    after: PageVisibility = field(default_factory=PageVisibility)
    actions: tuple[str, ...] = ()

    @property
    def recovered(self) -> bool | None:
        """恢复后是否可见；None 表示无法判定（探测失败）。"""
        return self.after.visible

    def describe(self) -> str:
        steps = "、".join(self.actions) if self.actions else "无"
        return (
            f"恢复前[{self.before.describe()}] "
            f"执行[{steps}] 恢复后[{self.after.describe()}]"
        )


async def _bounded_call(awaitable: Any, timeout: float) -> tuple[bool, Any]:
    """有界等待一个可等待对象；超时返回 ``(False, None)`` 并弃管。

    与 ``click_guard.wait_bounded`` 同口径：Playwright 调用被取消后不保证返回，
    所以超时后 **不 await 已取消的任务**。这里延迟导入，避免与 click_guard
    形成循环依赖（后者需要本模块的帧探测）。
    """
    from app.services.execution.click_guard import wait_bounded

    task = asyncio.ensure_future(awaitable)
    if not await wait_bounded(task, max(0.0, timeout)):
        return False, None
    return True, await task


async def probe_page_visibility(
    page: "Page",
    *,
    timeout_seconds: float = _VISIBILITY_PROBE_TIMEOUT_SECONDS,
) -> PageVisibility:
    """只读探测页面当前可见性（有界；页面冻结时降级为带 error 的结果）。"""
    if not is_usable(page):
        return PageVisibility(error="页面不可用")
    try:
        done, raw = await _bounded_call(
            page.evaluate(_VISIBILITY_PROBE_JS), timeout_seconds
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 纯诊断，失败降级
        return PageVisibility(error=f"{type(exc).__name__}: {str(exc)[:160]}")
    if not done:
        return PageVisibility(error=f"探测超过 {timeout_seconds:.1f}s 已弃管")
    return PageVisibility.of(raw)


async def _cdp_session_for(page: "Page") -> Any:
    """取（必要时创建）页面级 CDP 会话；不可用时返回 None（非 Chromium / 已失效）。"""
    session = getattr(page, _CDP_SESSION_ATTR, None)
    if session is not None:
        return session
    context = getattr(page, "context", None)
    factory = getattr(context, "new_cdp_session", None)
    if factory is None:
        return None
    try:
        done, created = await _bounded_call(
            factory(page), _VISIBILITY_ACTION_TIMEOUT_SECONDS
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 不支持的驱动按不可用处理
        logger.debug(f"[PageHealth] 创建 CDP 会话失败（忽略）: {exc}")
        return None
    if not done or created is None:
        return None
    with contextlib.suppress(Exception):
        setattr(page, _CDP_SESSION_ATTR, created)
    return created


async def _cdp_send(page: "Page", method: str, params: dict | None = None) -> bool:
    """发送一条 CDP 命令（有界）；失败只记 debug，不改变调用方流程。"""
    try:
        session = await _cdp_session_for(page)
        if session is None:
            return False
        done, _ = await _bounded_call(
            session.send(method, params or {}), _VISIBILITY_ACTION_TIMEOUT_SECONDS
        )
        return bool(done)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 恢复是尽力而为
        # 会话可能已随页面/上下文失效：丢弃缓存，下次重新建立
        with contextlib.suppress(Exception):
            setattr(page, _CDP_SESSION_ATTR, None)
        logger.debug(f"[PageHealth] CDP {method} 失败（忽略）: {exc}")
        return False


async def restore_page_visibility(page: "Page") -> VisibilityRecovery:
    """把页面重新拉回前台并保持「有焦点」，尽力让 rAF 恢复产帧（站点无关）。

    有头 Chromium 在 Xvfb 下可能被窗口管理器判定为遮挡 / 后台：此时渲染线程
    仍然活着，但 rAF 被节流到 0，Playwright 的 actionability 轮询会永远等不到
    结论。三步都只解决「窗口/文档不可见」：

    1. ``bring_to_front``：把目标页提到窗口栈最前；
    2. ``Emulation.setFocusEmulationEnabled``：即使窗口被遮挡也保持页面聚焦，
       是 Chromium 官方提供的后台渲染对策；
    3. ``Page.setWebLifecycleState(active)``：把被冻结的文档唤醒。

    所有动作各自有界（页面冻结时它们也可能不返回），失败只记录、不抛出；
    返回恢复前后的可见性快照，供调用方判断是否值得继续重试。
    """
    before = await probe_page_visibility(page)
    actions: list[str] = []

    activate = getattr(page, "bring_to_front", None)
    if activate is not None:
        try:
            done, _ = await _bounded_call(
                activate(), _VISIBILITY_ACTION_TIMEOUT_SECONDS
            )
            actions.append("bring_to_front" if done else "bring_to_front(超时)")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 激活失败不改变原判定
            actions.append(f"bring_to_front(失败:{type(exc).__name__})")
    else:
        actions.append("bring_to_front(不可用)")

    if getattr(page, _FOCUS_EMULATED_FLAG, False):
        actions.append("focus_emulation(已启用)")
    elif await _cdp_send(
        page, "Emulation.setFocusEmulationEnabled", {"enabled": True}
    ):
        with contextlib.suppress(Exception):
            setattr(page, _FOCUS_EMULATED_FLAG, True)
        actions.append("focus_emulation")
    else:
        actions.append("focus_emulation(不可用)")

    if await _cdp_send(page, "Page.setWebLifecycleState", {"state": "active"}):
        actions.append("lifecycle_active")
    else:
        actions.append("lifecycle_active(不可用)")

    after = await probe_page_visibility(page)
    logger.warning(
        f"[PageHealth] 页面可见性恢复: 前[{before.describe()}] "
        f"后[{after.describe()}] 步骤={actions}"
    )
    return VisibilityRecovery(before=before, after=after, actions=tuple(actions))


@dataclass(frozen=True)
class FrameProgress:
    """一次「页面是否在产帧」的探测结果（站点无关，只测渲染进度）。

    - ``frames``：探测窗口内 requestAnimationFrame 实际回调次数；
    - ``window_ms``：探测窗口长度；
    - ``error``：探测本身失败（页面崩溃 / 已关闭）时的异常文本，此时
      无法判定是否产帧，``stalled`` 一律为 False（不让探测失败误判成未产帧）；
    - ``timed_out``：探测请求本身在「窗口 + 宽限」内都没能返回——渲染进程
      已经冻结到连 ``setTimeout`` 都跑不了，属于最严重的「不产帧」形态。
      **不能**把这种页面当成「探测失败、照常点击」，否则后续每次 Playwright
      调用都会一直挂着（实测有 4 分钟无任何日志的静默挂死）；
    - ``visibility``：探测时 ``document.visibilityState``（hidden / visible 等）。
      用于区分「只是被遮挡 / 退到后台」与真正的渲染进程冻结，也便于告警检索。
    """

    frames: int
    window_ms: float
    error: str | None = None
    timed_out: bool = False
    visibility: str | None = None

    @property
    def stalled(self) -> bool:
        """是否**确认**页面未产帧（探测失败时不判定）。"""
        return self.error is None and self.frames <= 0

    @property
    def renderer_frozen(self) -> bool:
        """页面是否「冻结到无法产帧」（含探测卡死这种更严重的形态）。"""
        return self.stalled or self.timed_out

    def describe(self) -> str:
        if self.timed_out:
            return f"帧探测无响应（>{self.window_ms:.0f}ms，渲染进程疑似冻结）"
        if self.error is not None:
            return f"帧探测失败（{self.error}）"
        text = f"{self.window_ms:.0f}ms 内产帧 {self.frames} 次"
        if self.visibility:
            text += f"（visibilityState={self.visibility}）"
        return text


#: 帧探测的宽限秒数：窗口之外再多等这么久，仍未返回即认为渲染进程冻结
#: （页面仍在正常跑的时候，探测一定能在窗口结束时返回）。
_FRAME_PROBE_GRACE_SECONDS: Final[float] = 1.0


#: 帧探测脚本：用 ``setTimeout`` 收尾，**不依赖 rAF 触发**，
#: 因此页面哪怕一帧都不渲染，探测也能在窗口结束后正常返回 0。
_FRAME_PROBE_JS: Final[str] = """
    async (windowMs) => {
      let frames = 0;
      let running = true;
      const tick = () => {
        frames += 1;
        if (running) requestAnimationFrame(tick);
      };
      try {
        requestAnimationFrame(tick);
      } catch (e) {
        return { frames: 0, error: String(e) };
      }
      await new Promise((resolve) => setTimeout(resolve, windowMs));
      running = false;
      return {
        frames,
        error: null,
        visibility:
          typeof document === "undefined" ? null : document.visibilityState || null,
      };
    }
"""


async def probe_frame_progress(
    page: "Page", *, window_ms: float = 300
) -> FrameProgress:
    """测量页面在 ``window_ms`` 内产出多少渲染帧（用于识别「页面未产帧」）。

    为什么需要它：Playwright 的可操作性轮询（元素是否 stable）依赖渲染线程的
    ``requestAnimationFrame``。有头 Chromium 跑在 Xvfb / 页面被遮挡、退到后台时
    rAF 可能完全不触发，"等元素稳定" 就会一直等不到结论——配置 5s 的 click
    实测空转上百秒，日志里却看不出任何原因。这里给动作层一个**可区分**的判断依据。

    Args:
        page: 待探测页面。
        window_ms: 探测窗口（毫秒），窗口内 0 次 rAF 即判定未产帧。

    Returns:
        :class:`FrameProgress`；页面不可用时返回带 ``error`` 的结果。
    """
    if not is_usable(page):
        return FrameProgress(frames=0, window_ms=max(0.0, window_ms), error="页面不可用")
    window = max(0.0, window_ms)
    # 必须自己套超时：探测脚本靠 in-page ``setTimeout`` 收尾，渲染进程冻结时
    # 它永远不返回，``page.evaluate`` 就会无限挂住——护栏本身变成新的挂死点。
    # 且超时后**只能弃管**（见 click_guard.wait_bounded）：取消 Playwright 调用
    # 不保证会返回，``await`` 它等于把护栏重新变成一个挂死点。
    from app.services.execution.click_guard import wait_bounded

    probe_task = asyncio.ensure_future(page.evaluate(_FRAME_PROBE_JS, window))
    if not await wait_bounded(probe_task, window / 1000.0 + _FRAME_PROBE_GRACE_SECONDS):
        return FrameProgress(frames=0, window_ms=window, timed_out=True)
    try:
        raw = await probe_task
    except Exception as exc:  # noqa: BLE001 - 探测失败不能影响动作主流程
        return FrameProgress(frames=0, window_ms=window, error=str(exc))

    frames = 0
    error = None
    visibility = None
    if isinstance(raw, dict):
        try:
            frames = int(raw.get("frames") or 0)
        except (TypeError, ValueError):
            frames = 0
        raw_error = raw.get("error")
        error = str(raw_error) if raw_error else None
        raw_visibility = raw.get("visibility")
        visibility = str(raw_visibility) if raw_visibility else None
    return FrameProgress(
        frames=frames,
        window_ms=max(0.0, window_ms),
        error=error,
        visibility=visibility,
    )


def page_url(page: "Page", default: str = "") -> str:
    """安全读取页面 URL（崩溃页读取可能抛异常）。"""
    try:
        return page.url or default
    except Exception:  # noqa: BLE001
        return default


def restorable_url(page: "Page") -> str | None:
    """崩溃页可用于重建后恢复导航的 URL；不可导航时返回 None。

    只接受 http / https：``about:blank``、``chrome://crash`` 这类地址重建后
    重放没有意义（后者还会立刻把新页面再打崩一次）。
    """
    url = page_url(page)
    return url if url.startswith(("http://", "https://")) else None


def _describe(page: "Page | None") -> str:
    """页面的一句话描述（日志用，失败不影响调用方）。"""
    if page is None:
        return "<none>"
    # URL 可能很长且带 query，日志只保留可辨识的前缀
    return (page_url(page) or "<about:blank>")[:80]


__all__ = [
    "FrameProgress",
    "PageVisibility",
    "VisibilityRecovery",
    "attach_crash_watcher",
    "is_crash_error",
    "is_crashed",
    "is_usable",
    "mark_crashed",
    "page_url",
    "probe_frame_progress",
    "probe_page_visibility",
    "recover_page",
    "restorable_url",
    "restore_page_visibility",
]
