"""工作流运行通知（开始 / 成功 / 失败 / 取消）

从 ``workflow_runner`` 拆出。双通道投递：

1. **外部推送**（PushMe / PushDeer / webhook 等）：只读用户的**全局**
   ``NotificationConfig``（不再按浏览器覆盖），未配置渠道时静默跳过；发送时携带
   ``mid``，由 be-message 投递侧统一按用户「外部推送总开关（push_enabled /
   免打扰时段）」拦截，本服务不再自行判断。
2. **站内系统通知**（be-message ``msg_notify``）：无需任何用户配置，仅受用户
   自身「接收系统通知」开关约束。

两条通道相互独立且均为弱依赖，任一失败只告警，绝不抛出打断执行。

是否投递由「通道 × 时机」2×2 矩阵决定（``notify_inbox_on_*`` / ``notify_push_on_*``，
见 ``app/models/workflow/notify_flags.py`` 与 docs/通知动作与运行告警计划书.md §E）：
``start`` 时机取「开始」列，其余（success / cancelled / failure）取「结束」列。
"""

from __future__ import annotations

from typing import Any

from loguru import logger

from app.config import settings
from app.models.database.workflow.models import UserWorkflow
from app.models.runtime.workflow_progress import render_loop_summaries
from app.models.workflow.notify_flags import NotifyChannel, NotifyChannelFlags
from app.services.RPA_browser.browser import BrowserService
from app.services.execution.actions.notify import has_push_channel
from app.services.message import push_msg
from app.services.mq.rpc_notify import publish_notify
from app.utils.depends.session_manager import DatabaseSessionManager

# 站内通知跳转地址（RPA 工作流管理页；无精确到单次运行的深链）
_WORKFLOW_PAGE_URL = "/app/rpa-browser/workflows"


def _run_notify_content(
    workflow: UserWorkflow,
    browser_id: int | None,
    run_id: str,
    *,
    summary: dict[str, Any] | None = None,
    error_message: str | None = None,
    duration_ms: float | None = None,
) -> str:
    """组装工作流运行通知正文（开始/结束共用主体，结束附结果）"""
    lines = [
        f"工作流：{workflow.name}（{workflow.workflow_id}）",
        f"触发方式：{workflow.trigger_type}",
        f"目标浏览器：{browser_id}",
        f"运行记录：{run_id}",
    ]
    if summary is not None:
        # 只给可数结果，不下「成功/失败」结论：有资源记录时按成功资源数
        # 报成功循环轮次，纯步骤工作流按成功步骤数报步骤。
        resource_total = int(summary.get("resource_total", 0) or 0)
        if resource_total > 0:
            lines.append(
                f"处理结果：成功循环 {summary.get('resource_success', 0)} 轮"
                f"（共 {resource_total} 条资源，跳过 {summary.get('resource_skipped', 0)}）"
            )
        else:
            total_steps = int(summary.get("total", 0) or 0)
            success_steps = int(summary.get("success", 0) or 0)
            if total_steps <= 0:
                lines.append("执行步骤：未执行任何步骤")
            elif success_steps == total_steps:
                lines.append(f"执行步骤：成功 {total_steps} 步")
            else:
                lines.append(f"执行步骤：成功 {success_steps}/{total_steps} 步")
    if duration_ms is not None:
        lines.append(f"耗时：{duration_ms / 1000:.1f} 秒")
    if error_message:
        lines.append(f"详情：{error_message}")
    # 运行告警：被 on_error=continue 容忍的失败（不改变结论，但可能已降级执行）
    tolerated = int(summary.get("tolerated", 0)) if summary else 0
    if tolerated > 0:
        lines.append(f"运行告警：{tolerated} 个步骤失败但已容错继续")
        # 循环维度：上面的「成功/失败/共 N 步」只数顶层步骤（循环整体算 1 步），
        # 看不见体内成败，补一行聚合（见 docs/通知动作与运行告警计划书.md §D4）
        loop_text = render_loop_summaries(
            (summary or {}).get("loop_summaries") or []
        )
        if loop_text:
            lines.append(f"循环统计：{loop_text}")
        for sample in (summary or {}).get("tolerated_samples") or []:
            lines.append(f"  - {sample}")
        lines.append("提示：这类失败不影响本次结果统计，但可能已降级执行，请检查相关配置。")
    return "\n".join(lines)


async def _notify_run(
    workflow: UserWorkflow,
    mid: int,
    browser_id: int | None,
    run_id: str,
    *,
    phase: str,
    summary: dict[str, Any] | None = None,
    error_message: str | None = None,
    duration_ms: float | None = None,
) -> bool:
    """工作流运行通知（开始 / 结束 / 停止），双通道按开关投递。

    结束态不再区分成功/失败：标题统一「工作流执行完成」，正文只给可数结果。

    标题携带 ``run_id`` 后缀：站内通知在 be-message 侧按 ``(target_value, title)``
    幂等判重，带上运行唯一标识才能区分不同运行、不被误吞。

    Returns:
        True 表示**外部推送**已发出（用于标记 run 记录 notified；站内通知不计入）。
    """
    # 「通道 × 时机」矩阵：start 取「开始」列，终态取「结束」列；空集直接跳过
    channels = NotifyChannelFlags.from_model(workflow).channels(
        is_start=phase == "start"
    )
    if not channels:
        logger.debug(
            f"[WorkflowRunner] 通知开关全关，跳过: run={run_id}, phase={phase}"
        )
        return False

    external_sent = False
    try:
        if phase == "start":
            prefix, subject = "工作流开始执行", push_msg.PushSubject.INFO
        elif phase == "cancelled":
            prefix, subject = "工作流已停止", push_msg.PushSubject.INFO
        else:
            # 结束不再区分成功/失败：文案只给可数结果（见 _run_notify_content）
            prefix, subject = "工作流执行完成", push_msg.PushSubject.INFO
        title = f"{prefix}: {workflow.name} (#{run_id[:8]})"
        content = _run_notify_content(
            workflow,
            browser_id,
            run_id,
            summary=summary,
            error_message=error_message,
            duration_ms=duration_ms,
        )

        # 通道一：外部推送
        # 只读全局 NotificationConfig（browser_id=None），不再按浏览器覆盖；
        # 携带 mid，由 be-message 投递侧按用户「外部推送总开关」统一拦截。
        # per-user 为空也照发：push_msg.send(conf=None) 由 be-message 合并全局
        # MESSAGE_CONFIG（旧版在这里直接跳过，导致 notified 永远为 0）。
        if NotifyChannel.PUSH in channels:
            try:
                async with DatabaseSessionManager.async_session() as session:
                    config = await BrowserService(mid).get_notification_config(
                        session
                    )
                if config is None:
                    logger.info(
                        f"[WorkflowRunner] 用户未配置外部推送，交由 be-message 合并全局 "
                        f"MESSAGE_CONFIG: run={run_id}, mid={mid}"
                    )
                    if not has_push_channel(settings.message_config):
                        logger.warning(
                            f"[WorkflowRunner] 全局 MESSAGE_CONFIG 也无可用渠道，"
                            f"站外通知不会送达: run={run_id}, mid={mid}"
                        )
                else:
                    logger.debug(
                        f"[WorkflowRunner] 使用用户外部推送配置: run={run_id}, mid={mid}"
                    )
                await push_msg.send(
                    title=title,
                    content=content,
                    conf=config,
                    subject=subject,
                    mid=mid,
                )
                external_sent = True
            except Exception as exc:  # noqa: BLE001 - 通知失败绝不影响业务
                logger.warning(
                    f"[WorkflowRunner] 外部推送异常: run={run_id}, error={exc}"
                )

        # 通道二：站内系统通知（be-message，无需配置；弱依赖静默降级）
        if NotifyChannel.INBOX in channels:
            try:
                await publish_notify(
                    mid, title, content, jump_url=_WORKFLOW_PAGE_URL
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    f"[WorkflowRunner] 站内通知异常: run={run_id}, error={exc}"
                )
    except Exception as exc:  # noqa: BLE001 - 兜底，通知链路绝不向上抛
        logger.warning(f"[WorkflowRunner] 发送运行通知异常: run={run_id}, error={exc}")

    return external_sent
