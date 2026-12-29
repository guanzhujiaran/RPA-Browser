"""多页面操作：open_page / close_page / switch_page。

设计见 ``docs/多页面并行执行计划书.md``：

- 页面用别名标识，后续步骤通过 ``params.page`` 引用；
- 页面数达到 ``browser_max_pages_per_context`` 时**等待空位**，不关闭任何已有页面
  （旧 ``new_page`` 会静默关最旧页，可能砸掉正在跑的页面）；
- 别名归属 ``(mid, browser_id)`` + 发起运行，运行结束由 ``close_owned`` 清理；
- 只按**页面索引**操作的场景（手动标签条 / 调试执行）统一走 ``close_page`` 的
  ``page_index`` 参数与 ``switch_page``，不再依赖 HTTP 专用页面路由。
"""

from __future__ import annotations

import time

from loguru import logger

from app.config import settings
from app.models.execution.action_param_models import (
    ClosePageParams,
    OpenPageParams,
    SwitchPageParams,
)
from app.models.execution.action_result_models import SwitchPageResult
from app.models.execution.builtin_action_types import BuiltinActionType
from app.services.RPA_browser.session.live_service import live_service
from app.services.RPA_browser.session.page_registry import (
    DEFAULT_PAGE_ALIAS,
    PageRegistryError,
    page_registry,
)
from app.services.execution.actions.base import (
    ActionResult,
    BaseAction,
    register_action_class,
)
from app.services.execution.actions.navigation import URLSecurityChecker


def _session_key(action: BaseAction) -> tuple[int, int]:
    """从执行元信息取 ``(mid, browser_id)``。"""
    browser_id = action.exec_meta.get("browser_id") or action.exec_meta.get(
        "session_id"
    )
    return int(action.mid), int(browser_id or 0)


def _owner_run_id(action: BaseAction) -> str:
    """页面归属的运行 ID（工作流里 = run_id；单动作执行为本次 execution_id）。"""
    return str(
        action.exec_meta.get("execution_id")
        or action.exec_meta.get("workflow_id")
        or ""
    )


def _context_pages(action: BaseAction) -> list:
    """当前浏览器上下文里的页面列表（索引与 ``/pages/list`` 下发的一致）。"""
    if action.page is None:
        return []
    try:
        return list(action.page.context.pages)
    except Exception:  # noqa: BLE001 - 上下文已关闭时退化为空
        return []


class OpenPageAction(BaseAction[OpenPageParams]):
    """按别名打开新页面（满则等待空位）。"""

    action_id: BuiltinActionType = BuiltinActionType.OPEN_PAGE
    action_type: BuiltinActionType = BuiltinActionType.OPEN_PAGE
    params: OpenPageParams

    async def _execute(self) -> ActionResult:
        start_time = time.time()
        valid, error_msg, validated = self.validate_params_with_model(self.params)
        if not valid or validated is None:
            return ActionResult(
                success=False,
                error=error_msg,
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )

        if self.page is None:
            return ActionResult(
                success=False,
                error="没有可用页面，无法创建新页面",
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )

        key = _session_key(self)
        security_check = (
            URLSecurityChecker.check_url_security(validated.url)
            if validated.url
            else None
        )
        try:
            page = await page_registry.open_page(
                key,
                alias=validated.name,
                opener=self.page,
                owner_run_id=_owner_run_id(self),
                url=validated.url,
                wait_until=str(validated.wait_until),
                nav_timeout=validated.nav_timeout,
                acquire_timeout=validated.acquire_timeout,
                capacity=int(settings.browser_max_pages_per_context),
                security_check=security_check,
            )
        except PageRegistryError as exc:
            return ActionResult(
                success=False,
                error=str(exc),
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )
        except Exception as exc:  # noqa: BLE001 - 底层异常收敛为可读错误
            logger.exception(f"[OpenPageAction] 打开页面失败: {exc}")
            return ActionResult(
                success=False,
                error=f"打开页面失败: {exc}",
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )

        try:
            page_count = len([p for p in page.context.pages if not p.is_closed()])
            current_url = page.url
        except Exception:  # noqa: BLE001 - 页面刚创建即被关闭
            page_count, current_url = 0, ""

        return ActionResult(
            success=True,
            data={
                "page_alias": validated.name,
                "page_count": page_count,
                "url": current_url,
            },
            execution_time=time.time() - start_time,
            action_id=self.metadata.id,
            action_name=self.metadata.name,
        )


class ClosePageAction(BaseAction[ClosePageParams]):
    """关闭页面：按别名（工作流）或按页面索引（手动 / 调试）。"""

    action_id: BuiltinActionType = BuiltinActionType.CLOSE_PAGE
    action_type: BuiltinActionType = BuiltinActionType.CLOSE_PAGE
    params: ClosePageParams

    async def _execute(self) -> ActionResult:
        start_time = time.time()
        valid, error_msg, validated = self.validate_params_with_model(self.params)
        if not valid or validated is None:
            return ActionResult(
                success=False,
                error=error_msg,
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )

        key = _session_key(self)
        if validated.name is not None:
            return await self._close_by_alias(key, validated.name, start_time)
        return await self._close_by_index(
            key, int(validated.page_index or 0), start_time
        )

    async def _close_by_alias(
        self, key: tuple[int, int], alias: str, start_time: float
    ) -> ActionResult:
        try:
            closed = await page_registry.close_page(
                key, alias=alias, run_id=_owner_run_id(self)
            )
        except PageRegistryError as exc:
            return ActionResult(
                success=False,
                error=str(exc),
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )

        if not closed:
            logger.warning(f"[ClosePageAction] 页面别名不存在或已关闭: {alias}")
        return ActionResult(
            success=True,
            data={
                "page_alias": alias,
                "closed": closed,
                "remaining_pages": len(page_registry.list_aliases(key)),
            },
            execution_time=time.time() - start_time,
            action_id=self.metadata.id,
            action_name=self.metadata.name,
        )

    async def _close_by_index(
        self, key: tuple[int, int], page_index: int, start_time: float
    ) -> ActionResult:
        """按页面索引关闭。

        与旧手动关闭接口语义一致：**不能关最后一页**，且被工作流别名占用的页面
        不允许手动关闭（避免砸掉正在跑的页面）。
        """

        def _fail(error: str) -> ActionResult:
            return ActionResult(
                success=False,
                error=error,
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )

        pages = _context_pages(self)
        if not pages:
            return _fail("没有可用页面，无法关闭")
        if not 0 <= page_index < len(pages):
            return _fail(f"页面索引 {page_index} 超出范围（共 {len(pages)} 个页面）")
        if len(pages) <= 1:
            return _fail("无法关闭最后一个页面")

        page = pages[page_index]
        alias = page_registry.find_alias(key, page)
        # main 是会话默认页：bind_main 后长期登记且 owner_run_id=""，不能仅凭
        # 别名存在就判定为「工作流占用」（否则没跑工作流也关不掉）。只有
        # 工作流 open_page 出来的别名页，或正被活跃工作流使用的页面才拒绝手动关闭。
        workflow_occupied = (
            alias is not None and alias != DEFAULT_PAGE_ALIAS
        ) or live_service.is_page_workflow_locked(key[0], key[1], page)
        if workflow_occupied:
            locked_alias = alias or DEFAULT_PAGE_ALIAS
            return _fail(
                f"页面 {locked_alias!r} 正在被工作流使用，不能手动关闭"
                "（请先停止对应工作流或用 close_page 动作关闭）"
            )
        if page.is_closed():
            return _fail(f"页面索引 {page_index} 已关闭，请重新获取页面列表")

        try:
            await page.close()
        except Exception as exc:  # noqa: BLE001 - 底层异常收敛为可读错误
            logger.exception(f"[ClosePageAction] 关闭页面失败: {exc}")
            return _fail(f"关闭页面失败: {exc}")

        return ActionResult(
            success=True,
            data={
                "page_index": page_index,
                "closed": True,
                "remaining_pages": len(_context_pages(self)),
            },
            execution_time=time.time() - start_time,
            action_id=self.metadata.id,
            action_name=self.metadata.name,
        )


class SwitchPageAction(BaseAction[SwitchPageParams]):
    """激活指定索引的页面（``bring_to_front``）。"""

    action_id: BuiltinActionType = BuiltinActionType.SWITCH_PAGE
    action_type: BuiltinActionType = BuiltinActionType.SWITCH_PAGE
    params: SwitchPageParams

    async def _execute(self) -> ActionResult:
        start_time = time.time()
        valid, error_msg, validated = self.validate_params_with_model(self.params)
        if not valid or validated is None:
            return ActionResult(
                success=False,
                error=error_msg,
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )

        def _fail(error: str) -> ActionResult:
            return ActionResult(
                success=False,
                error=error,
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )

        page_index = validated.page_index
        pages = _context_pages(self)
        if not pages:
            return _fail("没有可用页面，无法切换")
        if not 0 <= page_index < len(pages):
            return _fail(f"页面索引 {page_index} 超出范围（共 {len(pages)} 个页面）")

        page = pages[page_index]
        if page.is_closed():
            return _fail(f"页面索引 {page_index} 已关闭，请重新获取页面列表")

        try:
            await page.bring_to_front()
            url = page.url
            title = await page.title()
        except Exception as exc:  # noqa: BLE001 - 页面刚崩溃时收敛为可读错误
            logger.exception(f"[SwitchPageAction] 切换页面失败: {exc}")
            return _fail(f"切换页面失败: {exc}")

        return ActionResult(
            success=True,
            data=SwitchPageResult(page_index=page_index, url=url, title=title),
            execution_time=time.time() - start_time,
            action_id=self.metadata.id,
            action_name=self.metadata.name,
        )


register_action_class(OpenPageAction)
register_action_class(ClosePageAction)
register_action_class(SwitchPageAction)
