"""页面列表路由。

页面**操作**（新建 / 关闭 / 切换）统一走 `/actions/execute` 的内置动作
（``new_page`` / ``close_page`` / ``switch_page``），这里只保留只读的列表查询，
供前端标签条渲染。
"""

from app.services.RPA_browser.session.live_service import live_service
from fastapi import Depends
from bili_common.models.depends import BrowserReqAuthInfo
from bili_common.models.response import (
    StandardResponse,
    success_response,
    error_response,
)
from bili_common.models.response_code import ResponseCode
from app.utils.depends.security_depends import verify_browser_ownership
from ..base import new_webrtc_router
import loguru
from app.models.runtime.control import PagesListResponse

router = new_webrtc_router()


@router.post(
    "/pages/list",
    summary="获取页面列表",
    response_model=StandardResponse[PagesListResponse],
)
async def get_pages_list(
    browser_info: BrowserReqAuthInfo = Depends(verify_browser_ownership),
):
    """
    获取浏览器所有页面列表

    返回指定浏览器实例的全部页面信息（索引、URL、标题、是否当前活动页）。
    会话不存在时返回空列表，不报错。

    Args:
        browser_info: 浏览器认证信息（query browser_id）

    Returns:
        PagesListResponse: 页面列表
    """
    browser_id, mid = browser_info.browser_id, browser_info.auth_info.mid

    try:
        # 获取浏览器会话
        entry = live_service.get_browser_session_entry(mid, int(browser_id))
        if not entry:
            return success_response(data=PagesListResponse())
        # 🔑 调用 service 层方法获取页面列表（包含是否激活）
        pages = await entry.browser_session.get_all_page_infos()
        # 页面级工作流只读状态：逐页标记是否有运行中的工作流正在使用该页
        all_pages = entry.browser_session.all_pages
        for page_info, page in zip(pages, all_pages):
            page_info.workflow_running = live_service.is_page_workflow_locked(
                mid, browser_id, page
            )

        return success_response(data=PagesListResponse(pages=pages))
    except Exception as e:
        loguru.logger.error(f"获取页面列表失败: {e}")
        return error_response(
            code=ResponseCode.GET_BROWSER_INFO_FAILED,
            msg=f"获取页面列表失败: {str(e)}",
        )
