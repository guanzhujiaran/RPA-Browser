"""LLM 失败 / 降级通知（docs/通知动作与运行告警计划书.md §F）

覆盖：channel=off 不发；最终失败双通道各一次；降级开关 false 不发、true 发；
去重窗口内第二次不发；通知异常不改变 ActionResult；正文不含密钥原文。
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from bili_common.models.notify import NotifyLevelEnum
from langchain_core.messages import AIMessage

from app.models.execution.action_params import LLMParams
from app.services.RPA_browser.browser import BrowserService
from app.services.execution.actions import error_notify
from app.services.execution.actions.llm import LLMAction, _cooldown_model
from app.services.execution.actions.error_notify import reset_notify_dedupe
from app.services.execution.crud_service import workflow_crud_svr
from app.services.message import push_msg

MID = 119100736
RUN_ID = "b91f6b43abcdef"
WORKFLOW_ID = "123441504"
SECRET = "sk-abcdef12345678"


def _params(**overrides) -> LLMParams:
    values = {
        "server_url": "https://api.openai.com/v1",
        "api_key": SECRET,
        "model": "primary-model",
        "prompt": "写一条短评",
        "timeout": 60000,
    }
    values.update(overrides)
    return LLMParams(**values)


def _action(*, output_vars: list[str] | None = None, **overrides) -> LLMAction:
    action = LLMAction.new_action(
        mid=MID,
        page=None,
        variables={},
        params=_params(**overrides),
        output_vars=output_vars or [],
    )
    action.exec_meta = {
        "execution_id": RUN_ID,
        "workflow_id": WORKFLOW_ID,
        "browser_id": str(MID),
    }
    return action


def _patch_chat(result):
    """patch ChatOpenAI：返回指定消息或抛出指定异常。"""
    mock_chat = AsyncMock()
    if isinstance(result, Exception):
        mock_chat.ainvoke.side_effect = result
    else:
        mock_chat.ainvoke.return_value = result
    return MagicMock(return_value=mock_chat)


def _degraded_message() -> AIMessage:
    msg = AIMessage(content="备用模型的回复")
    msg.response_metadata = {"model_name": "fallback-model"}
    return msg


@pytest.fixture(autouse=True)
def _mock_channels(monkeypatch):
    """拦截两个通知通道与配置读取，全部走内存记录。"""
    calls: dict[str, list] = {"inbox": [], "push": []}

    async def fake_publish(mid, title, content, **kwargs):
        calls["inbox"].append(
            {"mid": mid, "title": title, "content": content, **kwargs}
        )
        return True

    async def fake_send(**kwargs):
        calls["push"].append(kwargs)

    async def fake_config(self, session, browser_id=None):
        return None

    monkeypatch.setattr(error_notify, "publish_notify", fake_publish)
    monkeypatch.setattr(error_notify.push_msg, "send", fake_send)
    monkeypatch.setattr(BrowserService, "get_notification_config", fake_config)
    monkeypatch.setattr(
        workflow_crud_svr, "get_by_workflow_id", AsyncMock(return_value=None)
    )
    reset_notify_dedupe()
    yield calls
    reset_notify_dedupe()


class TestLLMErrorNotify:
    @pytest.mark.asyncio(loop_scope="session")
    async def test_channel_off_sends_nothing(self, _mock_channels):
        """channel=off 时即使最终失败也完全不发通知。"""
        params = _params(
            error_notify_channel="off", error_notify_degraded=True
        )
        _cooldown_model(params.model, "api.openai.com", "402 余额不足", "no money")
        result = await _action(
            error_notify_channel="off", error_notify_degraded=True
        ).execute()

        assert not result.success
        assert _mock_channels["inbox"] == []
        assert _mock_channels["push"] == []

    @pytest.mark.asyncio(loop_scope="session")
    async def test_final_failure_sends_both_channels_once(self, _mock_channels):
        """全部模型冷却这个失败出口：双通道各一次，urgent + failure 主题。"""
        params = _params(error_notify_channel="both")
        _cooldown_model(params.model, "api.openai.com", "403 无权限", "forbidden")
        result = await _action(error_notify_channel="both").execute()

        assert not result.success
        assert len(_mock_channels["inbox"]) == 1
        assert len(_mock_channels["push"]) == 1
        inbox = _mock_channels["inbox"][0]
        push = _mock_channels["push"][0]
        assert inbox["level"] == NotifyLevelEnum.URGENT
        assert inbox["title"].endswith(f"(#{RUN_ID[:8]})")
        assert inbox["jump_url"] == "/app/rpa-browser/workflows"
        assert push["subject"] == push_msg.PushSubject.FAILURE
        assert push["conf"] is None  # 无 per-user 配置 → 交给 be-message 合并全局
        assert push["mid"] == MID
        assert "全部模型失败" in push["content"]
        assert "模型链：primary-model@api.openai.com#1" in push["content"]

    @pytest.mark.asyncio(loop_scope="session")
    async def test_jump_url_none_disables_link(self, _mock_channels):
        """显式传 jump_url=None 时站内通知不带跳转（调用方可覆盖默认值）。"""
        sent = await error_notify.notify_llm_event(
            mid=MID,
            channel="inbox",
            level=NotifyLevelEnum.IMPORTANT,
            subject="LLM 动作失败",
            title="LLM 动作失败: 测试",
            content="测试内容",
            dedupe_key="jump-url-none-test",
            jump_url=None,
        )

        assert sent is True
        assert len(_mock_channels["inbox"]) == 1
        assert _mock_channels["inbox"][0].get("jump_url") is None

    @pytest.mark.asyncio(loop_scope="session")
    async def test_degraded_switch(self, _mock_channels, monkeypatch):
        """降级默认不发；error_notify_degraded=True 才发 important + warning。"""
        monkeypatch.setattr(
            "app.services.execution.actions.llm.ChatOpenAI",
            _patch_chat(_degraded_message()),
        )

        off = await _action(error_notify_channel="both").execute()
        assert off.success
        assert off.data.fallback_used is True
        assert _mock_channels["inbox"] == []
        assert _mock_channels["push"] == []

        reset_notify_dedupe()
        on = await _action(
            error_notify_channel="both", error_notify_degraded=True
        ).execute()
        assert on.success
        assert len(_mock_channels["inbox"]) == 1
        assert len(_mock_channels["push"]) == 1
        assert _mock_channels["inbox"][0]["level"] == NotifyLevelEnum.IMPORTANT
        assert _mock_channels["push"][0]["subject"] == push_msg.PushSubject.WARNING
        assert "已降级" in _mock_channels["push"][0]["content"]

    @pytest.mark.asyncio(loop_scope="session")
    async def test_dedupe_window_blocks_second_event(self, _mock_channels, monkeypatch):
        """同一 mid/workflow/action/类别 在窗口内只发一次。"""
        monkeypatch.setattr(
            "app.services.execution.actions.llm.ChatOpenAI",
            _patch_chat(_degraded_message()),
        )
        for _ in range(2):
            result = await _action(
                error_notify_channel="both",
                error_notify_degraded=True,
                error_notify_cooldown_seconds=1800,
            ).execute()
            assert result.success

        assert len(_mock_channels["inbox"]) == 1
        assert len(_mock_channels["push"]) == 1

    @pytest.mark.asyncio(loop_scope="session")
    async def test_zero_cooldown_disables_dedupe(self, _mock_channels, monkeypatch):
        """cooldown_seconds=0 时每次都发。"""
        monkeypatch.setattr(
            "app.services.execution.actions.llm.ChatOpenAI",
            _patch_chat(_degraded_message()),
        )
        for _ in range(2):
            await _action(
                error_notify_channel="both",
                error_notify_degraded=True,
                error_notify_cooldown_seconds=0,
            ).execute()
        assert len(_mock_channels["push"]) == 2

    @pytest.mark.asyncio(loop_scope="session")
    async def test_notify_exception_does_not_change_result(
        self, _mock_channels, monkeypatch
    ):
        """通知通道抛异常时 ActionResult / 输出变量完全不变。"""

        async def boom(*args, **kwargs):
            raise RuntimeError("通知服务不可用")

        monkeypatch.setattr(error_notify, "publish_notify", boom)
        monkeypatch.setattr(error_notify.push_msg, "send", boom)
        monkeypatch.setattr(
            "app.services.execution.actions.llm.ChatOpenAI",
            _patch_chat(_degraded_message()),
        )
        action = _action(
            error_notify_channel="both",
            error_notify_degraded=True,
            output_vars=["answer"],
        )
        result = await action.execute()

        assert result.success
        assert result.error is None
        assert result.data.content == "备用模型的回复"
        assert action.variables["answer"] == "备用模型的回复"

    @pytest.mark.asyncio(loop_scope="session")
    async def test_content_scrubs_secrets(self, _mock_channels, monkeypatch):
        """错误里的 sk- 密钥不得进任何通道的标题或正文。"""
        exc = Exception(f"invalid api key: {SECRET}; Bearer abcdefgh12345678")
        monkeypatch.setattr(
            "app.services.execution.actions.llm.ChatOpenAI",
            _patch_chat(exc),
        )
        result = await _action(error_notify_channel="both").execute()

        assert not result.success
        assert len(_mock_channels["push"]) == 1
        assert len(_mock_channels["inbox"]) == 1
        for call in (*_mock_channels["push"], *_mock_channels["inbox"]):
            assert SECRET not in call["title"]
            assert SECRET not in call["content"]
            assert "abcdefgh12345678" not in call["content"]
        # params.api_key 也不能被拼进模型链
        assert SECRET not in _mock_channels["push"][0]["content"]
