"""页面级工作流只读状态单测（不启动浏览器 / 不连数据库）。"""

from __future__ import annotations

from types import SimpleNamespace

from app.models.runtime.live_service import BrowserSessionEntry
from app.services.RPA_browser.session.live_service import live_service


class FakePage:
    pass


def test_workflow_page_lock_is_per_page_and_cleared_on_run_end() -> None:
    mid, browser_id = 900001, 900002
    key = live_service._get_session_key(mid, browser_id)
    entry = BrowserSessionEntry(
        mid=mid,
        browser_id=browser_id,
        browser_session=SimpleNamespace(),  # type: ignore[arg-type]
    )
    live_service._browser_sessions[key] = entry

    page_a = FakePage()
    page_b = FakePage()
    try:
        assert live_service.is_page_workflow_locked(mid, browser_id, page_a) is False

        live_service.begin_workflow_run(mid, browser_id, "run-1")
        # 标记前不锁定（避免把未使用页面误判为只读）
        assert live_service.is_page_workflow_locked(mid, browser_id, page_a) is False
        assert (
            live_service.mark_workflow_page(mid, browser_id, "run-1", page_a) is True
        )
        assert live_service.is_page_workflow_locked(mid, browser_id, page_a) is True
        assert live_service.is_page_workflow_locked(mid, browser_id, page_b) is False

        # 非活跃运行 id（如单步调试）不能把页面标记为工作流只读
        assert (
            live_service.mark_workflow_page(mid, browser_id, "debug-x", page_b)
            is False
        )
        assert live_service.is_page_workflow_locked(mid, browser_id, page_b) is False

        live_service.end_workflow_run(mid, browser_id, "run-1")
        assert live_service.is_page_workflow_locked(mid, browser_id, page_a) is False
    finally:
        live_service._browser_sessions.pop(key, None)
