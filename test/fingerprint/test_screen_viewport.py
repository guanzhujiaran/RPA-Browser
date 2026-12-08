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
