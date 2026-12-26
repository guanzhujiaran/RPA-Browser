"""
测试打印参数操作（调试用）
PrintAction 不依赖浏览器，仅打印变量替换后的内容，不执行实际操作
"""

import pytest

from app.models.execution.action_params import PrintParams


class TestPrintAction:
    """打印参数操作测试"""

    @pytest.mark.asyncio(loop_scope="session")
    async def test_print_message(self):
        """测试打印消息内容"""
        from app.services.execution.actions.debug import PrintAction

        action = PrintAction.new_action(
            mid=1,
            page=None,
            variables={"test": True},
            params=PrintParams(message="hello world"),
        )

        result = await action.execute()
        assert result.success
        assert result.data.message == "hello world"
        assert result.error is None

    @pytest.mark.asyncio(loop_scope="session")
    async def test_print_empty_message(self):
        """测试空消息（默认值）"""
        from app.services.execution.actions.debug import PrintAction

        action = PrintAction.new_action(
            mid=1,
            page=None,
            variables={},
            params=PrintParams(),
        )

        result = await action.execute()
        assert result.success
        assert result.data.message == ""

    @pytest.mark.asyncio(loop_scope="session")
    async def test_print_long_message_not_rejected(self):
        """调试打印长文本不得因长度校验直接失败

        2026-11-06 那轮：模型把整段思维链当评论输出，`评论内容=` 调试打印
        因为超过 10000 字直接校验失败，掩盖了真正的问题。
        """
        from app.services.execution.actions.debug import PrintAction

        message = "长" * 20000
        action = PrintAction.new_action(
            mid=1,
            page=None,
            variables={},
            params=PrintParams(message=message),
        )

        result = await action.execute()
        assert result.success
        assert result.data.message == message

    @pytest.mark.asyncio(loop_scope="session")
    async def test_print_without_params(self):
        """测试无参数（params=None，使用默认值）"""
        from app.services.execution.actions.debug import PrintAction

        action = PrintAction.new_action(
            mid=1,
            page=None,
            variables={},
        )

        result = await action.execute()
        assert result.success
        assert result.data.message == ""

    @pytest.mark.asyncio(loop_scope="session")
    async def test_print_with_output_vars(self):
        """测试 output_vars 合并：message 应被赋值到指定变量"""
        from app.services.execution.actions.debug import PrintAction

        action = PrintAction.new_action(
            mid=1,
            page=None,
            variables={},
            params=PrintParams(message="debug content"),
            output_vars=["printed_msg"],
        )

        result = await action.execute()
        assert result.success
        # output_vars 按顺序取 data 的值
        assert result.variables.get("printed_msg") == "debug content"
        # last_output 始终是完整的 data
        assert result.variables.get("last_output") is not None

    @pytest.mark.asyncio(loop_scope="session")
    async def test_print_does_not_require_browser(self):
        """测试 PrintAction 不需要浏览器上下文（page=None 也能正常执行）"""
        from app.services.execution.actions.debug import PrintAction

        action = PrintAction.new_action(
            mid=1,
            page=None,
            variables={},
            params=PrintParams(message="no browser needed"),
        )

        result = await action.execute()
        assert result.success
        assert result.data.message == "no browser needed"

    @pytest.mark.asyncio(loop_scope="session")
    async def test_print_metadata(self):
        """测试 PrintAction 元数据注册正确"""
        from app.models.execution.action_params import (
            BuiltinActionType,
            BUILTIN_ACTION_PARAMS_MAP,
            BUILTIN_ACTION_RESULT_MAP,
        )
        from app.services.execution.actions.all_actions import BUILTIN_ACTION_MAP
        from app.services.execution.actions.debug import PrintAction

        # action_type 枚举
        assert BuiltinActionType.PRINT.value == "print"
        assert BuiltinActionType.PRINT.nameDisplay == "打印参数"

        # map 注册
        assert BUILTIN_ACTION_MAP.get("print") is PrintAction
        assert BUILTIN_ACTION_PARAMS_MAP.get("print") is PrintParams
        assert BuiltinActionType.PRINT.result_model.__name__ == "PrintResult"
        assert BuiltinActionType.PRINT.params_model is PrintParams

        # json_schema 含 message 字段
        schema = BuiltinActionType.PRINT.metadata.json_schema
        assert "message" in schema.get("properties", {})

    @pytest.mark.asyncio(loop_scope="session")
    async def test_print_notify_true_delivers_immediately(self, monkeypatch):
        """notify=True 时即时走统一投递出口；默认 False 只打印不推送"""
        from app.models.execution.action_result_models import NotifyResult
        from app.services.execution.actions import debug as debug_mod
        from app.services.execution.actions.debug import PrintAction

        calls: list[dict] = []

        async def fake_deliver(**kwargs):
            calls.append(kwargs)
            return NotifyResult(deduped=False, inbox_sent=True, push_sent=True)

        monkeypatch.setattr(debug_mod, "deliver_notification", fake_deliver)

        quiet = PrintAction.new_action(
            mid=1, page=None, variables={},
            params=PrintParams(message="普通日志"),
        )
        quiet_result = await quiet.execute()
        assert quiet_result.success and not quiet_result.data.notified
        assert not calls

        action = PrintAction.new_action(
            mid=1, page=None, variables={},
            params=PrintParams(
                message="未登录\n请扫码",
                notify=True,
                notify_title="B站未登录",
                notify_level=3,
                notify_dedupe_key="bili_not_logged_in",
                notify_once_per_day=True,
            ),
        )
        result = await action.execute()
        assert result.success and result.data.notified
        assert len(calls) == 1
        assert calls[0]["mid"] == 1
        assert calls[0]["title"] == "B站未登录"
        assert calls[0]["content"] == "未登录\n请扫码"
        assert calls[0]["level"].value == 3
        assert calls[0]["dedupe_key"] == "bili_not_logged_in"
        assert calls[0]["once_per_day"] is True
        assert "push_config" not in calls[0]

    @pytest.mark.asyncio(loop_scope="session")
    async def test_print_notify_default_title_and_dedupe(self, monkeypatch):
        """notify_title 留空时取消息首行，去重命中不算本次已推送"""
        from app.models.execution.action_result_models import NotifyResult
        from app.services.execution.actions import debug as debug_mod
        from app.services.execution.actions.debug import PrintAction

        calls: list[dict] = []

        async def fake_deliver(**kwargs):
            calls.append(kwargs)
            return NotifyResult(deduped=True)

        monkeypatch.setattr(debug_mod, "deliver_notification", fake_deliver)
        action = PrintAction.new_action(
            mid=1, page=None, variables={},
            params=PrintParams(message="第一行提醒\n第二行细节", notify=True),
        )
        result = await action.execute()
        assert result.success and not result.data.notified
        assert calls[0]["title"] == "第一行提醒"
        assert calls[0]["content"] == "第一行提醒\n第二行细节"
