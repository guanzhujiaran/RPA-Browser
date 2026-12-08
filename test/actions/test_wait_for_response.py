"""wait_for_response 动作单测（本地路由拦截，不联网）

用 `page.route` 拦截请求并 fulfill，不需要任何外部服务；
这样能拿到真实的 Playwright `Response` 对象（状态码 / URL / 响应体）。
"""

import asyncio

import pytest
from playwright._impl._errors import Error as PlaywrightError
from playwright.async_api import Page, Route

from app.models.execution.action_params import LocatorSpec, WaitForResponseParams
from app.models.execution.enums import HttpMethodEnum, UrlPatternTypeEnum
from app.services.RPA_browser.session.page_health import FrameProgress, is_crash_error


class _ProbeSequence:
    """按调用顺序返回预设帧探测结果的假探测。"""

    def __init__(self, results: list[FrameProgress]):
        self.results = list(results)
        self.calls: list[float] = []

    async def __call__(self, page: Page, *, window_ms: float = 300) -> FrameProgress:
        self.calls.append(window_ms)
        index = min(len(self.calls) - 1, len(self.results) - 1)
        return self.results[index]


def _frames(produced: bool) -> FrameProgress:
    return FrameProgress(frames=1 if produced else 0, window_ms=300)


@pytest.fixture(autouse=True)
def clear_frame_cache(page: Page):
    """帧探测结果按页缓存 TTL：逐用例失效，避免上一用例的「未产帧」结论污染后续点击。"""
    from app.services.execution.click_guard import invalidate_frame_state

    invalidate_frame_state(page)
    yield
    invalidate_frame_state(page)


class TestWaitForResponseAction:
    """等待 HTTP 响应"""

    @pytest.fixture(autouse=True)
    def setup(self, page: Page):
        self.page = page

    async def _prepare(self) -> None:
        """注册路由（GET→201 / POST→202）+ 清空页面，确保用例互不影响。"""

        async def _handler(route: Route) -> None:
            # GET 与 POST 返回不同状态码，用于验证 method 过滤真的生效
            if route.request.method.upper() == "POST":
                await route.fulfill(status=202, body="pong-post")
            else:
                await route.fulfill(status=201, body="pong-get")

        await self.page.unroute_all()
        await self.page.route("**/api/ping", _handler)
        await self.page.goto("about:blank")

    async def _start(self, **params):
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        action = WaitForResponseAction.new_action(
            mid=1, page=self.page, variables={}, params=params
        )
        task = asyncio.create_task(action.execute())
        # 让动作先进入「注册响应监听」状态，再触发请求（避免先命中后注册的竞态）
        await asyncio.sleep(0.3)
        return task

    @pytest.mark.asyncio(loop_scope="session")
    async def test_hit_returns_status_and_body(self):
        """命中后返回状态码 / 是否成功 / URL / 响应体文本（字符串，不是 dict）"""
        await self._prepare()
        task = await self._start(
            url_pattern="**/api/ping", include_body=True, timeout=5000
        )
        await self.page.set_content(
            '<script>setTimeout(() => fetch("https://mock.local/api/ping"), 50)</script>'
        )
        result = await task

        assert result.success
        assert result.data.response_status == 201
        assert result.data.response_ok is True
        assert "api/ping" in result.data.response_url
        assert result.data.response_text == "pong-get"

    @pytest.mark.asyncio(loop_scope="session")
    async def test_timeout_fails(self):
        """超时即失败（与 wait 的「超时也成功」语义相反）"""
        await self._prepare()
        result = await (
            await self._start(url_pattern="**/api/nothing-here", timeout=1000)
        )

        assert not result.success
        assert "超时" in (result.error or "")

    @pytest.mark.asyncio(loop_scope="session")
    async def test_method_filter_skips_non_matching(self):
        """先到的 GET 不匹配 method=POST 时继续等待，最终拿到 POST 的响应"""
        await self._prepare()
        task = await self._start(
            url_pattern="**/api/ping", method=HttpMethodEnum.POST, timeout=5000
        )
        await self.page.set_content(
            "<script>"
            'setTimeout(() => fetch("https://mock.local/api/ping"), 30);'
            'setTimeout(() => fetch("https://mock.local/api/ping", {method: "POST"}), 200);'
            "</script>"
        )
        result = await task

        assert result.success
        # GET 打的是 201，POST 打的是 202：拿到 202 说明确实按 method 过滤了
        assert result.data.response_status == 202

    @pytest.mark.asyncio(loop_scope="session")
    async def test_regex_pattern(self):
        """regex 模式匹配响应 URL"""
        await self._prepare()
        task = await self._start(
            url_pattern=r".*/api/ping$",
            pattern_type=UrlPatternTypeEnum.REGEX,
            timeout=5000,
        )
        await self.page.set_content(
            '<script>setTimeout(() => fetch("https://mock.local/api/ping"), 50)</script>'
        )
        result = await task

        assert result.success
        assert result.data.response_status == 201

    @pytest.mark.asyncio(loop_scope="session")
    async def test_include_body_default_off(self):
        """include_body 默认关闭：不读响应体，response_text 为空串"""
        await self._prepare()
        task = await self._start(url_pattern="**/api/ping", timeout=5000)
        await self.page.set_content(
            '<script>setTimeout(() => fetch("https://mock.local/api/ping"), 50)</script>'
        )
        result = await task

        assert result.success
        assert result.data.response_text == ""

    @pytest.mark.asyncio(loop_scope="session")
    async def test_trigger_missing_element_fails_fast(self):
        """触发元素不存在：按 trigger_timeout 快速失败（<5s），错误带 not_found"""
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        await self._prepare()
        await self.page.set_content("<div>no button here</div>")
        started = asyncio.get_running_loop().time()

        action = WaitForResponseAction.new_action(
            mid=1,
            page=self.page,
            variables={},
            params=WaitForResponseParams(
                url_pattern="**/api/ping",
                trigger_locator=LocatorSpec(value="#not-exist"),
                trigger_timeout=2000,
                timeout=8000,
                trigger_retries=2,
            ),
        )
        result = await action.execute()
        elapsed = asyncio.get_running_loop().time() - started

        assert not result.success
        assert "触发点击失败" in (result.error or "")
        assert "not_found" in (result.error or "")
        assert elapsed < 5.0, f"元素不存在应在 trigger_timeout 内收口，实际 {elapsed:.2f}s"

    @pytest.mark.asyncio(loop_scope="session")
    async def test_trigger_hidden_element_fails_fast(self):
        """触发元素在 DOM 里但不可见：即时判失败（不等 trigger_timeout）"""
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        await self._prepare()
        await self.page.set_content(
            "<style>#go { display: none; }</style><button id='go'>提交</button>"
        )
        started = asyncio.get_running_loop().time()

        action = WaitForResponseAction.new_action(
            mid=1,
            page=self.page,
            variables={},
            params=WaitForResponseParams(
                url_pattern="**/api/ping",
                trigger_locator=LocatorSpec(value="#go"),
                trigger_timeout=5000,
                timeout=8000,
            ),
        )
        result = await action.execute()
        elapsed = asyncio.get_running_loop().time() - started

        assert not result.success
        assert "not_visible" in (result.error or "")
        assert elapsed < 5.0, f"不可见元素应即时失败，实际 {elapsed:.2f}s"

    @pytest.mark.asyncio(loop_scope="session")
    async def test_missing_url_pattern_fails(self):
        """url_pattern 必填"""
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            WaitForResponseParams(url_pattern="")

        await self._prepare()
        result = await (await self._start(url_pattern="", timeout=1000))
        assert not result.success

    # ── trigger_locator：把「点击」放进等待窗口，从根上消除注册过晚的竞态 ──

    @pytest.mark.asyncio(loop_scope="session")
    async def test_trigger_locator_captures_response(self):
        """由本动作自己点击触发请求：注册在前、触发在后，必定捕获"""
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        await self._prepare()
        # 点击后立刻发请求（响应很快，模拟"click 内部就回收"的极端情况）
        await self.page.set_content(
            """
            <button id="go">提交</button>
            <script>
              document.getElementById('go').addEventListener('click', () => {
                fetch('https://mock.local/api/ping', {method: 'POST'});
              });
            </script>
            """
        )

        action = WaitForResponseAction.new_action(
            mid=1,
            page=self.page,
            variables={},
            params=WaitForResponseParams(
                url_pattern="**/api/ping",
                method=HttpMethodEnum.POST,
                include_body=True,
                trigger_locator=LocatorSpec(value="#go"),
                timeout=5000,
            ),
        )
        result = await action.execute()

        assert result.success
        assert result.data.response_status == 202
        assert result.data.response_text == "pong-post"

    @pytest.mark.asyncio(loop_scope="session")
    async def test_trigger_click_failure_is_distinguishable(self):
        """触发元素不可点时，错误信息应指向「点击失败」而不是「等待超时」"""
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        await self._prepare()
        await self.page.set_content("<div>no button here</div>")

        action = WaitForResponseAction.new_action(
            mid=1,
            page=self.page,
            variables={},
            params=WaitForResponseParams(
                url_pattern="**/api/ping",
                trigger_locator=LocatorSpec(value="#not-exist"),
                trigger_timeout=1000,
                timeout=5000,
            ),
        )
        result = await action.execute()

        assert not result.success
        assert "触发点击失败" in (result.error or "")

    @pytest.mark.asyncio(loop_scope="session")
    async def test_failure_logs_include_element_diagnostics(self):
        """失败时 logs 带选择器 / 命中数 / 元素 / 布局 / 中心点 / 鼠标派发状态"""
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        await self._prepare()
        await self.page.set_content(
            """
            <button id="go">发布</button>
            <script>
              document.getElementById('go').addEventListener('click', () => {
                window.__clicked = (window.__clicked || 0) + 1;
              });
            </script>
            """
        )

        action = WaitForResponseAction.new_action(
            mid=1,
            page=self.page,
            variables={},
            params=WaitForResponseParams(
                url_pattern="**/api/nothing-here",
                trigger_locator=LocatorSpec(value="#go"),
                trigger_timeout=3000,
                timeout=1000,
            ),
        )
        result = await action.execute()

        assert not result.success
        joined = "\n".join(result.logs)
        for needle in (
            "触发元素诊断",
            "选择器=css=#go",
            "命中数=1",
            "BUTTON#go",
            "outerHTML=",
            "disabled=false",
            "boundingClientRect=",
            "中心点=",
            "命中元素(穿透shadow)=",
            "鼠标事件诊断",
            "派发状态=已派发",
            "down/up目标一致=",
        ):
            assert needle in joined, f"logs 缺少 {needle}: {joined}"

    @pytest.mark.asyncio(loop_scope="session")
    async def test_trigger_timeout_bounds(self):
        """trigger_timeout 与 timeout 同口径（>=1000ms）"""
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            WaitForResponseParams(url_pattern="**/api/ping", trigger_timeout=100)

    # ── trigger_retries：首次点击被页面吞掉（没发请求）时重新点击 ──

    @pytest.mark.asyncio(loop_scope="session")
    async def test_trigger_retry_recovers_when_first_click_swallowed(self):
        """第一次点击不发请求、第二次才发：重试后应命中响应并成功

        站点常见现象：点击时前端状态未就绪，点击被静默吞掉（无请求、无报错），
        这类偶发失败只能靠「重新注册监听 + 再点一次」恢复。
        """
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        await self._prepare()
        await self.page.set_content(
            """
            <button id="go">提交</button>
            <script>
              let n = 0;
              document.getElementById('go').addEventListener('click', () => {
                n += 1;
                // 仅第二次点击才真正发请求，模拟首次点击被吞
                if (n >= 2) fetch('https://mock.local/api/ping', {method: 'POST'});
              });
            </script>
            """
        )

        action = WaitForResponseAction.new_action(
            mid=1,
            page=self.page,
            variables={},
            params=WaitForResponseParams(
                url_pattern="**/api/ping",
                method=HttpMethodEnum.POST,
                trigger_locator=LocatorSpec(value="#go"),
                trigger_timeout=3000,
                trigger_retries=1,
                trigger_retry_interval=100,
                timeout=1000,
            ),
        )
        result = await action.execute()

        assert result.success
        assert result.data.response_status == 202

    @pytest.mark.asyncio(loop_scope="session")
    async def test_frame_stall_reactivates_then_clicks(self, monkeypatch):
        """未产帧时先激活窗口复探：恢复产帧后按正常点击触发请求，不判失败"""
        from app.services.execution import click_guard as click_guard_module
        from app.services.execution.actions import wait_for_response as wfr_module
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        await self._prepare()
        await self.page.set_content(
            """
            <button id="go">发布</button>
            <script>
              document.getElementById('go').addEventListener('click', () => {
                fetch('https://mock.local/api/ping', {method: 'POST'});
              });
            </script>
            """
        )
        click_probe = _ProbeSequence(
            [_frames(False), _frames(False), _frames(True)]
        )
        monkeypatch.setattr(click_guard_module, "probe_frame_progress", click_probe)
        fallback_probe = _ProbeSequence([_frames(True)])
        monkeypatch.setattr(wfr_module, "probe_frame_progress", fallback_probe)
        activations: list[int] = []

        async def _fake_bring_to_front() -> None:
            activations.append(1)

        monkeypatch.setattr(self.page, "bring_to_front", _fake_bring_to_front)

        action = WaitForResponseAction.new_action(
            mid=1,
            page=self.page,
            variables={},
            params=WaitForResponseParams(
                url_pattern="**/api/ping",
                method=HttpMethodEnum.POST,
                trigger_locator=LocatorSpec(value="#go"),
                trigger_timeout=3000,
                trigger_frame_stall_policy="fail",
                timeout=2000,
            ),
        )
        result = await action.execute()

        assert activations, "未产帧后必须先激活窗口"
        assert fallback_probe.calls, "激活后必须复探一次"
        assert result.success
        assert result.data.response_status == 202

    @pytest.mark.asyncio(loop_scope="session")
    async def test_frame_stall_force_clicks_when_still_frozen(self, monkeypatch):
        """复探仍为 0 帧时 force 点击一次：不依赖 rAF 也能把请求发出去"""
        from app.services.execution import click_guard as click_guard_module
        from app.services.execution.actions import wait_for_response as wfr_module
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        await self._prepare()
        await self.page.set_content(
            """
            <button id="go">发布</button>
            <script>
              document.getElementById('go').addEventListener('click', () => {
                fetch('https://mock.local/api/ping', {method: 'POST'});
              });
            </script>
            """
        )
        click_probe = _ProbeSequence([_frames(False), _frames(False)])
        monkeypatch.setattr(click_guard_module, "probe_frame_progress", click_probe)
        fallback_probe = _ProbeSequence([_frames(False)])
        monkeypatch.setattr(wfr_module, "probe_frame_progress", fallback_probe)

        async def _fake_bring_to_front() -> None:
            return None

        monkeypatch.setattr(self.page, "bring_to_front", _fake_bring_to_front)

        action = WaitForResponseAction.new_action(
            mid=1,
            page=self.page,
            variables={},
            params=WaitForResponseParams(
                url_pattern="**/api/ping",
                method=HttpMethodEnum.POST,
                trigger_locator=LocatorSpec(value="#go"),
                trigger_timeout=3000,
                trigger_frame_stall_policy="fail",
                timeout=2000,
            ),
        )
        result = await action.execute()

        assert len(click_probe.calls) >= 2, "首次探测 + force 点击前复探"
        assert result.success
        assert result.data.response_status == 202

    @pytest.mark.asyncio(loop_scope="session")
    async def test_trigger_dispatch_event_recovers_when_down_up_split(self):
        """按下瞬间元素被重排带走（mouseup 落到别处 → 没有 click）：
        trigger_dispatch_event=true 时改用事件派发兜底，请求仍能发出。"""
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        await self._prepare()
        await self.page.set_content(
            """
            <button id="go">发布</button>
            <script>
              const go = document.getElementById('go');
              // 模拟长文页点击瞬间的懒加载重排：按下后按钮立刻上移
              go.addEventListener('pointerdown', () => {
                go.style.transform = 'translateY(-260px)';
              });
              go.addEventListener('click', () => {
                fetch('https://mock.local/api/ping', { method: 'POST' });
              });
            </script>
            """
        )

        action = WaitForResponseAction.new_action(
            mid=1,
            page=self.page,
            variables={},
            params=WaitForResponseParams(
                url_pattern="**/api/ping",
                method=HttpMethodEnum.POST,
                trigger_locator=LocatorSpec(value="#go"),
                trigger_timeout=3000,
                trigger_dispatch_event=True,
                timeout=2000,
            ),
        )
        result = await action.execute()

        assert result.success
        # 同页面不开兜底会失败（见下一个用例），因此这里成功本身就证明走了事件派发
        assert result.data.response_status == 202

    @pytest.mark.asyncio(loop_scope="session")
    async def test_trigger_without_dispatch_event_keeps_failing_on_split(self):
        """同一页面不开兜底：保持旧行为（点击报成功但请求没发出）"""
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        await self._prepare()
        await self.page.set_content(
            """
            <button id="go">发布</button>
            <script>
              const go = document.getElementById('go');
              go.addEventListener('pointerdown', () => {
                go.style.transform = 'translateY(-260px)';
              });
              go.addEventListener('click', () => {
                fetch('https://mock.local/api/ping', { method: 'POST' });
              });
            </script>
            """
        )

        action = WaitForResponseAction.new_action(
            mid=1,
            page=self.page,
            variables={},
            params=WaitForResponseParams(
                url_pattern="**/api/ping",
                method=HttpMethodEnum.POST,
                trigger_locator=LocatorSpec(value="#go"),
                trigger_timeout=3000,
                timeout=1000,
            ),
        )
        result = await action.execute()

        assert not result.success
        joined = "\n".join(result.logs)
        assert "down/up目标一致=否" in joined, joined

    @pytest.mark.asyncio(loop_scope="session")
    async def test_trigger_retries_exhausted_reports_attempts(self):
        """重试用尽仍无请求：失败信息带上实际点击次数，便于区分「点了没用」与「没点」

        触发重试有硬上限 1 次：配置 2 次也只会点 2 下（首次 + 1 次重试）。
        多试只会把一次失败拖成几十秒空转。
        """
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        await self._prepare()
        await self.page.set_content('<button id="go">提交</button>')

        action = WaitForResponseAction.new_action(
            mid=1,
            page=self.page,
            variables={},
            params=WaitForResponseParams(
                url_pattern="**/api/ping",
                trigger_locator=LocatorSpec(value="#go"),
                trigger_timeout=3000,
                trigger_retries=2,
                trigger_retry_interval=0,
                timeout=1000,
            ),
        )
        result = await action.execute()

        assert not result.success
        assert "已点击 2 次" in (result.error or "")

    @pytest.mark.asyncio(loop_scope="session")
    async def test_trigger_retries_default_off(self):
        """默认 trigger_retries=0：保持旧行为（只点一次，不重试）"""
        from pydantic import ValidationError

        params = WaitForResponseParams(url_pattern="**/api/ping")
        assert params.trigger_retries == 0
        assert params.trigger_retry_interval == 500

        with pytest.raises(ValidationError):
            WaitForResponseParams(url_pattern="**/api/ping", trigger_retries=9)

    # ── 请求观测：区分「没发出」与「已发出但没响应」 ──

    @pytest.mark.asyncio(loop_scope="session")
    async def test_timeout_reports_request_not_sent(self):
        """点击后没有任何匹配请求：error 归类 request_not_sent，日志带 request_sent=false"""
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        await self._prepare()
        await self.page.set_content('<button id="go">提交</button>')

        action = WaitForResponseAction.new_action(
            mid=1,
            page=self.page,
            variables={},
            params=WaitForResponseParams(
                url_pattern="**/api/ping",
                method=HttpMethodEnum.POST,
                trigger_locator=LocatorSpec(value="#go"),
                trigger_timeout=2000,
                timeout=1000,
            ),
        )
        result = await action.execute()

        assert not result.success
        assert "request_not_sent" in (result.error or "")
        joined = "\n".join(result.logs)
        assert "request_sent=false" in joined, joined
        assert "匹配请求=0" in joined, joined

    @pytest.mark.asyncio(loop_scope="session")
    async def test_timeout_reports_request_sent_no_response_with_failure_reason(self):
        """请求已发出但被中断：归类 request_sent_no_response，并记录 requestfailed 原因"""
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        await self._prepare()
        await self.page.unroute_all()

        async def _abort(route: Route) -> None:
            await route.abort("failed")

        await self.page.route("**/api/ping", _abort)
        await self.page.set_content(
            """
            <button id="go">提交</button>
            <script>
              document.getElementById('go').addEventListener('click', () => {
                fetch('https://mock.local/api/ping', {method: 'POST'});
              });
            </script>
            """
        )

        action = WaitForResponseAction.new_action(
            mid=1,
            page=self.page,
            variables={},
            params=WaitForResponseParams(
                url_pattern="**/api/ping",
                method=HttpMethodEnum.POST,
                trigger_locator=LocatorSpec(value="#go"),
                trigger_timeout=2000,
                timeout=1000,
            ),
        )
        result = await action.execute()

        assert not result.success
        assert "request_sent_no_response" in (result.error or "")
        joined = "\n".join(result.logs)
        assert "request_sent=true" in joined, joined
        assert "匹配请求: POST" in joined, joined
        assert "resource_type=fetch" in joined, joined
        assert "请求失败: POST" in joined, joined
        assert "reason=" in joined, joined

    @pytest.mark.asyncio(loop_scope="session")
    async def test_retry_refused_when_request_already_sent(self):
        """请求已发出但响应丢失：禁止再次点击，避免评论 / 转发重复提交"""
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        await self._prepare()
        await self.page.unroute_all()

        async def _abort(route: Route) -> None:
            await route.abort("failed")

        await self.page.route("**/api/ping", _abort)
        await self.page.set_content(
            """
            <button id="go">发布</button>
            <script>
              window.__clicks = 0;
              document.getElementById('go').addEventListener('click', () => {
                window.__clicks += 1;
                fetch('https://mock.local/api/ping', {method: 'POST'});
              });
            </script>
            """
        )

        action = WaitForResponseAction.new_action(
            mid=1,
            page=self.page,
            variables={},
            params=WaitForResponseParams(
                url_pattern="**/api/ping",
                method=HttpMethodEnum.POST,
                trigger_locator=LocatorSpec(value="#go"),
                trigger_timeout=2000,
                trigger_retries=1,
                trigger_retry_interval=50,
                timeout=1000,
            ),
        )
        result = await action.execute()

        assert not result.success
        assert "request_sent_no_response" in (result.error or "")
        assert await self.page.evaluate("window.__clicks") == 1, "不得重复点击"
        joined = "\n".join(result.logs)
        assert "拒绝重试以避免重复提交" in joined, joined

    @pytest.mark.asyncio(loop_scope="session")
    async def test_response_business_code_is_recorded(self):
        """收到响应但业务 code != 0：记录 code / message，动作本身仍视为命中响应"""
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        await self._prepare()
        await self.page.unroute_all()

        async def _handler(route: Route) -> None:
            await route.fulfill(
                status=200, body='{"code":-111,"message":"CSRF 校验失败"}'
            )

        await self.page.route("**/api/ping", _handler)
        await self.page.set_content(
            '<script>setTimeout(() => fetch("https://mock.local/api/ping"), 50)</script>'
        )

        action = WaitForResponseAction.new_action(
            mid=1,
            page=self.page,
            variables={},
            params=WaitForResponseParams(
                url_pattern="**/api/ping", include_body=True, timeout=5000
            ),
        )
        result = await action.execute()

        assert result.success
        assert result.data.response_code == -111
        assert result.data.response_message == "CSRF 校验失败"
        assert "响应业务码: code=-111" in "\n".join(result.logs)

    # ── 验证码 / 编辑器模型：命中即失败，且不再点击 ──

    @pytest.mark.asyncio(loop_scope="session")
    async def test_captcha_blocks_click_and_reports_captcha_required(self):
        """点击前检测到风控验证码：直接 captcha_required，不再点击 / 重试"""
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        await self._prepare()
        await self.page.set_content(
            """
            <button id="go">发布</button>
            <div id="risk" data-v-risk>请完成验证</div>
            <script>
              document.getElementById('go').addEventListener('click', () => {
                window.__clicked = (window.__clicked || 0) + 1;
              });
            </script>
            """
        )

        action = WaitForResponseAction.new_action(
            mid=1,
            page=self.page,
            variables={},
            params=WaitForResponseParams(
                url_pattern="**/api/ping",
                trigger_locator=LocatorSpec(value="#go"),
                trigger_timeout=2000,
                trigger_retries=1,
                captcha_locator=LocatorSpec(value="[data-v-risk]"),
                timeout=1000,
            ),
        )
        result = await action.execute()

        assert not result.success
        assert "captcha_required" in (result.error or "")
        clicked = await self.page.evaluate("window.__clicked || 0")
        assert clicked == 0, "出现验证码时不应点击发布"
        assert "点击前验证码探测: visible=true" in "\n".join(result.logs)

    @pytest.mark.asyncio(loop_scope="session")
    async def test_success_logs_include_editor_model_values(self):
        """成功发布也要在动作日志里留下点击前的编辑器模型值"""
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        await self._prepare()
        await self.page.unroute_all()

        async def _handler(route: Route) -> None:
            await route.fulfill(status=200, body='{"code":0}')

        await self.page.route("**/api/ping", _handler)
        await self.page.set_content(
            """
            <div id="host">
              <button id="go">发布</button>
            </div>
            <script>
              (() => {
                const host = document.getElementById('host');
                host.inputValue = '要发布的评论';
                host.nodes = [document.getElementById('go')];
                document.getElementById('go').addEventListener('click', () => {
                  fetch('https://mock.local/api/ping', {method: 'POST'});
                });
              })();
            </script>
            """
        )

        action = WaitForResponseAction.new_action(
            mid=1,
            page=self.page,
            variables={},
            params=WaitForResponseParams(
                url_pattern="**/api/ping",
                method=HttpMethodEnum.POST,
                trigger_locator=LocatorSpec(value="#go"),
                trigger_timeout=2000,
                trigger_model_locator=LocatorSpec(value="#host"),
                timeout=3000,
            ),
        )
        result = await action.execute()

        assert result.success, result.error
        joined = "\n".join(result.logs)
        assert "点击前编辑器模型:" in joined, joined
        assert "inputValue=非空" in joined, joined
        assert "nodes=非空" in joined, joined
        assert "点击后编辑器模型:" in joined, joined

    @pytest.mark.asyncio(loop_scope="session")
    async def test_empty_editor_model_blocks_click(self):
        """编辑器内部模型为空：直接 editor_model_empty，不点击发布"""
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        await self._prepare()
        await self.page.set_content(
            """
            <div id="host">
              <div id="editor" contenteditable="true">已有文本</div>
              <button id="go">发布</button>
            </div>
            <script>
              (() => {
                const host = document.getElementById('host');
                host.inputValue = '';
                host.nodes = [];
                document.getElementById('go').addEventListener('click', () => {
                  window.__clicked = (window.__clicked || 0) + 1;
                });
              })();
            </script>
            """
        )

        action = WaitForResponseAction.new_action(
            mid=1,
            page=self.page,
            variables={},
            params=WaitForResponseParams(
                url_pattern="**/api/ping",
                trigger_locator=LocatorSpec(value="#go"),
                trigger_timeout=2000,
                trigger_model_locator=LocatorSpec(value="#host"),
                timeout=1000,
            ),
        )
        result = await action.execute()

        assert not result.success
        assert "editor_model_empty" in (result.error or "")
        clicked = await self.page.evaluate("window.__clicked || 0")
        assert clicked == 0, "编辑器模型为空时不应点击发布"
        joined = "\n".join(result.logs)
        assert "点击前编辑器模型:" in joined, joined
        assert "inputValue=空" in joined, joined
        assert "nodes=空" in joined, joined

    @pytest.mark.asyncio(loop_scope="session")
    async def test_request_not_sent_circuit_breaker_short_circuits(self):
        """连续 request_not_sent 达到阈值：置熔断标记，后续调用不再点击"""
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        await self.page.set_content(
            """
            <button id="go">发布（不发请求）</button>
            <script>
              document.getElementById('go').addEventListener('click', () => {
                window.__clicked = (window.__clicked || 0) + 1;
              });
            </script>
            """
        )
        variables: dict = {"_test": True}
        params = WaitForResponseParams(
            url_pattern="**/api/reply/add",
            method=HttpMethodEnum.POST,
            trigger_locator=LocatorSpec(value="#go"),
            trigger_timeout=2000,
            timeout=3000,
            trigger_retries=0,
            failure_streak_var="reply_not_sent_streak",
            failure_streak_threshold=2,
            circuit_open_var="reply_circuit_open",
        )

        for _ in range(2):
            action = WaitForResponseAction.new_action(
                mid=1, page=self.page, variables=variables, params=params
            )
            result = await action.execute()
            assert not result.success
            assert "request_not_sent" in (result.error or "")

        assert variables.get("reply_not_sent_streak") == 2
        assert variables.get("reply_circuit_open") is True

        clicks_before = await self.page.evaluate("window.__clicked || 0")
        action = WaitForResponseAction.new_action(
            mid=1, page=self.page, variables=variables, params=params
        )
        result = await action.execute()
        clicks_after = await self.page.evaluate("window.__clicked || 0")

        assert not result.success
        assert "request_not_sent_circuit_open" in (result.error or "")
        assert clicks_after == clicks_before, "熔断后不得再点击触发元素"

    @pytest.mark.asyncio(loop_scope="session")
    async def test_failure_evidence_saved_on_request_not_sent(self, tmp_path):
        """失败取证：截图落盘 + activeElement 摘要 + 全量请求 + console/pageerror"""
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        await self.page.set_content(
            """
            <button id="go">发布（不发请求）</button>
            <script>
              document.getElementById('go').addEventListener('click', () => {
                window.__clicked = (window.__clicked || 0) + 1;
                console.error('click-console-boom');
                setTimeout(() => { throw new Error('page-boom'); }, 0);
              });
            </script>
            """
        )
        action = WaitForResponseAction.new_action(
            mid=1,
            page=self.page,
            variables={},
            params=WaitForResponseParams(
                url_pattern="**/api/reply/add",
                method=HttpMethodEnum.POST,
                trigger_locator=LocatorSpec(value="#go"),
                trigger_timeout=2000,
                timeout=3000,
                trigger_retries=0,
                failure_evidence=True,
                evidence_dir=str(tmp_path),
                evidence_max_items=10,
            ),
        )
        result = await action.execute()

        assert not result.success
        joined = "\n".join(result.logs)
        assert "失败取证-截图:" in joined, joined
        assert "失败取证-activeElement:" in joined, joined
        assert "失败取证-全量请求:" in joined, joined
        assert "click-console-boom" in joined, joined
        assert "page-boom" in joined, joined
        assert list(tmp_path.glob("wait_for_response_*.png")), "截图必须落盘"


class _CrashExpectContext:
    """假的 expect_response 上下文：`event.value` 立即抛 Target crashed。"""

    async def __aenter__(self):
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        future.set_exception(PlaywrightError("Target crashed"))
        return _CrashExpectEvent(future)


class _CrashExpectEvent:
    def __init__(self, future: asyncio.Future):
        self.value = future

    def is_done(self) -> bool:
        return True

    def _cancel(self) -> None:
        return None


class _CrashExpectPage:
    """只覆盖 expect_response 的页面代理（其余调用透传给真实页面）。"""

    def __init__(self, page: Page):
        self._page = page

    def __getattr__(self, name):
        return getattr(self._page, name)

    def expect_response(self, *_args, **_kwargs):
        return _CrashExpectContext()


class TestWaitForResponseCrashRecovery:
    """页面崩溃必须保留崩溃特征，并区分「点击前可重试 / 点击后不可重试」"""

    @pytest.fixture(autouse=True)
    def setup(self, page: Page):
        self.page = page

    async def _prepare(self) -> None:
        await self.page.unroute_all()
        await self.page.goto("about:blank")
        await self.page.set_content('<button id="go">发布</button>')

    @pytest.mark.asyncio(loop_scope="session")
    @pytest.mark.parametrize(
        "crash_text",
        [
            "Locator.evaluate: Target crashed",
            "Target page, context or browser has been closed",
        ],
    )
    async def test_pre_click_crash_keeps_crash_feature(self, monkeypatch, crash_text):
        """点击前崩溃：异常带崩溃特征向上抛，交给引擎重建后重试一次。"""
        import app.services.execution.actions.wait_for_response as wfr

        async def _raise(*_args, **_kwargs):
            raise PlaywrightError(crash_text)

        monkeypatch.setattr(wfr, "resolve_target", _raise)
        await self._prepare()

        action = wfr.WaitForResponseAction.new_action(
            mid=1,
            page=self.page,
            variables={},
            params=WaitForResponseParams(
                url_pattern="**/api/reply/add",
                method=HttpMethodEnum.POST,
                trigger_locator=LocatorSpec(value="#go"),
                trigger_timeout=2000,
                timeout=1000,
            ),
        )
        result = await action.execute()

        assert not result.success
        assert is_crash_error(result.error), result.error
        assert "Page crashed" in (result.error or "")
        # 点击前崩溃允许重建后重试，不能带 crash_retry_safe=False
        assert (result.error_details or {}).get("crash_retry_safe") is not False

    @pytest.mark.asyncio(loop_scope="session")
    async def test_post_click_crash_is_not_retry_safe(self):
        """点击已派发后页面崩溃：仍标记 page_crashed，但禁止引擎重试（防重复提交）。"""
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        await self._prepare()
        proxy = _CrashExpectPage(self.page)

        action = WaitForResponseAction.new_action(
            mid=1,
            page=proxy,
            variables={},
            params=WaitForResponseParams(
                url_pattern="**/api/reply/add",
                method=HttpMethodEnum.POST,
                trigger_locator=LocatorSpec(value="#go"),
                trigger_timeout=2000,
                timeout=1000,
            ),
        )
        result = await action.execute()

        assert not result.success
        assert "page_crashed" in (result.error or "")
        assert "禁止重试" in (result.error or "")
        assert (result.error_details or {}).get("crash_retry_safe") is False

    @pytest.mark.asyncio(loop_scope="session")
    async def test_failure_evidence_includes_risk_request_and_all_responses(
        self, tmp_path
    ):
        """失败取证：全量请求能检索到风控端点，全量响应带状态码。"""
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        await self.page.unroute_all()

        async def _risk_handler(route: Route) -> None:
            await route.fulfill(status=200, body='{"code":-352,"message":"risk"}')

        await self.page.route("**/ExClimbWuzhi", _risk_handler)
        await self.page.set_content(
            """
            <button id="go">发布（只打风控）</button>
            <script>
              document.getElementById('go').addEventListener('click', () => {
                fetch('https://mock.local/ExClimbWuzhi', {method: 'POST'});
              });
            </script>
            """
        )

        action = WaitForResponseAction.new_action(
            mid=1,
            page=self.page,
            variables={},
            params=WaitForResponseParams(
                url_pattern="**/x/v2/reply/add**",
                method=HttpMethodEnum.POST,
                trigger_locator=LocatorSpec(value="#go"),
                trigger_timeout=2000,
                timeout=1500,
                trigger_retries=0,
                failure_evidence=True,
                evidence_dir=str(tmp_path),
                evidence_max_items=10,
            ),
        )
        result = await action.execute()

        assert not result.success
        joined = "\n".join(result.logs)
        assert "ExClimbWuzhi" in joined, joined
        assert "失败取证-全量响应:" in joined, joined
        assert "status=200" in joined, joined

    @pytest.mark.asyncio(loop_scope="session")
    async def test_failure_evidence_reads_matched_url_business_code(self):
        """URL 命中 matcher 的响应必须读出 HTTP 状态码 + 业务码。"""
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
            _RequestTrace,
        )

        class _FakeResponse:
            async def text(self):
                return '{"code":-352,"message":"风控校验失败"}'

        trace = _RequestTrace()
        trace.matched_url_responses.append(
            ("POST", "https://mock.local/x/v2/reply/add", 200, _FakeResponse())
        )
        action = WaitForResponseAction.new_action(
            mid=1,
            page=self.page,
            variables={},
            params=WaitForResponseParams(url_pattern="**/x/v2/reply/add**"),
        )

        lines = await action._response_business_code_lines(trace)
        joined = "\n".join(lines)

        assert "status=200" in joined
        assert "code=-352" in joined
        assert "风控校验失败" in joined


#: 发布按钮「慢但正常」：入场动画 5s 才停稳，Playwright 的可操作性轮询要等它稳定。
#: 这正是实测失败形态（B站发布按钮点击耗时 4.5~7.5s，早期被 3000ms×1.5 的点击
#: 预算提前掐断 → 误判成「鼠标事件未派发」；该预算已删除）。
_SLOW_SETTLING_PUBLISH_HTML = """
<html><body>
  <style>
    @keyframes settle { from { transform: translateX(0px); } to { transform: translateX(60px); } }
    #pub { position: absolute; top: 40px; left: 20px; animation: settle 5s linear forwards; }
  </style>
  <button id="pub"
          onclick="fetch('https://mock.local/x/v2/reply/add', {method: 'POST', body: '{}'})">
    发布
  </button>
</body></html>
"""


class TestSlowPublishTrigger:
    """「页面在渲染、但可操作性迟迟不满足」的慢点击必须能正常完成"""

    @pytest.fixture(autouse=True)
    def setup(self, page: Page):
        self.page = page

    async def _prepare(self) -> None:
        async def _handler(route: Route) -> None:
            await route.fulfill(status=200, body='{"code":0}')

        await self.page.unroute_all()
        await self.page.route("**/x/v2/reply/add**", _handler)
        await self.page.set_content(_SLOW_SETTLING_PUBLISH_HTML)

    async def _run(self, trigger_timeout: float):
        from app.services.execution.actions.wait_for_response import (
            WaitForResponseAction,
        )

        action = WaitForResponseAction.new_action(
            mid=1,
            page=self.page,
            variables={},
            params=WaitForResponseParams(
                url_pattern="**/x/v2/reply/add**",
                pattern_type=UrlPatternTypeEnum.GLOB,
                method=HttpMethodEnum.POST,
                trigger_locator=LocatorSpec(value="#pub"),
                trigger_timeout=trigger_timeout,
                timeout=8000,
            ),
        )
        return await action.execute()

    @pytest.mark.asyncio(loop_scope="session")
    async def test_budget_8000_lets_slow_publish_click_through(self):
        """5s 级别的慢点击不再被任何「timeout × 倍率」预算提前掐断：请求正常发出并命中"""
        await self._prepare()

        result = await self._run(trigger_timeout=8000)

        assert result.success, result.error
        assert result.data.response_status == 200
        assert result.execution_time > 5.0, "点击确实很慢，不是碰巧即时完成"

