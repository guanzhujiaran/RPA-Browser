"""审核 / 治理状态变更 → 站内通知统一入口（2.71.0）。

背景：RPA 侧存在多条「管理端审核 / 状态流转」链路（认证、审批单、用户封禁、反馈、
内容下架封禁），但历史上只有内容下架封禁会通知作者。本模块把「状态变更 → 站内通知」
收敛为一个入口，供各管理端服务调用，保证：

1. **文案统一**：`{subject}{结果}` + 资源 ID + 详情；
2. **可追溯**：站内系统通知（`msg_notify`），带跳转地址；
3. **幂等可控**：有资源 ID 时标题含 `#id`（同一资源同一结果重复操作自动去重）；
   账号级通知（封禁 / 解封）标题追加时间，保证每次处置都能送达
   （be-message 幂等键为 `(target_value, title)`）；
4. **弱依赖**：RPC 未连接 / 超时一律返回 False 并告警，绝不阻塞管理端主流程。

注意责任边界：审核动作发生在 be-message 的（`review_resource` / `hide_resource` RPC），
通知由 be-message 侧发出，本模块**不重复发**；本模块只服务 RPA 管理端直接改状态的链路。
"""

from __future__ import annotations

from datetime import datetime

from bili_common.models import StrEnumAutoDoc
from bili_common.models.notify import NotifyLevelEnum
from loguru import logger

from app.services.mq.rpc_notify import publish_notify


class AuditNoticeOutcome(StrEnumAutoDoc):
    """治理 / 审核结果（决定通知标题与默认等级）。"""

    APPROVED = "approved"
    REJECTED = "rejected"
    HIDDEN = "hidden"
    RESTORED = "restored"
    VERIFIED = "verified"
    REVOKED = "revoked"
    BANNED = "banned"
    LIFTED = "lifted"
    HANDLED = "handled"


# 结果 → 标题后缀（统一措辞，避免各调用方自造文案）
_OUTCOME_LABEL: dict[AuditNoticeOutcome, str] = {
    AuditNoticeOutcome.APPROVED: "已通过审核",
    AuditNoticeOutcome.REJECTED: "未通过审核",
    AuditNoticeOutcome.HIDDEN: "已下架",
    AuditNoticeOutcome.RESTORED: "已恢复",
    AuditNoticeOutcome.VERIFIED: "已获得官方认证",
    AuditNoticeOutcome.REVOKED: "官方认证已被撤销",
    AuditNoticeOutcome.BANNED: "已被封禁",
    AuditNoticeOutcome.LIFTED: "已解封",
    AuditNoticeOutcome.HANDLED: "已处理",
}

# 负面结果统一用 IMPORTANT，正面结果用 NORMAL
_NEGATIVE_OUTCOMES: frozenset[AuditNoticeOutcome] = frozenset(
    {
        AuditNoticeOutcome.REJECTED,
        AuditNoticeOutcome.HIDDEN,
        AuditNoticeOutcome.BANNED,
        AuditNoticeOutcome.REVOKED,
    }
)


async def notify_audit_result(
    *,
    mid: int | str,
    subject: str,
    outcome: AuditNoticeOutcome,
    detail: str = "",
    resource_id: int | str | None = None,
    jump_url: str | None = None,
    level: NotifyLevelEnum | None = None,
) -> bool:
    """给被处理的用户发一条站内通知（弱依赖）。

    Args:
        mid: 接收人 mid。
        subject: 对象名称，如「动作」「工作流」「审批单」「账号」「反馈」。
        outcome: 状态变更结果。
        detail: 补充说明（封禁原因 / 审批意见 / 处理备注等），写入正文。
        resource_id: 资源主键；有值时写进标题用于去重与定位。
        jump_url: 站内跳转地址（前端路由串）。
        level: 覆盖默认通知等级（默认：负面结果 IMPORTANT，其余 NORMAL）。

    Returns:
        bool: 通知是否发送成功（RPC 未连接 / 超时时为 False，不抛异常）。
    """
    label = _OUTCOME_LABEL[outcome]
    title = f"{subject}{label}"
    if resource_id is not None:
        title = f"{title}（#{resource_id}）"
    else:
        # 账号级通知无资源 ID：追加时间，避免 (target_value, title) 幂等把
        # 「封禁 → 解封 → 再封禁」的后续通知吞掉
        title = f"{title} · {datetime.now():%Y-%m-%d %H:%M:%S}"

    lines = [f"您的{subject}{label}。"]
    if detail.strip():
        lines.append(detail.strip())

    try:
        return await publish_notify(
            mid=mid,
            title=title,
            content="\n".join(lines),
            level=level
            or (
                NotifyLevelEnum.IMPORTANT
                if outcome in _NEGATIVE_OUTCOMES
                else NotifyLevelEnum.NORMAL
            ),
            jump_url=jump_url,
        )
    except Exception as e:  # 双保险：publish_notify 本身已吞异常
        logger.warning(f"审核结果站内通知发送失败（弱依赖）: mid={mid} title={title} err={e}")
        return False


__all__ = ["AuditNoticeOutcome", "notify_audit_result"]
