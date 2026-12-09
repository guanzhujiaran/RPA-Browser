"""会话启动 / 关闭链路上的浏览器参数策略。

不启动真实 Chromium（太慢且依赖 AppImage），用替身验证四件事：

1. 启动参数必须带上 `--disk-cache-size` / `--media-cache-size`（限流）；
2. headless 必须恒为 False：新旧 headless 都可被目标站检测，一律 headful + Xvfb；
3. GPU 合成策略：默认下发 `--disable-gpu-compositing`（容器 Xvfb 只有 Mesa llvmpipe，
   GPU 合成实测 203%~283% CPU，仅关合成后 52%~63%，且 WebGL 扩展列表/渲染器
   与改造前完全一致），`BROWSER_DISABLE_GPU_COMPOSITING=false` 时不下发；
4. 会话关闭（``aclose()``）后必须对该 profile 触发一次一级清理
   （``include_code_cache=False``，保留 Code Cache 与登录态）。

见 docs/浏览器profile磁盘占用优化计划书.md §3.1 / §3.2 / §5。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.services.RPA_browser.base.base_engines as base_module
from app.config import CONF, settings
from app.services.RPA_browser.base.base_engines import BaseUndetectedPlaywright
from app.services.RPA_browser.session.profile_storage_service import (
    ProfilePurgeResult,
)


class _FakePage:
    def __init__(self) -> None:
        self.handlers: dict[str, object] = {}

    def on(self, event: str, handler: object) -> None:
        self.handlers[event] = handler


class _FakeBrowser:
    def __init__(self) -> None:
        self.closed = False

    async def new_page(self) -> _FakePage:
        return _FakePage()

    async def close(self) -> None:
        self.closed = True


class _FakeBotright:
    """替代 botright.Botright：只保留 flags / new_browser / close 语义。"""

    instances: list["_FakeBotright"] = []

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.flags: list[str] = []
        self.browser = _FakeBrowser()
        self.closed = False
        self.launch_kwargs: dict[str, object] = {}
        _FakeBotright.instances.append(self)

    def __await__(self):
        async def _resolve() -> "_FakeBotright":
            return self

        return _resolve().__await__()

    async def new_browser(self, **kwargs: object) -> _FakeBrowser:
        self.launch_kwargs = kwargs
        return self.browser

    async def close(self) -> None:
        self.closed = True


class _FakeFingerprintParams:
    """只提供 launch_browser_span 会读到的字段。"""

    proxy_server: str | None = None
    proxy_bypass: str | None = None
    fingerprint_real_version = "150.0.0.0"
    patchright_browser_ua = "Mozilla/5.0"
    browserforge_fingerprint_object = None
    viewport = {"width": 1920, "height": 1080}
    screen = {"width": 1920, "height": 1080}
    device_scale_factor = 1.0

    def fp_2_args_list(self) -> list[str]:
        return ["--fingerprint=12345"]


@pytest.fixture()
def _patched_launch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """把启动链路的外部依赖全部换成替身，profile 目录落到 tmp_path。"""
    _FakeBotright.instances.clear()
    monkeypatch.setattr(CONF.Path, "user_data_dir", str(tmp_path))
    monkeypatch.setattr(base_module, "Botright", _FakeBotright)

    async def _get_exec_info(**_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(full_version="150.0.0.0")

    async def _ensure_extracted(_exec_info: object) -> str:
        return "/bin/true"

    monkeypatch.setattr(
        base_module.browser_exec_info_helper, "get_exec_info", _get_exec_info
    )
    monkeypatch.setattr(base_module, "ensure_appimage_extracted", _ensure_extracted)
    return tmp_path


@pytest.mark.asyncio
async def test_launch_passes_cache_size_flags(_patched_launch, monkeypatch) -> None:
    monkeypatch.setattr(settings, "browser_disk_cache_size_mb", 128)
    monkeypatch.setattr(settings, "browser_media_cache_size_mb", 64)

    instance = BaseUndetectedPlaywright(mid=1, browser_id=2)
    generator = instance.launch_browser_span(_FakeFingerprintParams())
    await generator.__anext__()
    await generator.aclose()

    flags = _FakeBotright.instances[0].flags
    assert "--disk-cache-size=134217728" in flags
    assert "--media-cache-size=67108864" in flags
    assert "--fingerprint=12345" in flags


@pytest.mark.asyncio
async def test_launch_skips_flags_when_disabled(_patched_launch, monkeypatch) -> None:
    """0 = 不下发，退回浏览器默认行为。"""
    monkeypatch.setattr(settings, "browser_disk_cache_size_mb", 0)
    monkeypatch.setattr(settings, "browser_media_cache_size_mb", 0)

    instance = BaseUndetectedPlaywright(mid=1, browser_id=2)
    generator = instance.launch_browser_span(_FakeFingerprintParams())
    await generator.__anext__()
    await generator.aclose()

    flags = _FakeBotright.instances[0].flags
    assert not any(flag.startswith("--disk-cache-size=") for flag in flags)
    assert not any(flag.startswith("--media-cache-size=") for flag in flags)


@pytest.mark.asyncio
async def test_headless_true_is_forced_to_headful(_patched_launch) -> None:
    """headless 必须恒为 False：新旧 headless 都可被目标站检测，一律 headful。"""
    instance = BaseUndetectedPlaywright(mid=1, browser_id=2, headless=True)
    assert instance.headless is False

    generator = instance.launch_browser_span(_FakeFingerprintParams())
    await generator.__anext__()
    await generator.aclose()

    fake = _FakeBotright.instances[0]
    # 传给 botright 的必须是 False（最终 playwright launch 的 headless 来源）
    assert fake.kwargs["headless"] is False
    # 也不允许有任何 --headless* 开关混进命令行
    assert not any(flag.startswith("--headless") for flag in fake.flags)


@pytest.mark.asyncio
async def test_launch_disables_gpu_compositing_by_default(_patched_launch, monkeypatch) -> None:
    """默认关闭 GPU 合成：避免 Chrome 在 Xvfb 上把合成器压到 Mesa llvmpipe（4~5 倍 CPU）。"""
    monkeypatch.setattr(settings, "browser_disable_gpu_compositing", True)

    instance = BaseUndetectedPlaywright(mid=1, browser_id=2)
    generator = instance.launch_browser_span(_FakeFingerprintParams())
    await generator.__anext__()
    await generator.aclose()

    flags = _FakeBotright.instances[0].flags
    assert "--disable-gpu-compositing" in flags
    # 不能顺手把 WebGL 也禁掉：扩展列表会变，检测面差异变大
    assert "--disable-gpu" not in flags


@pytest.mark.asyncio
async def test_launch_can_reenable_gpu_compositing_for_debug(
    _patched_launch, monkeypatch
) -> None:
    """有真实 GPU 的调试机回滚：BROWSER_DISABLE_GPU_COMPOSITING=false 时不下发。"""
    monkeypatch.setattr(settings, "browser_disable_gpu_compositing", False)

    instance = BaseUndetectedPlaywright(mid=1, browser_id=2)
    generator = instance.launch_browser_span(_FakeFingerprintParams())
    await generator.__anext__()
    await generator.aclose()

    flags = _FakeBotright.instances[0].flags
    assert "--disable-gpu-compositing" not in flags


@pytest.mark.asyncio
async def test_close_triggers_http_cache_purge(_patched_launch, monkeypatch) -> None:
    monkeypatch.setattr(settings, "browser_profile_cache_purge_on_close", True)
    purged: list[tuple[str, bool]] = []

    async def _fake_purge(
        profile_dir: str | Path,
        *,
        include_code_cache: bool,
        in_use_dirs: frozenset[str] | None = None,
        dry_run: bool = False,
    ) -> ProfilePurgeResult:
        purged.append((str(profile_dir), include_code_cache))
        return ProfilePurgeResult(profile_dir=str(profile_dir))

    monkeypatch.setattr(
        base_module.ProfileStorageService, "purge_profile_async", _fake_purge
    )

    instance = BaseUndetectedPlaywright(mid=1, browser_id=2)
    generator = instance.launch_browser_span(_FakeFingerprintParams())
    browser = await generator.__anext__()
    assert browser.closed is False
    await generator.aclose()

    # 关闭后的清理是「异步任务」：让出一轮事件循环让它跑完
    for _ in range(5):
        await asyncio.sleep(0)

    assert browser.closed is True
    assert purged == [(str(Path(_patched_launch) / "1" / "2"), False)]
