"""actionlogrecord 表空间空洞回收（P0）回归测试。

覆盖：
- 阈值判断（占比 + 绝对值同时满足）；
- 开关关闭 / 节流 / 进程锁占用时跳过且不碰数据库；
- 正常流程 ANALYZE → 读统计 → ALTER TABLE FORCE → 释放 GET_LOCK；
- DDL 失败只告警（ERROR + 推送）不向上抛，不打断调度；
- cleanup() 末尾串联 reclaim_tablespace()。
"""

from unittest import mock

import pytest

from app.services.execution.crud_service import action_log_crud
from app.services.execution.crud_service.action_log_crud import (
    ActionLogCrudService,
    TablespaceReclaimResult,
    _should_reclaim_tablespace,
)
from app.config import settings


@pytest.fixture(autouse=True)
def _reset_reclaim_state(monkeypatch):
    monkeypatch.setattr(action_log_crud, "_last_tablespace_reclaim_check_at", 0.0)
    monkeypatch.setattr(settings, "action_log_tablespace_reclaim_enabled", True)
    monkeypatch.setattr(settings, "action_log_tablespace_reclaim_interval", 86400)
    monkeypatch.setattr(settings, "action_log_tablespace_max_free_pct", 20.0)
    monkeypatch.setattr(settings, "action_log_tablespace_min_free_gb", 1.0)
    monkeypatch.setattr(settings, "action_log_tablespace_lock_wait_timeout", 30)
    yield


class _FakeResult:
    def __init__(self, *, scalar=None, mappings_row=None, rows=None):
        self._scalar = scalar
        self._mappings_row = mappings_row
        self._rows = rows or []

    def scalar(self):
        return self._scalar

    def mappings(self):
        return self

    def first(self):
        return self._mappings_row

    def all(self):
        return self._rows


class _FakeConn:
    """按 SQL 关键字返回预设结果的假连接，并记录执行顺序。"""

    def __init__(self, *, fail_on_alter: bool = False, file_per_table: str = "ON"):
        self.executed: list[str] = []
        self._fail_on_alter = fail_on_alter
        self._file_per_table = file_per_table
        self._stat_calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def commit(self):
        return None

    async def execute(self, stmt, params=None):
        sql = str(stmt)
        self.executed.append(sql)
        if "GET_LOCK" in sql:
            return _FakeResult(scalar=1)
        if "RELEASE_LOCK" in sql:
            return _FakeResult(scalar=1)
        if "ANALYZE TABLE" in sql:
            return _FakeResult()
        if "information_schema.TABLES" in sql:
            self._stat_calls += 1
            if self._stat_calls == 1:
                return _FakeResult(
                    mappings_row={
                        "data_bytes": 1 * 1024**3,
                        "free_bytes": 12 * 1024**3,
                    }
                )
            return _FakeResult(
                mappings_row={
                    "data_bytes": 900 * 1024**2,
                    "free_bytes": 10 * 1024**2,
                }
            )
        if "innodb_file_per_table" in sql:
            return _FakeResult(rows=[("innodb_file_per_table", self._file_per_table)])
        if "ALTER TABLE" in sql:
            if self._fail_on_alter:
                raise RuntimeError("模拟锁等待超时")
            return _FakeResult()
        return _FakeResult()


def _patch_engine(monkeypatch, conn: _FakeConn):
    fake_engine = mock.Mock()
    fake_engine.connect = mock.Mock(return_value=conn)
    monkeypatch.setattr(
        action_log_crud.DatabaseSessionManager, "engine", fake_engine, raising=False
    )


def test_threshold_requires_both_pct_and_absolute_size():
    one_gb = 1024**3
    assert _should_reclaim_tablespace(1 * one_gb, 12 * one_gb, 20.0, one_gb) is True
    # 占比够但绝对值不足 1GB
    assert _should_reclaim_tablespace(1024**2, 512 * 1024**2, 20.0, one_gb) is False
    # 绝对值够但占比不足 20%
    assert _should_reclaim_tablespace(10 * one_gb, 2 * one_gb, 20.0, one_gb) is False
    assert _should_reclaim_tablespace(1 * one_gb, 0, 20.0, one_gb) is False


@pytest.mark.asyncio
async def test_disabled_switch_skips_without_touching_db(monkeypatch):
    monkeypatch.setattr(settings, "action_log_tablespace_reclaim_enabled", False)
    engine = mock.Mock()
    monkeypatch.setattr(
        action_log_crud.DatabaseSessionManager, "engine", engine, raising=False
    )
    result = await ActionLogCrudService.reclaim_tablespace(force=True)
    assert result.is_skipped
    engine.connect.assert_not_called()


@pytest.mark.asyncio
async def test_process_lock_busy_skips(monkeypatch):
    assert action_log_crud._TABLESPACE_RECLAIM_PROCESS_LOCK.acquire(False)
    try:
        result = await ActionLogCrudService.reclaim_tablespace(force=True)
    finally:
        action_log_crud._TABLESPACE_RECLAIM_PROCESS_LOCK.release()
    assert result.is_skipped
    assert "已有回收任务" in result.skipped_reason


@pytest.mark.asyncio
async def test_reclaim_runs_analyze_then_force_and_reports_reclaimed(monkeypatch):
    conn = _FakeConn()
    _patch_engine(monkeypatch, conn)

    result = await ActionLogCrudService.reclaim_tablespace(force=True)

    assert result.is_reclaimed is True
    assert result.checked is True
    assert result.error == ""
    assert result.data_free_bytes == 12 * 1024**3
    assert result.reclaimed_bytes > 0
    joined = "\n".join(conn.executed)
    assert "ANALYZE TABLE `actionlogrecord`" in joined
    assert "SET SESSION lock_wait_timeout = 30" in joined
    assert "ALTER TABLE `actionlogrecord` FORCE" in joined
    assert "RELEASE_LOCK" in joined


@pytest.mark.asyncio
async def test_below_threshold_skips_alter(monkeypatch):
    conn = _FakeConn()
    # 占比 10% 未达 20%
    original_execute = conn.execute

    async def execute(stmt, params=None):
        sql = str(stmt)
        if "information_schema.TABLES" in sql:
            conn.executed.append(sql)
            return _FakeResult(
                mappings_row={
                    "data_bytes": 9 * 1024**3,
                    "free_bytes": 1 * 1024**3,
                }
            )
        return await original_execute(stmt, params)

    conn.execute = execute  # type: ignore[method-assign]
    _patch_engine(monkeypatch, conn)

    result = await ActionLogCrudService.reclaim_tablespace(force=True)

    assert result.checked is True
    assert result.is_reclaimed is False
    assert result.error == ""
    assert not any("ALTER TABLE" in sql for sql in conn.executed)


@pytest.mark.asyncio
async def test_alter_failure_only_alerts_and_does_not_raise(monkeypatch):
    conn = _FakeConn(fail_on_alter=True)
    _patch_engine(monkeypatch, conn)
    send_error = mock.AsyncMock()
    monkeypatch.setattr(
        "app.services.message.push_msg.send_error", send_error
    )

    result = await ActionLogCrudService.reclaim_tablespace(force=True)

    assert result.error
    assert result.is_reclaimed is False
    send_error.assert_awaited_once()
    assert "RELEASE_LOCK" in "\n".join(conn.executed)


@pytest.mark.asyncio
async def test_cleanup_chains_tablespace_reclaim(monkeypatch):
    expired = mock.AsyncMock(return_value=3)
    capped = mock.AsyncMock(return_value=1)
    reclaim = mock.AsyncMock(
        return_value=TablespaceReclaimResult(checked=True)
    )
    monkeypatch.setattr(ActionLogCrudService, "cleanup_expired", expired)
    monkeypatch.setattr(ActionLogCrudService, "enforce_row_cap", capped)
    monkeypatch.setattr(ActionLogCrudService, "reclaim_tablespace", reclaim)

    deleted = await ActionLogCrudService.cleanup()

    assert deleted == 4
    reclaim.assert_awaited_once()
