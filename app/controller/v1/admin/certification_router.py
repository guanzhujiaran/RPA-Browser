"""官方认证标注 API（仅管理员/root 可写，任意登录用户可读）"""

from loguru import logger
from fastapi import APIRouter, Depends

from bili_common.deps.auth import AuthInfo, get_auth_info_from_header
from bili_common.models.response_code import ResponseCode
from bili_common.models.response import (
    StandardResponse,
    success_response,
    error_response,
)
from app.models.base.base_sqlmodel import BasePaginationReq
from app.models.system.rpa_admin import (
    CertifyRequest,
    CertificationItemResp,
    CertificationListRequest,
    CertificationListResponse,
)
from app.utils.depends.admin_depends import require_admin
from app.utils.depends.session_manager import DatabaseSessionManager
from app.services.admin_audit import log_admin_action
from app.services.audit_notify import AuditNoticeOutcome, notify_audit_result
from app.models.database.admin.models import Certification
from app.models.database.workflow.models import CompositeActionModel, UserWorkflow
from sqlmodel import select, func

router = APIRouter()  # tag 由 admin/__init__.py 聚合父路由统一提供


def _subject_label(target_type: str) -> str:
    """认证对象类型 → 通知文案主语。"""
    return {"action": "动作", "workflow": "工作流", "plugin": "插件"}.get(
        target_type, "内容"
    )


def _jump_url(target_type: str) -> str:
    """认证对象类型 → 站内跳转地址。"""
    return {
        "action": "/app/rpa-browser/actions",
        "workflow": "/app/rpa-browser/workflows",
    }.get(target_type, "/app/rpa-browser/community")


async def _sync_verified(
    session, target_type: str, target_id: str, value: bool
) -> int | None:
    """把认证标记同步到资源表，返回资源作者 mid（无对应本地表时返回 None）。

    历史缺口：认证只写 `rpa_certification`，`is_verified` 从未落资源，社区接口
    返回的认证位恒为 False（2.71.0 一并修复）。plugin 等无本地表的资源跳过落库，
    仅通知作者（若可解析）。
    """
    try:
        rid = int(target_id)
    except (TypeError, ValueError):
        return None
    model = None
    if target_type == "action":
        model = (
            await session.exec(
                select(CompositeActionModel).where(
                    CompositeActionModel.action_id == rid
                )
            )
        ).one_or_none()
    elif target_type == "workflow":
        model = (
            await session.exec(
                select(UserWorkflow).where(UserWorkflow.workflow_id == rid)
            )
        ).one_or_none()
    if model is None:
        return None
    # commit 会让 ORM 属性过期：作者 mid 先取到局部变量，避免 commit 后同步访问触发隐式 IO
    author_mid_raw = model.mid
    model.is_verified = value
    session.add(model)
    await session.commit()
    try:
        return int(author_mid_raw) if author_mid_raw else None
    except (TypeError, ValueError):
        return None


@router.post(
    "/certification/certify", response_model=StandardResponse[CertificationItemResp]
)
async def certify(
    request: CertifyRequest,
    auth: AuthInfo = Depends(require_admin),
):
    """标注资源为官方认证（仅管理员），已认证则更新"""
    try:
        logger.info(
            f"🏅 管理员({auth.mid}) 认证: {request.target_type}/{request.target_id}"
        )
        async with DatabaseSessionManager.async_session() as session:
            existing = await session.exec(
                select(Certification).where(
                    (Certification.target_type == request.target_type)
                    & (Certification.target_id == request.target_id)
                )
            )
            cert = existing.first()
            if cert is None:
                cert = Certification(
                    target_type=request.target_type,
                    target_id=request.target_id,
                    certified_by=auth.mid,
                    note=request.note,
                )
                session.add(cert)
            else:
                cert.certified_by = auth.mid
                cert.note = request.note
            await session.commit()
            await session.refresh(cert)
            # 认证状态同步到资源表（修复 is_verified 恒 False），并取出作者 mid
            author_mid = await _sync_verified(
                session, request.target_type, request.target_id, True
            )
            # _sync_verified 内部 commit 会让 cert 属性过期，响应前显式刷新
            await session.refresh(cert)
            await log_admin_action(
                auth.mid,
                "cert:certify",
                request.target_type,
                request.target_id,
                request.note,
            )
            # 弱依赖：认证状态变更通知作者
            if author_mid:
                await notify_audit_result(
                    mid=author_mid,
                    subject=_subject_label(request.target_type),
                    outcome=AuditNoticeOutcome.VERIFIED,
                    detail=request.note,
                    resource_id=request.target_id,
                    jump_url=_jump_url(request.target_type),
                )
            return success_response(data=_to_cert_item(cert), msg="已标注官方认证")
    except Exception as e:
        logger.error(f"❌ 认证失败: {e}")
        return error_response(
            msg=f"认证失败: {str(e)}", code=ResponseCode.INTERNAL_ERROR
        )


@router.post("/certification/revoke", response_model=StandardResponse[dict])
async def revoke_certification(
    request: CertifyRequest,
    auth: AuthInfo = Depends(require_admin),
):
    """撤销官方认证（仅管理员）"""
    try:
        async with DatabaseSessionManager.async_session() as session:
            existing = await session.exec(
                select(Certification).where(
                    (Certification.target_type == request.target_type)
                    & (Certification.target_id == request.target_id)
                )
            )
            cert = existing.first()
            if cert is None:
                # 前置状态不满足（撤销一个未认证的资源）：非「资源不存在」，用通用业务拒绝码
                return error_response(
                    msg="该资源未认证", code=ResponseCode.BUSINESS_ERROR
                )
            # 撤销前先把资源侧认证位落回 False（并取出作者 mid）
            author_mid = await _sync_verified(
                session, request.target_type, request.target_id, False
            )
            await session.delete(cert)
            await session.commit()
            await log_admin_action(
                auth.mid, "cert:revoke", request.target_type, request.target_id
            )
            # 弱依赖：撤销认证通知作者
            if author_mid:
                await notify_audit_result(
                    mid=author_mid,
                    subject=_subject_label(request.target_type),
                    outcome=AuditNoticeOutcome.REVOKED,
                    detail=request.note,
                    resource_id=request.target_id,
                    jump_url=_jump_url(request.target_type),
                )
            return success_response(
                data={"target_id": request.target_id}, msg="已撤销官方认证"
            )
    except Exception as e:
        logger.error(f"❌ 撤销认证失败: {e}")
        return error_response(
            msg=f"撤销失败: {str(e)}", code=ResponseCode.INTERNAL_ERROR
        )


@router.post(
    "/certification/list", response_model=StandardResponse[CertificationListResponse]
)
async def list_certifications(
    request: CertificationListRequest,
    auth: AuthInfo = Depends(get_auth_info_from_header),
):
    """查询官方认证列表（任意登录用户可读）"""
    try:
        async with DatabaseSessionManager.async_session() as session:
            stmt = select(Certification)
            if request.target_type:
                stmt = stmt.where(Certification.target_type == request.target_type)
            if request.target_id:
                stmt = stmt.where(Certification.target_id == request.target_id)

            count_stmt = select(func.count()).select_from(Certification)
            if request.target_type:
                count_stmt = count_stmt.where(
                    Certification.target_type == request.target_type
                )
            if request.target_id:
                count_stmt = count_stmt.where(
                    Certification.target_id == request.target_id
                )
            total_count = (await session.exec(count_stmt)).first() or 0

            result = await session.exec(
                stmt.order_by(Certification.id.desc())
                .offset((request.page - 1) * request.per_page)
                .limit(request.per_page)
            )
            items = [_to_cert_item(c) for c in result.all()]
            return success_response(
                data=CertificationListResponse(
                    page=request.page,
                    per_page=request.per_page,
                    total=total_count,
                    items=items,
                )
            )
    except Exception as e:
        logger.error(f"❌ 查询认证失败: {e}")
        return error_response(
            msg=f"查询失败: {str(e)}", code=ResponseCode.INTERNAL_ERROR
        )


def _to_cert_item(c: Certification) -> CertificationItemResp:
    return CertificationItemResp(
        id=c.id,
        target_type=c.target_type,
        target_id=c.target_id,
        certified_by=c.certified_by,
        note=c.note,
        created_at=c.created_at,
    )
