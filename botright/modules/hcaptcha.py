from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Optional

from hcaptcha_challenger import AgentConfig
from hcaptcha_challenger.agent import AgentV
from loguru import logger

from app.config import settings

if TYPE_CHECKING:
    from botright.extended_typing import BrowserContext, Page

tmp_dir = Path(__file__).parent.joinpath("tmp_dir")


class hCaptcha:
    def __init__(self, browser: BrowserContext, page: Page) -> None:
        """
        Initialize an hCaptcha solver.

        Args:
            browser (BrowserContext): The Playwright browser context to use.
            page (Page): The Playwright page where hCaptcha challenges will be solved.
        """
        self.browser = browser
        self.page = page

        self.retry_times = 8
        #: AgentV 在 ``__init__`` 里就 ``page.on("response", ...)``，构造即产生
        #: 「页面 ↔ 回调」强引用，页面关闭后仍会被事件表拽住。这里改成按需创建，
        #: 由 ``close()`` 注销监听，见 ``_agent()``。
        self.hcaptcha_agent: AgentV | None = None

    def _agent(self) -> AgentV:
        """取（必要时创建）AgentV：只有真正要解验证码时才建立监听。"""
        if self.hcaptcha_agent is None:
            self.hcaptcha_agent = AgentV(
                page=self.page,
                agent_config=AgentConfig(GEMINI_API_KEY=settings.GEMINI_API_KEY),
            )
        return self.hcaptcha_agent

    def close(self) -> None:
        """注销挂在该页面上的监听并断开引用（页面销毁前调用）。

        AgentV 构造时注册的是**页面级** ``response`` 监听，只要底层 Page 对象还在
        事件表里被引用，整棵 AgentV → RoboticArm → Page 的图就不会释放。
        页面已经关闭，这些回调不再可能被用到，必须显式摘除。
        """
        agent = self.hcaptcha_agent
        if agent is None:
            return
        try:
            self.page.remove_listener("response", agent._task_handler)
        except Exception as exc:  # noqa: BLE001 - 页面/连接可能已销毁
            logger.debug(f"注销 hCaptcha response 监听失败（忽略）: {exc}")
        self.hcaptcha_agent = None

    async def mock_captcha(self, rq_data: str) -> None:
        """
        Mock hCaptcha requests by intercepting network requests to getcaptcha.

        Args:
            rq_data (str): The data required for mocking the hCaptcha request.

        This method mocks the hCaptcha request and captures the generated hCaptcha token.
        """

        async def mock_json(route, request):
            payload = (
                {**request.post_data_json, "rqdata": rq_data, "hl": "en"}
                if rq_data
                else request.post_data_json
            )
            response = await self.page.request.post(
                request.url, form=payload, headers=request.headers
            )
            await route.fulfill(response=response)

        await self.page.route("https://hcaptcha.com/getcaptcha/**", mock_json)

    async def solve_hcaptcha(self, rq_data: Optional[str] = None) -> Optional[str]:
        """
        Solve an hCaptcha challenge.

        Args:
            rq_data (Optional[str]): Additional data required for solving the hCaptcha challenge.

        Returns:
            Optional[str]: The hCaptcha token if successfully solved; otherwise, None.

        This method captures the hCaptcha token by logging and mocking hCaptcha requests, then simulates clicking the
        hCaptcha checkbox to solve the challenge.
        """
        # Mocking Captcha Request
        if rq_data:
            await self.mock_captcha(rq_data)
        agent = self._agent()
        # Clicking Captcha Checkbox
        await agent.handle_checkbox()

        for pth in range(1, self.retry_times):
            result = await agent.execute()
            if result == agent.status.CHALLENGE_BACKCALL:
                await self.page.wait_for_timeout(500)
                fl = self.page.frame_locator(agent.HOOK_CHALLENGE)
                await fl.locator("//div[@class='refresh button']").click()
            elif result == agent.status.CHALLENGE_SUCCESS:
                if agent.cr:
                    captcha_token: str = agent.cr.generated_pass_UUID
                    return captcha_token

        return f"Exceeded maximum retry times of {self.retry_times}"

    async def get_hcaptcha(
        self,
        site_key: Optional[str] = "00000000-0000-0000-0000-000000000000",
        rq_data: Optional[str] = None,
    ) -> Optional[str]:
        """
        Get an hCaptcha token for a specific site.

        Args:
            site_key (Optional[str]): The site key for the hCaptcha challenge (default is a demo site key).
            rq_data (Optional[str]): Additional data required for solving the hCaptcha challenge.

        Returns:
            Optional[str]: The hCaptcha token if successfully obtained; otherwise, None.

        This method opens a new page, navigates to a specified hCaptcha demo page with the given site key, and
        solves the hCaptcha challenge to obtain the token.
        """
        page = await self.browser.new_page()
        await page.goto(f"https://accounts.hcaptcha.com/demo?sitekey={site_key}")
        return await page.solve_hcaptcha(rq_data=rq_data)
