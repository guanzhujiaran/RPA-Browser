"""页面别名注册表单测（FakePage，不依赖真实浏览器）。"""

from __future__ import annotations

import asyncio

import pytest

from app.services.RPA_browser.session.page_registry import (
    DEFAULT_PAGE_ALIAS,
    PageRegistry,
    PageRegistryError,
)
from app.services.RPA_browser.session.page_health import mark_crashed

KEY = (100, 200)


class FakePage:
    """最小 Page 替身：只实现注册表用到的接口。"""

    def __init__(self, context: "FakeContext") -> None:
        self.context = context
        self.closed = False
        self.url = "about:blank"

    def is_closed(self) -> bool:
        return self.closed

    async def close(self) -> None:
        self.closed = True

    async def bring_to_front(self) -> None:
        return None

    async def goto(self, url: str, **_kwargs) -> None:
        self.url = url


class FakeContext:
    def __init__(self) -> None:
        self._pages: list[FakePage] = []

    @property
    def pages(self) -> list[FakePage]:
        """真实浏览器里关闭的页会立刻从 context.pages 消失。"""
        return [p for p in self._pages if not p.closed]

    async def new_page(self) -> FakePage:
        page = FakePage(self)
        self._pages.append(page)
        return page


@pytest.fixture
def registry() -> PageRegistry:
    return PageRegistry()


@pytest.fixture
def opener() -> FakePage:
    context = FakeContext()
    page = FakePage(context)
    context._pages.append(page)  # noqa: SLF001 - 测试直接填充底层列表
    return page


async def test_open_and_get_alias(registry: PageRegistry, opener: FakePage) -> None:
    """按别名打开后可取回同一页面对象。"""
    page = await registry.open_page(
        KEY,
        alias="job1",
        opener=opener,
        owner_run_id="run-1",
        url="https://example.com",
        capacity=5,
    )

    assert registry.get(KEY, "job1") is page
    assert page.url == "https://example.com"
    assert registry.list_aliases(KEY, "run-1") == ["job1"]


async def test_duplicate_alias_rejected(registry: PageRegistry, opener: FakePage) -> None:
    """同一会话内别名不可重复。"""
    await registry.open_page(
        KEY, alias="job1", opener=opener, owner_run_id="run-1", capacity=5
    )

    with pytest.raises(PageRegistryError):
        await registry.open_page(
            KEY, alias="job1", opener=opener, owner_run_id="run-2", capacity=5
        )


async def test_capacity_waits_instead_of_closing(
    registry: PageRegistry, opener: FakePage
) -> None:
    """页面满且无可回收页时等待；close_page 释放后立即放行。"""
    context = opener.context
    registry.bind_main(KEY, opener)  # main 被引用，不可回收
    assert len(context.pages) == 1  # opener 占 1 个位置

    await registry.open_page(
        KEY, alias="a", opener=opener, owner_run_id="run-1", capacity=2
    )
    assert len(context.pages) == 2  # 已满

    waiter = asyncio.create_task(
        registry.open_page(
            KEY,
            alias="b",
            opener=opener,
            owner_run_id="run-1",
            capacity=2,
            acquire_timeout=10,
        )
    )
    await asyncio.sleep(0.1)
    assert not waiter.done()
    assert len(context.pages) == 2  # 关键：没有被偷偷关闭任何页面

    await registry.close_page(KEY, alias="a")
    await asyncio.wait_for(waiter, timeout=2)
    assert registry.get(KEY, "b") is not None


async def test_acquire_timeout_reports_error(
    registry: PageRegistry, opener: FakePage
) -> None:
    """等待空位超时返回可读错误（不关页）。"""
    registry.bind_main(KEY, opener)  # main 被引用，不可回收
    # opener 占 1 个位置，capacity=2 时再开一个即满
    await registry.open_page(
        KEY, alias="a", opener=opener, owner_run_id="run-1", capacity=2
    )

    with pytest.raises(PageRegistryError) as exc:
        await registry.open_page(
            KEY,
            alias="b",
            opener=opener,
            owner_run_id="run-1",
            capacity=2,
            acquire_timeout=0.05,
        )
    assert "等待空闲页面超时" in str(exc.value)


async def test_close_owned_only_closes_own_pages(
    registry: PageRegistry, opener: FakePage
) -> None:
    """运行结束只清理自己打开的页，main 与其它运行不受影响。"""
    registry.bind_main(KEY, opener)
    await registry.open_page(
        KEY, alias="mine", opener=opener, owner_run_id="run-1", capacity=5
    )
    await registry.open_page(
        KEY, alias="theirs", opener=opener, owner_run_id="run-2", capacity=5
    )

    closed = await registry.close_owned(KEY, "run-1")

    assert closed == ["mine"]
    assert registry.get(KEY, "mine") is None
    assert registry.get(KEY, "theirs") is not None
    assert registry.get(KEY, DEFAULT_PAGE_ALIAS) is opener


async def test_main_cannot_be_closed(registry: PageRegistry, opener: FakePage) -> None:
    """默认页面 main 不允许关闭。"""
    registry.bind_main(KEY, opener)

    with pytest.raises(PageRegistryError):
        await registry.close_page(KEY, alias=DEFAULT_PAGE_ALIAS)


async def test_foreign_page_cannot_be_closed(
    registry: PageRegistry, opener: FakePage
) -> None:
    """不能关闭属于其它运行的页面。"""
    await registry.open_page(
        KEY, alias="theirs", opener=opener, owner_run_id="run-2", capacity=5
    )

    with pytest.raises(PageRegistryError):
        await registry.close_page(KEY, alias="theirs", run_id="run-1")


async def test_full_prefers_recycling_unreferenced_pages(
    registry: PageRegistry, opener: FakePage
) -> None:
    """满了优先回收未标记页，绝不关闭工作流引用的别名页。"""
    registry.bind_main(KEY, opener)  # main 被引用
    await registry.open_page(
        KEY, alias="a", opener=opener, owner_run_id="run-1", capacity=3
    )
    manual = await registry.create_page(KEY, opener=opener, capacity=3)
    assert len(opener.context.pages) == 3  # main + a + manual，已满

    # 再开别名页：应回收 manual（未标记），而不是等待或关闭 a
    await registry.open_page(
        KEY,
        alias="b",
        opener=opener,
        owner_run_id="run-1",
        capacity=3,
        acquire_timeout=1,
    )

    assert manual.is_closed() is True
    assert registry.get(KEY, "a") is not None
    assert registry.get(KEY, "b") is not None
    assert len(opener.context.pages) == 3


async def test_manual_close_of_referenced_page_is_detected(
    registry: PageRegistry, opener: FakePage
) -> None:
    """手动关闭前可按页面对象反查到别名（工作流占用检查）。"""
    registry.bind_main(KEY, opener)
    page = await registry.open_page(
        KEY, alias="job", opener=opener, owner_run_id="run-1", capacity=5
    )

    assert registry.find_alias(KEY, page) == "job"
    assert registry.is_referenced(KEY, page) is True
    # 未被登记的页反查不到
    assert registry.find_alias(KEY, opener) == "main"


# ── 页面替换事件（WebRTC 帧源重绑依赖） ──


async def test_replace_page_notifies_listener(
    registry: PageRegistry, opener: FakePage
) -> None:
    """动作层重建页面后 replace_page 必须广播 old → new。"""
    registry.bind_main(KEY, opener)
    events: list[tuple] = []
    registry.add_replace_listener(lambda key, old, new: events.append((key, old, new)))
    new = await opener.context.new_page()

    assert registry.replace_page(opener, new) == 1
    assert events == [(KEY, opener, new)]


async def test_peek_keeps_crashed_entry(
    registry: PageRegistry, opener: FakePage
) -> None:
    """peek 只读窥视：崩溃登记必须保留，否则 replace_page 广播不了 old → new。"""
    registry.bind_main(KEY, opener)
    mark_crashed(opener)

    assert registry.peek(KEY, DEFAULT_PAGE_ALIAS) is opener
    # get 会顺手清理崩溃登记（用于「取可用页」的调用方）
    assert registry.get(KEY, DEFAULT_PAGE_ALIAS) is None
    assert registry.peek(KEY, DEFAULT_PAGE_ALIAS) is None


async def test_resolve_fallback_notifies_listener(
    registry: PageRegistry, opener: FakePage
) -> None:
    """登记页崩溃、回退到调用方页面时也要广播（否则帧源永远绑在死页上）。"""
    registry.bind_main(KEY, opener)
    events: list[tuple] = []
    registry.add_replace_listener(lambda key, old, new: events.append((key, old, new)))
    mark_crashed(opener)
    fallback = await opener.context.new_page()

    resolved = await registry.resolve(KEY, DEFAULT_PAGE_ALIAS, fallback=fallback)

    assert resolved is fallback
    assert events == [(KEY, opener, fallback)]


async def test_resolve_rebuild_restores_url_and_notifies(
    registry: PageRegistry, opener: FakePage
) -> None:
    """页面崩溃且无 fallback：重建页面、恢复原 URL，并广播替换事件。"""
    opener.url = "https://example.com/dynamic/123"
    registry.bind_main(KEY, opener)
    events: list[tuple] = []
    registry.add_replace_listener(lambda key, old, new: events.append((key, old, new)))
    mark_crashed(opener)

    resolved = await registry.resolve(KEY, DEFAULT_PAGE_ALIAS)

    assert resolved is not None and resolved is not opener
    assert resolved.url == "https://example.com/dynamic/123"
    assert events == [(KEY, opener, resolved)]


async def test_resolve_is_serialized_for_same_session(
    registry: PageRegistry, opener: FakePage
) -> None:
    """并发自愈只允许建一个新页（动作 / 引擎 / WebRTC 看门狗会同时触发）。"""
    registry.bind_main(KEY, opener)
    mark_crashed(opener)

    first, second = await asyncio.gather(
        registry.resolve(KEY, DEFAULT_PAGE_ALIAS),
        registry.resolve(KEY, DEFAULT_PAGE_ALIAS),
    )

    assert first is second
    assert len(opener.context.pages) == 1  # 旧页已关闭，只剩重建页


def test_engine_crash_retry_respects_safety_flag() -> None:
    """动作声明 crash_retry_safe=False 时（点击已派发），引擎不得重试。"""
    from app.services.execution.actions.base import ActionResult
    from app.services.execution.engine import ExecutionEngine

    safe = ActionResult(success=False, error="Target crashed")
    unsafe = ActionResult(
        success=False,
        error="Target crashed",
        error_details={"crash_retry_safe": False},
    )

    assert ExecutionEngine._crash_retry_allowed(safe) is True
    assert ExecutionEngine._crash_retry_allowed(unsafe) is False


async def test_retry_after_page_crash_retries_once_and_restores_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """崩溃重建重试只执行一次，并把崩溃前 URL 交给 recover_page 恢复。"""
    from app.services.execution import engine as engine_module
    from app.services.execution.actions.base import ActionResult
    from app.services.execution.engine import ExecutionEngine

    old_page = FakePage(FakeContext())
    old_page.url = "https://example.com/dynamic/9"
    new_page = FakePage(FakeContext())
    captured: dict = {}

    async def fake_recover(page, *, restore_url=None):
        captured["page"] = page
        captured["restore_url"] = restore_url
        return new_page

    class FakeAction:
        page = old_page
        calls = 0

        async def execute(self):
            self.calls += 1
            return ActionResult(success=True)

    monkeypatch.setattr(engine_module, "recover_page", fake_recover)
    monkeypatch.setattr(engine_module.page_registry, "replace_page", lambda old, new: 1)

    action = FakeAction()
    result = await ExecutionEngine()._retry_after_page_crash(
        action,
        registry_key=None,
        page_alias=DEFAULT_PAGE_ALIAS,
        owner_run_id="",
        current_page=old_page,
        action_id="wait_for_response",
    )

    assert result is not None and result.success
    assert action.calls == 1, "重建后只允许重试一次"
    assert action.page is new_page
    assert captured["restore_url"] == "https://example.com/dynamic/9"
