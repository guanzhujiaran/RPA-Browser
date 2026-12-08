"""响应级等待 Action - WaitForResponse

与 ``WaitAction`` 不同的是：本动作**超时即失败**。等不到匹配的响应说明请求没发出 /
没回来，继续往下走只会读到过期状态，因此必须交给 ``on_error`` / ``retry`` 接管。

站点无关：这里只做「按 URL 匹配 + 可选 HTTP 方法过滤」的通用机制，
不含任何域名、站点选择器或业务状态码分支。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from dataclasses import dataclass, field, replace
from typing import Any

from loguru import logger
from playwright._impl._errors import Error as PlaywrightError
from playwright._impl._errors import TimeoutError as PlaywrightTimeoutError

from app.models.database.workflow.models import BuiltinActionType
from app.models.execution.action_params import WaitForResponseParams, WaitForResponseResult
from app.models.execution.enums import (
    ElementFailureKindEnum,
    FrameStallPolicyEnum,
    LocatorPickEnum,
    UrlPatternTypeEnum,
)
from app.services.RPA_browser.session.page_health import (
    probe_frame_progress,
    restore_page_visibility,
)
from app.services.execution.actions.base import (
    ActionResult,
    BaseAction,
    register_action_class,
)
from app.services.execution.click_guard import (
    DEEP_ELEMENT_FROM_POINT_JS,
    ClickGuardConfig,
    ClickGuardOutcome,
    ClickOptions,
    ClickTimeoutError,
    EditorModelSnapshot,
    PageFrameStalledError,
    click_diagnostics_of_error,
    dispatch_probe_of_error,
    guarded_click,
    invalidate_frame_state,
    read_editor_model,
    resolve_budget_seconds,
    wait_bounded,
)
from app.services.execution.locator import (
    ActionabilityCheck,
    LocatorNotActionableError,
    LocatorNotFoundError,
    LocatorTarget,
    apply_pick,
    build_locator,
    classify_element_failure,
    describe_spec,
    resolve_target,
)

#: 响应体输出上限：再长对下游（if_else / llm / print）没有意义，还会撑大日志与变量池
_MAX_BODY_CHARS = 20000

#: 读取响应体的上限（秒）：状态码与 URL 已经够判定，正文读不到不该拖住动作
_BODY_READ_TIMEOUT_SECONDS: float = 5.0

#: 验证码探测单次上限（秒）：只读 is_visible，页面冻结时自己收口
_CAPTCHA_PROBE_TIMEOUT_SECONDS: float = 2.0

#: 请求观测单条 URL / 失败原因的字符上限（写进动作日志，必须有界）
_TRACE_URL_CHARS = 300
_TRACE_REASON_CHARS = 200
_TRACE_MAX_LINES = 5

#: 失败分类稳定标记（error / logs 里可直接检索）
REQUEST_NOT_SENT_MARKER = "request_not_sent"
REQUEST_SENT_NO_RESPONSE_MARKER = "request_sent_no_response"
CAPTCHA_REQUIRED_MARKER = "captcha_required"
EDITOR_MODEL_EMPTY_MARKER = "editor_model_empty"
EDITOR_MODEL_UNAVAILABLE_MARKER = "editor_model_unavailable"

#: 触发点击的重试硬上限。
#:
#: 重试的目的是覆盖「点击被页面静默吞掉（没发请求）」的偶发情况；超过 1 次基本
#: 说明元素状态不对，多试只会把一次失败拖成几十秒的空转（历史实测：3 次触发
#: × 30s 超时 ≈ 120s/次失败）。
_MAX_TRIGGER_RETRIES = 1

#: 触发元素诊断脚本的 in-page 上限（秒）：页面冻结时 evaluate 不返回，自己收口。
#: 诊断只读、失败即降级为一条带 error 的日志，**不参与任何重试 / 失败判定**。
#:
#: 点击**后**的回读单独放宽：长文页点击瞬间触发评论区 / 图片懒加载重排，
#: ``evaluate`` 实测普遍要 1s 以上才返回，1s 会把「点击后 rect / 命中元素」这类
#: 关键证据直接丢掉（run 34 就是这样什么都看不到）。
_DIAGNOSTIC_TIMEOUT_SECONDS: float = 3.0

#: 触发元素的只读诊断脚本（站点无关）：只看 DOM 属性与布局，不改页面状态。
#: 返回值在 Python 侧立刻转成值对象，供动作日志排查「选择器到底命中了谁」。
#:
#: 中心点命中用 ``deepElementFromPoint``（穿透 open shadow root）：目标按钮通常
#: 在 ``bili-comment-box`` 的 shadowRoot 内部，``document.elementFromPoint`` 只能
#: 返回宿主 ``BILI-COMMENTS``，完全看不出是不是点到了按钮。
_ELEMENT_DIAGNOSTIC_TEMPLATE = (
    r"""
(el) => {
  const clip = (value, limit) => {
    const s = value == null ? '' : String(value);
    return s.length > limit ? s.slice(0, limit) + '…' : s;
  };
  const classes = (node) => {
    const raw = node && node.className;
    return typeof raw === 'string' ? clip(raw.trim().replace(/\s+/g, '.'), 120) : '';
  };
"""
    + DEEP_ELEMENT_FROM_POINT_JS
    + r"""
  const box = el.getBoundingClientRect();
  const cx = box.left + box.width / 2;
  const cy = box.top + box.height / 2;
  let hit = null;
  try {
    const found = deepElementFromPoint(cx, cy);
    const node = found.node;
    if (node) {
      let inTarget = null;
      try {
        inTarget = node === el || el.contains(node) || node.contains(el);
      } catch (e) {
        inTarget = null;
      }
      hit = {
        tag: node.tagName || '',
        elementId: node.id ? '#' + node.id : '',
        cls: classes(node),
        text: clip(node.textContent, 120),
        shadowDepth: found.depth,
        inTarget: inTarget,
      };
    }
  } catch (e) {
    hit = { error: String(e) };
  }
  return {
    tag: el.tagName || '',
    elementId: el.id ? '#' + el.id : '',
    cls: classes(el),
    text: clip(el.textContent, 300),
    html: clip(el.outerHTML, 800),
    disabled: 'disabled' in el ? Boolean(el.disabled) : null,
    rect: [box.x, box.y, box.width, box.height],
    center: [cx, cy],
    hit: hit,
  };
}
"""
)

_ELEMENT_DIAGNOSTIC_SCRIPT = _ELEMENT_DIAGNOSTIC_TEMPLATE


@dataclass(frozen=True, slots=True)
class _HitElement:
    """中心点实际命中元素的描述（穿透 open shadow root，纯诊断值对象）。"""

    tag: str = ""
    element_id: str = ""
    classes: str = ""
    text: str = ""
    shadow_depth: int = 0
    in_target: bool | None = None
    error: str | None = None

    @classmethod
    def of(cls, raw: Any) -> _HitElement:
        """唯一边界转换：命中测试脚本的 JS 返回 → 值对象。"""
        if raw is None:
            # 脚本显式返回 ``hit: null``（中心点没有元素），不是读取失败
            return cls()
        if not isinstance(raw, dict):
            return cls(error="返回格式异常")
        if raw.get("error"):
            return cls(error=str(raw["error"])[:200])
        in_target_raw = raw.get("inTarget")
        try:
            shadow_depth = max(0, int(raw.get("shadowDepth") or 0))
        except (TypeError, ValueError):
            shadow_depth = 0
        return cls(
            tag=str(raw.get("tag") or ""),
            element_id=str(raw.get("elementId") or ""),
            classes=str(raw.get("cls") or ""),
            text=str(raw.get("text") or ""),
            shadow_depth=shadow_depth,
            in_target=None if in_target_raw is None else bool(in_target_raw),
        )

    def describe(self) -> str:
        """单行可读描述（写进日志 / 动作结果）。"""
        if self.error:
            return f"<读取失败: {self.error}>"
        if not self.tag and not self.element_id:
            return "<中心点无元素>"
        suffix = f".{self.classes}" if self.classes else ""
        in_target = (
            "未知" if self.in_target is None else ("是" if self.in_target else "否")
        )
        return (
            f"{self.tag}{self.element_id}{suffix} 文本={self.text!r} "
            f"shadow深度={self.shadow_depth} 属于目标={in_target}"
        )


@dataclass(frozen=True, slots=True)
class _ElementSnapshot:
    """触发元素的只读诊断快照（只写日志，不参与动作判定）。"""

    selector: str
    count: int
    phase: str
    attempt: int
    tag: str = ""
    element_id: str = ""
    classes: str = ""
    text: str = ""
    outer_html: str = ""
    disabled: bool | None = None
    rect: tuple[float, float, float, float] | None = None
    center: tuple[float, float] | None = None
    hit: _HitElement | None = None
    error: str | None = None

    @classmethod
    def of(
        cls, *, selector: str, count: int, phase: str, attempt: int, raw: Any
    ) -> _ElementSnapshot:
        """唯一边界转换：``locator.evaluate`` 的 JS 返回 → 值对象。"""
        base = cls(selector=selector, count=count, phase=phase, attempt=attempt)
        if not isinstance(raw, dict):
            return replace(base, error="evaluate 返回格式异常")
        try:
            rect_raw = raw.get("rect") or []
            center_raw = raw.get("center") or []
            rect = (
                (
                    float(rect_raw[0]),
                    float(rect_raw[1]),
                    float(rect_raw[2]),
                    float(rect_raw[3]),
                )
                if len(rect_raw) >= 4
                else None
            )
            center = (
                (float(center_raw[0]), float(center_raw[1]))
                if len(center_raw) >= 2
                else None
            )
            disabled_raw = raw.get("disabled")
            return replace(
                base,
                tag=str(raw.get("tag") or ""),
                element_id=str(raw.get("elementId") or ""),
                classes=str(raw.get("cls") or ""),
                text=str(raw.get("text") or ""),
                outer_html=str(raw.get("html") or ""),
                disabled=None if disabled_raw is None else bool(disabled_raw),
                rect=rect,
                center=center,
                hit=_HitElement.of(raw.get("hit")),
            )
        except (TypeError, ValueError) as exc:
            return replace(base, error=f"字段解析失败: {exc}")

    def describe(self) -> str:
        """单行可读描述（写进 logger 与 ActionResult.logs）。"""
        loc = self.tag + self.element_id + (f".{self.classes}" if self.classes else "")
        rect = (
            f"x={self.rect[0]:.1f} y={self.rect[1]:.1f} "
            f"w={self.rect[2]:.1f} h={self.rect[3]:.1f}"
            if self.rect
            else "<无>"
        )
        center = (
            f"({self.center[0]:.1f},{self.center[1]:.1f})" if self.center else "<无>"
        )
        disabled = "未知" if self.disabled is None else str(self.disabled).lower()
        hit = self.hit.describe() if self.hit else "<无>"
        suffix = f"; 诊断失败={self.error}" if self.error else ""
        return (
            f"触发元素诊断 第{self.attempt}次 {self.phase}: "
            f"选择器={self.selector} 命中数={self.count} 元素={loc or '<无>'} "
            f"文本={self.text!r} outerHTML={self.outer_html!r} disabled={disabled} "
            f"boundingClientRect=[{rect}] 中心点={center} "
            f"命中元素(穿透shadow)={hit}{suffix}"
        )


async def _collect_element_snapshot(
    target: LocatorTarget, *, phase: str, attempt: int
) -> _ElementSnapshot:
    """只读采集触发元素诊断；任何异常都降级成带 error 的快照，绝不影响判定。"""
    selector, count = target.description, target.count
    try:
        task = asyncio.ensure_future(
            target.locator.evaluate(_ELEMENT_DIAGNOSTIC_SCRIPT)
        )
        if not await wait_bounded(task, _DIAGNOSTIC_TIMEOUT_SECONDS):
            return _ElementSnapshot(
                selector=selector,
                count=count,
                phase=phase,
                attempt=attempt,
                error=f"evaluate 超过 {_DIAGNOSTIC_TIMEOUT_SECONDS:.1f}s 已弃管",
            )
        raw = await task
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 纯诊断，不能影响点击 / 等响应
        return _ElementSnapshot(
            selector=selector,
            count=count,
            phase=phase,
            attempt=attempt,
            error=f"{type(exc).__name__}: {str(exc)[:200]}",
        )
    return _ElementSnapshot.of(
        selector=selector, count=count, phase=phase, attempt=attempt, raw=raw
    )


def _record_diagnostic(diag_logs: list[str], line: str) -> None:
    """诊断行同时进 logger 与 ActionResult.logs（最终落 actionlogrecord.logs）。"""
    diag_logs.append(line)
    logger.info(f"[WaitForResponseAction] {line}")


def _record_dispatch(exc: BaseException, diag_logs: list[str]) -> None:
    """把点击异常上附着的诊断（布局漂移 / 命中元素 / 事件计数）写进动作日志。"""
    diagnostics = click_diagnostics_of_error(exc)
    if diagnostics is not None:
        for line in diagnostics.lines():
            _record_diagnostic(diag_logs, line)
        return
    # 兼容只挂了鼠标事件计数的旧异常
    probe = dispatch_probe_of_error(exc)
    if probe is not None:
        _record_diagnostic(diag_logs, probe.describe())


def _clip_trace(value: Any, limit: int) -> str:
    """日志字段有界裁剪（URL / 失败原因不允许无界写入）。"""
    text = "" if value is None else str(value)
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


@dataclass(slots=True)
class _RequestTrace:
    """一次触发尝试内的请求 / 响应观测（只读，不参与响应匹配本身）。

    用途：`expect_response` 超时后，区分「点击后请求根本没发出」与
    「请求已发出但没收到响应」。两者都长成超时，但排障方向完全不同：
    前者是点击 / 前端状态问题，后者是网络 / 服务端 / 风控拦截问题。
    """

    requests: list[dict[str, Any]] = field(default_factory=list)
    failures: list[dict[str, Any]] = field(default_factory=list)
    responses: list[dict[str, Any]] = field(default_factory=list)

    @property
    def sent(self) -> bool:
        """是否观测到至少一条匹配请求。"""
        return bool(self.requests)

    @property
    def classification(self) -> str:
        """失败分类：request_not_sent / request_sent_no_response。"""
        return (
            REQUEST_SENT_NO_RESPONSE_MARKER
            if self.sent
            else REQUEST_NOT_SENT_MARKER
        )

    def describe_lines(self) -> list[str]:
        """单行观测摘要 + 有界的请求 / 失败 / 响应明细。"""
        lines = [
            f"请求观测: request_sent={'true' if self.sent else 'false'} "
            f"匹配请求={len(self.requests)} requestfailed={len(self.failures)} "
            f"匹配响应={len(self.responses)}"
        ]
        for item in self.requests[:_TRACE_MAX_LINES]:
            lines.append(
                f"匹配请求: {item['method']} {item['url']} "
                f"resource_type={item['resource_type']}"
            )
        if len(self.requests) > _TRACE_MAX_LINES:
            lines.append(
                f"匹配请求: 其余 {len(self.requests) - _TRACE_MAX_LINES} 条已省略"
            )
        for item in self.failures[:_TRACE_MAX_LINES]:
            lines.append(
                f"请求失败: {item['method']} {item['url']} reason={item['failure']}"
            )
        if len(self.failures) > _TRACE_MAX_LINES:
            lines.append(
                f"请求失败: 其余 {len(self.failures) - _TRACE_MAX_LINES} 条已省略"
            )
        for item in self.responses[:_TRACE_MAX_LINES]:
            lines.append(
                f"匹配响应: {item['method']} {item['url']} "
                f"response_status={item['status']}"
            )
        return lines


def _request_matches(request, matcher: re.Pattern[str], expected_method: str | None) -> bool:
    """请求是否命中 url_pattern + method（与响应匹配口径保持一致）。"""
    try:
        if not matcher.fullmatch(request.url):
            return False
        if expected_method is None:
            return True
        return str(request.method).upper() == expected_method
    except Exception:  # noqa: BLE001 - 纯诊断，任何读取失败都按不命中处理
        return False


def _attach_request_trace(
    page,
    matcher: re.Pattern[str],
    expected_method: str | None,
    trace: _RequestTrace,
) -> list[tuple[str, Any]]:
    """在点击前注册请求 / 请求失败 / 响应监听，返回可移除的 (事件, handler) 列表。"""

    def on_request(request) -> None:
        if not _request_matches(request, matcher, expected_method):
            return
        try:
            resource_type = str(request.resource_type or "")
        except Exception:  # noqa: BLE001
            resource_type = ""
        trace.requests.append(
            {
                "method": str(request.method).upper(),
                "url": _clip_trace(request.url, _TRACE_URL_CHARS),
                "resource_type": resource_type,
            }
        )

    def on_request_failed(request) -> None:
        if not _request_matches(request, matcher, expected_method):
            return
        try:
            failure = _clip_trace(request.failure, _TRACE_REASON_CHARS)
        except Exception as exc:  # noqa: BLE001
            failure = f"<读取失败: {_clip_trace(exc, 120)}>"
        trace.failures.append(
            {
                "method": str(request.method).upper(),
                "url": _clip_trace(request.url, _TRACE_URL_CHARS),
                "failure": failure or "unknown",
            }
        )

    def on_response(response) -> None:
        try:
            request = response.request
            if not matcher.fullmatch(response.url):
                return
            method = str(request.method).upper()
            if expected_method is not None and method != expected_method:
                return
            status = int(response.status)
        except Exception:  # noqa: BLE001 - 纯诊断
            return
        trace.responses.append(
            {
                "method": method,
                "url": _clip_trace(response.url, _TRACE_URL_CHARS),
                "status": status,
            }
        )

    handlers: list[tuple[str, Any]] = [
        ("request", on_request),
        ("requestfailed", on_request_failed),
        ("response", on_response),
    ]
    for event_name, handler in handlers:
        page.on(event_name, handler)
    return handlers


def _detach_request_trace(page, handlers: list[tuple[str, Any]]) -> None:
    """摘除请求观测监听，避免跨步骤累积。"""
    for event_name, handler in handlers:
        with contextlib.suppress(Exception):
            page.remove_listener(event_name, handler)


def _extract_business_code(response_text: str) -> tuple[int | None, str]:
    """从响应体 JSON 中提取业务码 code / message（不可解析时返回 None）。"""
    if not response_text:
        return None, ""
    try:
        payload = json.loads(response_text)
    except (TypeError, ValueError):
        return None, ""
    if not isinstance(payload, dict):
        return None, ""
    code = payload.get("code")
    if not isinstance(code, int) or isinstance(code, bool):
        return None, ""
    return code, str(payload.get("message") or "")[:200]


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """把 Playwright 风格的 glob 转成正则（用于响应 URL 匹配）。

    与 Playwright 的 glob 口径一致：
    - ``*`` 匹配任意字符但**不跨** ``/``（避免 ``https://a.com/*`` 误命中整条深层路径）；
    - ``**`` 匹配任意字符（含 ``/``）；
    - ``?`` 匹配单个非 ``/`` 字符；
    - 其余字符按字面量转义。
    """
    out: list[str] = []
    i = 0
    length = len(pattern)
    while i < length:
        char = pattern[i]
        if char == "*":
            if i + 1 < length and pattern[i + 1] == "*":
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
            i += 1
            continue
        if char == "?":
            out.append("[^/]")
            i += 1
            continue
        out.append(re.escape(char))
        i += 1
    return re.compile("".join(out))


def _build_url_matcher(pattern: str, pattern_type: UrlPatternTypeEnum) -> re.Pattern[str]:
    """按 ``pattern_type`` 构建「整条 URL 匹配」的正则对象。"""
    if pattern_type is UrlPatternTypeEnum.REGEX:
        return re.compile(pattern)
    return _glob_to_regex(pattern)


class WaitForResponseAction(BaseAction[WaitForResponseParams]):
    """等待匹配的 HTTP 响应（命中即返回，超时即失败）"""

    action_id: BuiltinActionType = BuiltinActionType.WAIT_FOR_RESPONSE
    action_type: BuiltinActionType = BuiltinActionType.WAIT_FOR_RESPONSE
    params: WaitForResponseParams

    # 本动作的时长结构是「触发解析 + 触发点击 + 等响应（+1 次重试）」，各段都有自己的
    # 上限（trigger_timeout / params.timeout），而 ``params.timeout`` 只是「等响应」
    # 那一段。套用统一的 params.timeout×倍率 上限会把正常重试路径误杀，因此关掉
    # 动作级墙钟，由各段（``wait_bounded``）自己收口。
    guard_wall_clock: bool = False

    async def _captcha_visible(self, spec) -> bool:
        """探测风控验证码是否可见（只读、有界；失败按未出现处理）。

        选择器完全来自动作参数，动作本身不判断站点。命中任一可见元素即视为
        出现验证码——此时继续点击/等待只会被风控反复拦截，必须直接收口。
        """
        try:
            locator = build_locator(self.page, spec)
            if spec.pick is not None:
                locator = apply_pick(locator, spec, LocatorPickEnum.FIRST)
            count_task = asyncio.ensure_future(locator.count())
            if not await wait_bounded(count_task, _CAPTCHA_PROBE_TIMEOUT_SECONDS):
                return False
            count = await count_task
            if count <= 0:
                return False
            limit = 1 if spec.pick is not None else min(int(count), 5)
            for index in range(limit):
                visible_task = asyncio.ensure_future(locator.nth(index).is_visible())
                if not await wait_bounded(visible_task, _CAPTCHA_PROBE_TIMEOUT_SECONDS):
                    continue
                if await visible_task:
                    return True
            return False
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 纯诊断，探测失败不改变原流程
            logger.warning(
                f"[WaitForResponseAction] 验证码探测失败（按未出现处理）: {exc}"
            )
            return False

    async def _read_trigger_model(
        self, spec, properties: list[str]
    ) -> EditorModelSnapshot:
        """读取触发目标所属编辑器组件的内部模型（只读、有界）。"""
        locator = build_locator(self.page, spec)
        locator = apply_pick(locator, spec, LocatorPickEnum.FIRST)
        return await read_editor_model(locator, properties)

    async def _retry_trigger_after_frame_stall(
        self,
        target: LocatorTarget,
        options: ClickOptions,
        guard: ClickGuardConfig,
        trigger_desc: str,
        diag_logs: list[str],
    ) -> ClickGuardOutcome | None:
        """帧探测判「未产帧」时的兜底：恢复页面可见性 → 复探 → 仍冻结则 force 点击一次。

        Xvfb 有头 Chrome 在窗口被遮挡 / 退到后台时 rAF 会短暂停住，但页面本身
        往往仍可交互；直接判失败会把本该发出去的评论丢掉。恢复（bring_to_front /
        focus emulation / lifecycle active）后再探测一次：恢复产帧按正常点击重试，
        仍为 0 帧才用 ``force``（跳过 actionability，不依赖 rAF）。兜底只执行一次，
        失败仍由调用方按原错误收口。
        """
        page = self.page
        # 与 ClickGuard 同一套恢复口径：先拉前台，再开焦点模拟 / 唤醒文档生命周期。
        # 三步都只解决「窗口/文档不可见」，不含任何站点判断。
        recovery = await restore_page_visibility(page)
        _record_diagnostic(diag_logs, f"帧停顿兜底恢复: {recovery.describe()}")

        invalidate_frame_state(page)
        progress = await probe_frame_progress(
            page, window_ms=guard.frame_probe_window_ms
        )
        _record_diagnostic(diag_logs, f"帧停顿兜底复探: {progress.describe()}")
        frozen = progress.renderer_frozen
        logger.warning(
            f"[WaitForResponseAction] 触发点击未产帧，激活窗口后复探："
            f"{progress.describe()}，"
            f"{'仍冻结，force 点击一次' if frozen else '页面已恢复产帧，重新点击'}: "
            f"{trigger_desc}"
        )

        retry_guard = (
            replace(guard, stall_policy=FrameStallPolicyEnum.FORCE)
            if frozen
            else guard
        )
        try:
            outcome = await guarded_click(
                page, target.locator, options, retry_guard
            )
        except PageFrameStalledError as exc:
            _record_dispatch(exc, diag_logs)
            logger.warning(
                f"[WaitForResponseAction] 帧停顿兜底点击仍未产帧: {exc}"
            )
            return None
        except ClickTimeoutError as exc:
            _record_dispatch(exc, diag_logs)
            logger.warning(f"[WaitForResponseAction] 帧停顿兜底点击失败: {exc}")
            return None
        return outcome

    async def _execute(self) -> ActionResult[WaitForResponseResult]:
        start_time = time.time()

        try:
            _, _, params = self.validate_params_with_model(self.params)
        except ValueError as exc:
            return ActionResult(
                success=False,
                error=str(exc),
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )

        try:
            matcher = _build_url_matcher(params.url_pattern, params.pattern_type)
        except re.error as exc:
            return ActionResult(
                success=False,
                error=f"url_pattern 不是合法的正则表达式: {exc}",
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )

        expected_method = str(params.method).upper() if params.method is not None else None

        def _matches(response) -> bool:
            """响应是否命中：URL 整条匹配 + 可选方法过滤（先命中先返回）。"""
            if not matcher.fullmatch(response.url):
                return False
            if expected_method is None:
                return True
            return str(response.request.method).upper() == expected_method

        trigger = params.trigger_locator
        trigger_desc = describe_spec(trigger) if trigger is not None else "<无>"
        # 区分「点击触发失败」与「响应等不到」：两者都长成超时，
        # 但排障方向完全不同（元素不可点 vs 请求没回来），必须给出不同错误信息。
        #
        # 重试口径：只有「点击已完成、但没观测到匹配请求」才重试（说明请求没发出去），
        # 点击本身失败（元素不存在 / 不可见 / 不可点 / 未产帧）不重试——重试也只会
        # 再次失败，而且每多一次就是几十秒空转。已观测到请求时也禁止重试：那说明
        # 点击已生效，再点一次会重复提交（评论 / 转发都不能重发）。重试次数硬上限 1 次。
        max_attempts = (
            min(params.trigger_retries, _MAX_TRIGGER_RETRIES) + 1
            if trigger is not None
            else 1
        )
        if trigger is not None and params.trigger_retries > _MAX_TRIGGER_RETRIES:
            logger.warning(
                f"[WaitForResponseAction] trigger_retries={params.trigger_retries} 超过上限 "
                f"{_MAX_TRIGGER_RETRIES}，按 {_MAX_TRIGGER_RETRIES} 次执行"
            )
        trigger_guard = ClickGuardConfig(
            timeout_ms=float(params.trigger_timeout),
            stall_policy=params.trigger_frame_stall_policy,
            # 纯诊断：统计点击前后鼠标事件；不参与 force / 重试 / 失败判定
            dispatch_probe=True,
        )
        trigger_options = ClickOptions(
            force=False, dispatch_event=params.trigger_dispatch_event
        )
        response = None
        diag_logs: list[str] = []
        trace = _RequestTrace()

        def _fail_action(
            error: str, logs: list[str] | None = None
        ) -> ActionResult[WaitForResponseResult]:
            """失败出口统一带上已采集的诊断日志（不改变 error 与重试策略）。"""
            return self._fail(start_time, error=error, logs=[*(logs or []), *diag_logs])

        for attempt in range(1, max_attempts + 1):
            trigger_done = False
            # 成功路径也要把「点击前编辑器模型 / 验证码探测」写进 ActionResult.logs：
            # 发布步骤本身可能成功，但用户仍需要看到点击前的模型值，才能解释
            # 「为什么这次能发出去」或「模型是否曾为空」。
            captcha_before_line = ""
            model_before_line = ""
            captcha_after_line = ""
            model_after_line = ""
            trace = _RequestTrace()
            # 请求观测必须在点击之前注册：与 expect_response 同一时间窗，
            # 才能回答「点击后到底有没有发出请求」这个关键问题。
            trace_handlers = _attach_request_trace(
                self.page, matcher, expected_method, trace
            )
            try:
                # 关键点：**先注册监听，再触发**。Playwright 只捕获「注册之后到达」的响应，
                # 若把点击放在上一个步骤里，click 自身耗时（实测 2~3s）足以吞掉响应，
                # 本步骤再注册就只会等满 timeout。
                #
                # 这里刻意**不用 ``async with``**：``AsyncEventContextManager.__aexit__``
                # 在「没有异常退出」（也就是我们拿到判失败结论后直接 return）时会
                # ``await event.value``——提前 return 也会被拖满整个 ``params.timeout``，
                # 历史实测「678 次失败均值 120s」主要就来自这里：失败已经判定了，
                # 却还陪着等一个永远不会来的响应。这里显式取事件句柄，失败时 cancel。
                ctx = self.page.expect_response(_matches, timeout=params.timeout)
                event = await ctx.__aenter__()
                try:
                    if trigger is not None:
                        try:
                            # 触发前先做即时可操作性校验：元素本来就不存在 / 不可见 /
                            # 不可点时立刻失败，不再按 trigger_timeout 空转。
                            # 解析本身也要设上限：页面冻结时 in-page 调用不会返回。
                            resolve_task = asyncio.ensure_future(
                                resolve_target(
                                    self.page,
                                    trigger,
                                    None,
                                    timeout_ms=params.trigger_timeout,
                                    default_pick=LocatorPickEnum.STRICT,
                                    actionability=ActionabilityCheck(),
                                )
                            )
                            if not await wait_bounded(
                                resolve_task,
                                resolve_budget_seconds(params.trigger_timeout),
                            ):
                                logger.warning(
                                    f"[WaitForResponseAction] 触发元素解析超出预算: {trigger_desc}"
                                )
                                return _fail_action(
                                    error=(
                                        f"触发点击失败（element_unresponsive，"
                                        f"{params.trigger_timeout:.0f}ms + 宽限内解析无响应，"
                                        f"页面疑似冻结）: 定位器={trigger_desc}"
                                    ),
                                    logs=["元素解析超时，已放弃等待（页面疑似冻结）"],
                                )
                            target = await resolve_task
                            before_snapshot = await _collect_element_snapshot(
                                target, phase="点击前", attempt=attempt
                            )
                            _record_diagnostic(diag_logs, before_snapshot.describe())
                        except LocatorNotFoundError as exc:
                            logger.warning(
                                f"[WaitForResponseAction] 触发元素未命中: {trigger_desc}"
                            )
                            return _fail_action(
                                error=(
                                    f"触发点击失败（{ElementFailureKindEnum.NOT_FOUND.value}，"
                                    f"{params.trigger_timeout:.0f}ms 内没有命中元素）: "
                                    f"定位器={trigger_desc}"
                                ),
                                logs=[str(exc)],
                            )
                        except LocatorNotActionableError as exc:
                            logger.warning(
                                f"[WaitForResponseAction] 触发元素不可操作"
                                f"（{exc.kind.value}）: {trigger_desc}"
                            )
                            return _fail_action(
                                error=(
                                    f"触发点击失败（{exc.kind.value}，未等待，即时状态判定）: "
                                    f"定位器={trigger_desc}"
                                ),
                                logs=[str(exc)],
                            )

                        # 点击前双保险：风控验证码 / 编辑器内部模型。
                        # 命中任一异常都**不点击**——验证码下继续点只会被反复拦截；
                        # DOM 有文本但编辑器模型为空时，点击发布通常会被组件静默吞掉。
                        if params.captcha_locator is not None:
                            captcha_before = await self._captcha_visible(
                                params.captcha_locator
                            )
                            captcha_before_line = (
                                "点击前验证码探测: "
                                f"visible={'true' if captcha_before else 'false'}"
                            )
                            _record_diagnostic(diag_logs, captcha_before_line)
                            if captcha_before:
                                logger.warning(
                                    f"[WaitForResponseAction] 点击前检测到验证码"
                                    f"（{CAPTCHA_REQUIRED_MARKER}），停止触发与重试: "
                                    f"trigger={trigger_desc}"
                                )
                                return _fail_action(
                                    error=(
                                        f"等待响应失败（{CAPTCHA_REQUIRED_MARKER}："
                                        f"点击前检测到风控验证码，已停止触发与重试）: "
                                        f"pattern={params.url_pattern} "
                                        f"trigger={trigger_desc}"
                                    ),
                                    logs=["验证码已出现，未执行点击"],
                                )
                        if params.trigger_model_locator is not None:
                            model_before = await self._read_trigger_model(
                                params.trigger_model_locator,
                                params.trigger_model_properties,
                            )
                            model_before_line = f"点击前{model_before.describe()}"
                            _record_diagnostic(diag_logs, model_before_line)
                            if model_before.error:
                                logger.warning(
                                    f"[WaitForResponseAction] 编辑器模型读取失败"
                                    f"（{EDITOR_MODEL_UNAVAILABLE_MARKER}），不点击: "
                                    f"{model_before.error}"
                                )
                                return _fail_action(
                                    error=(
                                        f"点击前模型校验失败（{EDITOR_MODEL_UNAVAILABLE_MARKER}，"
                                        f"未点击）: 定位器="
                                        f"{describe_spec(params.trigger_model_locator)} "
                                        f"{model_before.describe()}"
                                    ),
                                )
                            if not model_before.ok:
                                logger.warning(
                                    f"[WaitForResponseAction] 编辑器内部模型为空"
                                    f"（{EDITOR_MODEL_EMPTY_MARKER}），不点击: "
                                    f"{model_before.describe()}"
                                )
                                return _fail_action(
                                    error=(
                                        f"点击前模型校验失败（{EDITOR_MODEL_EMPTY_MARKER}，"
                                        f"未点击）: 定位器="
                                        f"{describe_spec(params.trigger_model_locator)} "
                                        f"{model_before.describe()}"
                                    ),
                                )

                        try:
                            outcome = await guarded_click(
                                self.page,
                                target.locator,
                                trigger_options,
                                trigger_guard,
                            )
                        except PageFrameStalledError as exc:
                            _record_dispatch(exc, diag_logs)
                            logger.warning(
                                f"[WaitForResponseAction] 触发点击未产帧: {trigger_desc}"
                            )
                            outcome = await self._retry_trigger_after_frame_stall(
                                target,
                                trigger_options,
                                trigger_guard,
                                trigger_desc,
                                diag_logs,
                            )
                            if outcome is None:
                                return _fail_action(
                                    error=str(exc), logs=[str(exc)]
                                )
                            # 兜底点击已完成：后续「等不到响应」应按请求未发出
                            # 处理（走 trigger_retries），而不是误报点击超时。
                            trigger_done = True
                        except ClickTimeoutError as exc:
                            _record_dispatch(exc, diag_logs)
                            logger.warning(
                                f"[WaitForResponseAction] 触发点击失败: {trigger_desc}"
                            )
                            return _fail_action(error=str(exc), logs=[str(exc)])
                        for line in outcome.diagnostic_lines():
                            _record_diagnostic(diag_logs, line)
                        after_snapshot = await _collect_element_snapshot(
                            target, phase="点击后", attempt=attempt
                        )
                        _record_diagnostic(diag_logs, after_snapshot.describe())
                        if params.captcha_locator is not None:
                            captcha_after = await self._captcha_visible(
                                params.captcha_locator
                            )
                            captcha_after_line = (
                                "点击后验证码探测: "
                                f"visible={'true' if captcha_after else 'false'}"
                            )
                            _record_diagnostic(diag_logs, captcha_after_line)
                            if captcha_after:
                                logger.warning(
                                    f"[WaitForResponseAction] 点击后出现验证码"
                                    f"（{CAPTCHA_REQUIRED_MARKER}），不再重试: "
                                    f"trigger={trigger_desc}"
                                )
                                return _fail_action(
                                    error=(
                                        f"等待响应失败（{CAPTCHA_REQUIRED_MARKER}："
                                        f"点击后出现风控验证码，已停止重试）: "
                                        f"pattern={params.url_pattern} "
                                        f"trigger={trigger_desc}"
                                    ),
                                )
                        if params.trigger_model_locator is not None:
                            model_after = await self._read_trigger_model(
                                params.trigger_model_locator,
                                params.trigger_model_properties,
                            )
                            model_after_line = f"点击后{model_after.describe()}"
                            _record_diagnostic(diag_logs, model_after_line)
                        trigger_done = True
                    # 等响应本身也必须「有界 + 弃管」：驱动侧卡死时 event.value
                    # 永不返回（实测 4.5 分钟零日志），而这一层不能靠外层通用上限
                    # （本动作的 params.timeout 只描述这一段，外层已按结构关闭）。
                    wait_task = asyncio.ensure_future(event.value)
                    wait_budget = max(0.5, params.timeout / 1000.0 + 2.0)
                    if not await wait_bounded(wait_task, wait_budget):
                        for line in trace.describe_lines():
                            _record_diagnostic(diag_logs, line)
                        logger.warning(
                            f"[WaitForResponseAction] 等待响应无响应，已弃管: "
                            f"pattern={params.url_pattern} 预算={wait_budget:.1f}s "
                            f"分类={trace.classification}"
                        )
                        return _fail_action(
                            error=(
                                f"等待响应超时（{trace.classification}，"
                                f"{params.timeout}ms + 宽限内无匹配响应，"
                                f"页面/网络疑似冻结）: pattern={params.url_pattern} "
                                f"method={expected_method or 'ANY'} trigger={trigger_desc}"
                            ),
                            logs=[f"等待响应超过 {wait_budget:.1f}s 预算，已放弃等待"],
                        )
                    response = await wait_task
                finally:
                    # 提前收口时取消监听，不再空等那一次「本来就不会来的响应」。
                    # ``_cancel`` 正是 ``__aexit__`` 在异常路径上调用的同一个动作；
                    # 事件监听器随后由 Playwright 自身的超时清理统一摘除。
                    if not event.is_done():
                        event._cancel()
                break
            except PlaywrightTimeoutError as exc:
                if trigger is not None and not trigger_done:
                    kind = classify_element_failure(str(exc))
                    logger.warning(
                        f"[WaitForResponseAction] 触发点击超时（{kind.value}）: "
                        f"定位器={trigger_desc}"
                    )
                    _record_dispatch(exc, diag_logs)
                    return _fail_action(
                        error=(
                            f"触发点击失败（{kind.value}，"
                            f"{params.trigger_timeout:.0f}ms 内元素不可点击）: "
                            f"定位器={trigger_desc}"
                        ),
                        logs=[f"{exc}"],
                    )
                # 先落请求观测：无论后续重试还是收口，这组证据都是排障起点。
                for line in trace.describe_lines():
                    _record_diagnostic(diag_logs, line)
                # 验证码优先收口：风控挑战挂着时再点只会被反复拦截，
                # 而且每次重试都可能重复提交，必须在重试判定之前拦住。
                if (
                    trigger_done
                    and params.captcha_locator is not None
                    and await self._captcha_visible(params.captcha_locator)
                ):
                    logger.warning(
                        f"[WaitForResponseAction] 等待超时且检测到验证码"
                        f"（{CAPTCHA_REQUIRED_MARKER}），不再重试: "
                        f"pattern={params.url_pattern} trigger={trigger_desc}"
                    )
                    return _fail_action(
                        error=(
                            f"等待响应失败（{CAPTCHA_REQUIRED_MARKER}："
                            f"等待超时且页面出现风控验证码，已停止重试）: "
                            f"pattern={params.url_pattern} "
                            f"trigger={trigger_desc}"
                        ),
                    )
                # 防重复提交：只要已经观测到匹配请求，就说明点击**已经生效**，
                # 只是响应没回来（页面冻结 / 网络慢）。此时再点一次会重复发评论 /
                # 重复转发，宁可判失败交给 on_error，也不能重试。
                if attempt < max_attempts and trace.sent:
                    _record_diagnostic(
                        diag_logs,
                        f"已观测到匹配请求但未收到响应（{trace.classification}），"
                        f"拒绝重试以避免重复提交: pattern={params.url_pattern} "
                        f"trigger={trigger_desc}",
                    )
                elif attempt < max_attempts:
                    logger.warning(
                        f"[WaitForResponseAction] 第 {attempt}/{max_attempts} 次点击后未等到响应"
                        f"（{trace.classification}，request_sent=false），"
                        f"{params.trigger_retry_interval}ms 后重试: pattern={params.url_pattern} "
                        f"trigger={trigger_desc}"
                    )
                    if params.trigger_retry_interval > 0:
                        await asyncio.sleep(params.trigger_retry_interval / 1000)
                    continue
                logger.warning(
                    f"[WaitForResponseAction] 等待响应超时: pattern={params.url_pattern} "
                    f"pattern_type={params.pattern_type} method={expected_method} "
                    f"trigger={trigger_desc} attempts={attempt} "
                    f"分类={trace.classification}"
                )
                return _fail_action(
                    error=(
                        f"等待响应超时（{trace.classification}，"
                        f"{params.timeout}ms 内没有匹配的响应，"
                        f"已点击 {attempt} 次）: "
                        f"pattern={params.url_pattern} method={expected_method or 'ANY'} "
                        f"trigger={trigger_desc}"
                    ),
                    logs=[f"{exc}"],
                )
            except PlaywrightError as exc:
                # 非超时的元素级失败（detached / 不可见 / 视口外 / 被遮挡 …）：
                # 过去会一路冒泡到 BaseAction 变成笼统的「执行异常」，on_error 也看不出
                # 该走哪条降级分支。这里收敛成带明确分类的失败结果。
                kind = classify_element_failure(str(exc))
                logger.warning(
                    f"[WaitForResponseAction] 触发点击失败（{kind.value}）: "
                    f"定位器={trigger_desc}"
                )
                _record_dispatch(exc, diag_logs)
                return _fail_action(
                    error=f"触发点击失败（{kind.value}）: 定位器={trigger_desc}",
                    logs=[str(exc)],
                )
            finally:
                # 请求观测只覆盖本次尝试窗口，避免跨步骤 / 跨重试累积。
                _detach_request_trace(self.page, trace_handlers)

        if response is None:  # pragma: no cover - 循环内已覆盖所有失败出口
            return ActionResult(
                success=False,
                error="等待响应未产生结果（内部状态异常）",
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )

        response_text = ""
        if params.include_body:
            response_text = await self._read_body_text(response)

        status = int(response.status)
        try:
            response_method = str(response.request.method).upper()
            response_resource_type = str(response.request.resource_type or "")
        except Exception:  # noqa: BLE001 - 纯日志字段
            response_method = ""
            response_resource_type = ""
        response_code, response_message = _extract_business_code(response_text)
        success_logs = list(trace.describe_lines())
        for line in (
            captcha_before_line,
            model_before_line,
            captcha_after_line,
            model_after_line,
        ):
            if line:
                success_logs.append(line)
        success_logs.append(
            f"响应命中: response_status={status} method={response_method or '<未知>'} "
            f"resource_type={response_resource_type or '<未知>'} "
            f"url={_clip_trace(response.url, _TRACE_URL_CHARS)} "
            f"耗时={(time.time() - start_time) * 1000:.0f}ms"
        )
        if response_code is not None:
            success_logs.append(
                f"响应业务码: code={response_code} message={response_message!r}"
            )
            if response_code != 0:
                logger.warning(
                    f"[WaitForResponseAction] 响应业务码非 0: code={response_code} "
                    f"message={response_message} url={_clip_trace(response.url, _TRACE_URL_CHARS)}"
                )
        logger.info(
            f"[WaitForResponseAction] 命中响应: status={status} url={response.url} "
            f"method={response_method} body_chars={len(response_text)} "
            f"code={response_code}"
        )
        return ActionResult(
            success=True,
            data=WaitForResponseResult(
                response_status=status,
                response_ok=bool(response.ok),
                response_url=response.url,
                response_text=response_text,
                response_code=response_code,
                response_message=response_message,
            ),
            logs=success_logs,
            execution_time=time.time() - start_time,
            action_id=self.metadata.id,
            action_name=self.metadata.name,
        )

    def _fail(
        self, start_time: float, *, error: str, logs: list[str] | None = None
    ) -> ActionResult[WaitForResponseResult]:
        """构造失败结果（统一 execution_time / action 元信息，避免各处重复）。"""
        return ActionResult(
            success=False,
            error=error,
            execution_time=time.time() - start_time,
            action_id=self.metadata.id,
            action_name=self.metadata.name,
            logs=logs or [],
        )

    @staticmethod
    async def _read_body_text(response) -> str:
        """读取响应体文本并截断。

        响应体可能已被重定向 / 连接复用等情况丢弃（``text()`` 抛错），
        此时按空串返回：状态码与 URL 已经足够判定，不能因为读不到正文就判整个动作失败。
        """
        # 读正文同样要「有界 + 弃管」：连接半开时 text() 可以永远不返回
        body_task = asyncio.ensure_future(response.text())
        if not await wait_bounded(body_task, _BODY_READ_TIMEOUT_SECONDS):
            logger.warning(
                f"[WaitForResponseAction] 响应体读取超过 {_BODY_READ_TIMEOUT_SECONDS:.0f}s，按空串处理"
            )
            return ""
        try:
            text = await body_task
        except Exception as exc:  # noqa: BLE001 - 正文不可读属于可预期情况
            logger.warning(f"[WaitForResponseAction] 响应体读取失败，按空串处理: {exc}")
            return ""
        return text[:_MAX_BODY_CHARS]


# 自注册进内置动作注册表（base 的依赖倒置槽位，供控制流策略层按 action_id 查找）
register_action_class(WaitForResponseAction)
