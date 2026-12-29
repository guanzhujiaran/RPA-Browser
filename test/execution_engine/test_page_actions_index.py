"""页面内置动作（switch_page / close_page 按索引）单测。

覆盖「页面操作统一走执行接口」后的动作语义：

- ``switch_page``：按索引激活页面，越界 / 已关闭时返回可读错误；
- ``close_page`` 的 ``page_index`` 分支：不能关最后一页、不能关被工作流占用的别名页。

用 FakePage 替身，不依赖真实浏览器。
"""

from __future__ import annotations

import pytest

from app.services.RPA_browser.session.page_registry import page_registry
from app.services.execution.actions.page_actions import (
    ClosePageAction,
    SwitchPageAction,
)

KEY = (100, 200)


class FakePage:
    """最小 Page 替身：只实现页面动作与注册表用到的接口。"""

    def __init__(self, context: "FakeContext", title: str = "page") -> None:
        self.context = context
        self.closed = False
        self.url = "about:blank"
        self.title_text = title
        self.activated = 0

    def is_closed(self) -> bool:
        return self.closed

    async def close(self) -> None:
        self.closed = True

    async def bring_to_front(self) -> None:
        self.activated += 1

    async def title(self) -> str:
        return self.title_text

    async def goto(self, url: str, **_kwargs) -> None:
        self.url = url


class FakeContext:
    def __init__(self) -> None:
        self._pages: list[FakePage] = []

    @property
    def pages(self) -> list[FakePage]:
        """真实浏览器里关闭的页会立刻从 context.pages 消失。"""
        return [p for p in self._pages if not p.closed]

    def add(self, title: str = "page") -> FakePage:
        page = FakePage(self, title)
        self._pages.append(page)
        return page

    async def new_page(self) -> FakePage:
        """页面注册表 open_page 建页入口。"""
        return self.add("new")


def make_action(cls, page, params: dict, run_id: str = "run-1"):
    """构造动作并注入执行元信息（页面别名按 (mid, browser_id) 归属）。"""
    action = cls.new_action(mid=KEY[0], page=page, variables={}, params=params)
    action.exec_meta = {"browser_id": KEY[1], "execution_id": run_id}
    return action


@pytest.fixture
def context() -> FakeContext:
    ctx = FakeContext()
    ctx.add("main")
    ctx.add("tab-1")
    return ctx


@pytest.fixture(autouse=True)
def _cleanup_registry():
    """别名登记是全局单例，用例结束必须清理，避免影响其它测试。"""
    yield
    page_registry.drop_session(KEY)


async def test_switch_page_activates_target(context: FakeContext) -> None:
    """按索引切换：目标页 bring_to_front，返回索引 / url / title。"""
    first = context.pages[0]
    action = make_action(SwitchPageAction, first, {"page_index": 1})

    result = await action._execute()

    assert result.success is True
    assert context.pages[1].activated == 1
    assert result.data.page_index == 1
    assert result.data.title == "tab-1"


async def test_switch_page_rejects_out_of_range(context: FakeContext) -> None:
    action = make_action(SwitchPageAction, context.pages[0], {"page_index": 5})

    result = await action._execute()

    assert result.success is False
    assert "超出范围" in (result.error or "")


async def test_close_page_by_index_closes_target(context: FakeContext) -> None:
    action = make_action(ClosePageAction, context.pages[0], {"page_index": 1})

    result = await action._execute()

    assert result.success is True
    assert result.data["closed"] is True
    assert result.data["remaining_pages"] == 1


async def test_close_page_rejects_last_page() -> None:
    ctx = FakeContext()
    only = ctx.add("only")
    action = make_action(ClosePageAction, only, {"page_index": 0})

    result = await action._execute()

    assert result.success is False
    assert "最后一个页面" in (result.error or "")


async def test_close_page_by_index_rejects_alias_page(context: FakeContext) -> None:
    """工作流占用的别名页不允许按索引手动关闭。"""
    main = context.pages[0]
    alias_page = await page_registry.open_page(
        KEY, alias="job1", opener=main, owner_run_id="run-1", capacity=5
    )
    assert context.pages[2] is alias_page

    action = make_action(ClosePageAction, main, {"page_index": 2})
    result = await action._execute()

    assert result.success is False
    assert "不能手动关闭" in (result.error or "")
    assert alias_page.closed is False


async def test_close_page_allows_bound_main_without_workflow(
    context: FakeContext,
) -> None:
    """main 登记为默认别名但无活跃工作流时，允许手动关闭（之前被误判占用）。"""
    main = context.pages[0]
    page_registry.bind_main(KEY, main)  # 工作流运行过的残留登记，owner 为空

    action = make_action(ClosePageAction, main, {"page_index": 0})
    result = await action._execute()

    assert result.success is True
    assert main.closed is True
    assert result.data["closed"] is True


async def test_close_page_rejects_page_locked_by_active_workflow(
    context: FakeContext, monkeypatch
) -> None:
    """main 被活跃工作流占用时仍禁止手动关闭。"""
    from app.services.RPA_browser.session.live_service import live_service

    main = context.pages[0]
    page_registry.bind_main(KEY, main)
    monkeypatch.setattr(
        live_service, "is_page_workflow_locked", lambda *args, **kwargs: True
    )

    action = make_action(ClosePageAction, main, {"page_index": 0})
    result = await action._execute()

    assert result.success is False
    assert "不能手动关闭" in (result.error or "")
    assert main.closed is False


async def test_close_page_by_alias_still_works(context: FakeContext) -> None:
    """别名分支保持原语义：按别名关闭并释放容量。"""
    main = context.pages[0]
    await page_registry.open_page(
        KEY, alias="job1", opener=main, owner_run_id="run-1", capacity=5
    )

    action = make_action(ClosePageAction, main, {"name": "job1"})
    result = await action._execute()

    assert result.success is True
    assert result.data["closed"] is True
    assert result.data["page_alias"] == "job1"
