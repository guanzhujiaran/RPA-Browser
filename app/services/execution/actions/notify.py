"""通知操作 —— 站内系统通知 + 外部推送（双通道）

设计见 ``docs/通知动作与运行告警计划书.md``：

- 本动作只负责「发通知」这一**通用机制**，什么时候该发由动作 JSON 的 ``if_else`` 决定；
- 两个通道与工作流运行通知同一套语义：
  1. 站内系统通知 ``publish_notify``（be-message ``msg_notify``，无需用户配置，
     只受用户「接收系统通知」开关约束）；
  2. 外部推送 ``push_msg.send``（优先动作自带 ``push_config``，其次用户
     ``NotificationConfig``，都没有时回落部署级 ``MESSAGE_CONFIG``；
     ``push_enabled`` / 免打扰由 be-message 投递侧统一拦截）；
- **弱依赖**：任一通道异常只记 warning，动作仍返回成功，绝不断工作流；
- **去重**：进程内按 ``(mid, dedupe_key)`` 记忆投递记录，默认按服务时区自然日去重，
  避免「循环里每轮都发一条」把用户刷屏（通知本身幂等，最坏多一条）。
"""

from __future__ import annotations

import time
from datetime import datetime

from bili_common.models.notify import NotifyLevelEnum
from bili_common.models.push import PushChannelConfig
from loguru import logger

from app.config import settings
from app.models.database.workflow.models import BuiltinActionType
from app.models.execution.action_params import NotifyParams
from app.models.execution.action_result_models import NotifyResult
from app.services.RPA_browser.browser import BrowserService
from app.services.execution.actions.base import (
    ActionResult,
    BaseAction,
    register_action_class,
)
from app.services.message import push_msg
from app.services.mq.rpc_notify import publish_notify
from app.utils.depends.session_manager import DatabaseSessionManager

#: 去重表：(mid, dedupe_key) -> 投递日期（服务时区自然日；非按天去重时为 ""）
_DEDUPE: dict[tuple[str, str], str] = {}

#: 通知级别 → 外部推送主题（[i] 信息 / [w] 警告 / [f] 失败）
_LEVEL_SUBJECT: dict[NotifyLevelEnum, str] = {
    NotifyLevelEnum.NORMAL: push_msg.PushSubject.INFO,
    NotifyLevelEnum.IMPORTANT: push_msg.PushSubject.WARNING,
    NotifyLevelEnum.URGENT: push_msg.PushSubject.FAILURE,
}

#: 判定动作自带 push_config 是否真的配置了渠道：只看各渠道的凭据/地址字段，
#: 忽略模板、优先级等在「空配置」时也会带默认值的展示型字段。
_PUSH_CHANNEL_FIELDS: tuple[str, ...] = (
    "bark_push",
    "dd_bot_token",
    "fskey",
    "gobot_url",
    "gobot_token",
    "gotify_url",
    "gotify_token",
    "igot_push_key",
    "push_key",
    "deer_key",
    "chat_url",
    "chat_token",
    "push_plus_token",
    "we_plus_bot_token",
    "qmsg_key",
    "qywx_am",
    "qywx_key",
    "tg_bot_token",
    "aibotk_key",
    "smtp_server",
    "pushme_key",
    "chronocat_token",
    "webhook_url",
    "ntfy_topic",
    "wxpusher_app_token",
)


def has_push_channel(config) -> bool:
    """动作自带的 push_config 是否至少配置了一个渠道凭据。"""
    return any(
        str(getattr(config, name, "") or "").strip()
        for name in _PUSH_CHANNEL_FIELDS
    )


def _today() -> str:
    """服务时区（settings.app_timezone）的当前自然日，用于按天去重。"""
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo(settings.app_timezone)).strftime("%Y-%m-%d")
    except Exception:  # noqa: BLE001 - 时区不可用时不阻塞通知
        return datetime.now().strftime("%Y-%m-%d")


def _dedupe_bucket(once_per_day: bool) -> str:
    """去重窗口标识：按天去重取日期，否则固定空串（进程内只发一次）。"""
    return _today() if once_per_day else ""


def reset_dedupe() -> None:
    """清空去重表（测试 / 手动重发用）。"""
    _DEDUPE.clear()


async def deliver_notification(
    *,
    mid: int | str,
    title: str,
    content: str = "",
    level: NotifyLevelEnum = NotifyLevelEnum.NORMAL,
    channel: str = "both",
    jump_url: str | None = None,
    dedupe_key: str | None = None,
    once_per_day: bool = True,
    push_config: PushChannelConfig | None = None,
) -> NotifyResult:
    """唯一的通知投递出口：站内系统通知 + 外部推送（弱依赖、按 key 去重）

    供 ``notify`` 动作与 ``print(notify=True)`` 共用，保证所有提醒走同一套
    渠道优先级与去重语义；业务层只决定「何时发、发什么」，不碰投递细节。
    """
    mid = str(mid)
    title = (title or "").strip()
    if not title:
        title = "工作流提醒"

    key = (dedupe_key or title).strip()
    bucket = _dedupe_bucket(once_per_day)
    if (mid, key) in _DEDUPE and _DEDUPE[(mid, key)] == bucket:
        logger.info(
            f"[Notify] 命中去重，跳过发送: mid={mid}, key={key}, "
            f"window={'按天' if once_per_day else '进程内'}"
        )
        return NotifyResult(deduped=True)

    inbox_sent = False
    push_sent = False

    # ── 通道一：外部推送 ──
    # 配置优先级：动作自带 push_config（显式指定） > per-user NotificationConfig
    #              > 全局 MESSAGE_CONFIG（兜底） > 跳过。
    # 动作显式给了 push_config 但渠道为空（工作流变量未赋值）时**不回落**：
    # 那代表调用方明确要求「不推送」，避免半配置把消息发到错误渠道。
    if channel in ("both", "push"):
        try:
            config = push_config
            if config is not None:
                if has_push_channel(config):
                    logger.info(f"[Notify] 使用动作自带推送配置: mid={mid}")
                else:
                    logger.info(
                        f"[Notify] 动作自带推送配置为空（工作流未赋值），"
                        f"跳过外部推送: mid={mid}"
                    )
                    config = None
            else:
                async with DatabaseSessionManager.async_session() as session:
                    config = await BrowserService(
                        int(mid)
                    ).get_notification_config(session)
                if config is None:
                    # 生产库 notificationconfig 可能整表为空（用户从未配置），
                    # 此时用部署级的全局推送渠道兜底，保证告警能发出去。
                    global_config = settings.message_config
                    if has_push_channel(global_config):
                        config = global_config
                        logger.info(
                            f"[Notify] 无 per-user 通知配置，"
                            f"回落全局 MESSAGE_CONFIG: mid={mid}"
                        )
            if config:
                await push_msg.send(
                    title=title,
                    content=content or "",
                    conf=config,
                    subject=_LEVEL_SUBJECT.get(level, push_msg.PushSubject.INFO),
                    mid=int(mid),
                )
                push_sent = True
            else:
                logger.info(f"[Notify] 未配置外部推送渠道，跳过: mid={mid}")
        except Exception as exc:  # noqa: BLE001 - 通知失败绝不影响业务
            logger.warning(f"[Notify] 外部推送异常: mid={mid}, error={exc}")

    # ── 通道二：站内系统通知（无需配置；弱依赖静默降级）──
    if channel in ("both", "inbox"):
        try:
            inbox_sent = bool(
                await publish_notify(
                    mid,
                    title,
                    content or "",
                    level=level,
                    jump_url=jump_url,
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[Notify] 站内通知异常: mid={mid}, error={exc}")

    # 至少一个通道成功才记去重；全失败时保留后续重试的机会
    if inbox_sent or push_sent:
        _DEDUPE[(mid, key)] = bucket

    logger.info(
        f"[Notify] 通知已处理: mid={mid}, level={level.value}, "
        f"inbox={inbox_sent}, push={push_sent}, key={key}"
    )
    return NotifyResult(
        deduped=False, inbox_sent=inbox_sent, push_sent=push_sent
    )


class NotifyAction(BaseAction[NotifyParams]):
    """发送通知（站内系统通知 + 外部推送）"""

    action_id: BuiltinActionType = BuiltinActionType.NOTIFY
    action_type: BuiltinActionType = BuiltinActionType.NOTIFY
    params: NotifyParams

    async def _execute(self) -> ActionResult[NotifyResult]:
        start_time = time.time()

        valid, error_msg, p = self.validate_params_with_model(self.params)
        if not valid or not p:
            return ActionResult(
                success=False,
                error=error_msg,
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )

        if not (p.title or "").strip():
            return ActionResult(
                success=False,
                error="通知标题不能为空",
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )

        data = await deliver_notification(
            mid=self.mid,
            title=p.title,
            content=p.content,
            level=p.level,
            channel=p.channel,
            jump_url=p.jump_url,
            dedupe_key=p.dedupe_key,
            once_per_day=p.once_per_day,
            push_config=p.push_config,
        )
        return ActionResult(
            success=True,
            data=data,
            execution_time=time.time() - start_time,
            action_id=self.metadata.id,
            action_name=self.metadata.name,
        )


register_action_class(NotifyAction)
