"""工作流定时注册条件测试（纯字段判定，不启动调度器 / 不连数据库）。"""

from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

from app.models.database.workflow.models import UserWorkflow
from app.scheduler_manager import scheduler_manager_ist
from app.services.execution.crud_service import workflow_crud_svr
from app.services.execution.workflow_scheduler import (
    MANUAL_NEXT_RUN_CONFIG_KEY,
    RandomWindow,
    has_target_browser,
    is_schedulable,
    parse_manual_next_run,
    pick_random_run_time,
    plan_random_next_run,
    resolve_random_window,
    sync_workflow_job,
    to_local_naive,
    validate_manual_next_run,
    validate_random_config,
)


def _workflow(**overrides: Any) -> UserWorkflow:
    defaults: dict[str, Any] = {
        "mid": "1",
        "original_mid": "1",
        "name": "定时工作流",
        "workflow_id": 1001,
        "trigger_type": "cron",
        "trigger_config": {"cron": "*/5 * * * *"},
        "is_enabled": True,
        "browser_id": None,
        "browser_ids": None,
    }
    defaults.update(overrides)
    return UserWorkflow(**defaults)


def test_single_browser_is_schedulable() -> None:
    workflow = _workflow(browser_id=11)

    assert has_target_browser(workflow)
    assert is_schedulable(workflow)


def test_multi_browser_only_is_schedulable() -> None:
    """只配 browser_ids（导入分享 JSON 的典型情况）也应注册定时任务。"""
    workflow = _workflow(browser_id=None, browser_ids=[11, 12])

    assert has_target_browser(workflow)
    assert is_schedulable(workflow)


def test_no_browser_is_not_schedulable() -> None:
    workflow = _workflow(browser_id=None, browser_ids=[])

    assert not has_target_browser(workflow)
    assert not is_schedulable(workflow)


def test_disabled_workflow_is_not_schedulable() -> None:
    workflow = _workflow(browser_id=11, is_enabled=False)

    assert not is_schedulable(workflow)


def test_manual_trigger_is_not_schedulable() -> None:
    workflow = _workflow(browser_id=11, trigger_type="manual", trigger_config={})

    assert not is_schedulable(workflow)


def test_missing_cron_is_not_schedulable() -> None:
    workflow = _workflow(browser_id=11, trigger_config={})

    assert not is_schedulable(workflow)


def test_invalid_cron_is_not_schedulable() -> None:
    workflow = _workflow(browser_id=11, trigger_config={"cron": "not-a-cron"})

    assert not is_schedulable(workflow)


def test_banned_workflow_is_not_schedulable() -> None:
    workflow = _workflow(browser_id=11, is_banned=True)

    assert not is_schedulable(workflow)


def test_random_trigger_is_schedulable() -> None:
    for scope in ("full_day", "morning", "afternoon", "evening"):
        workflow = _workflow(
            browser_id=11,
            trigger_type="random",
            trigger_config={"random_scope": scope},
        )
        assert is_schedulable(workflow)


def test_random_custom_window_is_schedulable() -> None:
    workflow = _workflow(
        browser_id=11,
        trigger_type="random",
        trigger_config={"random_scope": "custom", "start_hour": 8, "end_hour": 20},
    )

    assert is_schedulable(workflow)


def test_random_invalid_config_is_not_schedulable() -> None:
    invalid_configs = [
        {},
        {"random_scope": "unknown"},
        {"random_scope": "custom"},
        {"random_scope": "custom", "start_hour": 20, "end_hour": 8},
        {"random_scope": "custom", "start_hour": -1, "end_hour": 8},
        {"random_scope": "custom", "start_hour": 8, "end_hour": 25},
        {"random_scope": "custom", "start_hour": True, "end_hour": 20},
    ]
    for config in invalid_configs:
        workflow = _workflow(browser_id=11, trigger_type="random", trigger_config=config)
        assert not is_schedulable(workflow), config


def test_random_without_browser_is_not_schedulable() -> None:
    workflow = _workflow(
        browser_id=None,
        browser_ids=[],
        trigger_type="random",
        trigger_config={"random_scope": "morning"},
    )

    assert not is_schedulable(workflow)


def test_pick_random_run_time_within_morning_window() -> None:
    window = resolve_random_window({"random_scope": "morning"})
    assert window == RandomWindow(start_hour=6, end_hour=12)

    now = datetime(2026, 12, 27, 8, 30, 15)
    for _ in range(200):
        picked = pick_random_run_time(window, now)
        assert picked > now
        assert picked.date() in (now.date(), now.date() + timedelta(days=1))
        assert window.contains(picked)


def test_pick_random_run_time_rolls_to_tomorrow_after_window() -> None:
    window = resolve_random_window({"random_scope": "morning"})
    now = datetime(2026, 12, 27, 12, 0, 0)
    for _ in range(100):
        picked = pick_random_run_time(window, now)
        assert picked == datetime(2026, 12, 28, picked.hour, picked.minute, 0)
        assert 6 <= picked.hour < 12


def test_pick_random_run_time_custom_window() -> None:
    window = resolve_random_window(
        {"random_scope": "custom", "start_hour": 22, "end_hour": 24}
    )
    assert window == RandomWindow(start_hour=22, end_hour=24)

    now = datetime(2026, 12, 27, 21, 0, 0)
    for _ in range(100):
        picked = pick_random_run_time(window, now)
        assert picked > now
        assert picked.date() in (now.date(), now.date() + timedelta(days=1))
        assert 22 <= picked.hour < 24


def test_plan_random_next_run_reuses_persisted_future_time() -> None:
    """服务重启后已落库且仍在未来的时间必须复用，不重新随机。"""
    window = resolve_random_window({"random_scope": "morning"})
    assert window is not None
    now = datetime(2026, 12, 27, 8, 30, 0)
    persisted = datetime(2026, 12, 27, 10, 15, 0)
    plan = plan_random_next_run(persisted, window, now)
    assert plan.next_run == persisted
    assert not plan.is_catch_up


def test_plan_random_next_run_catches_up_missed_time() -> None:
    """停机期间错过落库时间：启动后立刻补跑一次，而不是重新随机。"""
    window = resolve_random_window({"random_scope": "morning"})
    assert window is not None
    now = datetime(2026, 12, 27, 11, 0, 0)
    persisted = datetime(2026, 12, 27, 9, 30, 0)
    plan = plan_random_next_run(persisted, window, now)
    assert plan.next_run == now
    assert plan.is_catch_up


def test_plan_random_next_run_rerolls_when_missing_or_out_of_window() -> None:
    window = resolve_random_window({"random_scope": "morning"})
    assert window is not None
    now = datetime(2026, 12, 27, 8, 30, 15)
    for persisted in (None, datetime(2026, 12, 27, 14, 0, 0)):
        plan = plan_random_next_run(persisted, window, now)
        assert not plan.is_catch_up
        assert plan.next_run > now
        assert window.contains(plan.next_run)


def test_validate_random_config() -> None:
    assert validate_random_config({"random_scope": "full_day"}) is None
    assert validate_random_config({"random_scope": "custom", "start_hour": 0, "end_hour": 24}) is None
    assert validate_random_config({}) is not None
    assert validate_random_config({"random_scope": "bad"}) is not None
    assert validate_random_config({"random_scope": "custom", "start_hour": 10, "end_hour": 10}) is not None


def test_validate_manual_next_run_requires_five_minutes_ahead() -> None:
    now = datetime(2026, 12, 31, 10, 0, 30)
    assert validate_manual_next_run(now + timedelta(minutes=5), now) is not None
    assert validate_manual_next_run(now + timedelta(minutes=4), now) is not None
    assert validate_manual_next_run(now, now) is not None
    assert validate_manual_next_run(now + timedelta(minutes=5, seconds=1), now) is None
    assert validate_manual_next_run(now + timedelta(hours=2), now) is None


def test_parse_manual_next_run_and_local_naive() -> None:
    naive = datetime(2026, 12, 31, 16, 30, 0)
    config = {MANUAL_NEXT_RUN_CONFIG_KEY: naive.isoformat()}
    assert parse_manual_next_run(config) == naive
    assert parse_manual_next_run({}) is None
    assert parse_manual_next_run({MANUAL_NEXT_RUN_CONFIG_KEY: "not-a-datetime"}) is None
    assert parse_manual_next_run({MANUAL_NEXT_RUN_CONFIG_KEY: 123}) is None
    assert to_local_naive(naive.astimezone()) == naive


async def test_sync_workflow_job_reuses_future_manual_override(monkeypatch) -> None:
    """服务重启后 cron / random 工作流都应复用未来的一次性手动指定时间"""
    future = datetime.now() + timedelta(hours=2)
    registered: list[datetime] = []
    monkeypatch.setattr(
        scheduler_manager_ist,
        "add_date_job",
        lambda run_date, **kwargs: registered.append(run_date),
    )
    update_run_state = AsyncMock()
    monkeypatch.setattr(workflow_crud_svr, "update_run_state", update_run_state)

    for trigger_type, config in (
        ("random", {"random_scope": "morning", MANUAL_NEXT_RUN_CONFIG_KEY: future.isoformat()}),
        ("cron", {"cron": "*/5 * * * *", MANUAL_NEXT_RUN_CONFIG_KEY: future.isoformat()}),
    ):
        registered.clear()
        workflow = _workflow(
            browser_id=11,
            trigger_type=trigger_type,
            trigger_config=config,
            next_run_at=future,
        )
        assert await sync_workflow_job(workflow)
        assert registered == [future]
    update_run_state.assert_not_called()


async def test_sync_workflow_job_clears_expired_manual_override(monkeypatch) -> None:
    """停机期间错过的手动指定时间应清理标记并回到常规 cron 周期"""
    past = datetime.now() - timedelta(hours=1)
    cron_jobs: list[str] = []
    monkeypatch.setattr(
        scheduler_manager_ist,
        "add_cron_job",
        lambda cron_expression, **kwargs: cron_jobs.append(cron_expression),
    )
    updated_configs: list[dict] = []
    monkeypatch.setattr(
        workflow_crud_svr,
        "update",
        AsyncMock(side_effect=lambda **kwargs: updated_configs.append(kwargs["trigger_config"])),
    )
    monkeypatch.setattr(workflow_crud_svr, "update_run_state", AsyncMock())

    workflow = _workflow(
        browser_id=11,
        trigger_type="cron",
        trigger_config={"cron": "*/5 * * * *", MANUAL_NEXT_RUN_CONFIG_KEY: past.isoformat()},
        next_run_at=past,
    )
    assert await sync_workflow_job(workflow)
    assert cron_jobs == ["*/5 * * * *"]
    assert MANUAL_NEXT_RUN_CONFIG_KEY not in updated_configs[0]
