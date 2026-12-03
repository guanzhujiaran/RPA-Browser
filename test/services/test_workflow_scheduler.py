"""工作流定时注册条件测试（纯字段判定，不启动调度器 / 不连数据库）。"""

from typing import Any

from app.models.database.workflow.models import UserWorkflow
from app.services.execution.workflow_scheduler import (
    has_target_browser,
    is_schedulable,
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
