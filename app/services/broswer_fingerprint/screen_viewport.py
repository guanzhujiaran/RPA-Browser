"""桌面浏览器屏幕分辨率与视口（窗口大小）的真实分布采样。

数据来源：
- 屏幕分辨率（``screen.width × screen.height``，CSS/逻辑像素）：StatCounter
  桌面端 2025-11 ~ 2026-11 中国 / 全球份额。JS 里的 screen 报的是逻辑分辨率
  （物理像素 ÷ DPR），所以 1536×864 = 1920×1080@125%、1707×1067 =
  2560×1600@150%、1280×1200 = 高分屏@200% 这类高 DPI 逻辑尺寸同样常见；
  中国桌面端 1280×1200 占比约 20%，全球 1920×1080 约 32%。
- 视口（``window.innerWidth × innerHeight``）：ScreenSize.net 2026-06~11
  桌面样本（1,628 条）中 1280×720 占 10.9%、1920×920 占 8.4%、1920×1080
  占 5%；宽度分位 p25/p50/p75 ≈ 1280/1520/1920。CSS-Tricks / Set Studio 的
  窗口研究显示约四成会话的窗口明显小于屏幕，其余接近最大化。
- Windows 任务栏高度 40（Win10）/ 48（Win11）CSS px，自动隐藏时为 0；
  最大化窗口的视口高度 = 屏幕可用高度 - 浏览器 UI（本环境上下外框合计
  ``WINDOW_FRAME_HEIGHT``）。
"""

from __future__ import annotations

import random

from app.models.core.browser.fingerprint import (
    WINDOW_FRAME_HEIGHT,
    WINDOW_FRAME_WIDTH,
)

# (width, height, weight)
WeightedSize = tuple[int, int, float]

# 桌面端屏幕逻辑分辨率池。权重按「中国桌面为主、全球桌面兜底」合并
# StatCounter 2025-11 ~ 2026-11 的份额（中国 1920×1080≈25%、1280×1200≈20%、
# 2560×1440≈7.5%、1536×864≈5.4%、1707×1067≈2.6%、2560×1600≈2.3%；
# 全球 1920×1080≈32%、1536×864≈8.9%、1366×768≈7.2%、1280×720≈4.6%）。
DESKTOP_SCREEN_RESOLUTIONS: tuple[WeightedSize, ...] = (
    (1920, 1080, 28.0),
    (1280, 1200, 12.0),
    (1536, 864, 8.0),
    (1366, 768, 6.0),
    (1280, 720, 5.0),
    (2560, 1440, 6.0),
    (2560, 1600, 4.0),
    (1440, 900, 4.0),
    (1600, 900, 3.0),
    (1707, 1067, 3.0),
    (1680, 1050, 2.0),
    (1920, 1200, 2.0),
    (3840, 2160, 3.0),
    (2048, 1152, 1.5),
    (1280, 800, 1.5),
    (3440, 1440, 1.5),
    (1280, 1024, 1.0),
    (2560, 1080, 1.0),
    (1024, 768, 1.0),
    (2256, 1504, 1.0),
)

# Windows 任务栏（屏幕底部）高度 CSS px 及权重；0 表示任务栏自动隐藏。
TASKBAR_HEIGHT_CHOICES: tuple[tuple[int, float], ...] = (
    (0, 10.0),
    (40, 30.0),
    (48, 60.0),
)

# 视口（window.innerWidth × innerHeight）常见组合及相对权重，来自 ScreenSize.net
# 桌面样本的头部组合加少量稳定出现的中等窗口尺寸。
COMMON_DESKTOP_VIEWPORTS: tuple[WeightedSize, ...] = (
    (1280, 720, 12.0),
    (1920, 920, 8.0),
    (1366, 768, 6.0),
    (1920, 960, 5.0),
    (1920, 1080, 5.0),
    (1536, 864, 5.0),
    (1600, 900, 5.0),
    (1440, 900, 4.0),
    (1680, 1050, 3.0),
    (1280, 800, 3.0),
    (1280, 1024, 2.0),
    (1152, 864, 2.0),
    (1024, 768, 2.0),
    (2560, 1440, 2.0),
)

# 约四成会话是最大化 / 贴满可用区域（CSS-Tricks: 61% 窗口与屏幕差距 <200px），
# 其余为非最大化窗口：三成吸附到常见视口尺寸，三成是用户自由拖动出来的尺寸。
MAXIMIZED_VIEWPORT_PROBABILITY = 0.40
COMMON_VIEWPORT_PROBABILITY = 0.30

# 自由拖动窗口的尺寸范围（占最大可用视口的比例）与下限。
FREE_WINDOW_WIDTH_RATIO = (0.52, 0.90)
FREE_WINDOW_HEIGHT_RATIO = (0.55, 0.92)
FREE_WINDOW_MIN_WIDTH = 640
FREE_WINDOW_MIN_HEIGHT = 480


def _weighted_pick(
    items: tuple[WeightedSize, ...], rng: random.Random | None
) -> tuple[int, int]:
    """按权重抽取一个 (width, height)。"""
    rand = rng or random
    total = sum(weight for _, _, weight in items)
    threshold = rand.uniform(0.0, total)
    accumulated = 0.0
    for width, height, weight in items:
        accumulated += weight
        if threshold <= accumulated:
            return width, height
    return items[-1][0], items[-1][1]


def pick_desktop_screen_resolution(
    rng: random.Random | None = None,
) -> tuple[int, int]:
    """按真实桌面份额抽取一次屏幕逻辑分辨率（CSS px）。"""
    return _weighted_pick(DESKTOP_SCREEN_RESOLUTIONS, rng)


def pick_taskbar_height(rng: random.Random | None = None) -> int:
    """按真实 Windows 任务栏配置抽取一次任务栏高度（CSS px）。"""
    rand = rng or random
    roll = rand.random()
    accumulated = 0.0
    total = sum(weight for _, weight in TASKBAR_HEIGHT_CHOICES)
    for height, weight in TASKBAR_HEIGHT_CHOICES:
        accumulated += weight / total
        if roll <= accumulated:
            return height
    return TASKBAR_HEIGHT_CHOICES[-1][0]


def randomize_desktop_screen(screen, rng: random.Random | None = None):
    """把 browserforge ``ScreenFingerprint`` 改写为真实分布的一次采样。

    同时重算 ``availWidth/availHeight``（扣除任务栏），返回
    ``(width, height, avail_width, avail_height)``。
    """
    width, height = pick_desktop_screen_resolution(rng)
    taskbar_height = pick_taskbar_height(rng)
    screen.width = width
    screen.height = height
    screen.availWidth = width
    screen.availHeight = max(1, height - taskbar_height)
    screen.availTop = 0
    screen.availLeft = 0
    return width, height, screen.availWidth, screen.availHeight


def pick_desktop_viewport(
    avail_width: int,
    avail_height: int,
    rng: random.Random | None = None,
) -> tuple[int, int]:
    """按真实窗口行为抽取一次视口（window.innerWidth × innerHeight）。

    结果保证 ``viewport + WINDOW_FRAME_* <= avail``，即窗口外框不会超过屏幕
    可用区域（最大化时 outer 贴着 avail 边界）。
    """
    rand = rng or random
    max_width = max(1, avail_width - WINDOW_FRAME_WIDTH)
    max_height = max(1, avail_height - WINDOW_FRAME_HEIGHT)

    roll = rand.random()
    if roll < MAXIMIZED_VIEWPORT_PROBABILITY:
        return max_width, max_height

    if roll < MAXIMIZED_VIEWPORT_PROBABILITY + COMMON_VIEWPORT_PROBABILITY:
        width, height = _weighted_pick(COMMON_DESKTOP_VIEWPORTS, rand)
        return min(width, max_width), min(height, max_height)

    width = round(
        max_width * rand.uniform(FREE_WINDOW_WIDTH_RATIO[0], FREE_WINDOW_WIDTH_RATIO[1])
    )
    height = round(
        max_height
        * rand.uniform(FREE_WINDOW_HEIGHT_RATIO[0], FREE_WINDOW_HEIGHT_RATIO[1])
    )
    width = max(min(width, max_width), min(FREE_WINDOW_MIN_WIDTH, max_width))
    height = max(min(height, max_height), min(FREE_WINDOW_MIN_HEIGHT, max_height))
    return width, height


__all__ = [
    "COMMON_DESKTOP_VIEWPORTS",
    "DESKTOP_SCREEN_RESOLUTIONS",
    "TASKBAR_HEIGHT_CHOICES",
    "pick_desktop_screen_resolution",
    "pick_desktop_viewport",
    "pick_taskbar_height",
    "randomize_desktop_screen",
]
