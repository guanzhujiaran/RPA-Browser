"""工作流调试模式 TTL（docs/长跑运行内存加固计划书.md §6）

覆盖：False→True 设置到期时间、True→True 不续期、关闭清空、执行侧过期判定、
disable_expired_log_debug 幂等且清理后发站内通知。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlmodel import select

from app.config import settings
from app.models.database.workflow.models import UserWorkflow
from app.services.execution.crud_service import workflow_crud as crud_module
from app.services.execution.crud_service import workflow_crud_svr
from app.services.execution.workflow.run_workflow import effective_log_debug
from app.utils.depends.session_manager import DatabaseSessionManager

MID = "log-debug-ttl-test-mid"
NAME_PREFIX = "log-debug-ttl-test"


async def _cleanup() -> None:
    async with DatabaseSessionManager.async_session() as session:
        rows = (
            await session.exec(
                select(UserWorkflow).where(UserWorkflow.mid == MID)
            )
        ).all()
        for row in rows:
            await session.delete(row)
        await session.commit()


@pytest.fixture(autouse=True)
async def _clean_rows():
    await _cleanup()
    yield
    await _cleanup()


async def _create(log_debug: bool | None, suffix: str) -> UserWorkflow:
    return await workflow_crud_svr.create(
        mid=MID,
        name=f"{NAME_PREFIX}-{suffix}",
        custom_action_id=None,
        log_debug=log_debug,
    )


class TestLogDebugTtl:
    @pytest.mark.asyncio(loop_scope="session")
    async def test_false_to_true_sets_until(self):
        workflow = await _create(False, "false-to-true")
        assert workflow.log_debug is False
        assert workflow.log_debug_until is None

        updated = await workflow_crud_svr.update(
            workflow.id, log_debug=True
        )
        assert updated is not None
        assert updated.log_debug is True
        expected_days = settings.workflow_log_debug_max_days
        assert updated.log_debug_until is not None
        assert (
            updated.log_debug_until
            > datetime.now() + timedelta(days=expected_days - 1)
        )

    @pytest.mark.asyncio(loop_scope="session")
    async def test_true_to_true_does_not_extend(self):
        workflow = await _create(True, "true-to-true")
        first_until = workflow.log_debug_until
        assert first_until is not None

        sentinel = datetime(2030, 1, 1, 0, 0, 0)
        async with DatabaseSessionManager.async_session() as session:
            row = await session.get(UserWorkflow, workflow.id)
            row.log_debug_until = sentinel
            await session.commit()

        updated = await workflow_crud_svr.update(workflow.id, log_debug=True)
        assert updated is not None
        assert updated.log_debug_until == sentinel

    @pytest.mark.asyncio(loop_scope="session")
    async def test_disable_clears_until(self):
        workflow = await _create(True, "disable")
        assert workflow.log_debug_until is not None

        updated = await workflow_crud_svr.update(workflow.id, log_debug=False)
        assert updated is not None
        assert updated.log_debug is False
        assert updated.log_debug_until is None

    @pytest.mark.asyncio(loop_scope="session")
    async def test_max_days_zero_keeps_null(self, monkeypatch):
        monkeypatch.setattr(settings, "workflow_log_debug_max_days", 0)
        workflow = await _create(True, "zero-days")
        assert workflow.log_debug is True
        assert workflow.log_debug_until is None

    def test_effective_log_debug_expiry(self):
        now = datetime.now()
        assert effective_log_debug(
            SimpleNamespace(log_debug=True, log_debug_until=None), now
        )
        assert effective_log_debug(
            SimpleNamespace(
                log_debug=True, log_debug_until=now + timedelta(days=1)
            ),
            now,
        )
        assert not effective_log_debug(
            SimpleNamespace(
                log_debug=True, log_debug_until=now - timedelta(days=1)
            ),
            now,
        )
        assert not effective_log_debug(
            SimpleNamespace(log_debug=False, log_debug_until=None), now
        )

    @pytest.mark.asyncio(loop_scope="session")
    async def test_disable_expired_is_idempotent_and_notifies(self, monkeypatch):
        workflow = await _create(True, "cleanup")
        async with DatabaseSessionManager.async_session() as session:
            row = await session.get(UserWorkflow, workflow.id)
            row.log_debug_until = datetime.now() - timedelta(days=1)
            await session.commit()

        sent: list[dict] = []

        async def fake_publish(mid, title, content, **kwargs):
            sent.append(
                {"mid": mid, "title": title, "content": content, **kwargs}
            )
            return True

        monkeypatch.setattr(crud_module, "publish_notify", fake_publish)

        assert await workflow_crud_svr.disable_expired_log_debug() == 1
        assert len(sent) == 1
        assert "调试模式已自动关闭" in sent[0]["title"]
        assert str(workflow.workflow_id) in sent[0]["title"]
        assert sent[0]["jump_url"] == "/app/rpa-browser/workflows"

        async with DatabaseSessionManager.async_session() as session:
            row = await session.get(UserWorkflow, workflow.id)
            assert row.log_debug is False
            assert row.log_debug_until is None

        # 幂等：第二次没有任何待处理行，也不再发通知
        assert await workflow_crud_svr.disable_expired_log_debug() == 0
        assert len(sent) == 1

    @pytest.mark.asyncio(loop_scope="session")
    async def test_notify_failure_does_not_block_cleanup(self, monkeypatch):
        workflow = await _create(True, "notify-fail")
        async with DatabaseSessionManager.async_session() as session:
            row = await session.get(UserWorkflow, workflow.id)
            row.log_debug_until = datetime.now() - timedelta(seconds=1)
            await session.commit()

        monkeypatch.setattr(
            crud_module,
            "publish_notify",
            AsyncMock(side_effect=RuntimeError("RPC down")),
        )
        assert await workflow_crud_svr.disable_expired_log_debug() == 1
        async with DatabaseSessionManager.async_session() as session:
            row = await session.get(UserWorkflow, workflow.id)
            assert row.log_debug is False
            assert row.log_debug_until is None
