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
   并给出「down/up 是否落在同一元素」的结论（``click`` 没有增长即判定不一致）；
5. 派发鼠标前读两次 ``boundingBox`` 等「稳定框」：页面懒加载 / 重排会让元素在
   mousedown 与 mouseup 之间位移，两个事件落在不同元素上，浏览器就不会合成
   ``click``——这属于**机制**问题，与站点无关；
6. 可选地在坐标点击没有产生 ``click`` 事件时改用 ``locator.dispatch_event``
   兜底（无坐标，免疫重排）。

上面 4~6 项都只写日志与动作结果，不改变 ``force`` / 重试 / 失败判定（唯一例外是
第 6 项：它明确是一个「兜底动作」，只在显式开启时生效，且只在**没有 click 事件**
时触发，避免重复提交）。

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
from typing import Any, Sequence

from loguru import logger
from playwright.async_api import Locator

from app.models.execution.enums import FrameStallPolicyEnum
from app.services.RPA_browser.session.page_health import (
    FrameProgress,
    probe_frame_progress,
    restore_page_visibility,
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
#:
#: 除了 window 级计数，还在**目标元素**上挂一个捕获监听（``targetClick``）：
#: 按下与抬起落在不同元素上时，浏览器会把 ``click`` 派发到两者的**共同祖先**，
#: window 级计数照样会涨，只有「click 是否落在目标上」才能说明 down/up 是否分叉。
_ARM_DISPATCH_PROBE_SCRIPT = """
(el) => {
  const win = window;
  if (!win.__rpaClickDispatch) {
    win.__rpaClickDispatch = { pointerdown: 0, mousedown: 0, click: 0, targetClick: 0 };
  }
  const state = win.__rpaClickDispatch;
  if (typeof state.targetClick !== "number") state.targetClick = 0;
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
  if (el) {
    if (!el.__rpaClickTargetHandler) {
      el.__rpaClickTargetHandler = () => { state.targetClick += 1; };
    }
    el.addEventListener("click", el.__rpaClickTargetHandler, true);
  }
  return {
    pointerdown: state.pointerdown,
    mousedown: state.mousedown,
    click: state.click,
    targetClick: state.targetClick,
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
    targetClick: typeof state.targetClick === "number" ? state.targetClick : 0,
  };
}
"""

#: 点击**前**挂载诊断脚本的墙钟上限（秒）：页面冻结时 ``evaluate`` 同样不会返回。
#: 挂载失败只是没有基线，不能为了诊断把点击本身拖慢。
_DISPATCH_ARM_TIMEOUT_SECONDS: float = 1.0

#: 点击**后**回读诊断计数的墙钟上限（秒）。实测长文页在点击瞬间会触发评论区 /
#: 图片懒加载重排，``evaluate`` 普遍要 1s 以上才返回；1s 会把本来能采到的
#: down/up 结论直接丢掉，因此放宽到 3s（仍是纯诊断，与点击判定无关）。
_DISPATCH_READ_TIMEOUT_SECONDS: float = 3.0

#: 「稳定框」探测：相邻两次 ``boundingBox`` 之间的间隔（毫秒）。
_STABLE_BOX_INTERVAL_MS: float = 100.0

#: 「稳定框」探测的最大读取次数（含首次读取）：有界重试，绝不能无限等页面稳定。
_STABLE_BOX_ATTEMPTS: int = 4

#: 判定「两次读取位置相同」的容差（像素）：只吸收亚像素抖动，不掩盖真实位移。
_STABLE_BOX_TOLERANCE_PX: float = 0.5

#: 单次 ``boundingBox`` 的墙钟上限（秒）：页面冻结时它同样不返回。
_STABLE_BOX_READ_TIMEOUT_SECONDS: float = 3.0

#: 穿透 open shadow root 的命中测试函数（站点无关，供多处只读诊断脚本复用）。
#:
#: ``document.elementFromPoint`` 只会返回 shadow **宿主**（例如评论组件的外层
#: 自定义元素），目标按钮在 ``shadowRoot`` 内部时永远看不到；这里逐层进入 ``open``
#: shadowRoot 再取。
DEEP_ELEMENT_FROM_POINT_JS = """
  const deepElementFromPoint = (x, y) => {
    let node = document.elementFromPoint(x, y);
    let depth = 0;
    while (node && node.shadowRoot && typeof node.shadowRoot.elementFromPoint === "function") {
      let inner = null;
      try {
        inner = node.shadowRoot.elementFromPoint(x, y);
      } catch (e) {
        break;
      }
      if (!inner || inner === node) break;
      node = inner;
      depth += 1;
    }
    return { node: node, depth: depth };
  };
"""

#: 点击前的命中测试脚本：读取目标中心点**实际**命中的元素（穿透 shadow root）。
_CLICK_HIT_TEST_SCRIPT = (
    """
(el) => {
  const clip = (value, limit) => {
    const s = value == null ? '' : String(value);
    return s.length > limit ? s.slice(0, limit) + '…' : s;
  };
  const classes = (node) => {
    const raw = node && node.className;
    return typeof raw === 'string' ? clip(raw.trim().replace(/\\s+/g, '.'), 120) : '';
  };
"""
    + DEEP_ELEMENT_FROM_POINT_JS
    + """
  try {
    const box = el.getBoundingClientRect();
    const cx = box.left + box.width / 2;
    const cy = box.top + box.height / 2;
    const found = deepElementFromPoint(cx, cy);
    const node = found.node;
    if (!node) return { center: [cx, cy], hit: null };
    let inTarget = null;
    try {
      inTarget = node === el || el.contains(node) || node.contains(el);
    } catch (e) {
      inTarget = null;
    }
    return {
      center: [cx, cy],
      hit: {
        tag: node.tagName || '',
        elementId: node.id ? '#' + node.id : '',
        cls: classes(node),
        text: clip(node.textContent, 120),
        shadowDepth: found.depth,
        inTarget: inTarget,
      },
    };
  } catch (e) {
    return { error: String(e) };
  }
}
"""
)

#: 诊断快照挂在异常上的属性名（单一属性携带稳定框 / 命中 / 事件计数三类信息）。
_CLICK_DIAGNOSTICS_ATTR = "_rpa_click_diagnostics"

#: 兼容旧属性名：早期版本只挂鼠标事件计数。
_DISPATCH_PROBE_ATTR = "_rpa_dispatch_probe"


@dataclass(frozen=True, slots=True)
class MouseEventCounts:
    """一次点击前后的鼠标事件计数（纯诊断值对象）。"""

    pointerdown: int = 0
    mousedown: int = 0
    click: int = 0
    #: 落在**目标元素**上的 click 次数（down/up 分叉时 click 会派发到共同祖先，
    #: window 级 ``click`` 会增长而这一个不增长）。
    target_click: int = 0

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
                target_click=max(0, int(raw.get("targetClick", 0))),
            )
        except (TypeError, ValueError):
            return None

    @property
    def total(self) -> int:
        """所有事件计数之和（仅用于判断本次点击有没有产生输入事件）。"""
        return self.pointerdown + self.mousedown + self.click

    def describe(self) -> str:
        return (
            f"pointerdown={self.pointerdown} mousedown={self.mousedown} "
            f"click={self.click} click@目标={self.target_click} total={self.total}"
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
            target_click=self.after.target_click - self.before.target_click,
        )

    @property
    def dispatched(self) -> bool | None:
        """是否观察到鼠标事件：True=已派发，False=未派发，None=无法判定。"""
        delta = self.delta
        return None if delta is None else delta.total > 0

    @property
    def down_up_mismatch(self) -> bool | None:
        """down/up 是否落在**不同**元素上。

        ``click`` 只有在 mousedown 与 mouseup 命中同一元素时才会派发到该元素；
        落到不同元素时浏览器会把 click 派发到**共同祖先**，所以判据是
        「有按下，但目标元素上没有任何 click」——只看 window 级 click 会被
        共同祖先上的那次派发误导。

        Returns:
            True=不一致；False=一致（目标上收到了 click）或没有观察到按下；
            None=无法判定（计数缺失）。
        """
        delta = self.delta
        if delta is None:
            return None
        if delta.target_click > 0:
            return False
        return delta.pointerdown > 0 or delta.mousedown > 0

    def describe(self) -> str:
        before = self.before.describe() if self.before else "<未采集>"
        after = self.after.describe() if self.after else "<未采集>"
        delta = self.delta.describe() if self.delta else "<无法计算>"
        state = self.dispatched
        state_text = "未知" if state is None else ("已派发" if state else "未派发")
        mismatch = self.down_up_mismatch
        mismatch_text = (
            "未知"
            if mismatch is None
            else ("否（down/up 未落在同一元素）" if mismatch else "是")
        )
        suffix = f"; 诊断异常={self.error}" if self.error else ""
        return (
            f"鼠标事件诊断: 点击前[{before}] 点击后[{after}] 增量[{delta}] "
            f"派发状态={state_text} down/up目标一致={mismatch_text}{suffix}"
        )


@dataclass(frozen=True, slots=True)
class TargetRect:
    """元素在视口中的布局框（``bounding_box`` 的值对象）。"""

    x: float
    y: float
    width: float
    height: float

    @classmethod
    def of(cls, raw: Any) -> TargetRect | None:
        """唯一边界转换：``locator.bounding_box()`` 返回的 dict → 值对象。"""
        if not isinstance(raw, dict):
            return None
        try:
            return cls(
                x=float(raw["x"]),
                y=float(raw["y"]),
                width=float(raw["width"]),
                height=float(raw["height"]),
            )
        except (KeyError, TypeError, ValueError):
            return None

    def distance_to(self, other: TargetRect) -> float:
        """两个布局框的最大位移（像素，切比雪夫距离：任一维度变化都算漂移）。"""
        return max(
            abs(self.x - other.x),
            abs(self.y - other.y),
            abs(self.width - other.width),
            abs(self.height - other.height),
        )

    def describe(self) -> str:
        return (
            f"x={self.x:.1f} y={self.y:.1f} "
            f"w={self.width:.1f} h={self.height:.1f}"
        )


@dataclass(frozen=True, slots=True)
class StabilityProbe:
    """点击前「稳定框」探测结果（纯诊断 + 决定是否继续重读）。"""

    attempts: int = 0
    first: TargetRect | None = None
    last: TargetRect | None = None
    stable: bool = False
    error: str | None = None

    @property
    def drift_px(self) -> float | None:
        """首次与末次读取之间的最大位移（像素）；任一侧缺失时为 None。"""
        if self.first is None or self.last is None:
            return None
        return self.first.distance_to(self.last)

    def describe(self) -> str:
        if self.error:
            return f"点击前布局稳定性: 探测未完成（{self.error}）"
        if self.first is None or self.last is None:
            return "点击前布局稳定性: <元素没有布局框，已跳过>"
        drift = self.drift_px or 0.0
        state = "已稳定" if self.stable else "仍在漂移（已按当前位置点击）"
        return (
            f"点击前布局稳定性: 读取{self.attempts}次 "
            f"首次[{self.first.describe()}] 末次[{self.last.describe()}] "
            f"Δ={drift:.1f}px {state}"
        )


@dataclass(frozen=True, slots=True)
class ClickHitTest:
    """点击点**实际**命中的元素（穿透 open shadow root，纯诊断）。"""

    center: tuple[float, float] | None = None
    tag: str = ""
    element_id: str = ""
    classes: str = ""
    text: str = ""
    shadow_depth: int = 0
    in_target: bool | None = None
    error: str | None = None

    @classmethod
    def of(cls, raw: Any) -> ClickHitTest | None:
        """唯一边界转换：命中测试脚本的 JS 返回 → 值对象。"""
        if not isinstance(raw, dict):
            return None
        if raw.get("error"):
            return cls(error=str(raw["error"])[:200])
        center_raw = raw.get("center") or []
        center = (
            (float(center_raw[0]), float(center_raw[1]))
            if len(center_raw) >= 2
            else None
        )
        hit = raw.get("hit")
        if not isinstance(hit, dict):
            return cls(center=center)
        in_target_raw = hit.get("inTarget")
        try:
            shadow_depth = max(0, int(hit.get("shadowDepth") or 0))
        except (TypeError, ValueError):
            shadow_depth = 0
        return cls(
            center=center,
            tag=str(hit.get("tag") or ""),
            element_id=str(hit.get("elementId") or ""),
            classes=str(hit.get("cls") or ""),
            text=str(hit.get("text") or ""),
            shadow_depth=shadow_depth,
            in_target=None if in_target_raw is None else bool(in_target_raw),
        )

    def describe(self) -> str:
        if self.error:
            return f"点击点命中诊断: <读取失败: {self.error}>"
        center = (
            f"({self.center[0]:.1f},{self.center[1]:.1f})" if self.center else "<无>"
        )
        if not self.tag and not self.element_id:
            return f"点击点命中诊断: 中心点={center} <无元素>"
        loc = self.tag + self.element_id + (f".{self.classes}" if self.classes else "")
        in_target = (
            "未知" if self.in_target is None else ("是" if self.in_target else "否")
        )
        return (
            f"点击点命中诊断: 中心点={center} 命中元素={loc} "
            f"shadow深度={self.shadow_depth} 属于目标={in_target} 文本={self.text!r}"
        )


@dataclass(frozen=True, slots=True)
class ClickDiagnostics:
    """一次点击的诊断快照集合（失败时挂到异常上，由动作层写进 ``ActionResult.logs``）。"""

    stability: StabilityProbe | None = None
    hit: ClickHitTest | None = None
    dispatch: ClickDispatchProbe | None = None
    dispatch_event_used: bool = False

    def lines(self) -> list[str]:
        """逐条可读诊断（稳定框 → 命中元素 → 鼠标事件）。"""
        out: list[str] = []
        if self.stability is not None:
            out.append(self.stability.describe())
        if self.hit is not None:
            out.append(self.hit.describe())
        if self.dispatch is not None:
            out.append(self.dispatch.describe())
        if self.dispatch_event_used:
            out.append("兜底: 坐标点击未产生 click 事件，已改用 dispatch_event 派发")
        return out


def click_diagnostics_of_error(exc: BaseException) -> ClickDiagnostics | None:
    """读取异常上附着的点击诊断快照（动作层写 ``ActionResult.logs`` 用）。"""
    diag = getattr(exc, _CLICK_DIAGNOSTICS_ATTR, None)
    return diag if isinstance(diag, ClickDiagnostics) else None


def dispatch_probe_of_error(exc: BaseException) -> ClickDispatchProbe | None:
    """读取异常上附着的鼠标事件诊断（兼容旧调用点）。"""
    diag = click_diagnostics_of_error(exc)
    if diag is not None:
        return diag.dispatch
    probe = getattr(exc, _DISPATCH_PROBE_ATTR, None)
    return probe if isinstance(probe, ClickDispatchProbe) else None


def _attach_click_diagnostics(exc: BaseException, diag: ClickDiagnostics) -> None:
    """把诊断快照挂到异常上，绝不改变异常本身的类型与语义。"""
    with contextlib.suppress(Exception):
        setattr(exc, _CLICK_DIAGNOSTICS_ATTR, diag)
    if diag.dispatch is not None:
        with contextlib.suppress(Exception):
            setattr(exc, _DISPATCH_PROBE_ATTR, diag.dispatch)


async def _read_dispatch_counts(
    target: Locator, script: str, *, timeout_seconds: float
) -> MouseEventCounts | None:
    """执行诊断脚本并转成值对象；任何失败都降级为 None（不影响点击本身）。"""
    try:
        task = asyncio.ensure_future(target.evaluate(script))
        if not await wait_bounded(task, timeout_seconds):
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
    #: 坐标点击没有产生 ``click`` 事件（down/up 收到不同元素上）时，改用
    #: ``locator.dispatch_event`` 直接派发点击事件（无坐标、免疫重排）。
    #: 只在**没有 click 事件**时兜底，避免重复提交。
    dispatch_event: bool = False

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
        stable_box_interval_ms: 「稳定框」两次读取之间的间隔（毫秒）；``<=0``
            关闭稳定框探测。
        stable_box_attempts: 「稳定框」的最大读取次数（含首次），有界重试。
    """

    timeout_ms: float = 30000.0
    frame_probe_window_ms: float = 300.0
    frame_probe_ttl_seconds: float = 30.0
    stall_policy: FrameStallPolicyEnum = FrameStallPolicyEnum.FORCE
    dispatch_probe: bool = False
    stable_box_interval_ms: float = _STABLE_BOX_INTERVAL_MS
    stable_box_attempts: int = _STABLE_BOX_ATTEMPTS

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
    #: 点击前布局稳定性探测（是否在漂移、漂了多少像素）。
    stability: StabilityProbe | None = None
    #: 点击点实际命中的元素（穿透 shadow root）。
    hit: ClickHitTest | None = None
    #: 本次点击是否改用了 ``dispatch_event`` 兜底。
    dispatch_event_used: bool = False

    def diagnostic_lines(self) -> list[str]:
        """可直接写进 ``ActionResult.logs`` 的诊断行（与失败路径同一口径）。

        成功且布局没漂移时不输出稳定框行，避免给正常点击刷无意义日志；
        失败路径用 :meth:`ClickDiagnostics.lines` 全量输出（排障需要原始 rect）。
        """
        stability = (
            self.stability
            if self.stability is not None
            and (self.stability.drift_px or self.stability.error)
            else None
        )
        return ClickDiagnostics(
            stability=stability,
            hit=self.hit,
            dispatch=self.dispatch,
            dispatch_event_used=self.dispatch_event_used,
        ).lines()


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


async def _reactivate_and_reprobe(
    page, config: ClickGuardConfig, progress: FrameProgress
) -> FrameProgress:
    """帧探测判冻结时先恢复页面可见性再复探一次（Xvfb 遮挡 / 后台会让 rAF 停掉）。

    有头 Chromium 在窗口被遮挡或退到后台时 rAF 可能完全不触发，此时页面往往
    仍可正常交互；直接按 ``fail`` 收口会把「只是没在前台」误判成「渲染进程
    冻结」。恢复动作（bring_to_front / focus emulation / lifecycle active）与
    复探各自有界，不会把护栏本身变成新的挂死点。
    """
    recovery = await restore_page_visibility(page)
    logger.warning(
        f"[ClickGuard] 帧冻结，已尝试恢复页面可见性: {recovery.describe()}"
    )

    invalidate_frame_state(page)
    reprogress = await probe_frame_progress(
        page, window_ms=config.frame_probe_window_ms
    )
    logger.warning(
        f"[ClickGuard] 恢复页面后复探：{progress.describe()} → {reprogress.describe()}"
    )
    return reprogress


async def _read_target_rect(locator: Locator) -> tuple[TargetRect | None, str | None]:
    """读一次元素布局框（有界）；返回 (值对象, 失败原因)。"""
    try:
        task = asyncio.ensure_future(locator.bounding_box())
        if not await wait_bounded(task, _STABLE_BOX_READ_TIMEOUT_SECONDS):
            return None, f"boundingBox 超过 {_STABLE_BOX_READ_TIMEOUT_SECONDS:.1f}s 已弃管"
        return TargetRect.of(await task), None
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 探测失败只降级，不打断点击
        return None, f"{type(exc).__name__}: {str(exc)[:120]}"


async def stabilize_target(
    locator: Locator, config: ClickGuardConfig
) -> StabilityProbe:
    """派发鼠标前等「稳定框」：连续两次读取一致才算稳定。

    为什么必须做：页面懒加载 / 折叠展开会在点击瞬间重排，元素在 mousedown 与
    mouseup 之间位移，浏览器不会在**不同**元素上合成 ``click``——表现就是
    「点击成功但页面毫无反应」。这里只看机制（布局框是否还在动），不判断任何
    站点结构；重读有界，稳定不下来就按当前位置点并如实记录漂移量。
    """
    interval_ms = config.stable_box_interval_ms
    attempts = max(0, int(config.stable_box_attempts))
    if interval_ms <= 0 or attempts < 2:
        return StabilityProbe()

    first, error = await _read_target_rect(locator)
    if error is not None:
        return StabilityProbe(attempts=1, error=error)
    if first is None:
        return StabilityProbe(attempts=1, error="元素没有布局框（未附着或不可见）")

    previous = first
    for attempt in range(2, attempts + 1):
        await asyncio.sleep(interval_ms / 1000.0)
        current, error = await _read_target_rect(locator)
        if error is not None:
            return StabilityProbe(
                attempts=attempt, first=first, last=previous, error=error
            )
        if current is None:
            return StabilityProbe(
                attempts=attempt,
                first=first,
                last=previous,
                error="再次读取时布局框消失（元素已卸载）",
            )
        if current.distance_to(previous) <= _STABLE_BOX_TOLERANCE_PX:
            return StabilityProbe(
                attempts=attempt, first=first, last=current, stable=True
            )
        previous = current
    return StabilityProbe(attempts=attempts, first=first, last=previous, stable=False)


async def _hit_test_target(locator: Locator) -> ClickHitTest | None:
    """只读命中测试：看中心点实际落在谁身上（穿透 open shadow root）。"""
    try:
        task = asyncio.ensure_future(locator.evaluate(_CLICK_HIT_TEST_SCRIPT))
        if not await wait_bounded(task, _DISPATCH_READ_TIMEOUT_SECONDS):
            return ClickHitTest(error="evaluate 超时已弃管")
        return ClickHitTest.of(await task)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 纯诊断，不能影响点击
        return ClickHitTest(error=f"{type(exc).__name__}: {str(exc)[:200]}")


#: 读取编辑器内部模型的 in-page 上限（秒）：页面冻结时 evaluate 不返回，自己收口。
_EDITOR_MODEL_READ_TIMEOUT_SECONDS: float = 3.0

#: 单条模型属性预览的字符上限：模型值可能是一整段评论正文，日志只留可辨识前缀。
_EDITOR_MODEL_PREVIEW_CHARS = 120

#: 模型全文的字符上限：输入类动作需要拿全文与期望值做等价比较；
#: 上限与 InputParams.value 的 max_length（10000）同量级，避免无界传输。
_EDITOR_MODEL_TEXT_CHARS = 10000

#: 编辑器模型只读脚本（站点无关）：按调用方给的属性名读取组件内部状态。
#:
#: 为什么需要它：fill() 只保证把文本写进 DOM，富文本 / Web Component 编辑器
#: 往往还有一层内部模型（如 inputValue / nodes）。DOM 有值而模型为空时，
#: 点击发布通常会被组件静默吞掉——页面看起来「点了没反应」，排查时却只看到
#: DOM 文本正常。这里只读取、不修改任何页面状态。
_EDITOR_MODEL_SCRIPT = (
    r"""
(el, propertyNames) => {
  const clip = (value, limit) => {
    const text = value == null ? '' : String(value);
    return text.length > limit ? text.slice(0, limit) + '…' : text;
  };
  const full = (value, limit) => {
    const text = value == null ? '' : String(value);
    return text.length > limit ? text.slice(0, limit) : text;
  };
  const describe = (name) => {
    let value;
    try {
      value = el[name];
    } catch (error) {
      return { name: name, error: clip(error, 120) };
    }
    if (value === null || value === undefined) {
      return { name: name, type: 'null' };
    }
    if (typeof value === 'string') {
      return {
        name: name,
        type: 'string',
        length: value.length,
        preview: clip(value, 120),
        text: full(value, 10000),
      };
    }
    // NodeList / HTMLCollection / 数组：长度就是「是否有内容」的直接信号
    if (typeof value === 'object' && typeof value.length === 'number') {
      const parts = [];
      try {
        const size = Math.min(value.length, 20);
        for (let i = 0; i < size; i += 1) {
          const node = value[i];
          parts.push((node && (node.textContent || node.nodeValue)) || '');
        }
      } catch (error) {
        // 只影响预览，不影响长度判定
      }
      return {
        name: name,
        type: Array.isArray(value) ? 'array' : 'collection',
        length: value.length,
        preview: clip(parts.join(''), 120),
        text: full(parts.join(''), 10000),
      };
    }
    if (typeof value === 'object') {
      let text = '';
      try {
        text = value.textContent || value.value || '';
      } catch (error) {
        // 只影响预览
      }
      return {
        name: name,
        type: 'object',
        length: text ? String(text).length : null,
        preview: clip(text, 120),
        text: full(text, 10000),
      };
    }
    return { name: name, type: typeof value, preview: clip(value, 120) };
  };
  return { tag: el.tagName || '', props: propertyNames.map(describe) };
}
"""
)


@dataclass(frozen=True, slots=True)
class EditorModelEntry:
    """单个编辑器模型属性的读取结果（只读诊断值对象）。"""

    name: str
    preview: str = ""
    length: int | None = None
    non_empty: bool | None = None
    error: str | None = None
    #: 模型全文（字符串属性 / 集合拼接文本，由 JS 侧限制长度）。
    #: 仅用于输入动作做「与期望值一致」的等价比较；日志仍只用 preview。
    text: str = ""

    def describe(self) -> str:
        if self.error:
            return f"{self.name}=<读取失败: {self.error}>"
        length = f"len={self.length}" if self.length is not None else "len=未知"
        state = "未知" if self.non_empty is None else ("非空" if self.non_empty else "空")
        return f"{self.name}={state}({length}, preview={self.preview!r})"


@dataclass(frozen=True, slots=True)
class EditorModelSnapshot:
    """编辑器内部模型快照（inputValue / nodes 等；只读采集，由调用方决定是否阻断）。"""

    tag: str = ""
    entries: tuple[EditorModelEntry, ...] = ()
    ok: bool = False
    error: str | None = None

    @classmethod
    def of(cls, raw: Any) -> "EditorModelSnapshot":
        """唯一边界转换：``locator.evaluate`` 的 JS 返回 → 值对象。"""
        if not isinstance(raw, dict):
            return cls(error="evaluate 返回格式异常")
        items = raw.get("props")
        if not isinstance(items, list):
            return cls(tag=str(raw.get("tag") or ""), error="props 字段格式异常")
        entries: list[EditorModelEntry] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            if item.get("error"):
                entries.append(
                    EditorModelEntry(name=name, error=str(item["error"])[:120])
                )
                continue
            length_raw = item.get("length")
            try:
                length = (
                    int(length_raw)
                    if isinstance(length_raw, (int, float))
                    else None
                )
            except (TypeError, ValueError):
                length = None
            preview = str(item.get("preview") or "")[:_EDITOR_MODEL_PREVIEW_CHARS]
            text = str(item.get("text") or "")[:_EDITOR_MODEL_TEXT_CHARS]
            non_empty = length > 0 if length is not None else bool(preview.strip())
            entries.append(
                EditorModelEntry(
                    name=name,
                    preview=preview,
                    length=length,
                    non_empty=non_empty,
                    text=text,
                )
            )
        # 非空判定：优先看 inputValue（编辑器文本模型的主字段）。
        # nodes 这类集合可能始终包含空节点，单看 length 会把「空编辑器」误判为非空；
        # 只有在没有可用的 inputValue 时才退回「任一属性非空」。
        primary = next(
            (
                entry
                for entry in entries
                if entry.name == "inputValue"
                and entry.error is None
                and entry.non_empty is not None
            ),
            None,
        )
        ok = primary.non_empty if primary is not None else any(
            entry.non_empty for entry in entries
        )
        return cls(
            tag=str(raw.get("tag") or ""),
            entries=tuple(entries),
            ok=bool(ok),
        )

    def entry(self, name: str) -> EditorModelEntry | None:
        for item in self.entries:
            if item.name == name:
                return item
        return None

    @property
    def primary_text(self) -> str | None:
        """编辑器文本模型的全文（优先 inputValue）。

        ``None`` 表示没有可用的字符串全文（例如只读到了 nodes 集合），
        调用方应退化为「非空」校验，不能把 None 当成「内容为空」。
        """
        primary = self.entry("inputValue")
        if primary is not None and primary.error is None:
            # inputValue 是主字段：即使为空也必须返回空串（不能退到 nodes，
            # 否则「模型为空但 nodes 有占位内容」会被误当成有文本）。
            return primary.text
        for item in self.entries:
            if item.error is None and item.text:
                return item.text
        return None

    def describe(self) -> str:
        """单行可读描述（写进 logger 与 ActionResult.logs）。"""
        if self.error:
            return f"编辑器模型读取失败: {self.error}"
        if not self.entries:
            return "编辑器模型: <未读取到任何属性>"
        parts = " ".join(item.describe() for item in self.entries)
        state = "是" if self.ok else "否"
        return f"编辑器模型: 宿主={self.tag or '<无>'} {parts} 模型非空={state}"


async def read_editor_model(
    locator: Locator, properties: Sequence[str]
) -> EditorModelSnapshot:
    """只读读取编辑器组件宿主上的内部模型属性（有界，失败降级为 error）。

    调用方负责先把 ``locator`` 收窄到单个宿主元素（如 ``.first``）；
    这里不做任何站点判断，属性名完全由动作参数提供。
    """
    names = [str(name).strip() for name in properties if str(name).strip()]
    if not names:
        return EditorModelSnapshot(error="未配置模型属性名")
    try:
        count_task = asyncio.ensure_future(locator.count())
        if not await wait_bounded(count_task, _EDITOR_MODEL_READ_TIMEOUT_SECONDS):
            return EditorModelSnapshot(error="count 超时已弃管")
        if (await count_task) <= 0:
            return EditorModelSnapshot(error="编辑器宿主元素未命中")
        task = asyncio.ensure_future(
            locator.first.evaluate(_EDITOR_MODEL_SCRIPT, names)
        )
        if not await wait_bounded(task, _EDITOR_MODEL_READ_TIMEOUT_SECONDS):
            return EditorModelSnapshot(error="evaluate 超时已弃管")
        raw = await task
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 纯诊断，失败降级为带 error 的快照
        return EditorModelSnapshot(error=f"{type(exc).__name__}: {str(exc)[:200]}")
    return EditorModelSnapshot.of(raw)


async def _dispatch_click_event(
    locator: Locator, *, double: bool, timeout_ms: float
) -> bool:
    """用 ``dispatch_event`` 直接派发点击事件（无坐标，免疫重排）；失败返回 False。"""
    event = "dblclick" if double else "click"
    try:
        task = asyncio.ensure_future(
            locator.dispatch_event(event, timeout=timeout_ms or None)
        )
        if not await wait_bounded(task, resolve_budget_seconds(timeout_ms)):
            logger.warning(f"[ClickGuard] dispatch_event('{event}') 超时，兜底放弃")
            return False
        await task
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 兜底失败保留原始错误
        logger.warning(f"[ClickGuard] dispatch_event('{event}') 兜底失败: {exc}")
        return False
    logger.warning(
        f"[ClickGuard] 坐标点击未产生 click 事件（down/up 未落在同一元素），"
        f"已改用 dispatch_event('{event}') 兜底"
    )
    return True


def _fallback_needed(dispatch: ClickDispatchProbe | None) -> bool:
    """是否该改走 ``dispatch_event`` 兜底：目标元素上**没有**收到任何 click。

    按下被接收、抬起落到别处时 click 会派发到共同祖先，目标元素收不到；
    此时事件派发不会重复提交。计数不可用（诊断没挂上）时一律不兜底，
    避免在信息不足时改变行为。
    """
    if dispatch is None:
        return False
    delta = dispatch.delta
    if delta is None:
        return False
    return delta.target_click == 0


#: 点击前预滚动的最大预算（毫秒）。
#:
#: 为什么需要它：botright 的 ``Locator.click`` 实现顺序是
#: ``bounding_box() -> scroll_into_view_if_needed() -> mouse.click(旧坐标)``。
#: 元素原本在视口外时，滚动后仍按**滚动前**的坐标派发鼠标事件，轨迹命中不到目标，
#: 表现就是「点击了但页面毫无反应 / 发布一直不成功」。这里先滚动一次再进入
#: 稳定框与命中诊断，后续 botright 内部那次 scroll 变成 no-op，坐标才是最终视口坐标。
_SCROLL_INTO_VIEW_MAX_MS: float = 10000.0


async def _scroll_into_view_before_click(
    locator: Locator, timeout_ms: float
) -> None:
    """在计算点击坐标之前把目标滚进视口；失败只降级为日志（不改变点击语义）。"""
    budget_ms = max(
        2000.0,
        min(
            float(timeout_ms or 0) or _SCROLL_INTO_VIEW_MAX_MS,
            _SCROLL_INTO_VIEW_MAX_MS,
        ),
    )
    try:
        task = asyncio.ensure_future(
            locator.scroll_into_view_if_needed(timeout=budget_ms)
        )
        if not await wait_bounded(task, budget_ms / 1000.0 + 1.0):
            logger.warning("[ClickGuard] 点击前滚动进视口超时，按当前位置继续")
            return
        await task
        logger.debug("[ClickGuard] 点击前已滚动目标进视口")
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 滚动失败仍交给原点击路径报错
        logger.warning(f"[ClickGuard] 点击前滚动进视口失败（继续尝试点击）: {exc}")


async def guarded_click(
    page,
    locator: Locator,
    options: ClickOptions,
    config: ClickGuardConfig,
    *,
    double: bool = False,
) -> ClickGuardOutcome:
    """带「稳定框 + 未产帧识别 + 策略收口 + 点击诊断」的点击。

    Args:
        page: 执行点击的页面（用于帧探测）。
        locator: 已解析、已通过可操作性预校验的目标元素。
        options: 点击参数（``dispatch_event=True`` 时启用事件派发兜底）。
        config: 帧探测 / 稳定框 / 诊断配置。
        double: 是否双击。

    Returns:
        :class:`ClickGuardOutcome`（是否因未产帧改走 ``force``、耗时、帧探测结果、
        稳定框与命中诊断、可选的鼠标事件计数、是否走了事件派发兜底）。

    Raises:
        PageFrameStalledError: 确认未产帧且策略为 ``fail``。
        playwright TimeoutError / Error: 原样透传，由动作层按类型收纳（异常上会
            附上完整点击诊断，供动作层写入 ``ActionResult.logs``）。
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
            # 先尝试激活页面再复探：Xvfb / 窗口被遮挡时 rAF 会停，但页面本身
            # 仍可交互，直接判失败会误杀正常点击。
            progress = await _reactivate_and_reprobe(page, config, progress)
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

    # 预滚动：必须在读稳定框 / 命中点 / 让 botright 计算鼠标轨迹之前完成。
    # trial 只做检查，不改变页面滚动位置。
    if not options.trial:
        await _scroll_into_view_before_click(locator, config.timeout_ms)

    # 稳定框：布局还在漂移时点下去，mousedown / mouseup 会落到不同元素上，
    # 浏览器压根不会合成 click。trial 只做检查，不额外等待；确认未产帧时也不探测
    # （冻结页面的 boundingBox 同样不返回，探测只会白等）。
    stability: StabilityProbe | None = None
    if not options.trial and not frame_stall_force:
        stability = await stabilize_target(locator, config)
        if stability.drift_px or stability.error:
            logger.info(f"[ClickGuard] {stability.describe()}")

    # 诊断计数：必须在点击之前挂基线；trial 只做检查，挂了也观察不到真实点击。
    # 事件派发兜底需要「有没有 click」这个结论，因此开启兜底时强制采样。
    diagnostics_on = (config.dispatch_probe or options.dispatch_event) and not options.trial
    hit: ClickHitTest | None = None
    dispatch: ClickDispatchProbe | None = None
    if diagnostics_on:
        hit = await _hit_test_target(locator)
        if hit is not None:
            logger.info(f"[ClickGuard] {hit.describe()}")
        dispatch = ClickDispatchProbe(
            before=await _read_dispatch_counts(
                locator,
                _ARM_DISPATCH_PROBE_SCRIPT,
                # 兜底要靠基线判定「目标上有没有 click」，基线采不到就没有结论，
                # 因此开兜底时用与回读同样的宽松上限（否则慢页面会静默失去兜底）。
                timeout_seconds=(
                    _DISPATCH_READ_TIMEOUT_SECONDS
                    if options.dispatch_event
                    else _DISPATCH_ARM_TIMEOUT_SECONDS
                ),
            )
        )

    click_error: BaseException | None = None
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
        click_error = exc

    if dispatch is not None:
        dispatch = replace(
            dispatch,
            after=await _read_dispatch_counts(
                locator,
                _READ_DISPATCH_PROBE_SCRIPT,
                timeout_seconds=_DISPATCH_READ_TIMEOUT_SECONDS,
            ),
        )
        _log_dispatch(dispatch)

    dispatch_event_used = False
    if options.dispatch_event and _fallback_needed(dispatch):
        dispatch_event_used = await _dispatch_click_event(
            locator, double=double, timeout_ms=config.timeout_ms
        )
        if dispatch_event_used:
            # 兜底派发成功即视为本次点击已完成，不再把坐标点击的异常抛给上层
            click_error = None

    if click_error is not None:
        diagnostics = ClickDiagnostics(
            stability=stability,
            hit=hit,
            dispatch=dispatch,
            dispatch_event_used=dispatch_event_used,
        )
        for line in diagnostics.lines():
            logger.warning(f"[ClickGuard] {line}")
        _attach_click_diagnostics(click_error, diagnostics)
        raise click_error

    return ClickGuardOutcome(
        elapsed_seconds=time.monotonic() - started,
        forced=frame_stall_force,
        frame_progress=progress,
        dispatch=dispatch,
        stability=stability,
        hit=hit,
        dispatch_event_used=dispatch_event_used,
    )


def _log_dispatch(probe: ClickDispatchProbe) -> None:
    """诊断快照统一落 logger；动作层可再把它写进 ``ActionResult.logs``。"""
    logger.info(f"[ClickGuard] {probe.describe()}")


__all__ = [
    "DEEP_ELEMENT_FROM_POINT_JS",
    "FRAME_STALLED_MARKER",
    "RESOLVE_GRACE_SECONDS",
    "ClickDiagnostics",
    "ClickDispatchProbe",
    "ClickGuardConfig",
    "ClickGuardOutcome",
    "ClickHitTest",
    "ClickOptions",
    "ClickTimeoutError",
    "EditorModelEntry",
    "EditorModelSnapshot",
    "MouseEventCounts",
    "PageFrameStalledError",
    "StabilityProbe",
    "TargetRect",
    "click_diagnostics_of_error",
    "dispatch_probe_of_error",
    "guarded_click",
    "invalidate_frame_state",
    "read_editor_model",
    "resolve_budget_seconds",
    "stabilize_target",
    "wait_bounded",
]
