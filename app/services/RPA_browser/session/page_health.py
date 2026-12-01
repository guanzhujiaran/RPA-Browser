"""浏览器页面健康检查与崩溃自愈（通用机制，不含任何站点逻辑）。

Chrome 的 renderer 进程可能因内存压力 / 渲染异常直接崩溃，Playwright 侧表现为：

- 等待元素：``Locator.wait_for: Target crashed``
- 导航：``Page.goto: Page crashed``
- 求值 / 截图：``Page.xxx: Target crashed``

崩溃后 ``page.is_closed()`` **仍然返回 False**：Page 对象还在，只是它绑定的 renderer
已经没了，之后每次调用都会立刻抛 ``TargetClosedError``（Call log 里是 ``Page crashed``）。
所以「只判 ``is_closed``」的存活判断会把死页面当成活页面继续下发，一次崩溃会让整轮
运行的剩余步骤全部瞬间失败（实测：崩溃后每条 navigate 的耗时都是 0s）。

本模块只提供「机制」，供页面注册表 / 动作层复用：

- ``attach_crash_watcher``：页面创建处统一挂 ``crash`` 事件，崩溃即打标；
- ``is_crashed`` / ``is_usable``：健康判定（关闭 + 崩溃）；
- ``is_crash_error``：从异常文本识别崩溃（事件回调可能晚于异常到达，双保险）；
- ``recover_page``：在同一个 context 下重建页面（调用方负责重绑别名）。

判定「崩溃」一律用**页面对象上的标记 + 异常文本**，不引入任何站点相关的 URL /
选择器判断：任何页面都可能崩，任何页面都该能重建。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from loguru import logger

if TYPE_CHECKING:  # pragma: no cover - 仅类型标注
    from botright.playwright_mock import Page

#: 页面崩溃标记属性名（挂在 Page 实例上，避免全局字典持有页面引用）
_CRASHED_FLAG: Final[str] = "_bili_page_crashed"

#: 崩溃监听是否已挂载（幂等标记：同一页面只挂一次，防止重复回调）
_WATCHER_FLAG: Final[str] = "_bili_crash_watcher_attached"

#: 无法对页面继续操作时的异常特征（小写包含匹配）
#:
#: 覆盖两类：
#: 1. renderer 崩溃 —— ``Page crashed`` / ``Target crashed``；
#: 2. 页面 / 上下文 / 浏览器已被关闭 —— 后续调用同样必然失败。
#: 二者在业务上等价：**这个 Page 对象已不可用**，需要换一个页面。
_UNUSABLE_HINTS: Final[tuple[str, ...]] = (
    "page crashed",
    "target crashed",
    "target page, context or browser has been closed",
    "target closed",
    "browser has been closed",
)


def attach_crash_watcher(page: "Page") -> None:
    """给页面挂 ``crash`` 事件监听（幂等）。

    必须在**页面创建后立刻**调用：崩溃事件是 Playwright 主动推送的唯一可靠信号，
    错过事件就只能靠异常文本兜底（那时页面已经死过一次了）。

    Args:
        page: 新建 / 已绑定的页面对象；None 或已挂过则直接返回。
    """
    if page is None or getattr(page, _WATCHER_FLAG, False):
        return

    def _on_crash(*_args: object) -> None:
        mark_crashed(page, reason="crash 事件")

    try:
        page.on("crash", _on_crash)
    except Exception as exc:  # noqa: BLE001 - 个别 mock / 旧版 driver 没有 crash 事件
        logger.debug(f"[PageHealth] 挂载 crash 监听失败: {exc}")
        return

    try:
        setattr(page, _WATCHER_FLAG, True)
    except Exception:  # noqa: BLE001 - 属性不可写时不阻塞业务，仅失去幂等标记
        logger.debug("[PageHealth] 无法写入监听标记，可能重复挂载")


def mark_crashed(page: "Page", *, reason: str = "") -> None:
    """把页面标记为已崩溃（幂等）。

    标记只影响**后续取用**：已经在进行的调用由调用方自己处理异常。
    """
    if page is None or getattr(page, _CRASHED_FLAG, False):
        return
    try:
        setattr(page, _CRASHED_FLAG, True)
    except Exception:  # noqa: BLE001 - 属性不可写时退化为「只能靠 is_usable 探测」
        logger.warning("[PageHealth] 无法写入崩溃标记（页面属性不可写）")
    logger.warning(f"[PageHealth] 页面已崩溃: {_describe(page)}{reason and f'，来源={reason}'}")


def is_crashed(page: "Page") -> bool:
    """页面是否已被标记为崩溃。"""
    if page is None:
        return True
    return bool(getattr(page, _CRASHED_FLAG, False))


def is_usable(page: "Page") -> bool:
    """页面是否还能安全下发（未崩溃、未关闭）。"""
    if page is None or is_crashed(page):
        return False
    try:
        return not page.is_closed()
    except Exception:  # noqa: BLE001 - 页面对象已失效
        return False


def is_crash_error(exc: BaseException | str | None) -> bool:
    """异常 / 错误文本是否代表「页面已不可用」（崩溃 / 已关闭）。

    同时接受异常对象与字符串：动作层有的把异常收敛成 ``ActionResult.error``，
    这里统一判定，避免两处各写一套特征表。
    """
    if exc is None:
        return False
    text = (exc if isinstance(exc, str) else str(exc)).lower()
    return any(hint in text for hint in _UNUSABLE_HINTS)


async def recover_page(
    page: "Page",
    *,
    restore_url: str | None = None,
) -> "Page | None":
    """在崩溃页面的同一个 context 下重建一个页面。

    Args:
        page: 已崩溃 / 已关闭的页面，用它的 ``context`` 新建页面。
        restore_url: 可选，重建后导航回该地址（失败不抛，交由后续步骤判定）。

    Returns:
        新页面；context 也不可用时返回 None。
    """
    context = None
    context_error: Exception | None = None
    try:
        context = page.context
    except Exception as exc:  # noqa: BLE001 - context 随浏览器一起没了
        context_error = exc

    if context is None:
        logger.error(f"[PageHealth] 无法重建页面：context 不可用（{context_error}）")
        return None

    try:
        new_page = await context.new_page()
    except Exception as exc:  # noqa: BLE001
        logger.error(f"[PageHealth] 重建页面失败: {exc}")
        return None

    attach_crash_watcher(new_page)

    try:
        await new_page.bring_to_front()
    except Exception as exc:  # noqa: BLE001 - 激活失败不影响使用
        logger.debug(f"[PageHealth] 重建后 bring_to_front 失败: {exc}")

    # 旧页面彻底作废：先打标（防止别处继续取用），再尽力关闭释放资源
    mark_crashed(page, reason="recover_page")
    try:
        if not page.is_closed():
            await page.close()
    except Exception as exc:  # noqa: BLE001 - 崩溃页关闭常常抛错，忽略
        logger.debug(f"[PageHealth] 关闭崩溃页面失败（忽略）: {exc}")

    if restore_url:
        try:
            await new_page.goto(restore_url, wait_until="domcontentloaded")
        except Exception as exc:  # noqa: BLE001 - 恢复导航失败由后续步骤处理
            logger.debug(f"[PageHealth] 重建后恢复导航失败（忽略）: {restore_url}, {exc}")

    logger.info(f"[PageHealth] 已重建页面: {_describe(new_page)}")
    return new_page


def page_url(page: "Page", default: str = "") -> str:
    """安全读取页面 URL（崩溃页读取可能抛异常）。"""
    try:
        return page.url or default
    except Exception:  # noqa: BLE001
        return default


def _describe(page: "Page | None") -> str:
    """页面的一句话描述（日志用，失败不影响调用方）。"""
    if page is None:
        return "<none>"
    # URL 可能很长且带 query，日志只保留可辨识的前缀
    return (page_url(page) or "<about:blank>")[:80]


__all__ = [
    "attach_crash_watcher",
    "is_crash_error",
    "is_crashed",
    "is_usable",
    "mark_crashed",
    "page_url",
    "recover_page",
]
