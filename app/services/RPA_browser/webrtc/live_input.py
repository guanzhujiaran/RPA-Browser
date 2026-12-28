"""直播画面直接交互输入分发。

观看者直接在直播画面上点击 / 移动鼠标 / 滚轮时，由本模块把归一化坐标换算为
当前页面真实视口的 CSS 像素，并直接调用 Playwright 的 ``page.mouse`` 派发输入。

设计要点：
- 独立于内置动作系统：不写动作日志、不占用执行引擎，避免高频鼠标移动污染日志；
- 坐标由前端按视频内容区域归一化为 0~1，后端按页面真实视口折算，
  与 WebRTC 采集分辨率 / 清晰度档位 / 设备像素比无关；
- 所有 Playwright 调用有界超时，页面冻结时不阻塞请求。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from loguru import logger

if TYPE_CHECKING:  # pragma: no cover - 仅类型标注
    from botright.playwright_mock import Page

InputAction = Literal["move", "click", "wheel", "text", "key"]
MouseButton = Literal["left", "right", "middle"]

#: 单次输入派发的最大等待时间（秒）
INPUT_TIMEOUT_SECONDS: float = 5.0
#: 滚轮单次累计的像素上限（防止前端异常放大值）
MAX_WHEEL_DELTA: float = 2000.0


@dataclass(frozen=True, slots=True)
class LiveInputCommand:
    """一条直播画面输入指令（值对象）。"""

    action: InputAction
    x: float | None = None
    y: float | None = None
    button: MouseButton = "left"
    click_count: int = 1
    delta_x: float = 0.0
    delta_y: float = 0.0
    text: str = ""
    key: str = ""


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


async def _viewport_size(page: "Page") -> tuple[int, int]:
    """取页面真实视口尺寸（CSS 像素）；视口未显式配置时回退页面内查询。"""
    viewport = getattr(page, "viewport_size", None)
    if isinstance(viewport, dict):
        width = int(viewport.get("width") or 0)
        height = int(viewport.get("height") or 0)
        if width > 0 and height > 0:
            return width, height

    size = await asyncio.wait_for(
        page.evaluate(
            "() => ({ width: window.innerWidth, height: window.innerHeight })"
        ),
        timeout=INPUT_TIMEOUT_SECONDS,
    )
    if not isinstance(size, dict):
        raise RuntimeError("无法获取页面视口尺寸")
    width = int(size.get("width") or 0)
    height = int(size.get("height") or 0)
    if width <= 0 or height <= 0:
        raise RuntimeError("页面视口尺寸非法")
    return width, height


def normalized_to_pixel(
    normalized_x: float, normalized_y: float, width: int, height: int
) -> tuple[float, float]:
    """把 0~1 归一化坐标换算为视口 CSS 像素，并钳制在视口内。"""
    px = _clamp(normalized_x, 0.0, 1.0) * max(width - 1, 0)
    py = _clamp(normalized_y, 0.0, 1.0) * max(height - 1, 0)
    return px, py


async def apply_live_input(page: "Page", command: LiveInputCommand) -> None:
    """把输入指令派发到目标页面（有界超时）。"""
    width, height = await _viewport_size(page)

    if command.action == "move":
        if command.x is None or command.y is None:
            raise ValueError("move 缺少坐标")
        px, py = normalized_to_pixel(command.x, command.y, width, height)
        await asyncio.wait_for(
            page.mouse.move(px, py),
            timeout=INPUT_TIMEOUT_SECONDS,
        )
        logger.debug(f"[LiveInput] move ({px:.1f}, {py:.1f})")
        return

    if command.action == "click":
        if command.x is None or command.y is None:
            raise ValueError("click 缺少坐标")
        px, py = normalized_to_pixel(command.x, command.y, width, height)
        await asyncio.wait_for(
            page.mouse.click(
                px,
                py,
                button=command.button,
                click_count=command.click_count,
            ),
            timeout=INPUT_TIMEOUT_SECONDS,
        )
        logger.debug(
            f"[LiveInput] click ({px:.1f}, {py:.1f}) "
            f"button={command.button} count={command.click_count}"
        )
        return

    if command.action == "wheel":
        delta_x = _clamp(command.delta_x, -MAX_WHEEL_DELTA, MAX_WHEEL_DELTA)
        delta_y = _clamp(command.delta_y, -MAX_WHEEL_DELTA, MAX_WHEEL_DELTA)
        if delta_x == 0 and delta_y == 0:
            return
        await asyncio.wait_for(
            page.mouse.wheel(delta_x, delta_y),
            timeout=INPUT_TIMEOUT_SECONDS,
        )
        logger.debug(f"[LiveInput] wheel ({delta_x:.1f}, {delta_y:.1f})")
        return

    if command.action == "text":
        text = command.text
        if not text:
            return
        await asyncio.wait_for(
            page.keyboard.type(text),
            timeout=INPUT_TIMEOUT_SECONDS,
        )
        logger.debug(f"[LiveInput] text len={len(text)}")
        return

    if command.action == "key":
        key = command.key.strip()
        if not key:
            raise ValueError("key 缺少按键名")
        await asyncio.wait_for(
            page.keyboard.press(key),
            timeout=INPUT_TIMEOUT_SECONDS,
        )
        logger.debug(f"[LiveInput] key {key}")
        return

    raise ValueError(f"不支持的输入类型: {command.action}")


__all__ = [
    "InputAction",
    "MouseButton",
    "LiveInputCommand",
    "normalized_to_pixel",
    "apply_live_input",
]
