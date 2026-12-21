"""
LLM Action — 基于 LangChain ChatOpenAI，支持结构化输出
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, List
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from bili_common.models.notify import NotifyLevelEnum
from langchain_openai import ChatOpenAI
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.runnables import RunnableLambda
from loguru import logger
from pydantic import BaseModel, create_model, Field as PydanticField

from app.config import settings
from app.models.database.workflow.models import BuiltinActionType
from app.models.execution.action_param_models import _parse_model_configs
from app.models.execution.action_params import (
    LLMModelConfig,
    LLMParams,
    LLMResult,
)
from app.services.execution.actions.base import ActionResult, BaseAction, register_action_class
from app.services.execution.actions.error_notify import (
    notify_llm_event,
    scrub_secrets as _scrub_secrets,
)
from app.services.message import push_msg


# ── 动态 Pydantic 模型构建 ─────────────────────────────────

_JSON_TYPE_MAP: Dict[str, type] = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list,
    "object": dict,
}


def _create_model_from_schema(
    schema: dict, model_name: str = "StructuredOutput"
) -> type[BaseModel]:
    """从 JSON Schema 动态创建 Pydantic 模型，用于 LangChain structured output。"""
    fields: Dict[str, Any] = {}
    properties = schema.get("properties", {})
    required: set = set(schema.get("required", []))

    for field_name, field_schema in properties.items():
        json_type = field_schema.get("type", "string")
        field_desc = field_schema.get("description", "")

        py_type = _JSON_TYPE_MAP.get(json_type)
        if py_type is None:
            py_type = str

        if field_name in required:
            fields[field_name] = (py_type, PydanticField(description=field_desc))
        else:
            fields[field_name] = (
                py_type | None,
                PydanticField(default=None, description=field_desc),
            )

    if not fields:
        fields["content"] = (str, PydanticField(description="提取的内容"))

    return create_model(model_name, **fields)


# ── LLMAction ──────────────────────────────────────────────


class LLMAction(BaseAction[LLMParams]):
    """LLM 对话操作（基于 LangChain ChatOpenAI，支持 structured output）"""

    action_id: BuiltinActionType = BuiltinActionType.LLM
    action_type: BuiltinActionType = BuiltinActionType.LLM
    params: LLMParams
    #: 内部已用 asyncio.wait_for 给整条回退链设硬上界（timeout × 模型数）。
    #: 基类墙钟是 timeout × 1.5 + 1，2 个以上模型时会先杀掉动作，只剩 action_timeout，
    #: 拿不到逐模型失败明细（见 docs/LLM模型回退计划书.md §5.3）。
    guard_wall_clock: bool = False

    @classmethod
    def new_action(
        cls,
        *,
        mid: int,
        page,
        variables: Dict,
        params: LLMParams | None = None,
        timeout: int = 30000,
        input_vars: Dict | None = None,
        output_vars: List[str] | None = None,
        action_name: str | None = None,
    ):
        safe_params = cls._convert_params(params or {})
        kwargs = {
            "action_id": cls.action_id,
            "action_type": cls.action_type,
            "mid": mid,
            "page": page,
            "params": safe_params,
            "timeout": timeout,
            "input_vars": input_vars or {},
            "output_vars": output_vars or [],
            "variables": variables or {},
        }
        if action_name is not None:
            kwargs["_action_name"] = action_name
        return cls(**kwargs)

    async def _notify_event(
        self,
        *,
        outcome: str,
        params: LLMParams,
        failures: list[_LLMFailure],
        cooling: list[str] | None = None,
        response_model: str | None = None,
    ) -> None:
        """组装并发送失败/降级通知；弱依赖，任何异常都不得改变 ActionResult。"""
        if params.error_notify_channel == "off":
            return
        if outcome == "degraded" and not params.error_notify_degraded:
            return

        meta = self.exec_meta or {}
        run_id = str(meta.get("execution_id") or "")
        workflow_id = meta.get("workflow_id") or 0
        browser_id = meta.get("browser_id") or "-"
        action_name = str(getattr(self.metadata, "name", None) or "LLM")

        workflow_name = str(workflow_id)
        try:
            if workflow_id:
                from app.services.execution.crud_service import workflow_crud_svr

                workflow = await workflow_crud_svr.get_by_workflow_id(int(workflow_id))
                if workflow is not None:
                    workflow_name = f"{workflow.name}（{workflow_id}）"
        except Exception as exc:  # noqa: BLE001 - 弱依赖，查不到就用 workflow_id
            logger.debug(
                f"[LLMNotify] 查询工作流名失败，回退为 id: {workflow_id}, error={exc}"
            )

        model_chain = " → ".join(
            f"{model}@{_endpoint_of(url)}#{index}"
            for index, (model, url, _key) in enumerate(
                self._model_configs(params), start=1
            )
        ) or "-"

        lines = [
            f"工作流：{workflow_name}",
            f"运行记录：{run_id or '-'}",
            f"目标浏览器：{browser_id}",
            f"动作：LLM({action_name})",
            f"模型链：{model_chain}",
        ]
        if outcome == "degraded":
            lines.append("结果：已降级（备用模型接管）")
            if response_model and response_model != params.model:
                lines.append(f"实际应答模型：{response_model}")
        else:
            lines.append("结果：全部模型失败")
        if cooling:
            lines.append(f"冷却跳过：{'；'.join(cooling)}")
        error_text = _format_llm_failures(failures, limit=8, max_length=1200)
        if error_text:
            lines.append(f"错误：{error_text}")
        lines.append("提示：检查额度/Key，或补充可用备用模型")

        failure = outcome == "failure"
        try:
            await notify_llm_event(
                mid=self.mid,
                channel=params.error_notify_channel,
                level=NotifyLevelEnum.URGENT if failure else NotifyLevelEnum.IMPORTANT,
                subject=(
                    push_msg.PushSubject.FAILURE
                    if failure
                    else push_msg.PushSubject.WARNING
                ),
                title=f"LLM 动作{'失败' if failure else '降级'}: {action_name}",
                content="\n".join(lines),
                dedupe_key=f"{workflow_id}|{action_name}|{outcome}",
                cooldown_seconds=params.error_notify_cooldown_seconds,
                run_id=run_id or None,
            )
        except Exception as exc:  # noqa: BLE001 - 双保险：通知绝不冒泡
            logger.warning(f"[LLMNotify] 通知异常（已忽略）: mid={self.mid}, error={exc}")

    async def _execute(self) -> ActionResult[LLMResult]:
        start_time = time.time()

        # 参数校验
        valid, error_msg, validated_params = self.validate_params_with_model(
            self.params
        )
        if not valid or not validated_params:
            return ActionResult(
                success=False,
                error=error_msg,
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )

        prompt = validated_params.prompt
        if not prompt:
            return ActionResult(
                success=False,
                error="prompt 不能为空",
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )

        messages = [
            SystemMessage(content=validated_params.system_prompt),
            HumanMessage(content=prompt),
        ]

        # 回退链上下文：先声明再进 try，保证任何分支（含超时）都能安全引用
        failures: list[_LLMFailure] = []
        configs: list[tuple[str, str, str]] = []
        cooling: list[str] = []
        budget_seconds = 0.0
        try:
            # 先剔除处于失败冷却期的模型（欠费 / 密钥失效 / 模型下线 / 当日额度耗尽）。
            # 这些错误本轮内不会自愈，重复调用只会让每一步都白等 20~130s。
            configs, cooling = self._split_by_health(
                self._model_configs(validated_params)
            )
            if cooling:
                _log_cooling(cooling)
            if not configs:
                error = (
                    "所有 LLM 模型均处于失败冷却期（401/402/403/404/当日额度耗尽），"
                    f"本次直接跳过调用，冷却结束后自动重试：{'；'.join(cooling)}"
                )
                logger.error(f"[LLMAction] {error}")
                await self._notify_event(
                    outcome="failure",
                    params=validated_params,
                    failures=failures,
                    cooling=cooling,
                )
                return ActionResult(
                    success=False,
                    error=error,
                    execution_time=time.time() - start_time,
                    action_id=self.metadata.id,
                    action_name=self.metadata.name,
                )

            # 主模型 + 备用模型 → LangChain 回退链（主模型抛异常时按顺序切下一个）
            runnable = self._build_runnable(validated_params, failures, configs)
            # 调用前先落一条日志：LLM 是整条工作流里最可能长时间阻塞的一步
            # （每模型各自 timeout，回退链成倍放大），不打印就会出现
            # 「循环卡住、后续步骤全不执行且没有任何报错」的观感。
            logger.info(
                f"[LLMAction] 开始调用 LLM: 模型链="
                f"{[model for model, _url, _key in configs]}, "
                f"单模型超时={validated_params.timeout}ms, "
                f"结构化输出={bool(validated_params.response_schema)}"
            )

            # 整条回退链必须有**硬上界**：底层 HTTP 客户端的 timeout 只在单次请求内
            # 生效，一旦某次请求卡在读响应体上（TLS 读挂起 / 服务端只回头不回体），
            # 这一步既不会失败也不会返回，工作流就停在原地：后面的输入框填写、点发送、
            # 点赞、转发全都不执行，而且没有任何错误可报（因为「还没失败」）。
            # 预算 = 单模型 timeout × 实际参与回退的模型数（冷却中的模型不算），
            # 超时即当作失败，交由 on_error 策略降级。
            budget_seconds = validated_params.timeout / 1000.0 * len(configs)
            if validated_params.response_schema:
                call = self._call_structured(runnable, messages, validated_params)
            else:
                call = self._call_text(runnable, messages, validated_params)
            result = await asyncio.wait_for(call, timeout=budget_seconds)

            # 成功但「换过模型 / 有模型失败 / 有模型被冷却跳过」都是降级，
            # 默认只留日志；用户打开 error_notify_degraded 才会发通知。
            actual_model = getattr(result, "model", None) or validated_params.model
            if cooling or failures or actual_model != validated_params.model:
                await self._notify_event(
                    outcome="degraded",
                    params=validated_params,
                    failures=failures,
                    cooling=cooling,
                    response_model=actual_model,
                )
            return ActionResult(
                success=True,
                data=result,
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )

        except asyncio.TimeoutError:
            error = (
                f"LLM 调用整体超时：预算 {budget_seconds:.0f}s "
                f"（单模型 {validated_params.timeout / 1000.0:.0f}s × "
                f"{len(configs)} 个模型），已强制终止"
            )
            logger.error(f"[LLMAction] {error}")
            if failures:
                error = f"{error}；已失败模型：{_format_llm_failures(failures)}"
            await self._notify_event(
                outcome="failure",
                params=validated_params,
                failures=failures,
                cooling=cooling,
            )
            return ActionResult(
                success=False,
                error=error,
                logs=_failure_logs(failures),
                error_details=_failure_details(failures),
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )

        except Exception as e:
            # `with_fallbacks` 全失败时只抛出**第一个**异常（langchain 内部 `raise
            # first_error`），备用模型的失败原因会丢，因此用包装层收集到的 failures
            # 拼一条完整说明：每项带「端点 + 序号 + 错误类别」，超出条数按类别计数。
            error = str(e)
            if failures:
                error = (
                    f"所有模型均失败（{len(failures)} 个）："
                    f"{_format_llm_failures(failures)}"
                )
                logger.error(f"[LLMAction] 模型回退链全部失败: {error}")
            await self._notify_event(
                outcome="failure",
                params=validated_params,
                failures=failures,
                cooling=cooling,
            )
            return ActionResult(
                success=False,
                error=error,
                logs=_failure_logs(failures),
                error_details=_failure_details(failures),
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )

    def _build_chat_model(
        self,
        *,
        model: str,
        server_url: str,
        api_key: str,
        params: LLMParams,
    ) -> ChatOpenAI:
        """按一份配置构造 ChatOpenAI（主模型与每个备用模型各一份实例）"""
        return ChatOpenAI(
            model=model,
            openai_api_key=api_key,
            openai_api_base=server_url,
            temperature=params.temperature,
            max_tokens=params.max_tokens,
            timeout=params.timeout / 1000.0,
            # 重试交给回退链：主模型失败立刻切备用模型，比原地重试同一个坏模型更快
            max_retries=0,
        )

    @staticmethod
    def _resolve_fallbacks(params: LLMParams) -> list[LLMModelConfig]:
        """备用模型来源（二选一，`fallbacks` 优先）

        - `fallbacks`：动作面板里直接配的数组；
        - `fallbacks_json`：工作流变量注入的 JSON 文本（`{{llm_fallbacks}}` 在步骤执行前
          已被模板替换成字符串）。
        文本解析失败只告警并退化为「单模型」，不因配置写错打断整轮抽奖。
        """
        if params.fallbacks:
            return list(params.fallbacks)
        if not params.fallbacks_json:
            return []
        try:
            return [LLMModelConfig(**item) for item in _parse_model_configs(params.fallbacks_json)]
        except Exception as exc:  # noqa: BLE001 - 配置错误降级为单模型
            logger.warning(
                f"[LLMAction] fallbacks_json 解析失败，退化为单模型: {exc}"
            )
            return []

    def _model_configs(self, params: LLMParams) -> list[tuple[str, str, str]]:
        """按「主模型 → 备用模型」展开配置三元组，供回退链与健康过滤共用"""
        configs: list[tuple[str, str, str]] = [
            (params.model, params.server_url, params.api_key)
        ]
        configs.extend(
            (fb.model, fb.server_url, fb.api_key)
            for fb in self._resolve_fallbacks(params)
        )
        return configs

    @staticmethod
    def _split_by_health(
        configs: list[tuple[str, str, str]],
    ) -> tuple[list[tuple[str, str, str]], list[str]]:
        """把配置分成「可用」与「冷却中」两组

        返回 (可用配置, 冷却说明)。可用为空时由调用方直接失败，不再发起任何请求，
        从而把「整轮都拿同一个坏模型重试」的时间成本压到 0。
        """
        active: list[tuple[str, str, str]] = []
        cooling: list[str] = []
        for model, server_url, _api_key in configs:
            endpoint = _endpoint_of(server_url)
            state = _cooling_state(model, endpoint)
            if state is None:
                active.append((model, server_url, _api_key))
            else:
                kind, _message = state
                # 只保留「模型@端点（类别）」：完整错误原文只在首次 _cooldown_model
                # 打印，冷却跳过每轮都刷 WARNING 会把容器日志淹没。
                cooling.append(f"{model}@{endpoint}（{kind}）")
        return active, cooling

    def _build_runnable(
        self,
        params: LLMParams,
        failures: list[_LLMFailure],
        configs: list[tuple[str, str, str]] | None = None,
    ):
        """构造「主模型 → 备用模型…」回退链（LangChain ``with_fallbacks``）

        - 无备用模型时直接返回主模型的可调用对象（行为与改造前一致）；
        - 有备用模型时，主模型抛异常（429 / 401 / 超时 / 5xx / 连接失败）自动按顺序
          尝试下一个，全部失败则抛出最后一个异常；
        - 结构化输出模式下每个模型先各自 ``with_structured_output``，再组回退链；
        - ``configs`` 显式传入时以它为准（调用方会先剔除处于冷却期的模型），
          不传则按「主模型 + 全部备用模型」构造。

        见 ``docs/LLM模型回退计划书.md``。
        """
        if configs is None:
            configs = self._model_configs(params)

        runnables: list = []
        for index, (model, server_url, api_key) in enumerate(configs, start=1):
            chat = self._build_chat_model(
                model=model,
                server_url=server_url,
                api_key=api_key,
                params=params,
            )
            callable_obj: object = chat
            if params.response_schema:
                schema_model = _create_model_from_schema(params.response_schema)
                callable_obj = chat.with_structured_output(
                    schema_model, method="json_schema"
                )
            runnables.append(
                _remember_failure(
                    model,
                    callable_obj,
                    failures,
                    index=index,
                    endpoint=_endpoint_of(server_url),
                )
            )

        if len(runnables) == 1:
            return runnables[0]

        logger.info(
            f"[LLMAction] 启用模型回退链: "
            f"{[model for model, _url, _key in configs]}"
        )
        return runnables[0].with_fallbacks(
            runnables[1:], exceptions_to_handle=(Exception,)
        )

    async def _call_text(
        self,
        runnable,
        messages: list,
        params: LLMParams,
    ) -> LLMResult:
        """纯文本模式"""
        ai_message: AIMessage = await runnable.ainvoke(messages)
        usage = _extract_usage(ai_message)
        content = (
            ai_message.content
            if isinstance(ai_message.content, str)
            else str(ai_message.content)
        )
        if params.strip_whitespace:
            content = content.strip()
        if params.max_content_length and len(content) > params.max_content_length:
            raise ValueError(
                f"LLM 输出长度 {len(content)} 超过上限 {params.max_content_length}，"
                f"疑似把思维链/说明整段当成答案输出，已按失败处理以便回退"
            )
        response_model = ai_message.response_metadata.get("model_name", params.model)
        # 尽力而为的启发式：应答模型名与请求模型不一致 → 说明用到了备用模型。
        # 不能只看 params.fallbacks：生产用 fallbacks_json 注入模型池，旧口径恒为 false。
        fallback_used = response_model != params.model
        if fallback_used:
            logger.info(
                f"[LLMAction] 请求模型 {params.model} 未应答，实际由 {response_model} 接管"
            )

        return LLMResult(
            content=content,
            role="assistant",
            model=response_model,
            usage=usage,
            is_structured=False,
            fallback_used=fallback_used,
        )

    async def _call_structured(
        self,
        runnable,
        messages: list,
        params: LLMParams,
    ) -> LLMResult:
        """结构化输出模式：LangChain with_structured_output 自动保证数据符合 schema"""
        ai_result: BaseModel = await runnable.ainvoke(messages)
        structured_data = ai_result.model_dump()
        content_text = json.dumps(structured_data, ensure_ascii=False, indent=2)

        usage = _extract_usage(
            getattr(
                ai_result, "usage_metadata", getattr(ai_result, "response_metadata", {})
            )
        )
        response_meta = getattr(ai_result, "response_metadata", None) or {}
        if not isinstance(response_meta, dict):
            response_meta = {}
        response_model = (
            response_meta.get("model_name") or response_meta.get("model") or params.model
        )

        return LLMResult(
            content=content_text,
            role="assistant",
            model=response_model,
            usage=usage,
            is_structured=True,
            structured_data=structured_data,
        )


# 自注册进内置动作注册表（base 的依赖倒置槽位，供控制流策略层按 action_id 查找）

register_action_class(LLMAction)


# ── 工具函数 ───────────────────────────────────────────────


@dataclass(frozen=True)
class _LLMFailure:
    """一次模型调用的失败现场（用于「全部失败」时的完整汇报）。

    ``with_fallbacks`` 内部只保留第一个异常（``langchain_core/runnables/
    fallbacks.py`` 里的 ``raise first_error``），备用模型的异常会被静默吞掉；
    因此只能在回退链的每一环外面包一层，把失败逐个记下来。这里固定三项：

    - ``label``：``模型@端点#序号``。LLM 列表里常见「同名模型 + 多个 key/中转站」，
      只记模型名无法区分到底哪个配置挂了；
    - ``kind``：错误类别（429 限流 / 401 鉴权 / 超时 / 连接失败 …），便于快速判断
      是「配额用尽」还是「key 写错」；
    - ``message``：脱敏 + 截断后的原始错误摘要。
    """

    label: str
    kind: str
    message: str


#: 错误文本 → 类别的兜底匹配表（HTTP 状态在 _classify_llm_error 里优先处理）
_LLM_ERROR_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    # 402 必须排在 429 前面：`insufficient_quota` 同时含 "quota"，放后面会被误判成限流
    (
        "402 余额不足",
        ("402", "insufficient balance", "insufficient_quota", "payment required"),
    ),
    ("429 限流", ("429", "rate limit", "rate_limit", "too many requests", "quota")),
    (
        "401 鉴权失败",
        ("401", "unauthorized", "invalid api key", "invalid_api_key", "authentication"),
    ),
    ("403 无权限", ("403", "forbidden", "permission denied", "no permission")),
    ("404 模型或端点不存在", ("404", "not found", "model_not_found", "does not exist")),
    (
        "5xx 服务端错误",
        ("500", "502", "503", "504", "internal server error", "bad gateway"),
    ),
    (
        "连接失败",
        ("connection", "connect", "econnrefused", "getaddrinfo", "network", "proxy"),
    ),
    ("超时", ("timeout", "timed out", "read timeout")),
)

def _endpoint_of(server_url: str | None) -> str:
    """取端点标识（host:port），不把完整 URL/query 带进通知。"""
    if not server_url:
        return "-"
    parsed = urlparse(server_url if "://" in server_url else f"http://{server_url}")
    return parsed.netloc or server_url


def _classify_llm_error(exc: BaseException) -> str:
    """给异常归类（优先 status_code，其次异常类型，最后文本关键字）。"""
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "超时"

    status = getattr(exc, "status_code", None)
    if status is None:
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
    if isinstance(status, int):
        if status == 402:
            return "402 余额不足"
        if status == 429:
            # 「当天免费额度用尽」与「瞬时被限流」处置不同：前者继续重试只会白等，
            # 必须识别出来交给模型健康冷却（见 _cooldown_model）。
            text = str(exc).lower()
            if any(
                needle in text
                for needle in (
                    "free-models-per-day",
                    "per day",
                    "daily",
                    "quota",
                    "credit",
                    "insufficient",
                )
            ):
                return "429 额度耗尽"
            return "429 限流"
        if status == 401:
            return "401 鉴权失败"
        if status == 403:
            return "403 无权限"
        if status == 404:
            return "404 模型或端点不存在"
        if 500 <= status < 600:
            return "5xx 服务端错误"
        return f"HTTP {status}"

    text = str(exc).lower()
    for kind, needles in _LLM_ERROR_KEYWORDS:
        if any(needle in text for needle in needles):
            return kind
    return "调用失败"


# ── 模型健康冷却（进程内） ─────────────────────────────────
#
# 背景（2026-11-06 run 4e7b37d）：主模型 openrouter free 当日额度耗尽、备用
# siliconflow 余额不足（402），75 次调用里有 60 次失败，其中慢的 130s，累计
# 1730s（占整轮 27%），但每次失败都是「换个模型再来一遍」的固定流程。
# 这类错误（401/402/403/404/额度耗尽）在几分钟内不可能自愈，本轮内重复调用
# 只是浪费墙钟时间。这里用一个进程内冷却表：某模型命中致命错误后进入冷却，
# 后续步骤在构造回退链时直接跳过它；冷却到期自动恢复（进程重启也会恢复）。
#
# 注意：只冷却「确定性失败」，瞬时 429 限流 / 超时 / 5xx 不进冷却——它们本来
# 就靠回退链即时切换，冷却反而会把可用模型锁死。

#: key = f"{model}@{endpoint}", value = (monotonic 截止时间, 错误类别, 错误摘要)
_MODEL_COOLDOWN: dict[str, tuple[float, str, str]] = {}

#: 兜底冷却时长（秒）：不属于「按类别分级」的致命错误用它。
_MODEL_COOLDOWN_SECONDS = 600.0

#: 命中即冷却的错误类别
_COOLDOWN_KINDS: frozenset[str] = frozenset(
    {"401 鉴权失败", "402 余额不足", "403 无权限", "404 模型或端点不存在", "429 额度耗尽"}
)
#: 额度耗尽按天恢复：冷却到次日 0 点，但至少 30 分钟（刚充值时不会锁死太久）
_DAILY_QUOTA_KINDS: frozenset[str] = frozenset({"429 额度耗尽", "402 余额不足"})
#: 鉴权 / 无权限 / 模型下线：固定 30 分钟
_AUTH_KINDS: frozenset[str] = frozenset(
    {"401 鉴权失败", "403 无权限", "404 模型或端点不存在"}
)
_MIN_AUTH_COOLDOWN_SECONDS = 30 * 60.0

#: 已告警过的冷却项：key -> monotonic 截止时间（同一窗口内只 WARNING 一次）
_COOLDOWN_WARNED: dict[str, float] = {}


def reset_model_cooldown() -> None:
    """清空模型冷却表与告警去重表（测试与「配置变更后立即重试」用）"""
    _MODEL_COOLDOWN.clear()
    _COOLDOWN_WARNED.clear()


def _cooldown_key(model: str, endpoint: str) -> str:
    return f"{model}@{endpoint}"


def _cooling_state(model: str, endpoint: str) -> tuple[str, str] | None:
    """模型处于冷却期时返回 (类别, 摘要)，否则返回 None（过期项顺手清理）"""
    key = _cooldown_key(model, endpoint)
    item = _MODEL_COOLDOWN.get(key)
    if item is None:
        return None
    until, kind, message = item
    if until <= time.monotonic():
        _MODEL_COOLDOWN.pop(key, None)
        return None
    return kind, message


def _cooldown_seconds(kind: str) -> float:
    """按错误类别决定冷却窗口（秒），见 docs/LLM模型回退计划书.md §5.2。"""
    if kind in _DAILY_QUOTA_KINDS:
        try:
            tz = ZoneInfo(settings.app_timezone)
        except Exception:  # noqa: BLE001 - 时区配置错误不能阻塞冷却
            tz = None
        now = datetime.now(tz) if tz is not None else datetime.now()
        next_midnight = (now + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        return max((next_midnight - now).total_seconds(), _MIN_AUTH_COOLDOWN_SECONDS)
    if kind in _AUTH_KINDS:
        return _MIN_AUTH_COOLDOWN_SECONDS
    return _MODEL_COOLDOWN_SECONDS


def _cooldown_model(model: str, endpoint: str, kind: str, message: str) -> None:
    """把模型标记为短路状态；非致命类别直接忽略。

    完整错误原文只在**首次**进入冷却时 WARNING，后续同键命中降为 DEBUG：
    一次运行几十次失败都带完整 429/403 原文会淹没容器日志。
    """
    if kind not in _COOLDOWN_KINDS:
        return
    key = _cooldown_key(model, endpoint)
    first = _cooling_state(model, endpoint) is None
    duration = _cooldown_seconds(kind)
    _MODEL_COOLDOWN[key] = (time.monotonic() + duration, kind, message)
    if first:
        logger.warning(
            f"[LLMAction] 模型 {model}@{endpoint} 命中 {kind}，"
            f"冷却 {duration:.0f}s：{message}"
        )
    else:
        logger.debug(
            f"[LLMAction] 模型 {model}@{endpoint} 再次命中 {kind}，"
            f"冷却延长至 {duration:.0f}s"
        )


def _log_cooling(cooling: list[str]) -> None:
    """冷却跳过告警降噪：同一 (model, endpoint) 一个冷却窗口内只 WARNING 一次。"""
    if not cooling:
        return
    now = time.monotonic()
    fresh: list[str] = []
    repeated: list[str] = []
    for entry in cooling:
        key = entry.split("（", 1)[0]
        if _COOLDOWN_WARNED.get(key, 0.0) > now:
            repeated.append(entry)
            continue
        fresh.append(entry)
        item = _MODEL_COOLDOWN.get(key)
        _COOLDOWN_WARNED[key] = item[0] if item else now + _MODEL_COOLDOWN_SECONDS
    if fresh:
        logger.warning(f"[LLMAction] 跳过处于冷却期的模型：{'；'.join(fresh)}")
    if repeated:
        logger.debug(
            f"[LLMAction] 跳过处于冷却期的模型（已告警过）：{'；'.join(repeated)}"
        )


def _format_llm_failures(
    failures: list[_LLMFailure],
    *,
    limit: int = 8,
    max_length: int = 1200,
) -> str:
    """把逐模型失败汇总成一行可读文本。

    - 最多展开 ``limit`` 条（每条含端点与类别），其余按类别计数，避免被长度截断后
      「后面的错误全部消失」；
    - 总长再兜一层 ``max_length``，防止单条超长报错（整页 HTML）把通知撑爆。
    """
    if not failures:
        return ""
    parts = [f"{f.label} {f.kind}：{f.message}" for f in failures[:limit]]
    rest = failures[limit:]
    if rest:
        counter = Counter(f.kind for f in rest)
        summary = "、".join(f"{kind}×{count}" for kind, count in counter.most_common())
        parts.append(f"其余 {len(rest)} 条：{summary}")
    text = "；".join(parts)
    return text if len(text) <= max_length else f"{text[:max_length]}…"


def _failure_logs(failures: list[_LLMFailure]) -> list[str]:
    """逐条失败日志（全量、不省略），供动作日志留痕与前端展开排查。"""
    return [f"LLM 模型失败 {f.label}（{f.kind}）：{f.message}" for f in failures]


def _failure_details(failures: list[_LLMFailure]) -> dict[str, Any] | None:
    """失败的结构化明细（写入 `ActionResult.error_details` → 动作日志 result_data）。

    `error` 是给人/通知看的文本摘要，超过列宽还会被截断；这里是机器可读版本，
    前端可据此按类别聚合（「3 个 401、2 个 429」）而不必解析字符串。
    """
    if not failures:
        return None
    return {
        "model_count": len(failures),
        "llm_failures": [asdict(item) for item in failures],
    }


def _remember_failure(
    model: str,
    runnable: object,
    failures: list[_LLMFailure],
    *,
    index: int = 1,
    endpoint: str = "-",
):
    """把模型包一层：失败时记录「哪个配置、什么类别、什么错误」再原样抛出

    ``with_fallbacks`` 只抛出第一个异常、不保留备用模型的失败原因
    （「主模型 429 / 备用模型 401」这种现场会只剩 429）。这里在回退链内逐模型记录，
    上层汇总成一条完整说明。
    """
    label = f"{model}@{endpoint}#{index}"

    async def _run(messages):
        try:
            return await runnable.ainvoke(messages)  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001 - 记完再抛，交给回退链处理
            kind = _classify_llm_error(exc)
            message = " ".join(_scrub_secrets(str(exc)).split())[:200]
            failures.append(_LLMFailure(label=label, kind=kind, message=message))
            logger.warning(f"[LLMAction] 模型 {label} 调用失败（{kind}）: {message}")
            # 确定性失败（密钥失效 / 欠费 / 模型下线 / 当日额度耗尽）→ 本轮内跳过该模型，
            # 避免「每条数据都拿同一个坏模型重试一遍」把整轮时间耗光。
            _cooldown_model(model, endpoint, kind, message)
            raise

    return RunnableLambda(_run)


def _extract_usage(msg: Any) -> Dict[str, int]:
    """从消息中提取 token 用量"""
    usage: Dict[str, int] = {}

    if hasattr(msg, "usage_metadata") and msg.usage_metadata:
        um = msg.usage_metadata
        usage = {
            "input_tokens": getattr(um, "input_tokens", 0) or 0,
            "output_tokens": getattr(um, "output_tokens", 0) or 0,
            "total_tokens": getattr(um, "total_tokens", 0) or 0,
        }
    elif hasattr(msg, "response_metadata") and msg.response_metadata.get("token_usage"):
        tu = msg.response_metadata["token_usage"]
        usage = {
            "prompt_tokens": tu.get("prompt_tokens", 0),
            "completion_tokens": tu.get("completion_tokens", 0),
            "total_tokens": tu.get("total_tokens", 0),
        }

    return usage
