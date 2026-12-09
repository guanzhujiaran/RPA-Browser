"""canvas 伪装降级（fingerprint-chromium issue #115）的回归测试。

``150.0.7871.186`` 保留使用，启动时自动追加 ``--disable-spoofing=canvas``，
规避「--fingerprint 下 WebGL readPixels(>=4x4) 必崩 renderer」。其余版本不受影响。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_project_root = Path(__file__).resolve().parents[2]
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

import app.services.RPA_browser.base.base_engines as base_module
from app.config import CONF
from app.models.core.browser.exec import disables_canvas_spoof
from app.services.RPA_browser.base.base_engines import BaseUndetectedPlaywright

UNSAFE = "150.0.7871.186"


class _FakePage:
    def on(self, event: str, handler: object) -> None:
        return None


class _FakeBrowser:
    async def new_page(self) -> _FakePage:
        return _FakePage()

    async def close(self) -> None:
        return None


class _FakeBotright:
    instances: list["_FakeBotright"] = []

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.flags: list[str] = []
        _FakeBotright.instances.append(self)

    def __await__(self):
        async def _resolve() -> "_FakeBotright":
            return self

        return _resolve().__await__()

    async def new_browser(self, **kwargs: object) -> _FakeBrowser:
        return _FakeBrowser()

    async def close(self) -> None:
        return None


class _FakeFingerprintParams:
    fingerprint_real_version = UNSAFE
    fingerprint_brand_version = UNSAFE
    patchright_browser_ua = "Mozilla/5.0 Chrome/150.0.0.0"
    patchright_fingerprint_dict = None
    fingerprint_browser = None
    proxy_server = None
    proxy_bypass = None
    browserforge_fingerprint_object = None
    viewport = {"width": 1280, "height": 720}
    screen = {"width": 1920, "height": 1080}
    device_scale_factor = 1.0

    def fp_2_args_list(self) -> list[str]:
        return ["--fingerprint=20261209", "--fingerprint-platform=windows"]


def test_canvas_spoof_unsafe_only_for_150() -> None:
    assert disables_canvas_spoof(UNSAFE) is True
    assert disables_canvas_spoof(f" {UNSAFE} ") is True
    assert disables_canvas_spoof(None) is False
    assert disables_canvas_spoof("148.0.7778.215") is False


@pytest.mark.asyncio
async def test_launch_150_appends_disable_spoofing_canvas(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _FakeBotright.instances.clear()
    monkeypatch.setattr(CONF.Path, "user_data_dir", str(tmp_path))
    monkeypatch.setattr(base_module, "Botright", _FakeBotright)

    async def _ensure_extracted(_exec_info: object) -> str:
        return "/bin/true"

    monkeypatch.setattr(base_module, "ensure_appimage_extracted", _ensure_extracted)
    monkeypatch.setattr(
        base_module.ProfileStorageService,
        "schedule_close_purge",
        lambda *_args, **_kwargs: None,
    )

    instance = BaseUndetectedPlaywright(mid=1, browser_id=2)
    generator = instance.launch_browser_span(_FakeFingerprintParams())
    await generator.__anext__()
    await generator.aclose()

    flags = _FakeBotright.instances[0].flags
    assert "--disable-spoofing=canvas" in flags
    # 种子保留：平台 / 硬件并发 / WebGL 等其余伪装不受影响
    assert "--fingerprint=20261209" in flags
    assert "--fingerprint-platform=windows" in flags
    # 版本与二进制保持 150
    assert _FakeBotright.instances[0].kwargs["browser_version"] == UNSAFE


@pytest.mark.asyncio
async def test_launch_safe_version_no_canvas_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _FakeBotright.instances.clear()
    monkeypatch.setattr(CONF.Path, "user_data_dir", str(tmp_path))
    monkeypatch.setattr(base_module, "Botright", _FakeBotright)

    async def _ensure_extracted(_exec_info: object) -> str:
        return "/bin/true"

    monkeypatch.setattr(base_module, "ensure_appimage_extracted", _ensure_extracted)
    monkeypatch.setattr(
        base_module.ProfileStorageService,
        "schedule_close_purge",
        lambda *_args, **_kwargs: None,
    )

    params = _FakeFingerprintParams()
    params.fingerprint_real_version = "148.0.7778.215"
    params.fingerprint_brand_version = "148.0.7778.215"
    params.patchright_browser_ua = "Mozilla/5.0 Chrome/148.0.0.0"

    instance = BaseUndetectedPlaywright(mid=1, browser_id=2)
    generator = instance.launch_browser_span(params)
    await generator.__anext__()
    await generator.aclose()

    flags = _FakeBotright.instances[0].flags
    assert "--disable-spoofing=canvas" not in flags
