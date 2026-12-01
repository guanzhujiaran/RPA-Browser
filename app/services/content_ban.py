"""内容治理服务：管理端对动作 / 工作流的下架封禁与解封。

对应计划书：``docs/rpa-内容下架封禁计划书.md``

设计要点：

- **封禁 = 三件事**：``is_banned=True``（治理状态，作者不可自行清除）、
  ``is_public=False``（社区下架）、``is_enabled=False``（禁止执行 / 调度）；
- **解封只恢复启用**，不自动恢复公开——重新公开仍需作者自行走发布审批
  （避免违规内容解封后立刻回到社区广场）；
- **站内通知是弱依赖**：RPC 未连接 / 超时只告警，不影响封禁落库；
- 不新增历史表：操作留痕走 ``admin_audit_log``（controller 侧 ``log_admin_action``）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from loguru import logger
from sqlmodel import select

from bili_common.models.notify import NotifyLevelEnum

from app.models.database.workflow.models import CompositeActionModel, UserWorkflow
from app.models.execution.action_params import normalize_composite_action_id
from app.services.execution.workflow_scheduler import (
    remove_workflow_job,
    sync_workflow_job,
)
from app.services.mq.rpc_notify import publish_notify
from app.utils.depends.session_manager import DatabaseSessionManager

#: 作者侧资源管理页（通知跳转目标，无精确到单条资源的深链）
_ACTION_PAGE_URL = "/app/rpa-browser/actions"
_WORKFLOW_PAGE_URL = "/app/rpa-browser/workflows"


@dataclass(slots=True, frozen=True)
class ContentBanOutcome:
    """一次封禁 / 解封的结果快照（供 controller 组装响应，避免裸 dict）"""

    mid: str
    name: str
    is_banned: bool
    is_enabled: bool
    is_public: bool
    ban_reason: str
    banned_at: datetime | None
    banned_by: str | None
    notified: bool


def _now_suffix() -> str:
    """通知标题的时间后缀。

    be-message 侧按 ``(target_value, title)`` 幂等：不带时间时
    「解封后又封禁」会与上一次封禁标题相同而被静默丢弃。
    """
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _ban_content(
    *,
    target_label: str,
    name: str,
    target_id: int,
    reason: str,
    impact: str,
) -> str:
    """封禁通知正文（动作 / 工作流共用骨架）"""
    return "\n".join(
        [
            f"{target_label}：{name}（{target_id}）",
            "处理结果：已下架封禁",
            f"原因：{reason}",
            f"影响：{impact}",
            "如需申诉，请在「反馈」中提供上述 ID，管理员将复核处理。",
        ]
    )


def _unban_content(
    *,
    target_label: str,
    name: str,
    target_id: int,
    reason: str,
    tail: str,
) -> str:
    """解封通知正文（动作 / 工作流共用骨架）"""
    return "\n".join(
        [
            f"{target_label}：{name}（{target_id}）",
            "处理结果：已解除封禁",
            f"说明：{reason or '无'}",
            f"当前状态：{tail}",
        ]
    )


async def _notify_author(
    mid: str,
    title: str,
    content: str,
    jump_url: str,
) -> bool:
    """向作者发一条站内系统通知（弱依赖，失败只告警）"""
    try:
        return await publish_notify(
            mid,
            title,
            content,
            level=NotifyLevelEnum.IMPORTANT,
            jump_url=jump_url,
        )
    except Exception as exc:  # noqa: BLE001 - 通知链路绝不向上抛
        logger.warning(f"[content_ban] 站内通知异常: mid={mid}, title={title}, {exc}")
        return False


def _apply_ban(
    model: CompositeActionModel | UserWorkflow,
    operator_mid: int,
    reason: str,
) -> None:
    """把封禁状态写到模型上（动作 / 工作流同构）"""
    model.is_banned = True
    model.ban_reason = reason
    model.banned_at = datetime.now()
    model.banned_by = str(operator_mid)
    model.is_public = False
    model.is_enabled = False
    model.updated_at = datetime.now()


def _apply_unban(model: CompositeActionModel | UserWorkflow) -> None:
    """清除封禁状态并恢复启用（动作 / 工作流同构）"""
    model.is_banned = False
    model.ban_reason = ""
    model.banned_at = None
    model.banned_by = None
    model.is_enabled = True
    model.updated_at = datetime.now()


class ContentBanService:
    """动作 / 工作流的下架封禁与解封"""

    # ═══════════════ 动作 ═══════════════

    async def ban_action(
        self,
        action_id: int,
        operator_mid: int,
        reason: str,
        notify: bool = True,
    ) -> ContentBanOutcome | None:
        """封禁动作（已封禁时幂等返回，不重复发通知）"""
        normalized_id = normalize_composite_action_id(action_id)
        async with DatabaseSessionManager.async_session() as session:
            result = await session.exec(
                select(CompositeActionModel).where(
                    CompositeActionModel.action_id == normalized_id
                )
            )
            model = result.first()
            if model is None:
                return None
            already_banned = model.is_banned
            _apply_ban(model, operator_mid, reason)
            await session.commit()
            await session.refresh(model)

        notified = False
        if notify and not already_banned:
            notified = await _notify_author(
                model.mid,
                f"动作已下架: {model.name} (#{model.action_id}, {_now_suffix()})",
                _ban_content(
                    target_label="动作",
                    name=model.name,
                    target_id=model.action_id,
                    reason=reason,
                    impact=(
                        "社区不再展示该动作，作者与引用方均无法执行；"
                        "引用该动作的工作流运行会被前置校验拒绝。"
                    ),
                ),
                _ACTION_PAGE_URL,
            )

        return ContentBanOutcome(
            mid=model.mid,
            name=model.name,
            is_banned=model.is_banned,
            is_enabled=model.is_enabled,
            is_public=model.is_public,
            ban_reason=model.ban_reason,
            banned_at=model.banned_at,
            banned_by=model.banned_by,
            notified=notified,
        )

    async def unban_action(
        self,
        action_id: int,
        operator_mid: int,
        reason: str = "",
        notify: bool = True,
    ) -> ContentBanOutcome | None:
        """解除动作封禁（未封禁时幂等返回，不重复发通知）"""
        normalized_id = normalize_composite_action_id(action_id)
        async with DatabaseSessionManager.async_session() as session:
            result = await session.exec(
                select(CompositeActionModel).where(
                    CompositeActionModel.action_id == normalized_id
                )
            )
            model = result.first()
            if model is None:
                return None
            was_banned = model.is_banned
            _apply_unban(model)
            await session.commit()
            await session.refresh(model)

        notified = False
        if notify and was_banned:
            notified = await _notify_author(
                model.mid,
                f"动作已恢复: {model.name} (#{model.action_id}, {_now_suffix()})",
                _unban_content(
                    target_label="动作",
                    name=model.name,
                    target_id=model.action_id,
                    reason=reason,
                    tail="已恢复启用；公开可见需重新提交发布审批。",
                ),
                _ACTION_PAGE_URL,
            )

        return ContentBanOutcome(
            mid=model.mid,
            name=model.name,
            is_banned=model.is_banned,
            is_enabled=model.is_enabled,
            is_public=model.is_public,
            ban_reason=model.ban_reason,
            banned_at=model.banned_at,
            banned_by=model.banned_by,
            notified=notified,
        )

    # ═══════════════ 工作流 ═══════════════

    async def ban_workflow(
        self,
        workflow_id: int,
        operator_mid: int,
        reason: str,
        notify: bool = True,
    ) -> ContentBanOutcome | None:
        """封禁工作流（先摘定时任务，避免封禁后仍被 cron 拉起）"""
        async with DatabaseSessionManager.async_session() as session:
            result = await session.exec(
                select(UserWorkflow).where(
                    UserWorkflow.workflow_id == int(workflow_id)
                )
            )
            model = result.first()
            if model is None:
                return None
            already_banned = model.is_banned
            _apply_ban(model, operator_mid, reason)
            await session.commit()
            await session.refresh(model)

        # 调度任务按 is_enabled 注册，这里显式摘除，保证封禁立即生效（不必等重启）
        remove_workflow_job(model.workflow_id)

        notified = False
        if notify and not already_banned:
            notified = await _notify_author(
                model.mid,
                f"工作流已下架: {model.name} (#{model.workflow_id}, {_now_suffix()})",
                _ban_content(
                    target_label="工作流",
                    name=model.name,
                    target_id=model.workflow_id,
                    reason=reason,
                    impact="定时任务已停止，手动运行会被拒绝；社区不再展示该工作流。",
                ),
                _WORKFLOW_PAGE_URL,
            )

        return ContentBanOutcome(
            mid=model.mid,
            name=model.name,
            is_banned=model.is_banned,
            is_enabled=model.is_enabled,
            is_public=model.is_public,
            ban_reason=model.ban_reason,
            banned_at=model.banned_at,
            banned_by=model.banned_by,
            notified=notified,
        )

    async def unban_workflow(
        self,
        workflow_id: int,
        operator_mid: int,
        reason: str = "",
        notify: bool = True,
    ) -> ContentBanOutcome | None:
        """解除工作流封禁（按 cron 重新注册定时任务）"""
        async with DatabaseSessionManager.async_session() as session:
            result = await session.exec(
                select(UserWorkflow).where(
                    UserWorkflow.workflow_id == int(workflow_id)
                )
            )
            model = result.first()
            if model is None:
                return None
            was_banned = model.is_banned
            _apply_unban(model)
            await session.commit()
            await session.refresh(model)

        await sync_workflow_job(model)

        notified = False
        if notify and was_banned:
            notified = await _notify_author(
                model.mid,
                f"工作流已恢复: {model.name} (#{model.workflow_id}, {_now_suffix()})",
                _unban_content(
                    target_label="工作流",
                    name=model.name,
                    target_id=model.workflow_id,
                    reason=reason,
                    tail="已恢复启用；公开可见需重新提交发布审批。",
                ),
                _WORKFLOW_PAGE_URL,
            )

        return ContentBanOutcome(
            mid=model.mid,
            name=model.name,
            is_banned=model.is_banned,
            is_enabled=model.is_enabled,
            is_public=model.is_public,
            ban_reason=model.ban_reason,
            banned_at=model.banned_at,
            banned_by=model.banned_by,
            notified=notified,
        )


content_ban_svc = ContentBanService()

__all__ = ["ContentBanOutcome", "ContentBanService", "content_ban_svc"]
