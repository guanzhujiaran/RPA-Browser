"""工作流运行前置校验的「时长权益」分支测试。

口径（docs/浏览器使用时长与会员权益计划书.md §3.1）：
- 手动运行不校验、不扣费；
- root 的定时运行与手动运行同口径（不校验、不扣费），由
  ``MembershipService.is_duration_exempt`` 短路；
- 普通用户的定时运行仍走 ``check_run_allowed``（余额 / 月卡），不通过即前置失败。

这里只关心「是否进入校验」这条分支，因此把目标浏览器解析 / 步骤加载 / 数据库会话
都替换为替身，不打真实 DB、不启动浏览器。
"""

import importlib
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.database.workflow.models import UserWorkflow, WorkflowRunTriggerEnum
from app.services import root_user_service as root_mod
from app.services.execution.workflow.precheck import WorkflowRunnerError
from app.services.membership.membership_service import MembershipService

# 包 ``app.services.execution.workflow`` 的 ``__init__`` 把同名函数 re-export 成
# 属性 ``run_workflow``，``import ... .run_workflow as m`` 拿到的是函数而非模块；
# 这里直接取子模块，才能替换其模块级依赖（_precheck 内部按模块全局名解析）。
run_workflow_mod = importlib.import_module(
    "app.services.execution.workflow.run_workflow"
)


class _FakeResult:
    """模拟 sqlmodel 查询结果：并发防护查询恒为「无 RUNNING 运行」"""

    def first(self) -> None:
        return None


class _FakeSession:
    async def exec(self, *_args: Any, **_kwargs: Any) -> _FakeResult:
        return _FakeResult()


class _FakeSessionCM:
    async def __aenter__(self) -> _FakeSession:
        return _FakeSession()

    async def __aexit__(self, *_exc: Any) -> bool:
        return False


class _FakeSessionManager:
    @staticmethod
    def async_session() -> _FakeSessionCM:
        return _FakeSessionCM()


def _workflow(mid: str = "11") -> UserWorkflow:
    return UserWorkflow(
        mid=mid,
        original_mid=mid,
        name="时长校验测试工作流",
        workflow_id=2001,
        custom_action_id=3001,
        browser_id=11,
        trigger_type="cron",
        trigger_config={"cron": "*/5 * * * *"},
    )


@pytest.fixture(autouse=True)
def _patch_precheck_deps(monkeypatch: pytest.MonkeyPatch):
    """替换外部依赖：浏览器解析 / 步骤加载 / 数据库会话"""

    async def _fake_resolve_browser(
        workflow: UserWorkflow, browser_id: int | None
    ) -> int:
        return int(workflow.browser_id or 0)

    async def _fake_load_steps(
        workflow: UserWorkflow,
    ) -> tuple[list[Any], Any]:
        return [], SimpleNamespace(input_vars=[])

    monkeypatch.setattr(
        run_workflow_mod, "_resolve_target_browser_id", _fake_resolve_browser
    )
    monkeypatch.setattr(run_workflow_mod, "_load_normalized_steps", _fake_load_steps)
    monkeypatch.setattr(
        run_workflow_mod, "DatabaseSessionManager", _FakeSessionManager
    )


async def test_scheduled_root_skips_duration_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """root 的定时运行不进入 check_run_allowed，直接放行"""
    monkeypatch.setattr(
        MembershipService,
        "is_duration_exempt",
        staticmethod(lambda mid: _async_true()),
    )

    called: list[int] = []

    async def _fake_check(mid: int, session: Any) -> bool:
        called.append(mid)
        return False  # 若无豁免，这里会抛「时长余额不足」

    monkeypatch.setattr(MembershipService, "check_run_allowed", _fake_check)

    target_browser_id, steps, variables = await run_workflow_mod._precheck(
        _workflow(mid="11"),
        trigger_source=WorkflowRunTriggerEnum.SCHEDULE,
        browser_id=11,
        run_id=None,
        started=0.0,
    )

    assert target_browser_id == 11
    assert steps == []
    assert variables == {}
    assert called == []


async def test_scheduled_normal_user_still_blocked_without_balance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非 root 的定时运行仍要校验余额（fail-closed 的线上表现）"""
    monkeypatch.setattr(
        MembershipService,
        "is_duration_exempt",
        staticmethod(lambda mid: _async_false()),
    )

    async def _fake_check(mid: int, session: Any) -> bool:
        return False

    monkeypatch.setattr(MembershipService, "check_run_allowed", _fake_check)

    with pytest.raises(WorkflowRunnerError, match="时长余额不足"):
        await run_workflow_mod._precheck(
            _workflow(mid="23"),
            trigger_source=WorkflowRunTriggerEnum.SCHEDULE,
            browser_id=11,
            run_id=None,
            started=0.0,
        )


async def test_manual_run_does_not_query_root_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """手动运行不校验时长，也不该为此打一次 root 身份 RPC"""
    root_mod.RootUserService.clear_cache()

    async def _boom(mid: int) -> bool:  # pragma: no cover - 不应被调用
        raise AssertionError("手动运行不应查询 root 身份")

    monkeypatch.setattr(MembershipService, "is_duration_exempt", staticmethod(_boom))

    target_browser_id, _steps, _variables = await run_workflow_mod._precheck(
        _workflow(mid="23"),
        trigger_source=WorkflowRunTriggerEnum.MANUAL,
        browser_id=11,
        run_id=None,
        started=0.0,
    )
    assert target_browser_id == 11


async def _async_true() -> bool:
    return True


async def _async_false() -> bool:
    return False
