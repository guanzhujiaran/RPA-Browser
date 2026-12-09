from app.models.runtime.control import PageInfo
import asyncio
import os
import signal
import time
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from typing import AsyncGenerator, Any, Dict
import uuid
import loguru
import psutil
from botright.playwright_mock import BrowserContext, Page
from app.models.runtime.session import (
    SessionCloseResponse,
    BrowserSessionCreateParams,
    BrowserSessionGetParams,
    BrowserSessionRemoveParams,
    SessionAllCloseResponse,
)
from app.models.runtime.api import (
    BrowserFingerprintQueryParams,
)
from app.models.core.browser.fingerprint import BaseFingerprintBrowserInitParams
from app.services.RPA_browser.base.base_engines import BaseUndetectedPlaywright
from app.utils.decorator import log_class_decorator
from app.utils.depends.session_manager import DatabaseSessionManager
from app.services.RPA_browser.fingerprint.browser_fingerprint_service import (
    BrowserFingerprintService,
)
from pydantic import computed_field
from app.config import settings
from app.services.RPA_browser.webrtc.stream_manager import WebRTCStreamManager
from app.services.RPA_browser.session.page_health import (
    attach_crash_watcher,
    is_usable,
)
from app.utils.memory_trim import trim_free_memory
from loguru import logger

# 🔑 全局锁字典，用于保护浏览器创建过程（key: f"{mid}_{browser_id}"）
_browser_creation_locks: Dict[str, asyncio.Lock] = {}
_global_browser_lock = asyncio.Lock()  # 用于保护 _browser_creation_locks 字典本身


@dataclass
class InitSessionRes:
    playwright_instance: BaseUndetectedPlaywright
    browser_context: BrowserContext
    browser_generator: AsyncGenerator[BrowserContext, Any]
    fingerprint_params: BaseFingerprintBrowserInitParams


async def _get_browser_creation_lock(mid, browser_id) -> asyncio.Lock:
    """
    获取浏览器创建锁（懒创建）

    Args:
        mid: 用户ID
        browser_id: 浏览器ID

    Returns:
        asyncio.Lock: 针对该uid+browser_id的锁
    """
    lock_key = f"{mid}_{browser_id}"
    async with _global_browser_lock:
        if lock_key not in _browser_creation_locks:
            _browser_creation_locks[lock_key] = asyncio.Lock()
        return _browser_creation_locks[lock_key]


async def _cleanup_browser_creation_lock(mid, browser_id):
    """
    清理浏览器创建锁（在浏览器创建完成后调用）

    Args:
        mid: 用户ID
        browser_id: 浏览器ID
    """
    lock_key = f"{mid}_{browser_id}"
    async with _global_browser_lock:
        _browser_creation_locks.pop(lock_key, None)


def kill_session_processes(user_data_dir: str) -> int:
    """强制杀掉某个会话对应的 Chromium 进程树（同步阻塞，调用方放线程池）。

    正常关闭链路可能卡死（``close_all_streams`` / ``browser_context.close`` 不返回），
    此时只能按 ``--user-data-dir`` 反查进程并 SIGKILL：
    Chromium 主进程与所有子进程都会带该参数，因此可以精确命中整个会话，
    不会波及其它会话；否则 ``SingletonLock`` 残留会让下一次启动复用失败。

    安全约束：只 kill
    1. 命令行里带该 ``user_data_dir`` 的进程；
    2. 上述进程的子进程（覆盖不带该参数的 zygote 等）。
    进程组只在「组长本身也属于本会话」时才整组 kill，避免误杀与主进程同组的其它服务。

    Returns:
        int: 实际命中的进程数（含子进程）
    """
    if not user_data_dir:
        return 0

    target = os.path.realpath(user_data_dir).rstrip("/")
    matched: set[int] = set()
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if not any(hint in name for hint in ("chrome", "chromium")):
                continue
            cmdline = proc.cmdline()
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
        for arg in cmdline:
            if not arg.startswith("--user-data-dir="):
                continue
            path = os.path.realpath(arg.split("=", 1)[1]).rstrip("/")
            if path == target:
                matched.add(proc.info["pid"])
            break

    if not matched:
        return 0

    # 补齐子进程（renderer / gpu 等可能不重复携带 --user-data-dir）
    all_pids = set(matched)
    for pid in list(matched):
        with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
            for child in psutil.Process(pid).children(recursive=True):
                all_pids.add(child.pid)

    own_pgid = os.getpgrp()
    pgids: set[int] = set()
    for pid in matched:
        try:
            pgid = os.getpgid(pid)
        except OSError:
            continue
        # 仅当组长本身也是本会话进程时才整组杀（Playwright 以独立进程组启动浏览器）
        if pgid in matched and pgid != own_pgid and pgid > 1:
            pgids.add(pgid)

    for pgid in pgids:
        with suppress(OSError):
            os.killpg(pgid, signal.SIGKILL)
    for pid in all_pids:
        with suppress(OSError):
            os.kill(pid, signal.SIGKILL)

    logger.warning(
        f"强制终止会话进程: user_data_dir={target}, pids={sorted(all_pids)}, pgids={sorted(pgids)}"
    )
    return len(all_pids)


@dataclass
class SessionInfo:
    """
    会话信息数据类
    尽量不要直接实例化：走 `WebRTCEnabledSession.new`（新建）或
    `from_init_data` / `_apply_init_data`（由初始化结果构造 / 原地回写）
    """

    playwright_instance: BaseUndetectedPlaywright
    #: 关闭后置空（见 ``release_browser_refs``）：会话一旦销毁，这两个引用会把
    #: 整棵 Playwright 对象树（Context → Page → 页面事件回调）留在进程里。
    browser_context: BrowserContext | None
    browser_generator: AsyncGenerator[BrowserContext, Any] | None
    fingerprint_params: BaseFingerprintBrowserInitParams
    _headless: bool
    created_at: datetime = datetime.now()
    logger: "loguru.Logger" = loguru.logger

    @classmethod
    def from_init_data(
        cls, init_data: InitSessionRes, headless: bool = False
    ) -> "SessionInfo":
        """
        会话实例的唯一构造入口：由 `_initialize_session` 的产物创建实例。

        新增初始化字段时只需改这里，避免各个创建路径漏赋值。
        ``headless`` 参数仅为兼容旧调用点保留，实际状态以引擎为准（引擎强制 headful）。
        """
        return cls(
            playwright_instance=init_data.playwright_instance,
            browser_context=init_data.browser_context,
            browser_generator=init_data.browser_generator,
            fingerprint_params=init_data.fingerprint_params,
            # 以底层引擎为准：引擎强制 headful（headless 会被目标站检测），
            # 调用方传进来的 headless=True 只能作为告警线索，不能写进会话状态 ——
            # 否则 /browser/info 会谎报 is_headless=true，实际却是有头。
            _headless=init_data.playwright_instance.headless,
        )

    def _apply_init_data(self, init_data: InitSessionRes) -> None:
        """
        把初始化结果原地写回当前实例。

        供「会话已关闭后就地重建」使用：池与 LiveService 持有的是本对象引用，
        只能原地更新字段，不能换成新实例。
        """
        self.playwright_instance = init_data.playwright_instance
        self.browser_context = init_data.browser_context
        self.browser_generator = init_data.browser_generator
        self.fingerprint_params = init_data.fingerprint_params

    def release_browser_refs(self) -> None:
        """会话销毁后断开底层引用（幂等，close / force_close 的 finally 调用）。

        三处引用都会拖住整棵树，必须主动摘除：

        1. ``page_registry`` 里按 ``(mid, browser_id)`` 登记的页面别名（旧行为从不删除，
           每个会话的 ``main`` 页永远存活，连带 context / 页面事件回调一起留在内存）；
        2. ``browser_generator``：挂起中的异步生成器持有 ``botright`` 与浏览器局部变量；
        3. ``browser_context``：Playwright 上下文包装对象是 Page 包装对象的根。
        """
        # 延迟导入 registry：page_registry 属于 session 子包，而 session/__init__ 会拉起
        # live_service → playwright_pool → 本模块；写在文件头会在「先导本模块」时撞上
        # partially-initialized module（与本文件其它 registry 用法保持一致）。
        from app.services.RPA_browser.session.page_registry import page_registry

        try:
            page_registry.drop_session(
                (
                    int(self.playwright_instance.mid),
                    int(self.playwright_instance.browser_id),
                )
            )
        except Exception as exc:  # noqa: BLE001 - 清理失败不影响关闭语义
            self.logger.warning(f"丢弃页面登记失败（忽略）: {exc}")
        self.browser_generator = None
        self.browser_context = None
        # 浏览器生命周期里的临时大对象会把分配器高水位抬高，对象释放后 RSS 不会
        # 自己降回去；会话销毁时把空闲页还给 OS，让 RSS 尽量回落到基线。
        trim_free_memory()

    @computed_field
    @property
    def is_closed(self) -> bool:
        """检查会话是否已关闭（``browser_context`` 被回收为 None 也算关闭）"""
        context = self.browser_context
        if context is None:
            return True

        # 如果没有页面，认为是关闭状态
        if not context.pages:
            return True

        # 检查第一个页面是否关闭
        try:
            return context.pages[0].is_closed()
        except (AttributeError, IndexError):
            return True

    @computed_field
    @property
    def headless(self) -> bool:
        return self._headless

    @property
    def all_pages(self) -> list[Page]:
        """获取所有页面列表（自动为每个页面设置 page_id）"""
        if self.browser_context is None or self.is_closed:
            return []
        return self.browser_context.pages

    async def get_all_page_infos(self) -> list[PageInfo]:
        """获取所有页面信息列表（自动为每个页面设置 page_id）"""
        ret_list = []
        for idx, p in enumerate(self.all_pages):
            ret_list.append(
                PageInfo(
                    index=idx,
                    url=p.url,
                    title=await p.title(),
                )
            )
        return ret_list


@log_class_decorator.decorator
class WebRTCEnabledSession(SessionInfo):
    page_methods_to_enhance: list[str] = [
        "click",
        "fill",
        "type",
        "press",
        "check",
        "uncheck",
        "select_option",
        "set_input_files",
        "focus",
        "blur",
        "drag_and_drop",
        "hover",
        "goto",
        "reload",
        "wait_for_selector",
        "wait_for_function",
        "evaluate",
        "evaluate_handle",
        "query_selector",
        "query_selector_all",
    ]

    # WebRTC 管理器缓存（惰性属性，首次访问时自动初始化，无需 enable_webrtc）
    __webrtc_mgr_cache = None

    @property
    def _webrtc_manager(self) -> WebRTCStreamManager:
        """
        WebRTC 管理器（惰性初始化，首次访问时自动创建）。
        使用 weakref 持有 session，无循环引用。
        流在首次调用 start_stream() 时才真正分配资源，在此之前管理器为空壳。
        """
        if self.__webrtc_mgr_cache is None:
            self.__webrtc_mgr_cache = WebRTCStreamManager(self)
        return self.__webrtc_mgr_cache

    @property
    def max_pages(self) -> int:
        """获取最大页面数限制"""
        return settings.browser_max_pages_per_context

    @property
    def webrtc_manager(self) -> WebRTCStreamManager:
        """
        获取 WebRTC 管理器（始终可用，无需 enable_webrtc）。

        管理器在会话创建时就已初始化，但流资源直到
        首次调用 start_stream() 时才分配。
        """
        return self._webrtc_manager

    @property
    def webrtc_active_streams(self) -> int:
        """获取活跃的 WebRTC 流数量"""
        if self._webrtc_manager:
            return self._webrtc_manager.active_stream_count
        return 0

    @property
    def webrtc_total_streams(self) -> int:
        """获取总的 WebRTC 流数量"""
        if self._webrtc_manager:
            return self._webrtc_manager.total_stream_count
        return 0

    async def _close_step(self, coro, label: str) -> bool:
        """执行单个关闭步骤：超时 / 异常只记录，不阻塞后续回收。

        关闭链路必须保持「失败不阻塞回收」的语义：``close_all_streams`` /
        ``browser_context.close`` 在极端情况下可能永不返回，这里用超时兜底，
        超时由上层 ``release_browser_session`` 负责 kill 进程 + 删池对象。
        """
        timeout = max(1, settings.browser_session_release_timeout)
        try:
            result = await asyncio.wait_for(coro, timeout=timeout)
            # 关闭流 / 上下文返回 None，视为成功；close_page 等返回 bool 的沿用其结果
            return True if result is None else bool(result)
        except asyncio.TimeoutError:
            self.logger.error(
                f"{label}超时({timeout}s)，跳过并继续回收: "
                f"mid={self.playwright_instance.mid}, browser_id={self.playwright_instance.browser_id}"
            )
        except Exception as e:
            self.logger.error(
                f"{label}失败，跳过并继续回收: "
                f"mid={self.playwright_instance.mid}, browser_id={self.playwright_instance.browser_id}, error: {e}"
            )
        return False

    async def close(self, page_index: int | None = None) -> SessionCloseResponse:
        """
        关闭会话或指定页面

        Args:
            page_index: 如果提供，则只关闭指定索引的页面；否则关闭整个会话

        Returns:
            SessionCloseResponse: 关闭响应
        """
        try:
            # 如果启用了 WebRTC，先关闭所有 WebRTC 流
            if self._webrtc_manager:
                await self._close_step(self._webrtc_manager.close_all_streams(), "关闭 WebRTC 流")

            # 如果指定了页面索引，只关闭该页面
            if page_index is not None:
                success = await self._close_step(
                    self.close_page(page_index), f"关闭页面 {page_index}"
                )
                if success:
                    return SessionCloseResponse(
                        mid=self.playwright_instance.mid,
                        browser_id=self.playwright_instance.browser_id,
                        is_closed=True,
                        feedback=f"页面 {page_index} 已关闭",
                    )
                else:
                    return SessionCloseResponse(
                        mid=self.playwright_instance.mid,
                        browser_id=self.playwright_instance.browser_id,
                        is_closed=False,
                        feedback=f"关闭页面 {page_index} 失败",
                    )

            # 否则关闭整个会话

            # 关闭浏览器上下文
            closed = True
            try:
                if self.browser_context and not (
                    self.browser_context.pages
                    and self.browser_context.pages[0].is_closed()
                ):
                    closed = await self._close_step(
                        self.browser_context.close(), "关闭浏览器上下文"
                    ) and closed

                # 关闭浏览器生成器（挂起中的生成器不会自己走到 ``await browser.close()``，
                # 必须显式 aclose 才能释放它持有的 botright / 浏览器局部变量）
                if self.browser_generator:
                    closed = await self._close_step(
                        self.browser_generator.aclose(), "关闭浏览器生成器"
                    ) and closed
            finally:
                # 无论关闭成功与否都要断开引用：失败路径上这些对象同样不可再用，
                # 留着只会让整棵对象树常驻（由 LiveService 负责 kill 进程）
                self.release_browser_refs()

            return SessionCloseResponse(
                mid=self.playwright_instance.mid,
                browser_id=self.playwright_instance.browser_id,
                is_closed=closed,
                feedback="会话已优雅关闭" if closed else "会话关闭步骤超时/失败，已继续回收",
            )
        except Exception as e:
            self.release_browser_refs()
            self.logger.error(f"关闭会话时出错: {e}")
            return SessionCloseResponse(
                mid=self.playwright_instance.mid,
                browser_id=self.playwright_instance.browser_id,
                is_closed=False,
                feedback=f"关闭会话时出错: {str(e)}",
            )

    async def force_close(self) -> SessionCloseResponse:
        """强制关闭会话"""
        try:
            # 强制关闭所有 WebRTC 流
            if self._webrtc_manager:
                await self._close_step(self._webrtc_manager.close_all_streams(), "强制关闭 WebRTC 流")

            try:
                # 强制关闭浏览器上下文
                if self.browser_context:
                    await self._close_step(self.browser_context.close(), "强制关闭浏览器上下文")

                # 关闭浏览器生成器（同 close：必须 aclose 才能释放生成器持有的引用）
                if self.browser_generator:
                    await self._close_step(self.browser_generator.aclose(), "强制关闭浏览器生成器")
            finally:
                self.release_browser_refs()

            return SessionCloseResponse(
                mid=self.playwright_instance.mid,
                browser_id=self.playwright_instance.browser_id,
                is_closed=True,
                feedback="会话已强制关闭",
            )
        except Exception as e:
            self.release_browser_refs()
            self.logger.error(f"强制关闭会话时出错: {e}")
            return SessionCloseResponse(
                mid=self.playwright_instance.mid,
                browser_id=self.playwright_instance.browser_id,
                is_closed=False,
                feedback=f"强制关闭会话时出错: {str(e)}",
            )

    async def __new_page(self) -> Page:
        """创建新页面并自动注入插件"""
        # 检查页面数量限制
        await self._enforce_page_limit()

        page = await self.browser_context.new_page()
        # 崩溃监听必须在页面刚创建时挂上：crash 事件是 Playwright 唯一的主动信号
        attach_crash_watcher(page)
        # 禁用下载功能
        self._disable_downloads(page)
        self.logger.info(
            f"📄 创建新页面，当前页面总数: {len(self.browser_context.pages)}/{self.max_pages}"
        )
        return page

    def _disable_downloads(self, page: Page) -> None:
        """
        禁用页面下载功能

        通过拦截所有下载事件来阻止文件下载
        """

        async def on_download(download):
            """下载事件处理器 - 取消所有下载"""
            try:
                # 取消下载
                await download.cancel()
                self.logger.warning(f"已阻止下载: {download.url}")
            except Exception as e:
                self.logger.error(f"取消下载失败: {e}")

        # 监听下载事件
        page.on("download", on_download)

    async def _enforce_page_limit(self):
        """
        强制执行页面数量限制
        如果页面数量超过限制，关闭最旧的页面
        """
        all_pages = self.all_pages
        current_count = len(all_pages)

        if current_count >= self.max_pages:
            pages_to_close = current_count - self.max_pages + 1
            self.logger.warning(
                f"⚠️ 页面数量达到限制 ({current_count}/{self.max_pages})，将关闭 {pages_to_close} 个最旧的页面"
            )

            # 关闭最旧的页面（前面的页面）
            for i in range(pages_to_close):
                if i < len(all_pages):
                    old_page = all_pages[i]
                    try:
                        if not old_page.is_closed():
                            await old_page.close()
                            self.logger.info(f"🗑️ 已关闭旧页面: {old_page.url}")

                    except Exception as e:
                        self.logger.error(f"关闭旧页面失败: {e}")

            # 等待一下让浏览器完成清理
            await asyncio.sleep(0.5)

    async def create_new_page_with_limit(self, session_key=None) -> Page:
        """
        创建新页面并遵守页面数量限制（推荐用法）。

        语义（见 docs/多页面并行执行计划书.md）：
        - 页面数达到上限时**优先回收未被工作流引用的页面**（无别名的页）；
        - 没有可回收页时**等待空位**，绝不关闭工作流正在使用的别名页；
        - 传入 ``session_key=(mid, browser_id)`` 才能识别「哪些页被引用」，
          不传则退回旧的 `_enforce_page_limit`（关闭最旧页）行为。

        Args:
            session_key: ``(mid, browser_id)``，用于查询页面别名占用。
        """
        if session_key is not None:
            from app.services.RPA_browser.session.page_registry import (
                page_registry,
            )

            opener = next(
                (p for p in self.all_pages if not p.is_closed()), None
            )
            if opener is None:
                raise RuntimeError("没有可用页面，无法创建新页面")
            return await page_registry.create_page(
                session_key,
                opener=opener,
                capacity=int(self.max_pages),
            )
        return await self.__new_page()

    async def switch_to_page(self, page_index: int) -> Page:
        """
        切换到指定索引的页面

        Args:
            page_index: 页面索引（从0开始）

        Returns:
            Page: 切换后的页面对象

        Raises:
            IndexError: 如果索引超出范围
        """
        if self.is_closed:
            raise RuntimeError("会话已关闭，无法切换页面")

        all_pages = self.all_pages

        if not all_pages:
            raise IndexError("没有可用的页面")

        if page_index < 0 or page_index >= len(all_pages):
            raise IndexError(
                f"页面索引 {page_index} 超出范围，可用范围: 0-{len(all_pages) - 1}"
            )

        target_page = all_pages[page_index]

        # 使用 bring_to_front() 真正激活页面
        try:
            await target_page.bring_to_front()
            self.logger.info(f"✅ 已激活页面索引 {page_index}: {target_page.url}")
        except Exception as e:
            self.logger.warning(f"⚠️ bring_to_front() 失败: {e}，但仍返回页面对象")

        return target_page

    async def close_page(self, page_index: int) -> bool:
        """
        关闭指定索引的页面

        Args:
            page_index: 页面索引（从0开始）

        Returns:
            bool: 是否成功关闭
        """
        if self.is_closed:
            raise RuntimeError("会话已关闭，无法关闭页面")

        all_pages = self.all_pages

        if not all_pages:
            raise IndexError("没有可用的页面")

        if page_index < 0 or page_index >= len(all_pages):
            raise IndexError(
                f"页面索引 {page_index} 超出范围，可用范围: 0-{len(all_pages) - 1}"
            )

        target_page = all_pages[page_index]

        try:
            await target_page.close()

            self.logger.info(f"已关闭页面索引 {page_index}")
            return True
        except Exception as e:
            self.logger.error(f"关闭页面失败: {e}")
            return False

    async def get_current_page(self) -> Page:
        """获取当前活动页面并确保已注入插件。

        只有「未关闭且未崩溃」的页面才算可用：renderer 崩溃后 ``is_closed()``
        仍返回 False，把崩溃页当当前页下发会让后续步骤全部在死页面上失败。
        """
        all_pages = self.browser_context.pages if self.browser_context else []

        if not all_pages:
            # 没有页面，创建新页面
            return await self.__new_page()

        # 查找第一个未关闭且未崩溃的页面
        for page in all_pages:
            if is_usable(page):
                return page

        # 所有页面都关闭 / 崩溃了，创建新页面
        return await self.__new_page()

    async def _get_page(self):
        if self.is_closed:
            return await self._create_session()
        return self.browser_context.pages[0]

    @classmethod
    async def _initialize_session(
        cls, mid, browser_id, headless=False
    ) -> InitSessionRes:
        """初始化会话的公共方法（带锁保护，防止并发创建）"""
        # 🔑 获取针对 uid+browser_id 的锁
        lock = await _get_browser_creation_lock(mid, browser_id)
        async with lock:
            try:
                # 获取浏览器指纹信息
                async with DatabaseSessionManager.async_session() as session:
                    fingerprint_info = await BrowserFingerprintService.read_fingerprint(
                        browser_id=browser_id,
                        mid=mid,
                        session=session,
                    )

                if not fingerprint_info:
                    raise ValueError("浏览器指纹信息不存在")

                # 🔑 调试日志：记录指纹信息类型和字段
                logger.debug(f"指纹信息类型: {type(fingerprint_info).__name__}")
                fingerprint_dict = fingerprint_info.model_dump(exclude_none=True)
                logger.debug(f"指纹信息字段: {list(fingerprint_dict.keys())}")

                # 🔑 确保 fingerprint 字段存在（如果为 None 会被 exclude_none 排除）
                if "fingerprint" not in fingerprint_dict:
                    logger.warning(f"⚠️ fingerprint 字段不存在或为 None，设置为默认值 0")
                    fingerprint_dict["fingerprint"] = 0

                fingerprint_params = BaseFingerprintBrowserInitParams(
                    **fingerprint_dict
                )

                playwright_instance = BaseUndetectedPlaywright(
                    mid=mid, browser_id=browser_id, headless=headless
                )
                browser_generator = playwright_instance.launch_browser_span(
                    fingerprint_params
                )
                browser_context = await anext(browser_generator)

                return InitSessionRes(
                    playwright_instance=playwright_instance,
                    browser_context=browser_context,
                    browser_generator=browser_generator,
                    fingerprint_params=fingerprint_params,
                )
            finally:
                # 🔑 清理锁（可选，避免内存泄漏）
                await _cleanup_browser_creation_lock(mid, browser_id)

    async def _create_session(self):
        """
        就地重建已关闭会话的底层浏览器资源（见 `SessionInfo._apply_init_data`）。

        与 `new` 的区别只在写入方式：本方法是**同一个实例原地更新**，
        `new` 是**创建新实例**，二者的初始化流程与字段赋值都复用
        `_initialize_session` + `from_init_data` / `_apply_init_data`。
        """
        init_data = await self._initialize_session(
            mid=self.playwright_instance.mid,
            browser_id=self.playwright_instance.browser_id,
            headless=self.headless,
        )
        self._apply_init_data(init_data)

    @classmethod
    async def new(cls, mid, browser_id, headless=False):
        """
        创建新的浏览器实例，并且自动查询插件配置进行初始化
        """
        init_data = await cls._initialize_session(mid, browser_id, headless)
        return cls.from_init_data(init_data, headless)


@dataclass
class BrowserSession:
    """浏览器会话数据类，包含特定mid下的所有browser_id会话"""

    mid: int
    sessions: Dict[int, WebRTCEnabledSession]
    created_at: datetime = datetime.now()

    async def create_session(
        self, params: BrowserSessionCreateParams
    ) -> WebRTCEnabledSession:
        """添加新的会话（已关闭的就地重建）"""
        if sess := self.get_session(params):
            if not sess.is_closed:
                return sess
            # 用户手动关窗口 / 浏览器崩溃 / 显示环境重启后，池里留着的是**已关闭**的
            # 对象。直接返回它会让上层在「浏览器创建完成」之后立刻判定 closed
            # （LiveService._reuse_or_create_session_entry 第五阶段），表现为
            # 「创建过程中被关闭」并重试到失败。这里就地重建：池与 LiveService
            # 持有的是同一个实例引用，重建后立刻可用。
            logger.warning(
                f"会话已关闭，就地重建底层浏览器: mid={self.mid}, "
                f"browser_id={params.browser_id}"
            )
            # 先释放旧实例：可能只是页面被关、进程仍在，占着 user_data_dir 的
            # profile 锁，不关掉的话新实例启动后会立刻被踢掉（pages 为空）。
            with suppress(Exception):
                await sess.close()
            await sess._create_session()
            return sess
        session_info: WebRTCEnabledSession = await WebRTCEnabledSession.new(
            mid=self.mid,
            browser_id=params.browser_id,
            headless=params.headless,
        )
        # 注册插件
        self.sessions[params.browser_id] = session_info
        return session_info

    def get_session(
        self, params: BrowserSessionGetParams
    ) -> WebRTCEnabledSession | None:
        """根据browser_id获取会话"""
        if session_info := self.sessions.get(params.browser_id):
            session_info.last_used_at = int(time.time())
            return session_info
        return None

    async def remove_session(
        self, params: BrowserSessionRemoveParams
    ) -> SessionCloseResponse:
        """移除指定browser_id的会话（两条分支都必须从池里摘除）。"""
        session = self.sessions.get(params.browser_id)
        if session is None:
            return SessionCloseResponse(
                browser_id=params.browser_id,
                mid=self.mid,
                is_closed=False,
                feedback="会话不存在",
            )
        # 无论优雅关闭还是强制关闭，会话对象都已不可复用：不删池里的引用就等于
        # 把浏览器上下文 / 页面 / 生成器整棵对象树永久留在内存里（普通 close 分支
        # 此前漏删，每次「关闭浏览器」都涨一截）。
        try:
            if params.force_close:
                return await session.force_close()
            return await session.close()
        finally:
            self.sessions.pop(params.browser_id, None)

    async def remove_all_session(
        self, force_close: bool = False
    ) -> SessionAllCloseResponse:
        """移除所有会话"""
        res = SessionAllCloseResponse()
        for browser_id in list(self.sessions.keys()):
            if force_close:
                resp = await self.sessions[browser_id].force_close()
            else:
                resp = await self.sessions[browser_id].close()
            self.sessions.pop(browser_id, None)
            res.items.append(resp)
        return res


__all__ = [
    "SessionInfo",
    "WebRTCEnabledSession",
    "BrowserSession",
    "kill_session_processes",
]
