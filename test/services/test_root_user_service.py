"""root 身份解析测试（纯逻辑，不连 RabbitMQ / 不连数据库）。

覆盖「无请求上下文按 mid 反查 root」的唯一入口：定时运行预检、计费心跳、
最终结算、重启兜底都依赖它做 root 豁免。要求：
- 角色 == root 才算 root；
- RPC 未连接 / 抛异常 / 返回非 0 一律 fail-closed（按非 root 处理）；
- TTL 内命中缓存，不重复打 RPC。
"""

from typing import Any

import pytest

from app.services import root_user_service as root_mod
from app.services.root_user_service import RootUserService


class _FakeRpcClient:
    """最小 RPC 客户端替身：记录调用次数并返回预设响应"""

    def __init__(
        self,
        response: dict[str, Any] | None = None,
        *,
        connected: bool = True,
        exc: Exception | None = None,
    ) -> None:
        self.connected = connected
        self.calls: list[str] = []
        self._response = response or {"code": 0, "msg": "success", "data": None}
        self._exc = exc

    async def call(
        self, routing_key: str, payload: dict[str, Any], timeout: float = 0.0
    ) -> dict[str, Any]:
        self.calls.append(routing_key)
        if self._exc is not None:
            raise self._exc
        return self._response


@pytest.fixture(autouse=True)
def _clear_root_cache():
    """每个用例都从空缓存开始，避免 TTL 缓存互相污染"""
    RootUserService.clear_cache()
    yield
    RootUserService.clear_cache()


async def test_root_role_is_root(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeRpcClient(
        {"code": 0, "msg": "success", "data": {"uid": 1, "role": "root"}}
    )
    monkeypatch.setattr(root_mod, "rpc_client", fake)

    assert await RootUserService.is_root(1) is True
    assert fake.calls == ["message.pptr.rpc.get_user_info"]


async def test_normal_role_is_not_root(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeRpcClient(
        {"code": 0, "msg": "success", "data": {"uid": 1, "role": "level3"}}
    )
    monkeypatch.setattr(root_mod, "rpc_client", fake)

    assert await RootUserService.is_root(1) is False


async def test_rpc_error_falls_back_to_non_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """be-message 不可用时绝不能把所有人当 root 放行"""
    fake = _FakeRpcClient(exc=TimeoutError("RPC 请求超时（2.0s）"))
    monkeypatch.setattr(root_mod, "rpc_client", fake)

    assert await RootUserService.is_root(1) is False


async def test_rpc_not_connected_falls_back_to_non_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeRpcClient(connected=False)
    monkeypatch.setattr(root_mod, "rpc_client", fake)

    assert await RootUserService.is_root(1) is False
    assert fake.calls == []


async def test_non_zero_code_falls_back_to_non_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeRpcClient({"code": 404, "msg": "用户不存在", "data": {"uid": 1}})
    monkeypatch.setattr(root_mod, "rpc_client", fake)

    assert await RootUserService.is_root(1) is False


async def test_result_cached_within_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeRpcClient(
        {"code": 0, "msg": "success", "data": {"uid": 1, "role": "root"}}
    )
    monkeypatch.setattr(root_mod, "rpc_client", fake)

    assert await RootUserService.is_root(1) is True
    assert await RootUserService.is_root(1) is True
    assert len(fake.calls) == 1


async def test_invalidate_refetches(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeRpcClient(
        {"code": 0, "msg": "success", "data": {"uid": 1, "role": "root"}}
    )
    monkeypatch.setattr(root_mod, "rpc_client", fake)

    assert await RootUserService.is_root(1) is True
    RootUserService.invalidate(1)
    assert await RootUserService.is_root(1) is True
    assert len(fake.calls) == 2
