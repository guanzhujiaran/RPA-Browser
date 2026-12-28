"""直播画面直接输入分发单测（不启动真实浏览器）。"""

from __future__ import annotations

import pytest

from app.services.RPA_browser.webrtc.live_input import (
    LiveInputCommand,
    apply_live_input,
    normalized_to_pixel,
)


class FakeMouse:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def move(self, x: float, y: float) -> None:
        self.calls.append(("move", x, y))

    async def click(
        self, x: float, y: float, *, button: str = "left", click_count: int = 1
    ) -> None:
        self.calls.append(("click", x, y, button, click_count))

    async def wheel(self, delta_x: float, delta_y: float) -> None:
        self.calls.append(("wheel", delta_x, delta_y))


class FakeKeyboard:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def type(self, text: str) -> None:
        self.calls.append(("type", text))

    async def press(self, key: str) -> None:
        self.calls.append(("press", key))


class FakePage:
    def __init__(self, viewport: dict | None = None, fallback: dict | None = None) -> None:
        self.viewport_size = viewport
        self.mouse = FakeMouse()
        self.keyboard = FakeKeyboard()
        self._fallback = fallback

    async def evaluate(self, _script: str) -> dict:
        assert self._fallback is not None
        return self._fallback


def test_normalized_to_pixel_clamps_and_maps_to_viewport() -> None:
    assert normalized_to_pixel(0.0, 0.0, 1000, 500) == (0.0, 0.0)
    assert normalized_to_pixel(0.5, 0.5, 1000, 500) == (499.5, 249.5)
    assert normalized_to_pixel(1.0, 1.0, 1000, 500) == (999.0, 499.0)
    assert normalized_to_pixel(-1.0, 2.0, 1000, 500) == (0.0, 499.0)


async def test_move_uses_normalized_coordinates() -> None:
    page = FakePage(viewport={"width": 1280, "height": 720})
    await apply_live_input(page, LiveInputCommand(action="move", x=0.25, y=0.5))

    assert page.mouse.calls == [("move", 0.25 * 1279, 0.5 * 719)]


async def test_click_forwards_button_and_count() -> None:
    page = FakePage(viewport={"width": 800, "height": 600})
    await apply_live_input(
        page,
        LiveInputCommand(
            action="click", x=0.5, y=0.5, button="right", click_count=2
        ),
    )

    assert page.mouse.calls == [
        ("click", 399.5, 299.5, "right", 2),
    ]


async def test_wheel_forwards_and_clamps_delta() -> None:
    page = FakePage(viewport={"width": 800, "height": 600})
    await apply_live_input(
        page, LiveInputCommand(action="wheel", delta_x=100, delta_y=5000)
    )

    assert page.mouse.calls == [("wheel", 100, 2000.0)]


async def test_wheel_with_zero_delta_is_noop() -> None:
    page = FakePage(viewport={"width": 800, "height": 600})
    await apply_live_input(page, LiveInputCommand(action="wheel"))
    assert page.mouse.calls == []


async def test_viewport_falls_back_to_window_size() -> None:
    page = FakePage(viewport=None, fallback={"width": 400, "height": 300})
    await apply_live_input(page, LiveInputCommand(action="move", x=0.5, y=0.5))

    assert page.mouse.calls == [("move", 199.5, 149.5)]


async def test_missing_coordinates_raises() -> None:
    page = FakePage(viewport={"width": 800, "height": 600})
    with pytest.raises(ValueError):
        await apply_live_input(page, LiveInputCommand(action="click"))


async def test_text_action_types_text() -> None:
    page = FakePage(viewport={"width": 800, "height": 600})
    await apply_live_input(page, LiveInputCommand(action="text", text="你好 abc"))

    assert page.keyboard.calls == [("type", "你好 abc")]


async def test_key_action_presses_combo() -> None:
    page = FakePage(viewport={"width": 800, "height": 600})
    await apply_live_input(page, LiveInputCommand(action="key", key="Control+A"))

    assert page.keyboard.calls == [("press", "Control+A")]


async def test_empty_text_is_noop_and_empty_key_raises() -> None:
    page = FakePage(viewport={"width": 800, "height": 600})
    await apply_live_input(page, LiveInputCommand(action="text", text=""))
    assert page.keyboard.calls == []
    with pytest.raises(ValueError):
        await apply_live_input(page, LiveInputCommand(action="key", key="  "))
