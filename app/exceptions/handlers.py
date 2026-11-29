from fastapi import Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse, Response
import uuid
from bili_common.core.error_push import (
    format_exception_text,
    schedule_server_error_push,
    severity_of_code,
    should_push_code,
)
from bili_common.exceptions import (
    BUSINESS_CODE_HTTP_STATUS,
    SERVER_ERROR_HTTP_STATUS,
    http_status_for_code,
)
from bili_common.models.response import StandardResponse
from bili_common.models.response_code import ResponseCode


def _status_for_biz_code(code: int | None) -> int:
    """业务码 → 对外 HTTP 状态码（4xx 与业务码 → 200；500~599 → 同值）。

    契约见 bili_common 模块说明与 docs/response-code-design.md §8：
    业务失败由 body 的 `code` 表达，HTTP 非 200 只留给「真正的报错」（5xx）。
    """
    return http_status_for_code(code)


def _http_status_for_exception(status_code: int) -> int:
    """HTTP 异常状态码收敛：< 500 → 200，>= 500 原样保留。"""
    return status_code if status_code >= SERVER_ERROR_HTTP_STATUS else BUSINESS_CODE_HTTP_STATUS


from app.models.consts.enums import ConfigRunningModeEnum
import traceback
from app.config import settings
from sqlalchemy.exc import DisconnectionError, OperationalError
from app.models.common.exceptions.base_exception import (
    BaseException as CustomBaseException,
)

from loguru import logger


async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> Response:
    """处理HTTP异常，如 404 等。

    契约（docs/response-code-design.md §8）：< 500 的 HTTP 异常（未登录 / 无权限 /
    路由不存在 / 方法不允许 / 限流…）一律收敛为 **HTTP 200**，业务结果由 body 的
    `code` 表达；只有 >= 500 保留状态码。是否推送由 `ERROR_PUSH_MIN_STATUS`
    （默认 500）判定，调低后 4xx 也会告警。
    """
    if exc.status_code == 404:
        response = StandardResponse(
            code=ResponseCode.NOT_FOUND, data=None, msg="API endpoint not found"
        )
    else:
        # 对于其他HTTP异常，也进行统一包装
        # 处理detail可能是字典的情况
        if isinstance(exc.detail, dict):
            msg = exc.detail.get("msg", "Error occurred")
            # 如果字典中有code字段，使用它；否则使用HTTP状态码
            code = exc.detail.get("code", exc.status_code)
            data = exc.detail.get("data", None)
        else:
            msg = exc.detail or "Error occurred"
            code = exc.status_code
            data = None

        response = StandardResponse(code=code, data=data, msg=msg)

    http_status = _http_status_for_exception(exc.status_code)
    if http_status >= SERVER_ERROR_HTTP_STATUS:
        tb_text = format_exception_text(exc)
        logger.error(
            f"HTTP {exc.status_code} error: {exc.detail} "
            f"[{request.method} {request.url.path}]\n{tb_text}"
        )
    else:
        tb_text = ""
    # 推送与 HTTP 状态码解耦：默认只有 5xx 推，调低 ERROR_PUSH_MIN_STATUS 后 4xx 也推
    if should_push_code(exc.status_code):
        schedule_server_error_push(
            status=severity_of_code(exc.status_code),
            method=request.method,
            path=request.url.path,
            detail=f"HTTP {exc.status_code}: {exc.detail}",
            traceback_text=tb_text,
            amqp_url=settings.rabbitmq_url,
        )

    return JSONResponse(content=response.model_dump(), status_code=http_status)


async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> Response:
    """处理请求验证异常

    与 bili_common 契约对齐：参数校验失败返回 **HTTP 200** + `code = INVALID_PARAM(400)`。
    是否推送由 `ERROR_PUSH_MIN_STATUS` 决定（默认 500 不推，调到 400 才推）。
    """
    logger.exception(f"Request validation failed: {exc.errors()}")
    response = StandardResponse(
        code=ResponseCode.INVALID_PARAM,
        data=None,
        msg=f"请求参数验证失败: {exc.errors()}",
    )

    if should_push_code(ResponseCode.INVALID_PARAM):
        schedule_server_error_push(
            status=severity_of_code(ResponseCode.INVALID_PARAM),
            method=request.method,
            path=request.url.path,
            detail=f"请求参数验证失败: {exc.errors()}",
            amqp_url=settings.rabbitmq_url,
        )

    return JSONResponse(
        content=response.model_dump(), status_code=BUSINESS_CODE_HTTP_STATUS
    )


async def custom_exception_handler(request: Request, exc: CustomBaseException) -> Response:
    """处理自定义业务异常

    HTTP 状态码按业务码推导（4xx 与业务码 → 200；500~599 → 同值），
    业务失败由 body 的 `code` 表达 —— 详见 docs/response-code-design.md §8。
    是否推送由 `ERROR_PUSH_MIN_STATUS`（默认 500）按业务码等级判定。
    """
    code = exc.code or ResponseCode.INTERNAL_ERROR
    response = StandardResponse(
        code=code,
        data=None,
        msg=exc.msg or "Error occurred",
    )

    declared_status = getattr(exc, "http_status", None)
    status_code = _http_status_for_exception(declared_status or _status_for_biz_code(code))
    if should_push_code(code):
        schedule_server_error_push(
            status=severity_of_code(code),
            method=request.method,
            path=request.url.path,
            detail=f"{type(exc).__name__} (code={code}): {exc.msg}",
            amqp_url=settings.rabbitmq_url,
        )

    return JSONResponse(
        content=response.model_dump(),
        status_code=status_code,
    )


async def global_exception_handler(request: Request, exc: Exception) -> Response:
    """处理所有未捕获的异常，特别优化数据库连接丢失处理

    未捕获异常属「真正的报错」：HTTP 500 / 503 + 推送 pushme 告警。
    """

    # 生成错误ID用于追踪
    error_id = str(uuid.uuid4())

    # 检查是否为数据库连接丢失错误
    is_database_error = isinstance(exc, (DisconnectionError, OperationalError))
    is_connection_lost = is_database_error and (
        "Lost connection" in str(exc) or "MySQL server has gone away" in str(exc)
    )

    # 检查是否为自定义业务异常（有 code 和 msg 属性）
    exc_code = getattr(exc, "code", None)
    exc_msg = getattr(exc, "msg", None)
    is_custom_exception = exc_code is not None and exc_msg is not None

    # 获取详细的错误信息
    error_details = {
        "error_id": error_id,
        "error_type": type(exc).__name__,
        "error_message": str(exc),
        "traceback": traceback.format_exc(),
        "is_database_error": is_database_error,
        "is_connection_lost": is_connection_lost,
    }
    status_code = 500

    # 根据错误类型设置不同的响应
    if is_connection_lost:
        # 数据库连接丢失，返回503而不是500
        status_code = 503
        error_message = "数据库连接丢失，请稍后重试"
        response_code = ResponseCode.SERVICE_UNAVAILABLE
        logger.warning(
            f"Database connection lost (ID: {error_id}): {exc}\n{error_details['traceback']}"
        )
    elif is_custom_exception:
        # 自定义业务异常，使用异常中定义的 code 和 msg；
        # HTTP 状态码按业务码推导（业务码 → 200；HTTP 语义码 400~599 → 同值）
        response_code = exc_code
        error_message = exc_msg
        status_code = _status_for_biz_code(exc_code)
        logger.info(
            f"Custom exception (ID: {error_id}): {error_details['error_type']}: {error_message}"
        )
    else:
        # 未知异常
        response_code = ResponseCode.INTERNAL_ERROR
        error_message = (
            f"服务器内部错误 (错误ID: {error_id})\n{error_details['error_message']}"
        )
        logger.error(
            f"Unexpected error (ID: {error_id}): {error_details['error_type']}: {error_details['error_message']}\n{error_details['traceback']}",
        )

    log_level = logger.warning if is_connection_lost else logger.error
    log_level(
        f"Server Error (ID: {error_id}): {error_details['error_type']}: {error_details['error_message']}\n{error_details['traceback']}"
    )

    # 真正的报错（5xx）：按最低推送等级决定是否推送（fire-and-forget，不阻塞响应）
    if should_push_code(status_code):
        schedule_server_error_push(
            status=severity_of_code(status_code),
            method=request.method,
            path=request.url.path,
            detail=f"{error_details['error_type']}: {error_details['error_message']} (error_id={error_id})",
            traceback_text=error_details["traceback"],
            amqp_url=settings.rabbitmq_url,
        )

    # 在开发环境下，将错误详情添加到data中（自定义异常除外）
    if settings.RUNNING_MODE == ConfigRunningModeEnum.DEV and not is_custom_exception:
        response_data = {
            "error_id": error_id,
            "error_type": error_details["error_type"],
            "error_message": error_details["error_message"],
            "traceback": error_details["traceback"],
            "is_database_error": is_database_error,
            "is_connection_lost": is_connection_lost,
        }
    else:
        response_data = None

    response = StandardResponse(
        code=response_code,
        data=response_data,
        msg=error_message,
    )

    return JSONResponse(content=response.model_dump(), status_code=status_code)


async def database_connection_handler(request: Request, exc: Exception) -> Response:
    """专门的数据库连接错误处理器（依赖故障属真正的报错：503 + 推送告警）"""
    error_id = str(uuid.uuid4())
    is_connection_lost = "Lost connection" in str(
        exc
    ) or "MySQL server has gone away" in str(exc)

    logger.warning(f"Database connection error (ID: {error_id}): {exc}")

    if should_push_code(503):
        schedule_server_error_push(
            status=severity_of_code(503),
            method=request.method,
            path=request.url.path,
            detail=f"数据库连接异常: {type(exc).__name__}: {exc} (error_id={error_id})",
            traceback_text=format_exception_text(exc),
            amqp_url=settings.rabbitmq_url,
        )

    response_data = {
        "error_id": error_id,
        "error_type": type(exc).__name__,
        "is_connection_lost": is_connection_lost,
        "retry_after": 5,  # 建议客户端5秒后重试
    }

    response = StandardResponse(
        code=(
            ResponseCode.SERVICE_UNAVAILABLE
            if is_connection_lost
            else ResponseCode.INTERNAL_ERROR
        ),
        data=(
            response_data
            if settings.RUNNING_MODE == ConfigRunningModeEnum.DEV
            else {"error_id": error_id, "retry_after": 5}
        ),
        msg="数据库连接丢失，请稍后重试" if is_connection_lost else "数据库服务异常",
    )

    return JSONResponse(
        content=response.model_dump(),
        status_code=503,  # Service Unavailable
    )
