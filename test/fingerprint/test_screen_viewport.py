"""屏幕分辨率与视口（窗口大小）关系的回归测试。

真实浏览器里 ``screen >= window.outer >= window.inner``：
headful Chromium 的窗口外框固定占 8×131，所以视口必须收敛到
``screen - 外框``。编辑屏幕/视口后要同时保证：

1. ``window.outerWidth/Height`` 不会大于 ``screen.width/height``；
2. 指纹 JSON 里的 ``screen`` 与独立的 screen 列保持一致（避免只改一处）。
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.models.core.browser.fingerprint import (
    BaseFingerprintBrowserInitParams,
    WINDOW_FRAME_HEIGHT,
    WINDOW_FRAME_WIDTH,
)
from app.models.runtime.api import BrowserFingerprintUpsertParams


def _make_params(**overrides) -> BaseFingerprintBrowserInitParams:
    data = {
        "patchright_screen_width": 1920,
        "patchright_screen_height": 1080,
        "patchright_viewport_width": 1280,
        "patchright_viewport_height": 720,
        "patchright_fingerprint_dict": {
            "screen": {
                "width": 1920,
                "height": 1080,
                "availWidth": 1920,
                "availHeight": 1040,
                "devicePixelRatio": 1.25,
            }
        },
    }
    data.update(overrides)
    return BaseFingerprintBrowserInitParams.model_construct(**data)


def test_viewport_is_clamped_below_screen() -> None:
    """视口等于屏幕时，会被收敛到 screen - 窗口外框。"""
    params = _make_params(
        patchright_viewport_width=1920, patchright_viewport_height=1080
    )
    params.normalize_screen_viewport()

    assert params.patchright_viewport_width == 1920 - WINDOW_FRAME_WIDTH
    assert params.patchright_viewport_height == 1080 - WINDOW_FRAME_HEIGHT
    assert params.viewport == {
        "width": 1920 - WINDOW_FRAME_WIDTH,
        "height": 1080 - WINDOW_FRAME_HEIGHT,
    }


def test_screen_change_syncs_viewport_and_fingerprint_dict() -> None:
    """把屏幕改小、视口仍是旧的大值时：视口收敛，JSON 的 screen 同步。"""
    params = _make_params(
        patchright_screen_width=1366,
        patchright_screen_height=768,
        patchright_viewport_width=1920,
        patchright_viewport_height=1080,
    )
    params.normalize_screen_viewport()

    assert params.patchright_viewport_width == 1366 - WINDOW_FRAME_WIDTH
    assert params.patchright_viewport_height == 768 - WINDOW_FRAME_HEIGHT

    screen = params.patchright_fingerprint_dict["screen"]
    assert screen["width"] == 1366
    assert screen["height"] == 768
    # avail 不能超过新屏幕
    assert screen["availWidth"] == 1366
    assert screen["availHeight"] == 768
    # 其它字段（如 DPR）不能被覆盖
    assert screen["devicePixelRatio"] == 1.25


def test_small_viewport_is_kept_unchanged() -> None:
    """视口本来就在屏幕内时不做改动，只同步 JSON。"""
    params = _make_params()
    params.normalize_screen_viewport()

    assert params.patchright_viewport_width == 1280
    assert params.patchright_viewport_height == 720
    assert params.viewport == {"width": 1280, "height": 720}
    assert params.patchright_fingerprint_dict["screen"]["width"] == 1920


def test_screen_viewport_edit_params_reject_out_of_range_values() -> None:
    """用户手填的屏幕/视口有合理范围，非法值直接 400，而不是落库后运行时穿帮。"""
    with pytest.raises(ValidationError):
        BrowserFingerprintUpsertParams(patchright_screen_width=320)

    with pytest.raises(ValidationError):
        BrowserFingerprintUpsertParams(patchright_viewport_height=100)

    params = BrowserFingerprintUpsertParams(
        patchright_screen_width=2560,
        patchright_screen_height=1440,
        patchright_viewport_width=1920,
        patchright_viewport_height=1080,
    )
    assert params.patchright_screen_width == 2560


def test_desktop_screen_resolution_sampling_is_realistic() -> None:
    """屏幕分辨率来自真实份额池：主流值高频出现，且没有怪尺寸。"""
    import random

    from app.services.broswer_fingerprint.screen_viewport import (
        DESKTOP_SCREEN_RESOLUTIONS,
        pick_desktop_screen_resolution,
    )

    rng = random.Random(42)
    counter: dict[tuple[int, int], int] = {}
    for _ in range(5000):
        size = pick_desktop_screen_resolution(rng)
        counter[size] = counter.get(size, 0) + 1
        assert 1024 <= size[0] <= 5120
        # 1280×720（1920×1080@150% 的逻辑分辨率）也属于真实桌面屏幕
        assert 720 <= size[1] <= 2880
    pool = {(w, h) for w, h, _ in DESKTOP_SCREEN_RESOLUTIONS}
    assert set(counter) == pool
    # 1920×1080 是全球/中国桌面第一，应明显领先
    assert max(counter, key=counter.get) == (1920, 1080)
    # 中国桌面高分屏逻辑分辨率 1280×1200 必须出现且占比可观
    assert counter[(1280, 1200)] / 5000 > 0.08


def test_desktop_viewport_sampling_covers_maximized_and_windowed() -> None:
    """视口不再永远是最大化：既有贴满可用区域的，也有常见窗口和自由窗口。"""
    import random

    from app.services.broswer_fingerprint.screen_viewport import pick_desktop_viewport

    rng = random.Random(7)
    avail_w, avail_h = 1920, 1032
    max_w, max_h = avail_w - WINDOW_FRAME_WIDTH, avail_h - WINDOW_FRAME_HEIGHT
    viewports = [pick_desktop_viewport(avail_w, avail_h, rng) for _ in range(3000)]
    assert all(
        vw + WINDOW_FRAME_WIDTH <= avail_w and vh + WINDOW_FRAME_HEIGHT <= avail_h
        for vw, vh in viewports
    )
    maximized = sum(1 for vw, vh in viewports if (vw, vh) == (max_w, max_h))
    assert 0.3 < maximized / len(viewports) < 0.75
    # 真实用户最常见的 1280×720 窗口必须能抽到
    assert (1280, 720) in viewports


def test_desktop_viewport_sampling_clamps_small_screen() -> None:
    """小屏幕（1366×768）上窗口必须收敛到可用区域内，不能超出。"""
    import random

    from app.services.broswer_fingerprint.screen_viewport import pick_desktop_viewport

    rng = random.Random(1)
    avail_w, avail_h = 1366, 720
    for _ in range(500):
        vw, vh = pick_desktop_viewport(avail_w, avail_h, rng)
        assert vw + WINDOW_FRAME_WIDTH <= avail_w
        assert vh + WINDOW_FRAME_HEIGHT <= avail_h


async def test_generation_randomizes_viewport_when_user_has_no_default(
    monkeypatch,
) -> None:
    """没保存默认设置时，生成器不再固定 1920×1080 视口（否则总是最大化）。"""
    import random

    import app.services.broswer_fingerprint.fingerprint_gen as fingerprint_gen
    from app.models.core.browser.exec import BrowserExecInfoModel
    from app.models.runtime.api import BrowserFingerprintCreateParams

    exec_info = BrowserExecInfoModel(
        browser_ua=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36"
        ),
        download_url="https://example.invalid/chrome.AppImage",
        full_version="139.0.7258.139",
        exec_name="chrome-139.AppImage",
    )

    async def _resolve_none(*args, **kwargs):
        return None

    async def _pick_exec_info():
        return exec_info

    monkeypatch.setattr(fingerprint_gen, "resolve_exec_info", _resolve_none)
    monkeypatch.setattr(
        fingerprint_gen.browser_exec_info_helper, "pick_random_exec_info", _pick_exec_info
    )

    def _fake_screen(screen, rng=None):
        screen.width, screen.height = 1920, 1080
        screen.availWidth, screen.availHeight = 1920, 1032
        return 1920, 1080, 1920, 1032

    monkeypatch.setattr(fingerprint_gen, "randomize_desktop_screen", _fake_screen)
    random.seed(11)

    viewports = set()
    for _ in range(60):
        params = await fingerprint_gen.gen_from_browserforge_fingerprint(
            params=BrowserFingerprintCreateParams()
        )
        assert params.patchright_screen_width == 1920
        assert params.patchright_screen_height == 1080
        vw = params.patchright_viewport_width
        vh = params.patchright_viewport_height
        assert vw + WINDOW_FRAME_WIDTH <= 1920
        assert vh + WINDOW_FRAME_HEIGHT <= 1032
        viewports.add((vw, vh))
        screen = params.patchright_fingerprint_dict["screen"]
        assert screen["innerWidth"] == vw
        assert screen["innerHeight"] == vh
        assert screen["outerWidth"] == vw + WINDOW_FRAME_WIDTH
        assert screen["outerHeight"] == vh + WINDOW_FRAME_HEIGHT
    assert len(viewports) > 5
    assert (1912, 901) in viewports

    # 用户显式保存了默认视口时，仍按用户配置生效
    from app.models.database.browser.info import UserBrowserServerSideDefaultSetting

    user_settings = UserBrowserServerSideDefaultSetting(
        mid=1, default_viewport_width=1600, default_viewport_height=900
    )
    params = await fingerprint_gen.gen_from_browserforge_fingerprint(
        params=BrowserFingerprintCreateParams(), user_default_settings=user_settings
    )
    assert (params.patchright_viewport_width, params.patchright_viewport_height) == (
        1600,
        900,
    )
