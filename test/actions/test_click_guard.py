"""点击护栏（墙钟上限 / 未产帧识别）单测（真实 chromium，离线页面）

覆盖两类通用机制：

1. ``probe_frame_progress``：用 ``setTimeout`` 收尾的帧探测，页面在产帧时不误判；
2. 点击前探测到「页面未产帧」→ 按策略 ``force``（跳过 actionability 直接点）
   或 ``fail``（直接判失败，错误带 ``page_frame_stalled``）。

点击本身不设墙钟上限（``timeout × 倍率`` 会把「页面慢」误判成「鼠标事件未派发」），
长时间挂死由动作层的统一兜底收口。

「未产帧」用 monkeypatch 模拟：真实环境里 rAF 不触发只发生在 Xvfb / 页面被遮挡时，
无头测试环境无法稳定复现；配合「永不稳定的元素」（CSS 动画持续移动）即可验证
正常点击在该页面上本来会空转到超时，而护栏把它变成了可判定的结果。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

import pytest
from playwright.async_api import Page

from app.models.execution.action_params import ClickParams
from app.models.execution.enums import FrameStallPolicyEnum
from app.services.RPA_browser.session.page_health import FrameProgress, probe_frame_progress
from app.services.execution import click_guard
from app.services.execution.click_guard import (
    ClickDispatchProbe,
    ClickGuardConfig,
    ClickOptions,
    MouseEventCounts,
    PageFrameStalledError,
    guarded_click,
    invalidate_frame_state,
    stabilize_target,
)

#: 位置持续变化 → Playwright 的「元素是否 stable」永远满足不了
_MOVING_BUTTON_HTML = """
<html><body>
  <style>
    @keyframes slide { from { transform: translateX(0px); } to { transform: translateX(300px); } }
    #go { position: absolute; top: 20px; left: 20px; animation: slide 1s linear infinite alternate; }
  </style>
  <button id="go" onclick="window.__clicked = (window.__clicked || 0) + 1">go</button>
</body></html>
"""

_STATIC_BUTTON_HTML = """
<html><body>
  <button id="go" onclick="window.__clicked = (window.__clicked || 0) + 1">go</button>
</body></html>
"""

#: 目标按钮在 open shadow root 内部（``document.elementFromPoint`` 只能看到宿主）
_SHADOW_BUTTON_HTML = """
<html><body>
  <comment-box id="host"></comment-box>
  <script>
    const host = document.getElementById('host');
    const root = host.attachShadow({ mode: 'open' });
    root.innerHTML = '<style>button { width: 120px; height: 40px; }</style>'
      + '<button id="pub" onclick="window.__clicked = (window.__clicked || 0) + 1">发布</button>';
  </script>
</body></html>
"""


@dataclass(frozen=True)
class _StalledProbe:
    """假的「页面未产帧」探测结果。"""

    calls: list[float]

    async def __call__(self, page: Page, *, window_ms: float = 300) -> FrameProgress:
        self.calls.append(window_ms)
        return FrameProgress(frames=0, window_ms=window_ms)


@dataclass(frozen=True)
class _FrozenProbe:
    """假的「探测请求本身卡死」结果（渲染进程冻结）。"""

    async def __call__(self, page: Page, *, window_ms: float = 300) -> FrameProgress:
        return FrameProgress(frames=0, window_ms=window_ms, timed_out=True)


@dataclass
class _SequenceProbe:
    """按调用顺序返回预设探测结果的假探测（复探恢复产帧用）。"""

    results: list[FrameProgress]
    calls: list[float] = field(default_factory=list)

    async def __call__(self, page: Page, *, window_ms: float = 300) -> FrameProgress:
        self.calls.append(window_ms)
        index = min(len(self.calls) - 1, len(self.results) - 1)
        return self.results[index]


def _frames(produced: bool, window_ms: float = 300) -> FrameProgress:
    return FrameProgress(frames=1 if produced else 0, window_ms=window_ms)


class _FrozenPage:
    """页面替身：``evaluate`` 永不返回（模拟渲染进程冻结）。"""

    def is_closed(self) -> bool:
        return False

    async def evaluate(self, *args, **kwargs):
        await asyncio.sleep(60)


@pytest.fixture(autouse=True)
def clear_frame_cache(page: Page):
    """帧探测结果按页缓存，session 级共享页面必须逐用例失效，避免互相污染。"""
    invalidate_frame_state(page)
    yield
    invalidate_frame_state(page)


@pytest.fixture()
def stalled_probe(monkeypatch) -> _StalledProbe:
    probe = _StalledProbe(calls=[])
    monkeypatch.setattr(click_guard, "probe_frame_progress", probe)
    return probe


class TestFrameProbe:
    """帧探测本身"""

    @pytest.mark.asyncio(loop_scope="session")
    async def test_page_producing_frames_is_not_stalled(self, page: Page):
        await page.set_content("<div>hello</div>")

        progress = await probe_frame_progress(page, window_ms=200)

        assert progress.error is None
        assert progress.frames > 0
        assert progress.stalled is False

    @pytest.mark.asyncio(loop_scope="session")
    async def test_frozen_renderer_probe_is_bounded(self):
        """渲染进程冻结时探测自己不能挂死：窗口 + 宽限内必须返回 timed_out"""
        started = time.monotonic()

        progress = await probe_frame_progress(_FrozenPage(), window_ms=100)

        elapsed = time.monotonic() - started
        assert progress.timed_out is True
        assert progress.renderer_frozen is True
        assert elapsed < 2.0, f"探测必须有上限，实际 {elapsed:.2f}s"

    @pytest.mark.asyncio(loop_scope="session")
    async def test_unusable_page_reports_error_not_stalled(self):
        progress = await probe_frame_progress(None, window_ms=100)

        assert progress.stalled is False, "探测失败不能被误判成未产帧"
        assert progress.error


class TestGuardedClick:
    """点击护栏"""

    @pytest.fixture(autouse=True)
    def setup(self, page: Page):
        self.page = page

    async def _load(self, html: str) -> None:
        """装载页面并清零点击计数。

        注意 ``set_content`` 走 ``document.open/write``，复用同一个 window：
        ``window.__clicked`` 会跨用例残留，必须显式清零，否则断言会互相污染。
        """
        await self.page.set_content(html)
        await self.page.evaluate("window.__clicked = 0")

    @pytest.mark.asyncio(loop_scope="session")
    async def test_normal_click_is_untouched(self):
        """正常页面：探测到在产帧 → 不改写 force，点击即时完成"""
        await self._load(_STATIC_BUTTON_HTML)
        started = time.monotonic()

        outcome = await guarded_click(
            self.page,
            self.page.locator("#go"),
            ClickOptions(),
            ClickGuardConfig(timeout_ms=5000),
        )

        assert outcome.forced is False
        assert outcome.frame_progress is not None
        assert outcome.frame_progress.stalled is False
        assert time.monotonic() - started < 3.0
        assert await self.page.evaluate("window.__clicked") == 1

    @pytest.mark.asyncio(loop_scope="session")
    async def test_dispatch_probe_is_diagnostic_only(self):
        """开启后能读到点击前后的鼠标事件计数，但不改变 force / 点击次数"""
        await self._load(_STATIC_BUTTON_HTML)

        outcome = await guarded_click(
            self.page,
            self.page.locator("#go"),
            ClickOptions(),
            ClickGuardConfig(timeout_ms=5000, dispatch_probe=True),
        )

        assert outcome.forced is False
        assert outcome.dispatch is not None
        assert outcome.dispatch.before is not None
        assert outcome.dispatch.after is not None
        assert outcome.dispatch.dispatched is True
        assert "派发状态=已派发" in outcome.dispatch.describe()
        assert await self.page.evaluate("window.__clicked") == 1

    @pytest.mark.asyncio(loop_scope="session")
    async def test_dispatch_probe_default_off(self):
        """默认不挂载诊断，避免给所有点击都加两次 evaluate"""
        await self._load(_STATIC_BUTTON_HTML)

        outcome = await guarded_click(
            self.page,
            self.page.locator("#go"),
            ClickOptions(),
            ClickGuardConfig(timeout_ms=5000),
        )

        assert outcome.dispatch is None

    @pytest.mark.asyncio(loop_scope="session")
    async def test_frame_probe_is_cached_per_page(self, monkeypatch):
        """同一页面一个 TTL 窗口内只探测一次（不给每次点击加探测开销）"""
        probe = _SequenceProbe(results=[_frames(True)])
        monkeypatch.setattr(click_guard, "probe_frame_progress", probe)
        await self._load(_STATIC_BUTTON_HTML)
        config = ClickGuardConfig(timeout_ms=5000, frame_probe_ttl_seconds=60)

        await guarded_click(self.page, self.page.locator("#go"), ClickOptions(), config)
        await guarded_click(self.page, self.page.locator("#go"), ClickOptions(), config)

        assert probe.calls == [300], "第二次点击应命中缓存"

    @pytest.mark.asyncio(loop_scope="session")
    async def test_fail_policy_recovers_after_reactivation(self, monkeypatch):
        """fail 策略下先激活窗口复探：恢复产帧则正常点击，不再判失败"""
        probe = _SequenceProbe(results=[_frames(False), _frames(True)])
        monkeypatch.setattr(click_guard, "probe_frame_progress", probe)
        activations: list[float] = []

        async def _fake_bring_to_front() -> None:
            activations.append(time.monotonic())

        monkeypatch.setattr(self.page, "bring_to_front", _fake_bring_to_front)
        await self._load(_STATIC_BUTTON_HTML)

        outcome = await guarded_click(
            self.page,
            self.page.locator("#go"),
            ClickOptions(),
            ClickGuardConfig(
                timeout_ms=5000,
                stall_policy=FrameStallPolicyEnum.FAIL,
            ),
        )

        assert activations, "冻结后必须先激活窗口"
        assert len(probe.calls) == 2, "激活后必须复探一次"
        assert outcome.forced is False, "复探恢复产帧后应走正常点击"
        assert outcome.frame_progress is not None
        assert outcome.frame_progress.stalled is False
        assert await self.page.evaluate("window.__clicked") == 1

    @pytest.mark.asyncio(loop_scope="session")
    async def test_fail_policy_still_fails_after_reactivation(self, stalled_probe):
        """复探仍为 0 帧时 fail 策略继续判失败（不吞错误）"""
        await self._load(_MOVING_BUTTON_HTML)

        with pytest.raises(PageFrameStalledError):
            await guarded_click(
                self.page,
                self.page.locator("#go"),
                ClickOptions(),
                ClickGuardConfig(
                    timeout_ms=5000,
                    stall_policy=FrameStallPolicyEnum.FAIL,
                ),
            )

        assert len(stalled_probe.calls) == 2, "首次探测 + 激活后复探"

    @pytest.mark.asyncio(loop_scope="session")
    async def test_stalled_frames_force_completes_click_once(self, stalled_probe):
        """确认未产帧 → 跳过 actionability 直接点，成功且**只点一次**

        用静态按钮：force 点击 + 移动元素时落点会偏，导致有时点不到（那是
        元素位置问题，不是护栏重复点击问题），这里只想验证「只点一次」。
        """
        await self._load(_STATIC_BUTTON_HTML)
        started = time.monotonic()

        outcome = await guarded_click(
            self.page,
            self.page.locator("#go"),
            ClickOptions(),
            ClickGuardConfig(
                timeout_ms=5000,
                stall_policy=FrameStallPolicyEnum.FORCE,
            ),
        )

        assert outcome.forced is True
        assert outcome.frame_progress is not None and outcome.frame_progress.stalled
        assert time.monotonic() - started < 3.0, "force 点击不应等到 timeout"
        assert await self.page.evaluate("window.__clicked") == 1, "不应重复点击"

    @pytest.mark.asyncio(loop_scope="session")
    async def test_stalled_frames_fail_policy(self, stalled_probe):
        """策略 fail：直接判失败，错误信息带 page_frame_stalled"""
        await self._load(_MOVING_BUTTON_HTML)

        with pytest.raises(PageFrameStalledError) as exc:
            await guarded_click(
                self.page,
                self.page.locator("#go"),
                ClickOptions(),
                ClickGuardConfig(
                    timeout_ms=5000,
                    stall_policy=FrameStallPolicyEnum.FAIL,
                ),
            )

        assert click_guard.FRAME_STALLED_MARKER in str(exc.value)
        assert exc.value.frame_progress is not None

    @pytest.mark.asyncio(loop_scope="session")
    async def test_frozen_renderer_still_forces_click(self, monkeypatch):
        """探测卡死（页面冻结）也要按冻结处理：走 force，而不是「探测失败照常点」"""
        monkeypatch.setattr(click_guard, "probe_frame_progress", _FrozenProbe())
        await self._load(_STATIC_BUTTON_HTML)

        outcome = await guarded_click(
            self.page,
            self.page.locator("#go"),
            ClickOptions(),
            ClickGuardConfig(timeout_ms=5000),
        )

        assert outcome.forced is True
        assert outcome.frame_progress is not None
        assert outcome.frame_progress.timed_out is True
        assert await self.page.evaluate("window.__clicked") == 1


class TestStableBox:
    """点击前的「稳定框」探测（布局漂移会让 down/up 落到不同元素上）"""

    @pytest.fixture(autouse=True)
    def setup(self, page: Page):
        self.page = page

    @pytest.mark.asyncio(loop_scope="session")
    async def test_static_element_is_stable_after_two_reads(self):
        await self.page.set_content(_STATIC_BUTTON_HTML)
        started = time.monotonic()

        probe = await stabilize_target(
            self.page.locator("#go"), ClickGuardConfig()
        )

        assert probe.stable is True
        assert probe.attempts == 2, "两次读取一致即应停止重读"
        assert probe.drift_px == 0
        assert time.monotonic() - started < 2.0

    @pytest.mark.asyncio(loop_scope="session")
    async def test_moving_element_reports_drift_and_is_bounded(self):
        await self.page.set_content(_MOVING_BUTTON_HTML)

        probe = await stabilize_target(
            self.page.locator("#go"), ClickGuardConfig(stable_box_attempts=3)
        )

        assert probe.stable is False
        assert probe.attempts == 3, "重读必须有界"
        assert probe.drift_px is not None and probe.drift_px > 0
        assert "仍在漂移" in probe.describe()

    @pytest.mark.asyncio(loop_scope="session")
    async def test_stable_box_disabled_by_zero_interval(self):
        await self.page.set_content(_STATIC_BUTTON_HTML)

        probe = await stabilize_target(
            self.page.locator("#go"), ClickGuardConfig(stable_box_interval_ms=0)
        )

        assert probe.attempts == 0
        assert probe.describe() == "点击前布局稳定性: <元素没有布局框，已跳过>"


class TestShadowHitTest:
    """命中诊断必须穿透 open shadow root"""

    @pytest.fixture(autouse=True)
    def setup(self, page: Page):
        self.page = page

    @pytest.mark.asyncio(loop_scope="session")
    async def test_hit_test_pierces_shadow_root(self):
        await self.page.set_content(_SHADOW_BUTTON_HTML)
        await self.page.evaluate("window.__clicked = 0")

        # 先确认原生 elementFromPoint 只给宿主，说明这里的穿透是必要的
        host_tag = await self.page.evaluate(
            "document.elementFromPoint(60, 20).tagName"
        )
        assert host_tag == "COMMENT-BOX"

        outcome = await guarded_click(
            self.page,
            self.page.locator("comment-box #pub"),
            ClickOptions(),
            ClickGuardConfig(timeout_ms=5000, dispatch_probe=True),
        )

        assert outcome.hit is not None
        assert outcome.hit.tag == "BUTTON"
        assert outcome.hit.shadow_depth >= 1
        assert outcome.hit.in_target is True
        assert "shadow深度=1" in outcome.hit.describe()
        assert await self.page.evaluate("window.__clicked") == 1


class TestDownUpMismatch:
    """down/up 一致性判定（纯值对象逻辑）"""

    def test_press_without_click_is_mismatch(self):
        probe = ClickDispatchProbe(
            before=MouseEventCounts(),
            after=MouseEventCounts(pointerdown=1, mousedown=1, click=0),
        )

        assert probe.down_up_mismatch is True
        assert "down/up目标一致=否" in probe.describe()

    def test_click_on_ancestor_is_mismatch(self):
        """down/up 分叉时 click 会派发到共同祖先：window 有、目标没有"""
        probe = ClickDispatchProbe(
            before=MouseEventCounts(),
            after=MouseEventCounts(pointerdown=1, mousedown=1, click=1),
        )

        assert probe.down_up_mismatch is True, "click 没落在目标上就是分叉"
        assert "click@目标=0" in probe.describe()

    def test_target_click_means_down_up_on_same_element(self):
        probe = ClickDispatchProbe(
            before=MouseEventCounts(),
            after=MouseEventCounts(
                pointerdown=1, mousedown=1, click=1, target_click=1
            ),
        )

        assert probe.down_up_mismatch is False
        assert "down/up目标一致=是" in probe.describe()

    def test_no_input_events_is_consistent(self):
        probe = ClickDispatchProbe(before=MouseEventCounts(), after=MouseEventCounts())

        assert probe.down_up_mismatch is False, "没观察到按下就不该判成不一致"
        assert "down/up目标一致=是" in probe.describe()


class TestDispatchEventFallback:
    """坐标点击没有产生 click 事件时的事件派发兜底"""

    @pytest.fixture(autouse=True)
    def setup(self, page: Page):
        self.page = page

    async def _load(self, html: str) -> None:
        await self.page.set_content(html)
        await self.page.evaluate("window.__clicked = 0")

    @staticmethod
    async def _no_click_dispatch(self, locator, *, timeout_ms, force=None, double=False):
        """模拟「按下与抬起落在不同元素上」：浏览器不会合成 click 事件。"""
        return

    @pytest.mark.asyncio(loop_scope="session")
    async def test_fallback_dispatches_click_when_none_observed(self, monkeypatch):
        await self._load(_STATIC_BUTTON_HTML)
        monkeypatch.setattr(ClickOptions, "run", self._no_click_dispatch)

        outcome = await guarded_click(
            self.page,
            self.page.locator("#go"),
            ClickOptions(dispatch_event=True),
            ClickGuardConfig(timeout_ms=5000),
        )

        assert outcome.dispatch_event_used is True
        assert any("dispatch_event" in line for line in outcome.diagnostic_lines())
        assert await self.page.evaluate("window.__clicked") == 1

    @pytest.mark.asyncio(loop_scope="session")
    async def test_no_fallback_unless_enabled(self, monkeypatch):
        await self._load(_STATIC_BUTTON_HTML)
        monkeypatch.setattr(ClickOptions, "run", self._no_click_dispatch)

        outcome = await guarded_click(
            self.page,
            self.page.locator("#go"),
            ClickOptions(),
            ClickGuardConfig(timeout_ms=5000),
        )

        assert outcome.dispatch_event_used is False
        assert await self.page.evaluate("window.__clicked") == 0

class TestClickActionGuard:
    """ClickAction 接上护栏后的行为"""

    @pytest.fixture(autouse=True)
    def setup(self, page: Page):
        self.page = page

    async def _load(self, html: str) -> None:
        await self.page.set_content(html)
        await self.page.evaluate("window.__clicked = 0")

    async def _run(self, params: ClickParams):
        from app.services.execution.actions.interaction import ClickAction

        action = ClickAction.new_action(
            mid=1, page=self.page, variables={}, params=params
        )
        return await action.execute()

    @pytest.mark.asyncio(loop_scope="session")
    async def test_hidden_element_fails_fast_without_waiting_timeout(self):
        """元素存在但不可见：即时判失败，绝不按 timeout 空转"""
        await self.page.set_content(
            "<style>#hidden { display: none; }</style><button id='hidden'>go</button>"
        )
        started = time.monotonic()

        result = await self._run(ClickParams(locator={"value": "#hidden"}, timeout=5000))

        elapsed = time.monotonic() - started
        assert result.success is False
        assert elapsed < 1.5, f"不可见元素应立即失败，实际 {elapsed:.2f}s"
        assert "不可操作" in (result.error or "")

    @pytest.mark.asyncio(loop_scope="session")
    async def test_force_skips_actionability_precheck(self):
        """force=true 的语义就是跳过可操作性检查：不再产出「不可操作」判定"""
        await self.page.set_content(
            "<style>#hidden { display: none; }</style><button id='hidden'>go</button>"
        )

        result = await self._run(
            ClickParams(locator={"value": "#hidden"}, timeout=1000, force=True)
        )

        # force 之后是否成功由 Playwright 决定（元素没有可点位置时它自己会失败），
        # 关键是**不能再出现**我们的「命中但不可操作」预校验结论
        assert "不可操作" not in (result.error or "")

    @pytest.mark.asyncio(loop_scope="session")
    async def test_stalled_frame_click_is_recorded_in_logs(self, stalled_probe):
        """未产帧时：点击仍然成功，并在 logs 里留下 page_frame_stalled 标记"""
        await self._load(_MOVING_BUTTON_HTML)

        result = await self._run(ClickParams(locator={"value": "#go"}, timeout=5000))

        assert result.success is True
        assert any(click_guard.FRAME_STALLED_MARKER in line for line in result.logs)
        assert await self.page.evaluate("window.__clicked") == 1


class _RecordingLocator:
    """记录 guarded_click 调用顺序的假 Locator（只覆盖本用例需要的两个方法）。"""

    def __init__(self, calls: list, *, fail_scroll: bool = False):
        self.calls = calls
        self.fail_scroll = fail_scroll

    async def scroll_into_view_if_needed(self, timeout=None):
        self.calls.append(("scroll", timeout))
        if self.fail_scroll:
            raise RuntimeError("scroll failed")

    async def click(self, **kwargs):
        self.calls.append(("click", kwargs))


class TestScrollBeforeClick:
    """botright 的 click 先读 bounding_box 再滚动，视口外元素会按旧坐标点击。

    因此 guarded_click 必须先显式滚动，再进入稳定框 / 命中诊断 / 真实点击。
    """

    @pytest.mark.asyncio
    async def test_scroll_happens_before_click(self):
        calls: list = []
        locator = _RecordingLocator(calls)
        config = ClickGuardConfig(
            stall_policy=FrameStallPolicyEnum.IGNORE,
            stable_box_interval_ms=0,
            stable_box_attempts=0,
        )
        await guarded_click(None, locator, ClickOptions(), config)

        assert [c[0] for c in calls] == ["scroll", "click"]
        scroll_timeout = calls[0][1]
        assert 2000 <= scroll_timeout <= 10000, scroll_timeout

    @pytest.mark.asyncio
    async def test_trial_does_not_scroll(self):
        calls: list = []
        locator = _RecordingLocator(calls)
        config = ClickGuardConfig(
            stall_policy=FrameStallPolicyEnum.IGNORE,
            stable_box_interval_ms=0,
            stable_box_attempts=0,
        )
        await guarded_click(None, locator, ClickOptions(trial=True), config)

        assert [c[0] for c in calls] == ["click"]

    @pytest.mark.asyncio
    async def test_scroll_failure_does_not_block_click(self):
        calls: list = []
        locator = _RecordingLocator(calls, fail_scroll=True)
        config = ClickGuardConfig(
            stall_policy=FrameStallPolicyEnum.IGNORE,
            stable_box_interval_ms=0,
            stable_box_attempts=0,
        )
        await guarded_click(None, locator, ClickOptions(), config)

        assert [c[0] for c in calls] == ["scroll", "click"]
