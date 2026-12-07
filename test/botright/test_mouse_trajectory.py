"""人工鼠标轨迹取样点数的单元测试（点击耗时护栏）。

背景：``Mouse.click`` 会按贝塞尔曲线逐点派发 ``mouseMoved``，每个点都是一次 CDP
往返。固定 100 步时，B 站动态页 60fps 下一次点击的移动段要 1.7s；页面掉到 7fps
（评论区长列表 + 低配机器）时约 15s，直接顶穿点击的墙钟上限 → 记为「鼠标事件
未派发」的假失败。这里把「点数按位移长度取、且有上限」固化成测试。
"""

from __future__ import annotations

from botright.playwright_mock.mouse import (
    _MAX_TRAJECTORY_POINTS,
    _MIN_TRAJECTORY_POINTS,
    HumanizeMouseTrajectory,
    trajectory_point_count,
)


def test_point_count_is_bounded() -> None:
    """点数必须落在上下限之间，不能回到固定 100 步。"""
    for target in ((0, 0), (10, 10), (500, 300), (1900, 1000)):
        count = trajectory_point_count((0, 0), target)
        assert _MIN_TRAJECTORY_POINTS <= count <= _MAX_TRAJECTORY_POINTS
        assert count <= 20


def test_point_count_scales_with_distance() -> None:
    """同样的位移方向下，距离越远取样越多（短距离不该白付 20 次往返）。"""
    near = trajectory_point_count((0, 0), (120, 0))
    far = trajectory_point_count((0, 0), (1200, 0))
    assert near == _MIN_TRAJECTORY_POINTS
    assert far == _MAX_TRAJECTORY_POINTS
    assert near < far


def test_trajectory_keeps_endpoints() -> None:
    """减少取样只改密度，首尾点仍是起点/终点（否则点击落点会漂）。"""
    trajectory = HumanizeMouseTrajectory((5, 5), (900, 600))
    assert len(trajectory.points) == trajectory.point_count
    assert trajectory.points[0] == (5, 5)
    assert abs(trajectory.points[-1][0] - 900) < 1
    assert abs(trajectory.points[-1][1] - 600) < 1


def test_explicit_point_count_is_respected() -> None:
    """显式指定点数时按指定值取（保留可调入口）。"""
    trajectory = HumanizeMouseTrajectory((0, 0), (100, 0), point_count=100)
    assert len(trajectory.points) == 100
