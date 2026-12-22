"""LLM 动作失败 / 降级通知（弱依赖双通道，通用机制）。

设计见 ``docs/通知动作与运行告警计划书.md`` §F。本模块只做「发通知」这一
通用机制：脱敏、截断、进程内去重、异常兜底；什么时候该发由 ``LLMAction``
根据动作参数判断，这里不含任何站点 / 业务语义。

- 站内：``publish_notify``（be-message ``msg_notify``，标题带 run_id 后缀防幂等吞掉）；
- 站外：``push_msg.send``，优先 per-user ``NotificationConfig``；
  **没有 per-user 配置时传 ``conf=None``**，由 be-message 合并全局 ``MESSAGE_CONFIG``
  （不能因为用户没配过就跳过，否则告警永远发不出去）；
- 任一通道异常只 warning，绝不改变 ActionResult / 输出变量 / 成功路径耗时。
"""

from __future__ import annotations

import re
import time
from typing import Any

from bili_common.models.notify import NotifyLevelEnum
from loguru import logger

from app.services.RPA_browser.browser import BrowserService
from app.services.message import push_msg
from app.services.mq.rpc_notify import publish_notify
from app.utils.depends.session_manager import DatabaseSessionManager

#: 常见密钥形态（日志/通知里一律脱敏）
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"sk-[A-Za-z0-9_\-]{6,}"), "sk-***"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{8,}"), r"\1***"),
    (re.compile(r"(?i)(api[_-]?key[\"']?\s*[:=]\s*[\"']?)[^\s\"',}]{8,}"), r"\1***"),
)

#: 通知正文硬上限（错误单条 200 字在 _remember_failure 处截断，这里管整体）
_MAX_CONTENT_LENGTH = 1200

#: 站内通知跳转地址（与 workflow/notify.py 一致；只有工作流列表页，无单次运行深链）
_WORKFLOW_PAGE_URL = "/app/rpa-browser/workflows"

#: 进程内去重表：(mid, dedupe_key) -> monotonic 截止时间
_DEDUPE: dict[tuple[Any, str], float] = {}


def scrub_secrets(text: str) -> str:
    """把错误文本里的密钥打码（异常里偶尔会带出 Authorization / api_key）。"""
    cleaned = text
    for pattern, replacement in _SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def reset_notify_dedupe() -> None:
    """清空通知去重表（测试 / 手动重发用）。"""
    _DEDUPE.clear()


async def notify_llm_event(
    *,
    mid: int,
    channel: str,
    level: NotifyLevelEnum,
    subject: str,
    title: str,
    content: str,
    dedupe_key: str,
    cooldown_seconds: int = 1800,
    run_id: str | None = None,
    jump_url: str | None = _WORKFLOW_PAGE_URL,
) -> bool:
    """发一条 LLM 失败 / 降级通知（弱依赖，永不向上抛）。

    ``dedupe_key`` 由调用方拼成「workflow_id|action_name|通知类别」，连同 ``mid``
    构成进程内去重键；窗口命中时零 IO、零延迟直接返回。

    ``run_id`` 只用于站内标题的 ``#前8位`` 后缀（be-message 按标题幂等）；
    站外标题保持笼统，不写具体错误。

    ``jump_url`` 默认指向工作流列表页；调用方显式传 ``None`` 可去掉跳转。

    Returns:
        是否有通道完成投递；仅作观测用，调用方不得据此改变 ActionResult。
    """
    if channel == "off":
        return False

    now = time.monotonic()
    key = (mid, dedupe_key)
    if cooldown_seconds > 0:
        until = _DEDUPE.get(key)
        if until is not None and until > now:
            logger.debug(
                f"[LLMNotify] 命中去重窗口，跳过: mid={mid}, key={dedupe_key}"
            )
            return False

    safe_title = scrub_secrets(title)
    safe_content = scrub_secrets(content)
    if len(safe_content) > _MAX_CONTENT_LENGTH:
        safe_content = f"{safe_content[:_MAX_CONTENT_LENGTH]}…"
    # 站内通知在 be-message 按 (target_value, title) 幂等，带 run_id 才能区分不同运行
    inbox_title = f"{safe_title} (#{run_id[:8]})" if run_id else safe_title

    delivered = False

    if channel in ("inbox", "both"):
        try:
            if await publish_notify(
                mid,
                inbox_title,
                safe_content,
                level=level,
                jump_url=jump_url,
            ):
                delivered = True
        except Exception as exc:  # noqa: BLE001 - 通知失败绝不影响业务
            logger.warning(f"[LLMNotify] 站内通知异常: mid={mid}, error={exc}")

    if channel in ("push", "both"):
        try:
            config = None
            try:
                async with DatabaseSessionManager.async_session() as session:
                    config = await BrowserService(mid).get_notification_config(session)
            except Exception as exc:  # noqa: BLE001 - 配置读取失败仍走全局兜底
                logger.warning(
                    f"[LLMNotify] 读取用户推送配置异常，走全局配置: mid={mid}, error={exc}"
                )
                config = None
            if config is None:
                logger.info(
                    f"[LLMNotify] 用户未配置外部推送，交由 be-message 合并全局 "
                    f"MESSAGE_CONFIG: mid={mid}, key={dedupe_key}"
                )
            await push_msg.send(
                title=safe_title,
                content=safe_content,
                conf=config,
                subject=subject,
                mid=mid,
            )
            delivered = True
        except Exception as exc:  # noqa: BLE001 - 通知失败绝不影响业务
            logger.warning(f"[LLMNotify] 外部推送异常: mid={mid}, error={exc}")

    if cooldown_seconds > 0:
        _DEDUPE[key] = time.monotonic() + cooldown_seconds
    return delivered
