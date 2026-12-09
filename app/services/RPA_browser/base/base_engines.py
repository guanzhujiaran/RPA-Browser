import os
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any, AsyncGenerator
from playwright.async_api import BrowserContext
from pydantic import computed_field
from app.models.core.browser.exec import disables_canvas_spoof
from app.models.core.browser.fingerprint import BaseFingerprintBrowserInitParams
from app.utils.consts.browser_exe_info.browser_exec_info_utils import (
    browser_exec_info_helper,
)
from app.utils.http.proxy_utils import (
    resolve_browser_proxy_bypass,
    resolve_browser_proxy_server,
)
from app.config import CONF, settings
from app.services.RPA_browser.session.page_health import attach_crash_watcher
from app.services.RPA_browser.session.profile_storage_service import (
    ProfileStorageService,
)
from botright.botright import Botright
from loguru import logger
from scripts.initd.install_ungoogled_chromium import ensure_appimage_extracted


class BaseUndetectedPlaywright:
    default_args: list[str]
    _base_user_data_dir: os.PathLike[str]

    @computed_field
    @property
    def base_user_data_dir(self):
        return self._base_user_data_dir

    @computed_field
    @property
    def user_data_dir(self):
        return self._user_data_dir

    def __init__(
        self,
        mid: int,
        browser_id: int,
        *,
        headless: bool = False,
    ):
        """
        headless测试的时候设置成False
        """

        self.default_args = []
        self._base_user_data_dir = Path(CONF.Path.user_data_dir)
        self.mid = mid
        self.browser_id = browser_id  # 如果没有提供browser_id，则生成一个
        # 硬性约束：headless 必须为 False。
        # 老 headless（--headless）与新 headless（--headless=new）都会在
        # navigator.webdriver、window.outerWidth/outerHeight、插件列表、screenX/Y、
        # 窗口是否受 X 管理 等维度露出与 headful 的差异，目标站可直接判定。
        # 线上只允许 headful + Xvfb；调用方（旧客户端 / 未来的定时任务）误传 True 时
        # 强制降级为 headful 并告警，保证「所有会话都经虚拟显示渲染」这一反检测前提。
        if headless:
            logger.warning(
                "headless=True 已禁用（目标网站可检测），强制按 headful 启动: "
                f"mid={mid}, browser_id={browser_id}"
            )
        self.headless = False
        # 创建用户目录结构: mid/browser_id
        user_dir = os.path.join(self.base_user_data_dir, str(self.mid))
        os.makedirs(user_dir, exist_ok=True)  # 确保用户目录存在
        self._user_data_dir = os.path.join(user_dir, str(self.browser_id))

    async def launch_browser_span(
        self, fingerprint_params: BaseFingerprintBrowserInitParams
    ) -> AsyncGenerator[BrowserContext, Any]:
        """
        启动浏览器会话

        Args:
            fingerprint_params: 浏览器指纹参数，如果为None则使用默认参数
        """
        if fingerprint_params:
            # 指纹未指定代理时回退到项目默认代理（settings.default_proxy_server），
            # 并归一化成 botright 可解析的 host:port 形式（配置里可能带 http:// 前缀）。
            # 代理只通过下面 botright 的 proxy 参数下发（driver 会自己拼 --proxy-server），
            # 不在默认参数里重复设置同名开关。
            fingerprint_params.proxy_server = resolve_browser_proxy_server(
                fingerprint_params.proxy_server
            )
            # 绕过列表同样支持「浏览器单独配置 → 服务端环境变量」两级解析；
            # 代理由上面的 proxy_server 唯一决定，没有代理时绕过列表无意义。
            fingerprint_params.proxy_bypass = resolve_browser_proxy_bypass(
                fingerprint_params.proxy_bypass
            )
            logger.debug(
                f"浏览器代理: {fingerprint_params.proxy_server or '未配置（直连）'}"
                f"，绕过: {fingerprint_params.proxy_bypass or '无'}"
            )
        # 真实版本是权威键（决定启动哪个 AppImage）；UA 只用于兼容没回填真实版本的历史行。
        # 必须在 fp_2_args_list 之前解析：部分版本的规避开关要在启动参数里追加。
        browser_exec_info = await browser_exec_info_helper.get_exec_info(
            real_version=fingerprint_params.fingerprint_real_version,
            ua=fingerprint_params.patchright_browser_ua,
        )
        if fingerprint_params:
            self.default_args.extend(fingerprint_params.fp_2_args_list())
        if disables_canvas_spoof(browser_exec_info.full_version):
            # issue #115：150 的 canvas 伪装会让 WebGL readPixels(>=4x4) 必崩 renderer。
            # 只关 canvas 伪装、**保留 --fingerprint 种子**：平台 / 硬件并发 / WebGL
            # vendor-renderer / audio / 字体 / clientRects 仍按种子伪装，代价只有
            # canvas 哈希退回宿主真实渲染（跨 profile 相同）。
            self.default_args.append("--disable-spoofing=canvas")
            logger.warning(
                f"浏览器版本 {browser_exec_info.full_version} 已禁用 canvas 伪装"
                "（--disable-spoofing=canvas）：规避 WebGL readPixels 必崩的已知问题"
                "（fingerprint-chromium issue #115）；其余指纹伪装保持不变"
            )
        # 磁盘缓存上限：不设上限时长跑会话的 Default/Cache 会一路涨到 GB 级
        # （见 docs/浏览器profile磁盘占用优化计划书.md §3.1）。
        self.default_args.extend(self._disk_cache_args())
        # GPU 合成策略：容器 Xvfb 只有 Mesa llvmpipe，GPU 合成会把 CPU 打满
        self.default_args.extend(self._gpu_args())
        # 能 FUSE 挂载的环境（宿主机 / 给了 /dev/fuse + SYS_ADMIN 的容器）直接跑
        # AppImage 本体；完全没有 FUSE 时才一次性解包出 chromium 复用（见
        # scripts/initd/install_ungoogled_chromium.ensure_appimage_extracted）。
        executable_path = await ensure_appimage_extracted(browser_exec_info)
        botright_instance: Botright = await Botright(
            headless=self.headless,
            block_images=False,
            # user_action_layer 会在页面注入全屏 canvas，并监听每个 mousemove 画圆
            # （调试用可视化）。配合人性化轨迹的 100 点移动 = 每次移动几百次 canvas
            # 绘制，CPU 占用极高，已关闭（2.70.2）。
            user_action_layer=False,
            fingerprint=fingerprint_params.browserforge_fingerprint_object,
            execute_path=executable_path,
            # 让 Playwright 侧报告的版本与真实二进制一致（此前写死 139，装 150 也报 139）
            browser_version=browser_exec_info.full_version,
        )
        botright_instance.flags.extend(self.default_args)
        browser = await botright_instance.new_browser(
            proxy=fingerprint_params.proxy_server,
            proxy_bypass=fingerprint_params.proxy_bypass,
            user_data_dir=self._user_data_dir,
            viewport=fingerprint_params.viewport,
            screen=fingerprint_params.screen,
            device_scale_factor=fingerprint_params.device_scale_factor,
            accept_downloads=False,
        )
        # 使用新的 mock 好的页面，直接调用 new_page 就行了，botright 会自动处理关闭初始页面。
        # 初始页往往就是后续工作流的 main 页，这里同样要挂崩溃监听。
        attach_crash_watcher(await browser.new_page())
        try:
            yield browser
        finally:
            # 关闭路径必须是 finally：调用方通常用 ``aclose()`` 收尾（GeneratorExit 在
            # yield 处抛出），写在 yield 之后的清理**不会**执行，会漏掉：
            # 1. 浏览器上下文（进而残留全部页面与事件回调）；
            # 2. botright 实例（其 ``stoppable`` 列表持有上下文；不 close 就不会调用
            #    ``playwright.stop()``，每次会话创建留下的 driver 进程与连接对象都回收不掉）。
            with suppress(Exception):
                await browser.close()
            with suppress(Exception):
                await botright_instance.close()
            # 浏览器已退出：异步清掉该 profile 的 HTTP 缓存（保留 Code Cache / 登录态）。
            # 不阻塞关闭链路，也不影响「缓存清理失败 → 会话回收照样成功」的语义。
            ProfileStorageService.schedule_close_purge(self._user_data_dir)

    @staticmethod
    def _gpu_args() -> list[str]:
        """GPU 合成策略启动参数（``BROWSER_DISABLE_GPU_COMPOSITING``，默认关闭 GPU 合成）。

        为什么只关「GPU 合成」而不是 ``--disable-gpu``：容器里的 Xvfb 只能提供
        Mesa llvmpipe（纯软件 OpenGL）。Chrome 默认把合成器也压在 llvmpipe 上，
        同一动画页实测单会话 **203%~283% CPU**（4 核宿主被一个浏览器打满，
        crawler 事件循环跟着被饿死）；``--disable-gpu-compositing`` 后降到
        **52%~63%**（约 4.5 倍）。

        选它而不是 ``--disable-gpu`` 的原因（检测面最小）：

        - WebGL 仍走 llvmpipe，``getSupportedExtensions()`` 列表、vendor / renderer
          与改造前**逐项一致**（``--disable-gpu`` 会回落 SwiftShader，扩展列表不同）；
        - WebGL ``readPixels`` 输出哈希两模式一致；canvas2d 哈希会随软件合成变化一次，
          但同一模式下稳定（指纹内核仍按 seed 输出）；
        - Sannysoft / rebrowser / CreepJS 三站的判定与改造前完全相同。
        """
        if not settings.browser_disable_gpu_compositing:
            return []
        return ["--disable-gpu-compositing"]

    @staticmethod
    def _disk_cache_args() -> list[str]:
        """Chromium 磁盘缓存上限启动参数（0 = 不下发，退回浏览器默认值）。"""
        args: list[str] = []
        if settings.browser_disk_cache_size_mb > 0:
            args.append(
                f"--disk-cache-size={settings.browser_disk_cache_size_mb * 1024 * 1024}"
            )
        if settings.browser_media_cache_size_mb > 0:
            args.append(
                f"--media-cache-size={settings.browser_media_cache_size_mb * 1024 * 1024}"
            )
        return args
