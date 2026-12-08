"""PageFrameSource 换页重绑单测（不启动真实浏览器 / screencast）。"""

from __future__ import annotations

import pytest

from app.models.runtime.webrtc_models import WebRTCSessionConfig
from app.services.RPA_browser.webrtc.frame_source import PageFrameSource
from app.services.RPA_browser.webrtc.video_frame_producer import VideoFrameProducer


class FakePage:
    """帧源只用到 page 对象本身与日志描述，不需要真实 Playwright。"""

    def __init__(self, url: str) -> None:
        self.url = url
        self.viewport_size = {"width": 1280, "height": 720}
        self.closed = False

    def is_closed(self) -> bool:
        return self.closed


@pytest.fixture
def config() -> WebRTCSessionConfig:
    return WebRTCSessionConfig()


async def test_rebind_updates_page_and_restarts_screencast(monkeypatch, config):
    """换页后帧源指向新页面，并把「重启 screencast」交给生产者。"""
    old_page = FakePage("https://example.com/old")
    new_page = FakePage("https://example.com/new")
    source = PageFrameSource(0, old_page, config)
    replaced: list[FakePage] = []

    async def fake_replace_page(page):
        replaced.append(page)

    monkeypatch.setattr(source.producer, "replace_page", fake_replace_page)

    assert await source.rebind_page(new_page) is True
    assert source.page is new_page
    assert replaced == [new_page]


async def test_producer_replace_page_updates_binding_when_idle(config):
    """生产者未采集时换页只更新绑定，不需要（也不应）启动 screencast。"""
    old_page = FakePage("https://example.com/old")
    new_page = FakePage("https://example.com/new")
    producer = VideoFrameProducer(old_page, config)

    await producer.replace_page(new_page)

    assert producer.page is new_page
    assert producer.is_running is False


async def test_rebind_reports_failure_so_caller_can_recreate(monkeypatch, config):
    """新页面启动 screencast 失败时如实返回 False（调用方销毁帧源并让观看者重连）。"""
    old_page = FakePage("https://example.com/old")
    new_page = FakePage("https://example.com/new")
    source = PageFrameSource(0, old_page, config)

    async def fake_replace_page(_page):
        raise RuntimeError("screencast start failed")

    monkeypatch.setattr(source.producer, "replace_page", fake_replace_page)

    assert await source.rebind_page(new_page) is False
    assert source.page is new_page


async def test_rebind_same_page_is_noop(monkeypatch, config):
    """重复收到同一新页面的通知时不做任何重启（避免多入口重复触发）。"""
    page = FakePage("https://example.com/same")
    source = PageFrameSource(0, page, config)

    async def fake_replace_page(_page):  # pragma: no cover - 不应被调用
        raise AssertionError("同一页面不应触发 screencast 重启")

    monkeypatch.setattr(source.producer, "replace_page", fake_replace_page)

    assert await source.rebind_page(page) is True
