"""RPA 资源 RPC 服务端（FastStream RabbitBroker，2.18.0 新增）。

RPA-Browser 作为 RPC 服务端，暴露 `get_resource_detail` 方法，供 be-message
（RPC 客户端）按 `message.rpa.rpc.get_resource_detail` 同步调用，获取 RPA
资源（action / workflow / plugin / browser）详情，随互动状态一并返回前端。

路由键前缀 `message.rpa.rpc` 见 `bili_common.rpc.base`；契约（方法名 / 参数 /
响应模型）见 `bili_common.rpc.rpa`。

消息处理流程（与 be-message 的 message.pptr.rpc 对齐）：
1. FastStream 接收 RabbitMQ 消息，自动把 body JSON validate 为 params_model
2. handler 返回 `StandardResponse{code, msg, data}`，FastStream 自动序列化发送到 reply_to
3. 异常在 RPC 边界由 `rpc_safe` 翻译成 `error_response` 回包，避免客户端超时

⚠️ 本模块刻意使用**普通 `RabbitBroker`（非 FastAPI 集成）**：
`RabbitBroker` 的 FD 配置没有 FastAPI 的 `get_dependent`，FastStream 会自动
「decode 消息体 → 注入单个 params 参数」，因此这里 `@broker.subscriber` 是正确写法。
反过来在 FastAPI 集成的 `RabbitRouter` 上必须用 `@router.subscriber`，否则 handler
会直接收到原始 `RabbitMessage`（详见 be-message-service/app/core/broker.py 的说明），
切勿把本模块改用 RabbitRouter 而不改装饰器。

生命周期：本模块定义 `broker`（RabbitBroker），由 main.py 的 lifespan 显式
`start()` / `stop()` 管理（RPA 非 FastStream FastAPI 应用，不走 include_router）。
"""

import logging

from faststream.rabbit import RabbitBroker
from loguru import logger
from sqlalchemy import func, select

from datetime import datetime

from bili_common.models.push import PushChannelConfig
from bili_common.models.response import (
    StandardResponse,
    error_response,
    success_response,
)
from bili_common.rpc.base import rpa_rpc_routing_key_for
from bili_common.rpc.rpa import (
    AttachTagParams,
    AttachTagResult,
    CreateTagParams,
    CreateTagResult,
    DetachTagParams,
    DetachTagResult,
    GetNotifyConfigParams,
    GetNotifyConfigResult,
    GetResourceDetailParams,
    GetResourceDetailResult,
    HideResourceParams,
    HideResourceResult,
    ListTagsByTargetParams,
    ListTagsByTargetResult,
    ListTagsParams,
    ListTagsResult,
    ResourceDetail,
    ReviewResourceParams,
    ReviewResourceResult,
    RpaRpcMethodName,
    TagItemRpc,
)
from bili_common.rpc.safe import rpc_safe

from app.config import settings
from app.models.database.admin.models import (
    ApprovalRequest,
    ResourceTag,
    ResourceTagRel,
)
from app.models.database.browser.info import UserBrowserInfo
from app.models.database.workflow.models import (
    CompositeActionModel,
    UserWorkflow,
)
from app.utils.depends.session_manager import DatabaseSessionManager
from app.utils.faststream_log import faststream_logger_kwargs
from app.services.approval_service import (
    can_transition,
    sync_visibility_on_transition,
)

# RPA RPC 服务端 broker（RabbitBroker，默认 exchange，routing_key 即队列名）
# 与 action_log_consumer 同理：逐消息 access 日志由 QuietFastStreamLogger 丢弃，
# 其它 FastStream 日志按原级别转 loguru。
broker = RabbitBroker(
    settings.rabbitmq_url,
    log_level=logging.INFO,
    **faststream_logger_kwargs(),
)


# ---------------------------------------------------------------------------
# 资源详情查询（按 bizType 分派）
# ---------------------------------------------------------------------------


async def _load_resource(biz_type: str, biz_id: str, session=None):
    """按 bizType + 资源业务 id 加载资源实体（None=类型不支持或资源不存在）。

    bizId 统一为雪花 int 的十进制字符串（RPC 透传），各资源按自己的业务键查询：
    - rpa_action → ``action_id``（雪花 int）
    - rpa_workflow → ``workflow_id``（雪花 int）
    - rpa_browser → ``browser_id``（雪花 int）
    - rpa_tag → 表主键 ``id``（bizId 为其十进制 id）

    可传入已有 ``session`` 复用（写事务场景，避免实例在另一 session 关闭后 detached）；
    不传则内部开一个只读 session。
    """
    try:
        numeric_id = int(biz_id)
    except (TypeError, ValueError):
        return None

    async def _query(s):
        if biz_type == "rpa_action":
            r = await s.exec(
                select(CompositeActionModel).where(
                    CompositeActionModel.action_id == numeric_id
                )
            )
            return r.first()
        if biz_type == "rpa_workflow":
            r = await s.exec(
                select(UserWorkflow).where(UserWorkflow.workflow_id == numeric_id)
            )
            return r.first()
        if biz_type == "rpa_browser":
            r = await s.exec(
                select(UserBrowserInfo).where(
                    UserBrowserInfo.browser_id == numeric_id
                )
            )
            return r.first()
        if biz_type == "rpa_tag":
            r = await s.exec(select(ResourceTag).where(ResourceTag.id == numeric_id))
            return r.first()
        return None

    if session is not None:
        return await _query(session)
    async with DatabaseSessionManager.async_session() as s:
        return await _query(s)


def _jump_url(biz_type: str, biz_id: str) -> str:
    """按 bizType 生成前端落地页跳转地址。"""
    if biz_type == "rpa_action":
        return "/app/rpa-browser/actions"
    if biz_type == "rpa_workflow":
        return "/app/rpa-browser/workflows"
    if biz_type == "rpa_browser":
        return f"/app/rpa-browser/stream/{biz_id}"
    if biz_type == "rpa_tag":
        return "/app/admin/rpa/tag"
    return ""


def _to_detail(biz_type: str, biz_id, resource) -> ResourceDetail:
    """把资源实体映射为通用 ResourceDetail。"""
    # ResourceDetail.bizId 统一为字符串（跨类型 + 避免前端大整数精度丢失）
    biz_id_str = str(biz_id)
    if resource is None:
        return ResourceDetail(bizType=biz_type, bizId=biz_id_str)
    # action / workflow / plugin 走 CommunityResourceBase（name + original_mid）
    name = getattr(resource, "name", None) or ""
    author = getattr(resource, "original_mid", None) or getattr(resource, "mid", None)
    # browser 用 custom_name，作者取 mid
    if biz_type == "rpa_browser":
        name = (
            getattr(resource, "custom_name", None)
            or getattr(resource, "name", None)
            or ""
        )
        author = getattr(resource, "mid", None)
    # tag 无 original_mid/mid，作者取 created_by（供 be-message 驳回通知）
    if biz_type == "rpa_tag":
        author = getattr(resource, "created_by", None)
    return ResourceDetail(
        bizType=biz_type,
        bizId=biz_id_str,
        name=name,
        authorMid=str(author) if author is not None else None,
        jumpUrl=_jump_url(biz_type, biz_id_str),
    )


# ---------------------------------------------------------------------------
# RPC handler
# ---------------------------------------------------------------------------


@broker.subscriber(rpa_rpc_routing_key_for(RpaRpcMethodName.GET_RESOURCE_DETAIL))
@rpc_safe
async def rpc_get_resource_detail(
    params: GetResourceDetailParams,
) -> StandardResponse:
    """获取 RPA 资源详情（get_resource_detail）。

    Args:
        params: GetResourceDetailParams{bizType, bizId}

    Returns:
        StandardResponse data=GetResourceDetailResult{detail}
        资源不存在时 data.detail=None（弱依赖，不抛错）。
    """
    logger.info(
        f"[RpaRpcServer] 收到 get_resource_detail: bizType={params.bizType} bizId={params.bizId}"
    )
    resource = await _load_resource(params.bizType, params.bizId)
    detail = _to_detail(params.bizType, params.bizId, resource)
    return success_response(
        data=GetResourceDetailResult(detail=detail),
        msg="success" if resource is not None else "resource not found",
    )


@broker.subscriber(rpa_rpc_routing_key_for(RpaRpcMethodName.HIDE_RESOURCE))
@rpc_safe
async def rpc_hide_resource(
    params: HideResourceParams,
) -> StandardResponse:
    """举报处置：下架 RPA 本地资源（hide_resource，2.39.0）。

    Args:
        params: HideResourceParams{bizType, bizId, operatorMid, reason}

    说明：
        - lottery 归属 be-bilibili-crawler，本服务端不处理，返回 success=False；
        - rpa_action / rpa_workflow / rpa_plugin：置 ``is_public=False``，退出社区公开；
        - rpa_browser 为运行态浏览器实例（无 is_public 公开语义），不支持下架。

    Returns:
        StandardResponse data=HideResourceResult{success, message}
    """
    biz_type = params.bizType
    if biz_type not in ("rpa_action", "rpa_workflow"):
        return success_response(
            data=HideResourceResult(
                success=False,
                message=f"hide_resource 不处理类型 {biz_type}（lottery 归属 be-bilibili-crawler）",
            )
        )
    async with DatabaseSessionManager.async_session() as session:
        # 在当前写事务内按业务键加载（action_id / workflow_id），避免 detached
        resource = await _load_resource(biz_type, params.bizId, session)
        if resource is None:
            return success_response(
                data=HideResourceResult(success=False, message="资源不存在")
            )
        resource.is_public = False
        await session.commit()
    logger.info(
        f"[RpaRpcServer] hide_resource 已下架: bizType={biz_type} bizId={params.bizId} "
        f"operatorMid={params.operatorMid} reason={params.reason}"
    )
    return success_response(data=HideResourceResult(success=True))


# ---------------------------------------------------------------------------
# RPA 资源审核（review_resource）：把「发布到社区审批单」置通过/驳回
# ---------------------------------------------------------------------------

# bizType -> 审批单 resource_type（bizId 即资源业务 id，直接匹配审批单 resource_id）
_REVIEW_RESOURCE_TYPE: dict[str, str] = {
    "rpa_action": "action",
    "rpa_workflow": "workflow",
}


@broker.subscriber(rpa_rpc_routing_key_for(RpaRpcMethodName.REVIEW_RESOURCE))
@rpc_safe
async def rpc_review_resource(
    params: ReviewResourceParams,
) -> StandardResponse:
    """审核 RPA 资源：对其「发布到社区审批单(rpa_approval, action=publish)」置通过/驳回。

    Args:
        params: ReviewResourceParams{bizType, bizId, decision, operatorMid, note}

    说明：
        - 仅处理 rpa_action / rpa_workflow / rpa_tag；lottery / rpa_browser 不处理。
        - bizId 为资源业务 id（action_id/workflow_id 雪花 int 的十进制字符串），匹配
          rpa_approval 中 (resource_type, resource_id=bizId, action=publish) 的最新一条审批单。
        - 按审批状态机流转（pending → approved/rejected、approved → rejected、
          rejected → approved），撤回/恢复时同步资源 is_public：
          驳回即下架、恢复即重新公开；重复同一决策按幂等成功处理。

    Returns:
        StandardResponse data=ReviewResourceResult{success, message, approvalId}
    """
    biz_type = params.bizType
    if params.decision not in ("approved", "rejected"):
        return success_response(
            data=ReviewResourceResult(
                success=False, message="decision 必须为 approved / rejected"
            )
        )
    # rpa_tag：标签不走 rpa_approval 发布审批单，直接置审核状态 + 上架时间
    if biz_type == "rpa_tag":
        try:
            tag_pk = int(params.bizId)
        except (TypeError, ValueError):
            return success_response(
                data=ReviewResourceResult(success=False, message="标签 bizId 不合法")
            )
        async with DatabaseSessionManager.async_session() as session:
            tag = (
                await session.exec(
                    select(ResourceTag).where(ResourceTag.id == tag_pk)
                )
            ).first()
            if tag is None:
                return success_response(
                    data=ReviewResourceResult(success=False, message="标签不存在")
                )
            tag.audit_status = "normal" if params.decision == "approved" else "rejected"
            tag.pub_time = datetime.now() if params.decision == "approved" else None
            await session.commit()
        logger.info(
            f"[RpaRpcServer] review_resource {params.decision}: bizType=rpa_tag "
            f"bizId={params.bizId} operatorMid={params.operatorMid}"
        )
        return success_response(data=ReviewResourceResult(success=True))
    resource_type = _REVIEW_RESOURCE_TYPE.get(biz_type)
    if resource_type is None:
        return success_response(
            data=ReviewResourceResult(
                success=False,
                message=f"review_resource 不处理类型 {biz_type}",
            )
        )
    # bizId 即资源业务 id（action_id / workflow_id），审批单 resource_id 直接存它
    biz_resource_id = params.bizId
    async with DatabaseSessionManager.async_session() as session:
        # 取该资源发布到社区的最新一条审批单（不限 pending，支持已通过后撤回）
        approval = (
            await session.exec(
                select(ApprovalRequest)
                .where(
                    ApprovalRequest.resource_type == resource_type,
                    ApprovalRequest.resource_id == biz_resource_id,
                    ApprovalRequest.action == "publish",
                )
                .order_by(ApprovalRequest.id.desc())
            )
        ).first()
        if approval is None:
            return success_response(
                data=ReviewResourceResult(
                    success=False,
                    message="未找到该资源的发布审批单",
                )
            )
        old_status = approval.status
        if old_status == params.decision:
            # 重复同一决策：幂等成功，避免审核重试把资源来回翻转
            return success_response(
                data=ReviewResourceResult(success=True, approvalId=approval.id)
            )
        if not can_transition(old_status, params.decision):
            return success_response(
                data=ReviewResourceResult(
                    success=False,
                    message=f"当前状态 {old_status} 不允许变更为 {params.decision}",
                )
            )
        approval.status = params.decision
        approval.reviewer_mid = params.operatorMid
        approval.review_note = params.note or approval.review_note
        approval.reviewed_at = datetime.now()
        # 撤回时下架、恢复时重新公开，与审批单状态同一事务提交
        await sync_visibility_on_transition(
            session, approval, old_status, params.decision
        )
        await session.commit()
        await session.refresh(approval)
    logger.info(
        f"[RpaRpcServer] review_resource {params.decision}: bizType={biz_type} "
        f"bizId={params.bizId} resource_id={biz_resource_id} approvalId={approval.id} "
        f"operatorMid={params.operatorMid}"
    )
    return success_response(
        data=ReviewResourceResult(success=True, approvalId=approval.id)
    )


# ---------------------------------------------------------------------------
# rpa_tag 全托管回调（2.49.0）：be-message 编排、RPA 落库
# ---------------------------------------------------------------------------


def _to_tag_item_rpc(t: ResourceTag) -> TagItemRpc:
    return TagItemRpc(
        id=t.id,
        name=t.name,
        color=t.color,
        createdBy=t.created_by,
        auditStatus=t.audit_status,
        pubTime=t.pub_time,
        createdAt=t.created_at,
    )


@broker.subscriber(rpa_rpc_routing_key_for(RpaRpcMethodName.CREATE_TAG))
@rpc_safe
async def rpc_create_tag(
    params: CreateTagParams,
) -> StandardResponse:
    """创建资源标签（create_tag）→ 落 `auditing`（be-message 编排）。"""
    async with DatabaseSessionManager.async_session() as session:
        name = (params.name or "").strip()
        if not name:
            return success_response(
                data=CreateTagResult(success=False, message="标签名不能为空")
            )
        existing = (
            await session.exec(select(ResourceTag).where(ResourceTag.name == name))
        ).first()
        if existing is not None:
            return success_response(
                data=CreateTagResult(success=False, message="标签名称已存在")
            )
        tag = ResourceTag(
            name=name,
            color=params.color or "#409EFF",
            created_by=params.createdMid,
            audit_status="auditing",
            pub_time=None,
        )
        session.add(tag)
        await session.commit()
        await session.refresh(tag)
    logger.info(
        f"[RpaRpcServer] create_tag: id={tag.id} name={name} createdMid={params.createdMid}"
    )
    return success_response(
        data=CreateTagResult(success=True, id=tag.id), msg="标签已提交，待审核"
    )


@broker.subscriber(rpa_rpc_routing_key_for(RpaRpcMethodName.ATTACH_TAG))
@rpc_safe
async def rpc_attach_tag(
    params: AttachTagParams,
) -> StandardResponse:
    """为资源关联标签（attach_tag）；仅可关联 `normal` 标签。"""
    async with DatabaseSessionManager.async_session() as session:
        tag = (
            await session.exec(
                select(ResourceTag).where(ResourceTag.id == params.tagId)
            )
        ).first()
        if tag is None:
            return success_response(
                data=AttachTagResult(success=False, message="标签不存在")
            )
        if tag.audit_status != "normal":
            return success_response(
                data=AttachTagResult(
                    success=False, message="该标签尚未审核通过，暂不可关联"
                )
            )
        existing = (
            await session.exec(
                select(ResourceTagRel).where(
                    (ResourceTagRel.tag_id == params.tagId)
                    & (ResourceTagRel.target_type == params.targetType)
                    & (ResourceTagRel.target_id == params.targetId)
                )
            )
        ).first()
        if existing is not None:
            return success_response(
                data=AttachTagResult(success=True, alreadyExist=True), msg="标签已关联"
            )
        rel = ResourceTagRel(
            tag_id=params.tagId,
            target_type=params.targetType,
            target_id=params.targetId,
            created_by=params.createdMid,
        )
        session.add(rel)
        await session.commit()
    logger.info(
        f"[RpaRpcServer] attach_tag: tagId={params.tagId} target={params.targetType}/{params.targetId}"
    )
    return success_response(data=AttachTagResult(success=True), msg="已关联标签")


@broker.subscriber(rpa_rpc_routing_key_for(RpaRpcMethodName.DETACH_TAG))
@rpc_safe
async def rpc_detach_tag(
    params: DetachTagParams,
) -> StandardResponse:
    """移除资源上的标签（detach_tag）。"""
    async with DatabaseSessionManager.async_session() as session:
        rel = (
            await session.exec(
                select(ResourceTagRel).where(
                    (ResourceTagRel.tag_id == params.tagId)
                    & (ResourceTagRel.target_type == params.targetType)
                    & (ResourceTagRel.target_id == params.targetId)
                )
            )
        ).first()
        if rel is None:
            return success_response(
                data=DetachTagResult(success=False, message="关联不存在")
            )
        await session.delete(rel)
        await session.commit()
    logger.info(
        f"[RpaRpcServer] detach_tag: tagId={params.tagId} target={params.targetType}/{params.targetId}"
    )
    return success_response(data=DetachTagResult(success=True), msg="已移除标签")


@broker.subscriber(rpa_rpc_routing_key_for(RpaRpcMethodName.LIST_TAGS))
@rpc_safe
async def rpc_list_tags(
    params: ListTagsParams,
) -> StandardResponse:
    """列出标签（list_tags）。`auditStatus` 为 None 时默认仅 `normal`；'all' 表示全部（管理端）。"""
    status_filter = (params.auditStatus or "normal").strip()
    page = max(params.page, 1)
    per_page = max(1, min(params.perPage, 200))
    async with DatabaseSessionManager.async_session() as session:
        base_stmt = select(ResourceTag)
        count_stmt = select(func.count()).select_from(ResourceTag)
        if status_filter != "all":
            base_stmt = base_stmt.where(ResourceTag.audit_status == status_filter)
            count_stmt = count_stmt.where(ResourceTag.audit_status == status_filter)
        total_row = (await session.exec(count_stmt)).first()
        total = int(total_row[0]) if total_row is not None else 0
        rows = (
            await session.exec(
                base_stmt.order_by(ResourceTag.id.desc())
                .offset((page - 1) * per_page)
                .limit(per_page)
            )
        ).all()
    return success_response(
        data=ListTagsResult(total=total, items=[_to_tag_item_rpc(t) for t in rows])
    )


@broker.subscriber(rpa_rpc_routing_key_for(RpaRpcMethodName.LIST_TAGS_BY_TARGET))
@rpc_safe
async def rpc_list_tags_by_target(
    params: ListTagsByTargetParams,
) -> StandardResponse:
    """查询某资源关联的标签（list_tags_by_target）；仅返回 `normal`。"""
    async with DatabaseSessionManager.async_session() as session:
        rows = (
            await session.exec(
                select(ResourceTag)
                .join(ResourceTagRel, ResourceTagRel.tag_id == ResourceTag.id)
                .where(
                    (ResourceTagRel.target_type == params.targetType)
                    & (ResourceTagRel.target_id == params.targetId)
                    & (ResourceTag.audit_status == "normal")
                )
            )
        ).all()
    return success_response(
        data=ListTagsByTargetResult(items=[_to_tag_item_rpc(t) for t in rows])
    )


# ---------------------------------------------------------------------------
# 用户外部推送渠道配置（2.62.0）：互动事件站外推送
# ---------------------------------------------------------------------------


@broker.subscriber(rpa_rpc_routing_key_for(RpaRpcMethodName.GET_NOTIFY_CONFIG))
@rpc_safe
async def rpc_get_notify_config(
    params: GetNotifyConfigParams,
) -> StandardResponse:
    """获取用户的外部推送渠道配置（get_notify_config，2.62.0）。

    be-message 在互动事件外推时调用：取该用户的**全局**通知配置
    （``rpa_notification_config``，browser_id=None），映射为 bili-common
    ``PushChannelConfig`` 返回；未配置渠道时 config=None（弱依赖，不抛错）。
    """
    from app.services.RPA_browser.browser.notification_service import (
        NotificationService,
    )

    async with DatabaseSessionManager.async_session() as session:
        row = await NotificationService.get_notification_config(
            str(params.mid), session, browser_id=None
        )
    # NotificationConfig 缺 push_plus_url 等字段、且多出 mid/id/browser_id，
    # PushChannelConfig 的 extra="ignore" 会忽略多余字段、缺字段走默认值。
    config = PushChannelConfig(**row.model_dump()) if row is not None else None
    return success_response(
        data=GetNotifyConfigResult(config=config),
        msg="success" if config is not None else "notify config not found",
    )


# ---------------------------------------------------------------------------
# 生命周期（供 main.py lifespan 调用）
# ---------------------------------------------------------------------------


async def start_rpc_server() -> None:
    """启动 RPA RPC 服务端（broker.start()）。"""
    await broker.start()
    logger.info("[RpaRpcServer] RPC 服务端已连接 RabbitMQ")


async def stop_rpc_server() -> None:
    """停止 RPA RPC 服务端。"""
    if broker.running:
        await broker.stop()
    logger.info("[RpaRpcServer] RPC 服务端已断开 RabbitMQ")


__all__ = [
    "broker",
    "start_rpc_server",
    "stop_rpc_server",
    "rpc_get_resource_detail",
    "rpc_hide_resource",
    "rpc_review_resource",
    "rpc_create_tag",
    "rpc_attach_tag",
    "rpc_detach_tag",
    "rpc_list_tags",
    "rpc_list_tags_by_target",
    "rpc_get_notify_config",
]
