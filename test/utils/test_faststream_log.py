"""FastStream 日志适配器测试。

覆盖 7ac577f 用 broker log_level=WARNING 压不住日志的现场问题：
Received / Processed 必须在入口被丢弃；waiting / 异常等其它 FastStream 日志
按原级别转给 loguru；DEBUG 下保留 FastStream 原生全量 access 日志。
"""

from __future__ import annotations

import logging

import pytest
from loguru import logger

from app.utils import faststream_log
from app.utils.faststream_log import QuietFastStreamLogger, faststream_logger_kwargs


@pytest.fixture
def captured():
    """捕获测试期间写入 loguru 的记录（含 level / message / exception）。"""
    records = []
    sink_id = logger.add(records.append, level="DEBUG")
    try:
        yield records
    finally:
        logger.remove(sink_id)


@pytest.mark.parametrize("message", ["Received", "Processed"])
def test_access_messages_are_dropped(captured, message):
    """逐消息 access 日志完全不输出。"""
    QuietFastStreamLogger().log(logging.INFO, message)
    assert captured == []


def test_other_service_log_is_forwarded_at_original_level(captured):
    """waiting for messages 保留，并按 broker 传入的 INFO 级别输出。"""
    QuietFastStreamLogger().log(logging.INFO, "`x` waiting for messages")
    assert len(captured) == 1
    record = captured[0].record
    assert record["level"].name == "INFO"
    assert record["message"] == "`x` waiting for messages"


def test_error_with_exception_is_forwarded(captured):
    """ERROR 日志带异常对象转给 loguru，异常正文可见。"""
    QuietFastStreamLogger().log(
        logging.ERROR,
        "handler failed",
        exc_info=ValueError("boom"),
    )
    assert len(captured) == 1
    record = captured[0].record
    assert record["level"].name == "ERROR"
    assert record["message"] == "handler failed"
    assert record["exception"] is not None
    assert "ValueError: boom" in str(captured[0])


@pytest.mark.parametrize("level", [0, 27, 99])
def test_unknown_level_falls_back_to_info(captured, level):
    """getLevelName 无法识别的级别回落 INFO，不让 loguru 抛错。"""
    QuietFastStreamLogger().log(level, "unknown level")
    assert len(captured) == 1
    assert captured[0].record["level"].name == "INFO"


def test_broken_exc_info_still_keeps_message(monkeypatch, captured):
    """exc_info 格式异常时至少保住正文，不把错误日志整条丢掉。"""
    real_logger = logger

    class _OptFailsLogger:
        def level(self, name):
            return real_logger.level(name)

        def opt(self, **_kwargs):
            raise RuntimeError("bad exc_info")

        def log(self, level, message):
            real_logger.log(level, message)

    monkeypatch.setattr(faststream_log, "logger", _OptFailsLogger())
    QuietFastStreamLogger().log(logging.ERROR, "still visible", exc_info=object())
    assert len(captured) == 1
    assert captured[0].record["message"] == "still visible"


def test_log_failure_never_raises(monkeypatch):
    """loguru 自身故障时适配器吞掉异常，绝不影响消息消费。"""

    class _BrokenLogger:
        def level(self, _name):
            raise RuntimeError("level lookup failed")

        def opt(self, **_kwargs):
            raise RuntimeError("opt failed")

        def log(self, *_args, **_kwargs):
            raise RuntimeError("sink failed")

    monkeypatch.setattr(faststream_log, "logger", _BrokenLogger())
    quiet = QuietFastStreamLogger()
    quiet.log(logging.INFO, "Received")
    quiet.log(logging.ERROR, "bad", exc_info=RuntimeError("x"))


def test_logger_kwargs_debug_keeps_faststream_default(monkeypatch):
    """DEBUG 下不注入自定义 logger，保留 FastStream 默认全量 access 日志。"""
    monkeypatch.setattr(
        type(faststream_log.settings),
        "effective_log_level",
        property(lambda _self: "DEBUG"),
    )
    assert faststream_logger_kwargs() == {}


@pytest.mark.parametrize("level", ["INFO", "WARNING"])
def test_logger_kwargs_other_levels_inject_quiet_logger(monkeypatch, level):
    """非 DEBUG 下必须传真实 logger 实例，绝不能传 None。"""
    monkeypatch.setattr(
        type(faststream_log.settings),
        "effective_log_level",
        property(lambda _self: level),
    )
    kwargs = faststream_logger_kwargs()
    assert set(kwargs) == {"logger"}
    assert isinstance(kwargs["logger"], QuietFastStreamLogger)
