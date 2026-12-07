"""wait_for_response 动作单测（本地路由拦截，不联网）

用 `page.route` 拦截请求并 fulfill，不需要任何外部服务；
这样能拿到真实的 Playwright `Response` 对象（状态码 / URL / 响应体）。
"""

import asyncio

import pytest
from playwright.async_api import Page, Route

from app.models.execution.action_params import LocatorSpec, WaitForResponseParams
from app.models.execution.enums import HttpMethodEnum, UrlPatternTypeEnum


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


#: 发布按钮「慢但正常」：入场动画 5s 才停稳，Playwright 的可操作性轮询要等它稳定。
#: 这正是实测失败形态（B站发布按钮点击耗时 4.5~7.5s，远超 3000ms×1.5 的墙钟上限）。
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
    """触发点击的墙钟预算必须覆盖「页面在渲染、但可操作性迟迟不满足」的慢点击"""

    @pytest.fixture(autouse=True)
    def setup(self, page: Page):
        self.page = page

    async def _prepare(self) -> None:
        async def _handler(route: Route) -> None:
            await route.fulfill(status=200, body='{"code":0}')

        await self.page.unroute_all()
        await self.page.route("**/x/v2/reply/add**", _handler)
        await self.page.set_content(_SLOW_SETTLING_PUBLISH_HTML)

    async def _run(self, trigger_timeout: float, wall_factor: float = 1.5):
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
                trigger_wall_time_factor=wall_factor,
                timeout=8000,
            ),
        )
        return await action.execute()

    @pytest.mark.asyncio(loop_scope="session")
    async def test_budget_8000_lets_slow_publish_click_through(self):
        """预算 8000ms（墙钟 12s）覆盖 5s 级别的慢点击：请求正常发出并命中"""
        await self._prepare()

        result = await self._run(trigger_timeout=8000)

        assert result.success, result.error
        assert result.data.response_status == 200
        assert result.execution_time > 5.0, "点击确实很慢，不是碰巧即时完成"

    @pytest.mark.asyncio(loop_scope="session")
    async def test_wall_clock_timeout_reports_effective_budget_and_dispatch(self):
        """墙钟收口时：文案报本次生效预算，并标注鼠标事件是否已派发

        这里把倍率压到 0.5（墙钟 1.5s < 点击自带的 3000ms），复现「Playwright
        自己的 timeout 不生效、由护栏收口」的形态。
        """
        await self._prepare()

        result = await self._run(trigger_timeout=3000, wall_factor=0.5)

        assert not result.success
        error = result.error or ""
        assert "点击实际耗时" in error
        # 生效预算必须与 elapsed 同一量级（旧文案会报配置的 4.50s，与 1.6s 矛盾）
        assert "1.50s 墙钟上限" in error
        assert "鼠标事件未派发" in error
        assert result.execution_time >= 1.5
