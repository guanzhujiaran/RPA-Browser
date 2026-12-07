"""点击护栏（墙钟上限 / 未产帧识别）单测（真实 chromium，离线页面）

覆盖三类通用机制：

1. ``probe_frame_progress``：用 ``setTimeout`` 收尾的帧探测，页面在产帧时不误判；
2. 点击前探测到「页面未产帧」→ 按策略 ``force``（跳过 actionability 直接点）
   或 ``fail``（直接判失败，错误带 ``page_frame_stalled``）；
3. 墙钟上限：不管页面是否产帧、Playwright 自己的 timeout 是否生效，
   实际耗时都不超过 ``timeout × 倍率``。

「未产帧」用 monkeypatch 模拟：真实环境里 rAF 不触发只发生在 Xvfb / 页面被遮挡时，
无头测试环境无法稳定复现；配合「永不稳定的元素」（CSS 动画持续移动）即可验证
正常点击在该页面上本来会空转到超时，而护栏把它变成了可判定的结果。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

import pytest
from playwright.async_api import Page

from app.models.execution.action_params import ClickParams
from app.models.execution.enums import ClickDispatchStateEnum, FrameStallPolicyEnum
from app.services.RPA_browser.session.page_health import FrameProgress, probe_frame_progress
from app.services.execution import click_guard
from app.services.execution.click_guard import (
    ClickGuardConfig,
    ClickOptions,
    ClickTimeoutError,
    PageFrameStalledError,
    guarded_click,
    invalidate_frame_state,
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


class _FrozenPage:
    """页面替身：``evaluate`` 永不返回（模拟渲染进程冻结）。"""

    def is_closed(self) -> bool:
        return False

    async def evaluate(self, *args, **kwargs):
        await asyncio.sleep(60)


@dataclass(frozen=True)
class _HangingClickOptions(ClickOptions):
    """永远不返回的点击（模拟「Playwright 自己的 timeout 也不生效」）。"""

    async def run(self, locator, *, timeout_ms: float, force: bool | None = None, double: bool = False) -> None:
        await asyncio.sleep(3600)


@dataclass(frozen=True)
class _DispatchedThenHangingOptions(ClickOptions):
    """先派发鼠标事件、再永远不返回（模拟「点了但动作没结束」）。"""

    async def run(self, locator, *, timeout_ms: float, force: bool | None = None, double: bool = False) -> None:
        await locator.dispatch_event("mousedown")
        await asyncio.sleep(3600)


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
    async def test_frame_probe_is_cached_per_page(self, stalled_probe):
        """同一页面一个 TTL 窗口内只探测一次（不给每次点击加探测开销）"""
        await self._load(_STATIC_BUTTON_HTML)
        config = ClickGuardConfig(timeout_ms=5000, frame_probe_ttl_seconds=60)

        await guarded_click(self.page, self.page.locator("#go"), ClickOptions(), config)
        await guarded_click(self.page, self.page.locator("#go"), ClickOptions(), config)

        assert stalled_probe.calls == [300], "第二次点击应命中缓存"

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

    @pytest.mark.asyncio(loop_scope="session")
    async def test_wall_clock_cap_bounds_hanging_click(self):
        """点击永不返回（Playwright 自身 timeout 也失效）时，墙钟上限必须兜底"""
        await self._load(_STATIC_BUTTON_HTML)
        started = time.monotonic()

        with pytest.raises(ClickTimeoutError) as exc:
            await guarded_click(
                self.page,
                self.page.locator("#go"),
                _HangingClickOptions(),
                ClickGuardConfig(
                    timeout_ms=1000,
                    wall_time_factor=1.5,
                    stall_policy=FrameStallPolicyEnum.IGNORE,
                ),
            )

        elapsed = time.monotonic() - started
        assert 1.4 <= elapsed < 2.5, f"墙钟上限应 ≈1.5s，实际 {elapsed:.2f}s"
        assert exc.value.elapsed_seconds > 0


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


class TestRemainingBudget:
    """「解析 + 点击」共用一份预算（验收口径：动作总时长 ≤ timeout × 1.5）"""

    @pytest.fixture(autouse=True)
    def setup(self, page: Page):
        self.page = page

    @pytest.mark.asyncio(loop_scope="session")
    async def test_remaining_budget_overrides_config(self):
        """动作层传入剩余预算时，以剩余预算为准（解析已经花掉的不再重复计时）"""
        await self.page.set_content(_STATIC_BUTTON_HTML)
        started = time.monotonic()

        with pytest.raises(ClickTimeoutError):
            await guarded_click(
                self.page,
                self.page.locator("#go"),
                _HangingClickOptions(),
                ClickGuardConfig(
                    timeout_ms=30000,
                    wall_time_factor=1.5,
                    stall_policy=FrameStallPolicyEnum.IGNORE,
                ),
                budget_seconds=0.8,
            )

        assert time.monotonic() - started < 1.6, "应按传入的剩余预算收口"

    @pytest.mark.asyncio(loop_scope="session")
    async def test_zero_remaining_budget_fails_immediately(self):
        await self.page.set_content(_STATIC_BUTTON_HTML)

        with pytest.raises(ClickTimeoutError):
            await guarded_click(
                self.page,
                self.page.locator("#go"),
                ClickOptions(),
                ClickGuardConfig(timeout_ms=5000),
                budget_seconds=0.0,
            )


def test_min_budget_picks_tightest():
    from app.services.execution.actions.interaction import _min_budget

    assert _min_budget(6.5, 2.0) == 2.0
    assert _min_budget(None, 2.0) == 2.0
    assert _min_budget(None, None) is None


class TestDispatchState:
    """超时后「鼠标事件是否已派发」的判定（决定能不能安全重试）"""

    @pytest.fixture(autouse=True)
    def setup(self, page: Page):
        self.page = page

    @pytest.mark.asyncio(loop_scope="session")
    async def test_not_dispatched_when_no_mouse_event(self):
        """点击压根没发出鼠标事件：判定未派发（可安全重试）"""
        await self.page.set_content(_STATIC_BUTTON_HTML)

        with pytest.raises(ClickTimeoutError) as exc:
            await guarded_click(
                self.page,
                self.page.locator("#go"),
                _HangingClickOptions(),
                ClickGuardConfig(
                    timeout_ms=1000,
                    wall_time_factor=1.0,
                    stall_policy=FrameStallPolicyEnum.IGNORE,
                ),
            )

        assert exc.value.dispatch_state is ClickDispatchStateEnum.NOT_DISPATCHED
        assert "鼠标事件未派发" in str(exc.value)

    @pytest.mark.asyncio(loop_scope="session")
    async def test_dispatched_when_mouse_event_seen(self):
        """已经派发过鼠标事件：判定已派发（不可重试，重试会重复点击）"""
        await self.page.set_content(_STATIC_BUTTON_HTML)

        with pytest.raises(ClickTimeoutError) as exc:
            await guarded_click(
                self.page,
                self.page.locator("#go"),
                _DispatchedThenHangingOptions(),
                ClickGuardConfig(
                    timeout_ms=1000,
                    wall_time_factor=1.0,
                    stall_policy=FrameStallPolicyEnum.IGNORE,
                ),
            )

        assert exc.value.dispatch_state is ClickDispatchStateEnum.DISPATCHED
        assert "鼠标事件已派发" in str(exc.value)

    @pytest.mark.asyncio(loop_scope="session")
    async def test_probe_disabled_reports_unknown(self):
        await self.page.set_content(_STATIC_BUTTON_HTML)

        with pytest.raises(ClickTimeoutError) as exc:
            await guarded_click(
                self.page,
                self.page.locator("#go"),
                _HangingClickOptions(),
                ClickGuardConfig(
                    timeout_ms=1000,
                    wall_time_factor=1.0,
                    stall_policy=FrameStallPolicyEnum.IGNORE,
                    dispatch_probe=False,
                ),
            )

        assert exc.value.dispatch_state is ClickDispatchStateEnum.UNKNOWN

    @pytest.mark.asyncio(loop_scope="session")
    async def test_retry_only_when_confirmed_undispatched(self):
        """确认未派发才重试；重试仍然超时后错误里要写明重试过"""
        await self.page.set_content(_STATIC_BUTTON_HTML)
        started = time.monotonic()

        with pytest.raises(ClickTimeoutError) as exc:
            await guarded_click(
                self.page,
                self.page.locator("#go"),
                _HangingClickOptions(),
                ClickGuardConfig(
                    timeout_ms=500,
                    wall_time_factor=1.0,
                    stall_policy=FrameStallPolicyEnum.IGNORE,
                    retry_undispatched_force=True,
                ),
            )

        elapsed = time.monotonic() - started
        assert "已按未派发重试 1 次" in str(exc.value)
        assert 0.8 <= elapsed < 3.0, f"应重试一次（≈1.0s），实际 {elapsed:.2f}s"

    @pytest.mark.asyncio(loop_scope="session")
    async def test_no_retry_when_already_dispatched(self):
        """已派发的点击绝不能重试（会重复评论 / 重复点赞）"""
        await self.page.set_content(_STATIC_BUTTON_HTML)
        started = time.monotonic()

        with pytest.raises(ClickTimeoutError) as exc:
            await guarded_click(
                self.page,
                self.page.locator("#go"),
                _DispatchedThenHangingOptions(),
                ClickGuardConfig(
                    timeout_ms=500,
                    wall_time_factor=1.0,
                    stall_policy=FrameStallPolicyEnum.IGNORE,
                    retry_undispatched_force=True,
                ),
            )

        elapsed = time.monotonic() - started
        assert "已按未派发重试" not in str(exc.value)
        assert elapsed < 1.6, f"已派发不得重试，实际 {elapsed:.2f}s"


class TestTimeoutBudgetNote:
    """超时文案必须报**实际生效预算**（不能出现「7.28s 超过 7.50s」）"""

    @pytest.fixture(autouse=True)
    def setup(self, page: Page):
        self.page = page

    @pytest.mark.asyncio(loop_scope="session")
    async def test_reports_remaining_budget_not_config_wall(self):
        await self.page.set_content(_STATIC_BUTTON_HTML)

        with pytest.raises(ClickTimeoutError) as exc:
            await guarded_click(
                self.page,
                self.page.locator("#go"),
                _HangingClickOptions(),
                ClickGuardConfig(
                    timeout_ms=30000,
                    wall_time_factor=1.5,
                    stall_policy=FrameStallPolicyEnum.IGNORE,
                    dispatch_probe=False,
                ),
                budget_seconds=0.6,
            )

        message = str(exc.value)
        # 报的是本次实际生效预算（0.60s），而不是配置的 45s 墙钟上限
        assert "超过生效预算 0.60s" in message
        assert exc.value.elapsed_seconds >= 0.6

    @pytest.mark.asyncio(loop_scope="session")
    async def test_reports_config_wall_when_budget_is_full(self):
        await self.page.set_content(_STATIC_BUTTON_HTML)

        with pytest.raises(ClickTimeoutError) as exc:
            await guarded_click(
                self.page,
                self.page.locator("#go"),
                _HangingClickOptions(),
                ClickGuardConfig(
                    timeout_ms=1000,
                    wall_time_factor=1.5,
                    stall_policy=FrameStallPolicyEnum.IGNORE,
                    dispatch_probe=False,
                ),
            )

        message = str(exc.value)
        assert "timeout=1000ms × 1.50" in message
        assert "生效预算" not in message
