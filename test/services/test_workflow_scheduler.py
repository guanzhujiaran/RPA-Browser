"""工作流定时注册条件测试（纯字段判定，不启动调度器 / 不连数据库）。"""

from datetime import datetime, timedelta
from typing import Any

from app.models.database.workflow.models import UserWorkflow
from app.services.execution.workflow_scheduler import (
    RandomWindow,
    has_target_browser,
    is_schedulable,
    pick_random_run_time,
    plan_random_next_run,
    resolve_random_window,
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
