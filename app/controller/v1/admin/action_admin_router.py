"""动作管理端接口（仅 root）

root 对**全部用户**的动作（CompositeActionModel）拥有监督与治理权限：
跨作者查看、下架封禁 / 解除封禁。与用户侧
``/browser/control/custom-actions/*``（按 mid 归属隔离）完全分离。

与封禁相关的语义（见 ``docs/rpa-内容下架封禁计划书.md``）：

- 封禁 = ``is_banned=True`` + ``is_public=False``（社区下架）+ ``is_enabled=False``
  （禁止执行 / 被工作流引用），作者不可自行恢复；
- 解封只恢复启用，不自动恢复公开（重新公开仍需作者走发布审批）；
- 封禁 / 解封都会向作者发站内系统通知（be-message ``msg_notify``）。

安全边界：所有端点均以 ``require_root`` 守卫，非 root 一律 403。
"""

from fastapi import APIRouter, Depends

from bili_common.deps.auth import AuthInfo
from bili_common.models.response import (
    StandardResponse,
    error_response,
    success_response,
)
from bili_common.models.response_code import ResponseCode

from app.models.base.base_sqlmodel import BasePaginationResp
from app.models.router.router_prefix import AdminActionRouterPath
from app.models.system.content_ban import (
    ActionAdminListItemResponse,
    ActionAdminListRequest,
    ActionBanRequest,
    ActionUnbanRequest,
    ContentBanResultResponse,
    ContentBanTargetType,
)
from app.models.workflow.composite_action_models import (
    CompositeActionDetailResponse,
    CompositeActionGetRequest,
    InputVarDefinition,
)
from app.services.admin_audit import log_admin_action
from app.services.content_ban import ContentBanOutcome, content_ban_svc
from app.services.execution.crud_service import action_crud_svr
from app.utils.depends.admin_depends import require_root

router = APIRouter()  # 由 admin/__init__.py 聚合父路由统一提供前缀 /api/admin/rpa


def _action_type_text(action_type: object) -> str:
    """动作类型转展示字符串（DB 里是 BuiltinActionType 枚举）"""
    return str(getattr(action_type, "value", action_type))


def _steps_to_dicts(steps: list) -> list[dict]:
    """steps 里的元素可能是 WorkflowStep 模型或 dict，统一转 dict"""
    return [
        step.model_dump() if hasattr(step, "model_dump") else step for step in steps
    ]


def _to_list_item(
    model, tags: list[str]
) -> ActionAdminListItemResponse:
    """动作 ORM 模型 → 管理端列表项（附带作者 mid 与封禁状态）"""
    return ActionAdminListItemResponse(
        id=model.id,
        action_id=model.action_id,
        mid=model.mid,
        name=model.name,
        version=model.version,
        content_hash=model.content_hash,
        action_type=_action_type_text(model.action_type),
        description=model.description,
        icon_series=model.icon_series,
        icon_id=model.icon_id,
        steps_count=len(model.steps) if model.steps else 0,
        tags=tags,
        is_enabled=model.is_enabled,
        is_public=model.is_public,
        is_banned=model.is_banned,
        ban_reason=model.ban_reason,
        banned_at=model.banned_at,
        banned_by=model.banned_by,
        likes_count=model.likes_count,
        reports_count=model.reports_count,
        is_verified=model.is_verified,
        forks_count=model.forks_count,
        forked_from_id=model.forked_from_id,
        created_at=model.created_at,
        updated_at=model.updated_at,
    )


def _to_detail(model, tags: list[str]) -> CompositeActionDetailResponse:
    """动作 ORM 模型 → 管理端详情（含 steps，供巡检内容）"""
    input_vars = [
        InputVarDefinition(**var) if isinstance(var, dict) else var
        for var in (model.input_vars or [])
    ]
    return CompositeActionDetailResponse(
        action_id=model.action_id,
        name=model.name,
        version=model.version,
        content_hash=model.content_hash,
        action_type=_action_type_text(model.action_type),
        description=model.description,
        icon_series=model.icon_series,
        icon_id=model.icon_id,
        mid=model.mid,
        parameters_schema=model.parameters_schema or [],
        steps=_steps_to_dicts(model.steps or []),
        tags=tags,
        input_vars=input_vars,
        output_vars=model.output_vars or [],
        is_enabled=model.is_enabled,
        is_public=model.is_public,
        timeout=model.timeout,
        retry_on_error=model.retry_on_error,
        retry_times=model.retry_times,
        retry_delay=model.retry_delay,
        log_enabled=model.log_enabled,
        log_debug=model.log_debug,
        log_record_params=model.log_record_params,
        log_record_result=model.log_record_result,
        log_record_variables=model.log_record_variables,
        log_record_page_snapshot=model.log_record_page_snapshot,
        log_only_on_error=model.log_only_on_error,
        log_max_payload_length=model.log_max_payload_length,
        log_retention_days=model.log_retention_days,
        likes_count=model.likes_count,
        reports_count=model.reports_count,
        is_verified=model.is_verified,
        forks_count=model.forks_count,
        forked_from_id=model.forked_from_id,
        is_banned=model.is_banned,
        ban_reason=model.ban_reason,
        banned_at=model.banned_at,
        banned_by=model.banned_by,
        created_at=model.created_at,
        updated_at=model.updated_at,
    )


def _to_ban_result(
    outcome: ContentBanOutcome, target_id: int
) -> ContentBanResultResponse:
    """封禁服务结果 → 统一响应（动作 / 工作流共用结构）"""
    return ContentBanResultResponse(
        target_type=ContentBanTargetType.ACTION,
        target_id=target_id,
        mid=outcome.mid,
        name=outcome.name,
        is_banned=outcome.is_banned,
        is_enabled=outcome.is_enabled,
        is_public=outcome.is_public,
        ban_reason=outcome.ban_reason,
        banned_at=outcome.banned_at,
        banned_by=outcome.banned_by,
        notified=outcome.notified,
    )


@router.post(
    AdminActionRouterPath.action_list,
    response_model=StandardResponse[
        BasePaginationResp[ActionAdminListItemResponse]
    ],
    summary="获取全量动作列表（管理端）",
)
async def list_actions_admin(
    request: ActionAdminListRequest,
    auth: AuthInfo = Depends(require_root),
) -> StandardResponse[BasePaginationResp[ActionAdminListItemResponse]]:
    """跨作者列出全部用户的动作（仅 root），支持名称/作者/公开/启用/封禁筛选与排序"""
    skip = (request.page - 1) * request.per_page
    total = await action_crud_svr.count_all(
        mid=request.mid,
        name=request.name,
        is_public=request.is_public,
        is_enabled=request.is_enabled,
        is_banned=request.is_banned,
    )
    models = await action_crud_svr.list_all(
        skip=skip,
        limit=request.per_page,
        sort_by=request.sort_by.value,
        sort_order=request.sort_order.value,
        mid=request.mid,
        name=request.name,
        is_public=request.is_public,
        is_enabled=request.is_enabled,
        is_banned=request.is_banned,
    )
    tags_map = await action_crud_svr.get_tags_for_actions([m.id for m in models])
    return success_response(
        BasePaginationResp[ActionAdminListItemResponse](
            page=request.page,
            per_page=request.per_page,
            total=total,
            items=[_to_list_item(m, tags_map.get(m.id, [])) for m in models],
        )
    )


@router.post(
    AdminActionRouterPath.action_get,
    response_model=StandardResponse[CompositeActionDetailResponse],
    summary="获取任意动作详情（管理端）",
)
async def get_action_admin(
    request: CompositeActionGetRequest,
    auth: AuthInfo = Depends(require_root),
) -> StandardResponse[CompositeActionDetailResponse]:
    """按雪花 action_id 获取任意用户的动作详情（仅 root，不做归属校验）"""
    model = await action_crud_svr.get_by_action_id(request.action_id)
    if not model:
        return error_response(ResponseCode.ACTION_NOT_FOUND, "动作不存在")
    tags = await action_crud_svr.get_tags_for_action(model.id or 0)
    return success_response(_to_detail(model, tags))


@router.post(
    AdminActionRouterPath.action_ban,
    response_model=StandardResponse[ContentBanResultResponse],
    summary="下架封禁动作（管理端）",
)
async def ban_action_admin(
    request: ActionBanRequest,
    auth: AuthInfo = Depends(require_root),
) -> StandardResponse[ContentBanResultResponse]:
    """下架并封禁任意动作（仅 root），同时向作者发站内通知"""
    outcome = await content_ban_svc.ban_action(
        action_id=request.action_id,
        operator_mid=auth.mid,
        reason=request.reason.strip(),
        notify=request.notify,
    )
    if outcome is None:
        return error_response(ResponseCode.ACTION_NOT_FOUND, "动作不存在")

    await log_admin_action(
        auth.mid,
        "action:ban",
        "action",
        request.action_id,
        f"owner={outcome.mid}, name={outcome.name}, reason={request.reason}, "
        f"notified={outcome.notified}",
    )
    return success_response(
        _to_ban_result(outcome, request.action_id), msg="动作已下架封禁"
    )


@router.post(
    AdminActionRouterPath.action_unban,
    response_model=StandardResponse[ContentBanResultResponse],
    summary="解除动作封禁（管理端）",
)
async def unban_action_admin(
    request: ActionUnbanRequest,
    auth: AuthInfo = Depends(require_root),
) -> StandardResponse[ContentBanResultResponse]:
    """解除任意动作的封禁（仅 root），恢复启用并通知作者"""
    outcome = await content_ban_svc.unban_action(
        action_id=request.action_id,
        operator_mid=auth.mid,
        reason=request.reason.strip(),
        notify=request.notify,
    )
    if outcome is None:
        return error_response(ResponseCode.ACTION_NOT_FOUND, "动作不存在")

    await log_admin_action(
        auth.mid,
        "action:unban",
        "action",
        request.action_id,
        f"owner={outcome.mid}, name={outcome.name}, reason={request.reason}, "
        f"notified={outcome.notified}",
    )
    return success_response(
        _to_ban_result(outcome, request.action_id), msg="动作已解除封禁"
    )


__all__ = ["router"]
