"""FastStream 日志适配器：丢弃逐消息 access 日志，其余接入 loguru。

背景：FastStream 的 ``LoggerState.log`` 用 ``log_level or self.log_level``，
"Received" / "Processed" 没有显式级别，会被提升到 broker 的 ``log_level``；
把 log_level 抬到 WARNING 只会让它们以 WARNING 继续刷屏（12-22 那次运行
3871 条 Received + 3871 条 Processed 占容器日志 99.3%），连 "waiting for
messages" 也被一并抬高。

这里改为给 ``RabbitBroker(logger=...)`` 传自定义 logger：FastStream 走
``ManualLoggerStorage``，所有日志（含异常）都经过 ``QuietFastStreamLogger.log``，
于是在入口处直接丢弃逐消息日志，其余按原级别转给 loguru。

约束：
- 绝不传 ``logger=None``（会走 EmptyLoggerStorage，异常日志一起被吞）；
- 不要在 ``faststream.access`` 父 logger 上挂过滤器（子 logger propagate=False
  且自带 StreamHandler，父级过滤器不生效）；
- 适配器绝不抛异常，避免影响消息消费。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from loguru import logger

from app.config import settings

# FastStream 的 _LoggingMiddleware 对每条消息固定打这两条（均无显式级别）。
_QUIET_MESSAGES = frozenset({"Received", "Processed"})


class QuietFastStreamLogger:
    """把 FastStream 日志转给 loguru，并丢弃逐消息 access 日志。

    ``log`` 签名与 FastStream 的 ``LoggerProto`` 一致；FastStream 内部把它包在
    ``RealLoggerObject`` 里调用，参数形式为
    ``log(level, msg, /, *, exc_info=..., extra=...)``。
    """

    __slots__ = ()

    def log(
        self,
        level: int,
        message: str,
        /,
        *,
        exc_info: Any = None,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        """丢弃 Received/Processed，其余按原级别写 loguru；任何异常内部吞掉。"""
        try:
            if isinstance(message, str) and message in _QUIET_MESSAGES:
                return

            level_name = logging.getLevelName(level)
            try:
                # getLevelName 对未知数值返回 "Level 27"，loguru 也不认 NOTSET。
                logger.level(level_name)
            except (ValueError, TypeError):
                level_name = "INFO"

            if exc_info:
                try:
                    logger.opt(exception=exc_info).log(level_name, message)
                except Exception:  # noqa: BLE001 - exc_info 格式异常时至少保住正文
                    logger.log(level_name, message)
            else:
                logger.log(level_name, message)
        except Exception:  # noqa: BLE001 - 日志故障绝不能打断消息消费
            pass


def faststream_logger_kwargs() -> dict:
    """返回给 ``RabbitBroker`` 的日志参数。

    DEBUG 下保持 FastStream 原生 access 日志（全量，便于排查）；其它级别注入
    ``QuietFastStreamLogger``，只丢逐消息日志，保留 waiting / 异常等服务日志。
    """
    if settings.effective_log_level == "DEBUG":
        return {}
    return {"logger": QuietFastStreamLogger()}


__all__ = ["QuietFastStreamLogger", "faststream_logger_kwargs"]
