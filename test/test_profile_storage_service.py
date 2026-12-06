"""浏览器 profile 缓存清理的边界。

覆盖点（见 docs/浏览器profile磁盘占用优化计划书.md §5）：
1. 一级清理（会话关闭）只删 HTTP 缓存，Code Cache 与登录态必须保留；
2. 二级清理（闲置清扫）才删 Code Cache / GPU 缓存 / 指标文件；
3. 被进程占用的 profile 一律跳过，不能清到正在跑的会话；
4. dry-run 只统计不删除。
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from app.services.RPA_browser.session.profile_storage_service import (
    ProfileStorageService,
)

_NO_IN_USE: frozenset[str] = frozenset()


def _make_profile(root: Path, mid: str = "100", browser_id: str = "200") -> Path:
    """构造一个最小可辨识的 profile：缓存 + 登录态 + GPU / 指标产物。"""
    profile = root / mid / browser_id
    default = profile / "Default"

    (default / "Cache" / "Cache_Data").mkdir(parents=True)
    (default / "Cache" / "Cache_Data" / "f_000001").write_bytes(b"x" * 1024)
    (default / "Code Cache" / "js").mkdir(parents=True)
    (default / "Code Cache" / "js" / "a").write_bytes(b"y" * 512)
    (default / "GPUCache").mkdir(parents=True)
    (default / "GPUCache" / "data_0").write_bytes(b"g" * 64)

    # 登录态 / 站点数据：任何一级清理都不允许动
    (default / "Cookies").write_bytes(b"cookie")
    (default / "Local Storage" / "leveldb").mkdir(parents=True)
    (default / "Local Storage" / "leveldb" / "000001.log").write_bytes(b"ls")
    (default / "Preferences").write_text("{}", encoding="utf-8")

    (profile / "GrShaderCache").mkdir(parents=True)
    (profile / "GrShaderCache" / "data_3").write_bytes(b"z" * 128)
    (profile / "BrowserMetrics-spare.pma").write_bytes(b"m" * 64)
    return profile


def test_close_purge_removes_http_cache_only(tmp_path: Path) -> None:
    """会话关闭清理：HTTP 缓存删掉，Code Cache / GPU / 登录态全部保留。"""
    profile = _make_profile(tmp_path)

    result = ProfileStorageService.purge_profile(
        profile, include_code_cache=False, in_use_dirs=_NO_IN_USE
    )

    assert result.skipped_reason is None
    assert result.freed_bytes > 0
    assert not (profile / "Default" / "Cache").exists()
    assert (profile / "Default" / "Code Cache" / "js" / "a").exists()
    assert (profile / "Default" / "GPUCache" / "data_0").exists()
    assert (profile / "BrowserMetrics-spare.pma").exists()
    assert (profile / "Default" / "Cookies").read_bytes() == b"cookie"
    assert (profile / "Default" / "Local Storage" / "leveldb" / "000001.log").exists()


def test_sweep_purge_removes_all_disposable_caches(tmp_path: Path) -> None:
    """闲置清扫：Code Cache / GPU 缓存 / 指标文件一并清掉，登录态仍保留。"""
    profile = _make_profile(tmp_path)

    result = ProfileStorageService.purge_profile(
        profile, include_code_cache=True, in_use_dirs=_NO_IN_USE
    )

    assert result.skipped_reason is None
    assert not (profile / "Default" / "Cache").exists()
    assert not (profile / "Default" / "Code Cache").exists()
    assert not (profile / "Default" / "GPUCache").exists()
    assert not (profile / "GrShaderCache").exists()
    assert not (profile / "BrowserMetrics-spare.pma").exists()
    assert (profile / "Default" / "Cookies").read_bytes() == b"cookie"
    assert (profile / "Default" / "Local Storage" / "leveldb" / "000001.log").exists()


def test_in_use_profile_is_skipped(tmp_path: Path) -> None:
    """被 Chromium 进程占用的 profile 必须跳过（目录原样保留）。"""
    profile = _make_profile(tmp_path)
    in_use = frozenset({os.path.realpath(profile)})

    result = ProfileStorageService.purge_profile(
        profile, include_code_cache=True, in_use_dirs=in_use
    )

    assert result.skipped_reason == "使用中"
    assert result.freed_bytes == 0
    assert (profile / "Default" / "Cache" / "Cache_Data" / "f_000001").exists()


def test_dry_run_keeps_files(tmp_path: Path) -> None:
    """dry-run 只回报可回收空间，不删任何文件。"""
    profile = _make_profile(tmp_path)

    result = ProfileStorageService.purge_profile(
        profile,
        include_code_cache=True,
        in_use_dirs=_NO_IN_USE,
        dry_run=True,
    )

    assert result.freed_bytes > 0
    assert result.removed_paths == 0
    assert (profile / "Default" / "Cache" / "Cache_Data" / "f_000001").exists()
    assert (profile / "Default" / "Code Cache" / "js" / "a").exists()


def test_sweep_skips_fresh_and_purges_idle(tmp_path: Path) -> None:
    """清扫任务：热 profile 跳过，闲置 profile 才清理。"""
    fresh = _make_profile(tmp_path, mid="100", browser_id="200")
    idle = _make_profile(tmp_path, mid="101", browser_id="201")

    # 把 idle 的活动标记整体拨回 2 小时前
    old = time.time() - 7200
    for path in (
        idle,
        idle / "Default",
        idle / "Default" / "Cookies",
        idle / "Default" / "Preferences",
    ):
        os.utime(path, (old, old))

    summary = ProfileStorageService.sweep_idle_profiles(
        tmp_path,
        idle_seconds=1800,
        in_use_dirs=_NO_IN_USE,
        include_code_cache=True,
    )

    assert summary.scanned_profiles == 2
    assert summary.skipped_fresh == 1
    assert len(summary.purged_profiles) == 1
    assert summary.freed_bytes > 0
    assert (fresh / "Default" / "Cache" / "Cache_Data" / "f_000001").exists()
    assert not (idle / "Default" / "Code Cache").exists()
    assert (idle / "Default" / "Cookies").read_bytes() == b"cookie"
