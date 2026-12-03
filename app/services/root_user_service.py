"""root 身份解析（无请求上下文场景）。

有请求上下文时 root 身份由网关经 ``x-bili-role`` 注入，FastAPI 依赖直接判定
（见 ``app/utils/depends/admin_depends.py`` 的 ``require_root``）；但定时任务预检、
计费心跳、重启兜底收口这些路径**没有请求上下文**，手上只有运行记录里的 ``mid``，
只能按 mid 反查：

- root 的权威存储是 pptr 用户表 ``TUserInfo.role``（网关 ``/identify`` 同一数据源）；
- RPA 不直连 pptr Postgres，走 be-message 的 ``message.pptr.rpc.get_user_info``
  （契约见 ``bili_common.rpc.pptr_user``），与站内通知 / GeoIP 共用同一 RPC 客户端。

弱依赖 + fail-closed：RPC 未连接 / 超时 / 返回非 0 / 用户不存在 → 一律视为非 root。
绝不能因为查不到身份就放行「免时长校验 / 免计费」，否则 be-message 抖动时所有用户
都会被临时当成 root。

进程内 TTL 缓存：预检、心跳、最终结算会在短时间内反复询问同一个 mid；角色变更属
低频操作，60s 的滞后可接受。
"""

from __future__ import annotations

import time

from bili_common.models.pptr_user_gateway import ROLE_ROOT
from bili_common.models.response import StandardResponse
from bili_common.rpc.base import RpcMethodName, pptr_routing_key_for
from bili_common.rpc.pptr_user import PptrGetUserInfoParams, PptrUserProfile
from loguru import logger

from app.services.mq.rpc_client import rpc_client

# 身份查询结果缓存时长（秒）：角色变更低频，60s 滞后足够，且能让一次心跳里
# 的「同一 mid 多次判定」只打一次 RPC。
_CACHE_TTL_SECONDS = 60.0

# 身份查询超时（秒）：预检 / 心跳都在关键路径上，be-message 不可用时必须快速
# 降级为「非 root」继续按普通用户口径处理，不能拖住整个运行。
_FETCH_TIMEOUT_SECONDS = 2.0

# 缓存条目上限：超过后整体清空（进程内缓存，无持久化需求）
_CACHE_MAX_SIZE = 4096

_cache: dict[int, tuple[float, bool]] = {}


async def _fetch_role(mid: int) -> str | None:
    """按 mid 反查 pptr 用户角色；查不到（未连接 / 超时 / 失败 / 不存在）返回 None"""
    routing_key = pptr_routing_key_for(RpcMethodName.GET_USER_INFO)
    if not rpc_client.connected:
        logger.warning(f"[RootUser] RPC 未连接，按非 root 处理: mid={mid}")
        return None

    params = PptrGetUserInfoParams(uid=mid)
    try:
        resp = await rpc_client.call(
            routing_key,
            params.model_dump(mode="json"),
            timeout=_FETCH_TIMEOUT_SECONDS,
        )
    except Exception as e:  # noqa: BLE001 - 身份查询是弱依赖，失败按非 root 降级
        logger.warning(
            f"[RootUser] 角色查询失败，按非 root 处理: mid={mid}, "
            f"routing_key={routing_key}, error={type(e).__name__}: {e}"
        )
        return None

    payload = StandardResponse[PptrUserProfile].model_validate(resp)
    if payload.code != 0 or payload.data is None:
        logger.warning(
            f"[RootUser] 角色查询返回失败码，按非 root 处理: mid={mid}, "
            f"code={payload.code}, msg={payload.msg}"
        )
        return None
    return payload.data.role


class RootUserService:
    """按 mid 判定 root 身份（无请求上下文场景的唯一入口）"""

    @staticmethod
    async def is_root(mid: int) -> bool:
        """该 mid 是否为 root 用户（fail-closed：查不到即为 False）"""
        mid = int(mid)
        now = time.monotonic()
        cached = _cache.get(mid)
        if cached is not None and now - cached[0] < _CACHE_TTL_SECONDS:
            return cached[1]

        role = await _fetch_role(mid)
        is_root = role == ROLE_ROOT
        if len(_cache) >= _CACHE_MAX_SIZE:
            _cache.clear()
        _cache[mid] = (now, is_root)
        return is_root

    @staticmethod
    def invalidate(mid: int) -> None:
        """丢弃某个 mid 的缓存（角色刚发生变更时由调用方显式刷新）"""
        _cache.pop(int(mid), None)

    @staticmethod
    def clear_cache() -> None:
        """清空全部缓存（供测试与角色批量变更场景使用）"""
        _cache.clear()


__all__ = ["RootUserService"]
