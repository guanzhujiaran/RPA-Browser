"""
导航类 Action - Navigate, NewPage
"""

from typing import Dict, Any, List

import contextlib
import asyncio
import re
import traceback
import socket
import ipaddress
from urllib.parse import urlparse
import time
from loguru import logger
from playwright._impl._errors import TimeoutError as PlaywrightTimeoutError
from app.services.execution.actions.base import ActionResult, BaseAction, register_action_class
from app.models.execution.action_params import (
    NavigateParams,
    NewPageParams,
    NavigateResult,
    NewPageResult,
    WaitForUrlParams,
    WaitForUrlResult,
)
from app.models.execution.enums import NavigateModeEnum, UrlPatternTypeEnum
from app.models.core.browser.security import SecurityCheckResult
from app.config import settings
from app.models.database.workflow.models import BuiltinActionType
from app.services.RPA_browser.session.page_health import (
    attach_crash_watcher,
    is_crash_error,
    recover_page,
)
from app.services.RPA_browser.session.page_registry import page_registry


class URLSecurityChecker:
    """URL 安全检查工具类"""

    @staticmethod
    def _check_protocol(scheme: str) -> SecurityCheckResult:
        """检查协议是否允许"""
        if scheme in ["http", "https", "about"]:
            return SecurityCheckResult(allowed=True)
        return SecurityCheckResult(
            allowed=False, reason=f"不支持的协议: {scheme}。只允许 http 和 https"
        )

    @staticmethod
    def _check_hostname_basic(hostname: str) -> SecurityCheckResult:
        """检查主机名基本规则"""
        localhost_variants = [
            "localhost",
            "localhost.localdomain",
            "ip6-localhost",
            "ip6-loopback",
        ]
        if hostname in localhost_variants:
            return SecurityCheckResult(allowed=False, reason="禁止访问 localhost")

        if hostname in ["127.0.0.1", "::1", "0.0.0.0"]:
            return SecurityCheckResult(
                allowed=False, reason=f"禁止访问回环地址: {hostname}"
            )

        return SecurityCheckResult(allowed=True)

    @staticmethod
    def _check_ip_address(ip_str: str, hostname: str) -> SecurityCheckResult:
        """检查 IP 地址安全性"""
        with contextlib.suppress(ValueError):
            ip = ipaddress.ip_address(ip_str)

            if ip.version == 4 and ip in ipaddress.ip_network("127.0.0.0/8"):
                return SecurityCheckResult(
                    allowed=False, reason="禁止访问 127.0.0.0/8 网段"
                )

            if ip.version == 6 and ip == ipaddress.ip_address("::1"):
                return SecurityCheckResult(
                    allowed=False, reason="禁止访问 IPv6 回环地址 ::1"
                )

            if ip.is_private:
                return SecurityCheckResult(
                    allowed=False, reason=f"禁止访问私有地址: {hostname}"
                )

            if ip.is_loopback:
                return SecurityCheckResult(
                    allowed=False, reason=f"禁止访问回环地址: {hostname}"
                )

            if ip.is_link_local:
                return SecurityCheckResult(
                    allowed=False, reason=f"禁止访问链路本地地址: {hostname}"
                )

            if ip.is_multicast:
                return SecurityCheckResult(
                    allowed=False, reason=f"禁止访问多播地址: {hostname}"
                )

            if ip.is_reserved:
                return SecurityCheckResult(
                    allowed=False, reason=f"禁止访问保留地址: {hostname}"
                )

            return SecurityCheckResult(allowed=True)

        return SecurityCheckResult(allowed=True)

    @staticmethod
    async def _check_dns_resolution(
        hostname: str, max_retries: int = 2
    ) -> SecurityCheckResult:
        """DNS 解析并检查地址安全性"""
        for attempt in range(max_retries):
            try:
                addr_info_v4 = socket.getaddrinfo(
                    hostname, None, socket.AF_INET, socket.SOCK_STREAM
                )
                addr_info_v6 = socket.getaddrinfo(
                    hostname, None, socket.AF_INET6, socket.SOCK_STREAM
                )
                all_addr_info = addr_info_v4 + addr_info_v6

                if not all_addr_info:
                    if attempt < max_retries - 1:
                        await asyncio.sleep(0.5)
                        continue
                    return SecurityCheckResult(
                        allowed=True,
                        reason=f"DNS 解析未返回地址，但允许浏览器尝试验证: {hostname}",
                    )

                for info in all_addr_info:
                    ip_str = info[4][0]
                    result = URLSecurityChecker._check_ip_address(ip_str, hostname)
                    if not result.allowed:
                        return result

                return SecurityCheckResult(allowed=True)

            except socket.gaierror:
                if attempt < max_retries - 1:
                    await asyncio.sleep(0.5)
                    continue
                return SecurityCheckResult(
                    allowed=True,
                    reason=f"DNS 解析失败（已重试{max_retries}次）: {hostname}。允许浏览器尝试验证",
                )
            except Exception as e:
                if attempt < max_retries - 1:
                    await asyncio.sleep(0.5)
                    continue
                return SecurityCheckResult(
                    allowed=True,
                    reason=f"DNS 检查异常（已重试{max_retries}次）: {str(e)}。允许浏览器尝试验证",
                )

        return SecurityCheckResult(allowed=True)

    @classmethod
    async def check_url_security(cls, url: str) -> SecurityCheckResult:
        """检查 URL 的安全性"""
        try:
            parsed = urlparse(url)
            hostname = parsed.hostname
            scheme = parsed.scheme.lower()

            # about: 协议（如 about:blank）无需主机名检查，直接放行
            if scheme == "about":
                return SecurityCheckResult(allowed=True)

            if not hostname:
                return SecurityCheckResult(allowed=False, reason="无法解析 URL 主机名")

            # 检查协议
            protocol_result = cls._check_protocol(scheme)
            if not protocol_result.allowed:
                return protocol_result

            # 清理主机名
            hostname = hostname.strip().lower()

            # 检查主机名基本规则
            hostname_result = cls._check_hostname_basic(hostname)
            if not hostname_result.allowed:
                return hostname_result

            # 尝试作为 IP 地址检查
            check_hostname = hostname.strip("[]")
            with contextlib.suppress(ValueError):
                ip = ipaddress.ip_address(check_hostname)

                if ip.version == 4 and ip in ipaddress.ip_network("127.0.0.0/8"):
                    return SecurityCheckResult(
                        allowed=False, reason="禁止访问 127.0.0.0/8 网段"
                    )

                if ip.version == 6 and ip == ipaddress.ip_address("::1"):
                    return SecurityCheckResult(
                        allowed=False, reason="禁止访问 IPv6 回环地址 ::1"
                    )

                if ip.is_private:
                    return SecurityCheckResult(
                        allowed=False, reason=f"禁止访问私有地址: {hostname}"
                    )

                if ip.is_loopback:
                    return SecurityCheckResult(
                        allowed=False, reason=f"禁止访问回环地址: {hostname}"
                    )

                if ip.is_link_local:
                    return SecurityCheckResult(
                        allowed=False, reason=f"禁止访问链路本地地址: {hostname}"
                    )

                if ip.is_multicast:
                    return SecurityCheckResult(
                        allowed=False, reason=f"禁止访问多播地址: {hostname}"
                    )

                if ip.is_reserved:
                    return SecurityCheckResult(
                        allowed=False, reason=f"禁止访问保留地址: {hostname}"
                    )

                return SecurityCheckResult(allowed=True)

            # DNS 解析检查
            return await cls._check_dns_resolution(hostname)

        except Exception as e:
            return SecurityCheckResult(
                allowed=False, reason=f"URL 安全检查失败: {str(e)}"
            )


class NavigateAction(BaseAction[NavigateParams]):
    """导航操作"""

    action_id: BuiltinActionType = BuiltinActionType.NAVIGATE
    action_type: BuiltinActionType = BuiltinActionType.NAVIGATE
    params: NavigateParams

    @classmethod
    def new_action(
        cls,
        *,
        mid: int,
        page,
        variables: Dict,
        params: NavigateParams | None = None,
        timeout: int = 30000,
        input_vars: Dict | None = None,
        output_vars: List[str] | None = None,
        action_name: str | None = None,
    ):
        safe_params = cls._convert_params(params or {})
        kwargs = {
            "action_id": cls.action_id,
            "action_type": cls.action_type,
            "mid": mid,
            "page": page,
            "params": safe_params,
            "timeout": timeout,
            "input_vars": input_vars or {},
            "output_vars": output_vars or [],
            "variables": variables or {},
        }
        if action_name is not None:
            kwargs["_action_name"] = action_name
        return cls(**kwargs)

    async def _execute(self) -> ActionResult[NavigateResult]:
        start_time = time.time()

        valid, error_msg, validated_params = self.validate_params_with_model(
            self.params
        )
        if not valid:
            return ActionResult(
                success=False,
                error=error_msg,
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )

        mode = validated_params.mode
        url = validated_params.url or ""
        wait_until = validated_params.wait_until
        timeout = validated_params.timeout

        # reload / back / forward 复用当前页面历史，不使用 url 与 wait_until（见参数模型）
        if mode is not NavigateModeEnum.GOTO:
            return await self._navigate_history(
                mode=mode, timeout=timeout, start_time=start_time
            )

        try:
            # 验证 URL 格式
            if not (
                url.startswith("http://")
                or url.startswith("https://")
                or url.startswith("about:")
            ):
                if "." in url and not url.startswith("www."):
                    url = "https://" + url
                elif url.startswith("www."):
                    url = "https://" + url
                else:
                    return ActionResult(
                        success=False,
                        error=f"无效的 URL 格式: {url}。只允许 http:// 和 https:// 协议的网站",
                        execution_time=time.time() - start_time,
                        action_id=self.metadata.id,
                        action_name=self.metadata.name,
                    )

            # 安全检查
            security_check = await URLSecurityChecker.check_url_security(url)
            if not security_check.allowed:
                return ActionResult(
                    success=False,
                    error=security_check.reason,
                    execution_time=time.time() - start_time,
                    action_id=self.metadata.id,
                    action_name=self.metadata.name,
                )

            # 执行导航（SQLModel 已验证参数）
            goto_kwargs = {"wait_until": str(wait_until), "timeout": timeout}
            response = await self._with_page_recovery(
                lambda: self.page.goto(url, **goto_kwargs),
                action_desc=f"goto {url}",
            )

            return ActionResult(
                success=True,
                data=NavigateResult(status=response.status if response else 0),
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )

        except Exception as e:
            error_traceback = traceback.format_exc()
            logger.error(f"[NavigateAction] 导航操作执行异常: {e}\n{error_traceback}")
            return ActionResult(
                success=False,
                error=str(e),
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
                logs=[
                    f"NavigateAction failed with exception: {str(e)}",
                    f"Traceback:\n{error_traceback}",
                ],
            )

    async def _with_page_recovery(self, operation, *, action_desc: str):
        """执行页面操作；页面已崩溃时**重建页面并重试一次**。

        崩溃不是「导航失败」，而是「承载它的页面没了」：同一次运行里后续步骤仍然
        拿着同一个 Page 对象，不重建的话每条导航都会 0s 失败（Page crashed）。

        重试只做一次：重建后立刻再崩说明是浏览器级问题（内存 / 渲染异常），
        继续重建只会堆积页面，交给上层按失败处理。
        """
        try:
            return await operation()
        except Exception as exc:
            if not is_crash_error(exc):
                raise
            logger.warning(
                f"[NavigateAction] {action_desc} 时页面已崩溃，重建后重试一次: {exc}"
            )
            old_page = self.page
            recovered = await recover_page(old_page)
            if recovered is None:
                raise
            # 注册表里的别名同步改指新页，避免下一步又把死页面取回来
            page_registry.replace_page(old_page, recovered)
            self.page = recovered
            return await operation()

    async def _navigate_history(
        self, mode: NavigateModeEnum, timeout: float, start_time: float
    ) -> ActionResult[NavigateResult]:
        """复用当前页面历史的导航（reload / back / forward）。

        这三个模式由浏览器直接基于当前历史动作，不经过 URL 组装与 URL 安全检查
        （没有新地址需要校验）；``status`` 统一按「无 HTTP 响应」返回 0。
        """
        try:
            if mode is NavigateModeEnum.RELOAD:
                response = await self._with_page_recovery(
                    lambda: self.page.reload(timeout=timeout), action_desc="reload"
                )
            elif mode is NavigateModeEnum.BACK:
                response = await self._with_page_recovery(
                    lambda: self.page.go_back(timeout=timeout), action_desc="go_back"
                )
            else:
                response = await self._with_page_recovery(
                    lambda: self.page.go_forward(timeout=timeout), action_desc="go_forward"
                )

            logger.info(
                f"[NavigateAction] {mode.value} 完成: url={self.page.url} "
                f"status={response.status if response else 0}"
            )
            return ActionResult(
                success=True,
                data=NavigateResult(status=response.status if response else 0),
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )
        except Exception as e:
            logger.warning(f"[NavigateAction] {mode.value} 执行异常: {e}")
            return ActionResult(
                success=False,
                error=str(e),
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )


class NewPageAction(BaseAction[NewPageParams]):
    """新建页面操作"""

    action_id: BuiltinActionType = BuiltinActionType.NEW_PAGE
    action_type: BuiltinActionType = BuiltinActionType.NEW_PAGE
    params: NewPageParams

    @classmethod
    def new_action(
        cls,
        *,
        mid: int,
        page,
        variables: Dict,
        params: NewPageParams | None = None,
        timeout: int = 30000,
        input_vars: Dict | None = None,
        output_vars: List[str] | None = None,
        action_name: str | None = None,
    ):
        safe_params = cls._convert_params(params or {})
        kwargs = {
            "action_id": cls.action_id,
            "action_type": cls.action_type,
            "mid": mid,
            "page": page,
            "params": safe_params,
            "timeout": timeout,
            "input_vars": input_vars or {},
            "output_vars": output_vars or [],
            "variables": variables or {},
        }
        if action_name is not None:
            kwargs["_action_name"] = action_name
        return cls(**kwargs)

    async def _execute(self) -> ActionResult[NewPageResult]:
        start_time = time.time()

        valid, error_msg, validated_params = self.validate_params_with_model(
            self.params
        )
        if not valid:
            return ActionResult(
                success=False,
                error=error_msg,
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )

        url = validated_params.url
        wait_until = validated_params.wait_until
        timeout = validated_params.timeout

        try:
            # 获取 browser_context
            if self.page:
                browser_context = self.page.context
            elif self.browser:
                logger.warning(
                    "没有可用的 page 对象，使用 browser.new_page() 创建新窗口"
                )
                new_page = await self.browser.new_page()
                browser_context = new_page.context
            else:
                return ActionResult(
                    success=False,
                    error="浏览器对象不可用，无法创建新页面",
                    execution_time=time.time() - start_time,
                    action_id=self.metadata.id,
                    action_name=self.metadata.name,
                )

            # 检查页面数量限制
            current_pages = len([p for p in browser_context.pages if not p.is_closed()])
            max_pages = settings.browser_max_pages_per_context

            if current_pages >= max_pages:
                # 不再自动关闭最旧页面：可能正好关掉工作流正在用的页，导致任务随机失败。
                # 需要多页面时用 open_page（满则等待）并在用完后 close_page。
                return ActionResult(
                    success=False,
                    error=(
                        f"页面数已达上限 {max_pages}（当前 {current_pages}）；"
                        "请先用 close_page 关闭不用的页面，或改用 open_page（满时自动等待）"
                    ),
                    execution_time=time.time() - start_time,
                    action_id=self.metadata.id,
                    action_name=self.metadata.name,
                )

            # 创建新页面
            new_page = await browser_context.new_page()
            # 新页面同样挂崩溃监听：动作层 / 引擎层都靠这个标记识别死页面
            attach_crash_watcher(new_page)

            # 🔑 激活新页面（bring to front）
            try:
                await new_page.bring_to_front()
                logger.info(f"✅ 新页面已激活: {new_page.url}")
            except Exception as e:
                logger.warning(f"⚠️ bring_to_front() 失败: {e}，但页面已创建")

            # 新页在 context.pages 中的位置：手动「新建页面」需要用它同步标签条
            try:
                new_page_index: int | None = list(browser_context.pages).index(new_page)
            except (AttributeError, ValueError):
                new_page_index = None

            # 如果提供了 URL，则导航到该 URL
            if url:
                security_check = await URLSecurityChecker.check_url_security(url)
                if not security_check.allowed:
                    await new_page.close()
                    return ActionResult(
                        success=False,
                        error=security_check.reason,
                        execution_time=time.time() - start_time,
                        action_id=self.metadata.id,
                        action_name=self.metadata.name,
                    )

                response = await new_page.goto(
                    url, wait_until=str(wait_until), timeout=timeout
                )
                page_count = len(
                    [p for p in browser_context.pages if not p.is_closed()]
                )

                return ActionResult(
                    success=True,
                    data=NewPageResult(
                        page_created=True,
                        status=response.status if response else None,
                        page_count=page_count,
                        page_index=new_page_index,
                    ),
                    execution_time=time.time() - start_time,
                    action_id=self.metadata.id,
                    action_name=self.metadata.name,
                )
            else:
                page_count = len(
                    [p for p in browser_context.pages if not p.is_closed()]
                )
                return ActionResult(
                    success=True,
                    data=NewPageResult(
                        page_created=True,
                        page_count=page_count,
                        page_index=new_page_index,
                    ),
                    execution_time=time.time() - start_time,
                    action_id=self.metadata.id,
                    action_name=self.metadata.name,
                )

        except Exception as e:
            error_traceback = traceback.format_exc()
            logger.error(
                f"[NewPageAction] 新建页面操作执行异常: {e}\n{error_traceback}"
            )
            return ActionResult(
                success=False,
                error=str(e),
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
                logs=[
                    f"NewPageAction failed with exception: {str(e)}",
                    f"Traceback:\n{error_traceback}",
                ],
            )


class WaitForUrlAction(BaseAction[WaitForUrlParams]):
    """等待页面 URL 匹配（命中即返回，超时即失败）"""

    action_id: BuiltinActionType = BuiltinActionType.WAIT_FOR_URL
    action_type: BuiltinActionType = BuiltinActionType.WAIT_FOR_URL
    params: WaitForUrlParams

    async def _execute(self) -> ActionResult[WaitForUrlResult]:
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

        # glob 交给 Playwright 原生匹配；regex 传编译后的 Pattern（Playwright 支持）
        pattern: str | re.Pattern[str]
        if params.pattern_type is UrlPatternTypeEnum.REGEX:
            try:
                pattern = re.compile(params.url_pattern)
            except re.error as exc:
                return ActionResult(
                    success=False,
                    error=f"url_pattern 不是合法的正则表达式: {exc}",
                    execution_time=time.time() - start_time,
                    action_id=self.metadata.id,
                    action_name=self.metadata.name,
                )
        else:
            pattern = params.url_pattern

        try:
            await self.page.wait_for_url(pattern, timeout=params.timeout)
        except PlaywrightTimeoutError as exc:
            logger.warning(
                f"[WaitForUrlAction] 等待 URL 超时: pattern={params.url_pattern} "
                f"pattern_type={params.pattern_type} current={self.page.url}"
            )
            return ActionResult(
                success=False,
                error=(
                    f"等待 URL 超时（{params.timeout}ms 内未匹配）: "
                    f"pattern={params.url_pattern}；当前 URL={self.page.url}"
                ),
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
                logs=[f"{exc}"],
            )

        matched_url = self.page.url
        logger.info(f"[WaitForUrlAction] 命中 URL: {matched_url}")
        return ActionResult(
            success=True,
            data=WaitForUrlResult(matched_url=matched_url),
            execution_time=time.time() - start_time,
            action_id=self.metadata.id,
            action_name=self.metadata.name,
        )


# 自注册进内置动作注册表（base 的依赖倒置槽位，供控制流策略层按 action_id 查找）

register_action_class(NavigateAction)
register_action_class(NewPageAction)
register_action_class(WaitForUrlAction)
