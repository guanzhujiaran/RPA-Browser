"""浏览器启动排队等待策略测试。

定时任务在后台执行，内存不足时应一直排队等启动名额（不是超时判失败）；
手动运行是用户触发的交互请求，保留 ``browser_launch_queue_max_wait_time`` 超时报错。
"""

import importlib

import pytest

from app.models.database.workflow.models import WorkflowRunTriggerEnum
from app.services.execution.workflow.run_workflow import _queue_wait_forever

# 包 __init__ 里的 live_service 是单例实例，会遮蔽同名子模块；
# 必须用 importlib 拿到真正的模块，才能 monkeypatch 模块级函数。
live_module = importlib.import_module("app.services.RPA_browser.session.live_service")


class _RecordingLaunchQueue:
    """记录 acquire 传入的超时值（None=配置上限，0=不限时）。"""

    def __init__(self) -> None:
        self.acquire_timeouts: list[float | None] = []

    async def acquire(
        self,
        mid: int,
        browser_id: int,
        *,
        is_vip: bool,
        timeout: float | None = None,
    ) -> None:
        self.acquire_timeouts.append(timeout)

    async def launch_settled(self, mid: int, browser_id: int) -> None:
        return None


class _FakeSession:
    is_closed = False


class _FakePool:
    async def get_session(self, params) -> _FakeSession:
        return _FakeSession()


def test_scheduled_trigger_waits_forever() -> None:
    assert _queue_wait_forever(WorkflowRunTriggerEnum.SCHEDULE) is True


def test_manual_trigger_keeps_queue_timeout() -> None:
    assert _queue_wait_forever(WorkflowRunTriggerEnum.MANUAL) is False


@pytest.mark.asyncio
async def test_session_entry_passes_forever_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    service = live_module.LiveService()
    service._browser_sessions.clear()
    queue = _RecordingLaunchQueue()
    monkeypatch.setattr(live_module, "get_default_session_pool", lambda: _FakePool())
    monkeypatch.setattr(live_module, "get_launch_queue", lambda: queue)

    await service.get_or_create_browser_session_entry(1, 2, queue_wait_forever=True)

    assert queue.acquire_timeouts == [0]


@pytest.mark.asyncio
async def test_session_entry_keeps_timeout_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = live_module.LiveService()
    service._browser_sessions.clear()
    queue = _RecordingLaunchQueue()
    monkeypatch.setattr(live_module, "get_default_session_pool", lambda: _FakePool())
    monkeypatch.setattr(live_module, "get_launch_queue", lambda: queue)

    await service.get_or_create_browser_session_entry(1, 2)

    assert queue.acquire_timeouts == [None]
