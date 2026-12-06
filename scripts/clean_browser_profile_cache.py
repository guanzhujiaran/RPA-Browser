"""手动清理浏览器 profile 的可丢弃缓存（开发 / 运维工具，不进生产链路）。

背景：``user_data_dir/{mid}/{browser_id}`` 里 ``Default/Cache`` 单目录实测可达 1.4 GB
（14.7 万个小文件），而真正的登录态只有几 MB。本脚本只删「删掉没有副作用」的缓存，
Cookies / Local Storage / IndexedDB / Service Worker / History 一律不动。

用法::

    # 1) 只看能回收多少（推荐先跑这个）
    .venv/bin/python scripts/clean_browser_profile_cache.py --dry-run

    # 2) 按线上口径清理「闲置超过 30 分钟」的 profile（最保守）
    .venv/bin/python scripts/clean_browser_profile_cache.py

    # 3) 强制清理全部 profile（含 Code Cache / GPU 缓存）
    .venv/bin/python scripts/clean_browser_profile_cache.py --all

    # 4) 只清 HTTP 缓存，保留 Code Cache（起页速度不掉）
    .venv/bin/python scripts/clean_browser_profile_cache.py --all --keep-code-cache

    # 5) 只处理某个 profile
    .venv/bin/python scripts/clean_browser_profile_cache.py \\
        --profile user_data_dir/149416208/104660032 --all
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import CONF, settings  # noqa: E402
from app.services.RPA_browser.session.profile_storage_service import (  # noqa: E402
    ProfileStorageService,
)


def _human(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}".rjust(10)
        value /= 1024
    return f"{value:.1f} TB".rjust(10)


def _iter_profiles(base_dir: Path) -> list[Path]:
    """按 ``{base}/{mid}/{browser_id}`` 约定枚举 profile 目录。"""
    profiles: list[Path] = []
    if not base_dir.is_dir():
        return profiles
    for mid_dir in sorted(base_dir.iterdir()):
        if not mid_dir.is_dir():
            continue
        for profile_dir in sorted(mid_dir.iterdir()):
            if profile_dir.is_dir():
                profiles.append(profile_dir)
    return profiles


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="清理浏览器 profile 的可丢弃缓存（保留登录态）"
    )
    parser.add_argument(
        "--base-dir",
        default=str(CONF.Path.user_data_dir),
        help=f"user_data_dir 根目录（默认 {CONF.Path.user_data_dir}）",
    )
    parser.add_argument(
        "--profile",
        action="append",
        default=[],
        help="只处理指定 profile 目录，可重复传",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="只统计可回收空间，不删除任何文件"
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="忽略闲置时长，处理全部 profile（默认只清闲置 profile）",
    )
    parser.add_argument(
        "--keep-code-cache",
        action="store_true",
        help="保留 Code Cache / GPU 缓存（只清 HTTP 缓存，起页速度不掉）",
    )
    parser.add_argument(
        "--idle-seconds",
        type=int,
        default=settings.browser_profile_cache_idle_seconds,
        help="判定「闲置」的阈值（秒，默认取 browser_profile_cache_idle_seconds）",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    base_dir = Path(args.base_dir).expanduser().resolve()
    if not base_dir.is_dir():
        print(f"❌ user_data_dir 不存在: {base_dir}")
        return 1

    explicit_profiles = [Path(path).expanduser().resolve() for path in args.profile]
    profiles = explicit_profiles or _iter_profiles(base_dir)
    if not profiles:
        print(f"ℹ️ 未发现 profile: {base_dir}")
        return 0

    include_code_cache = not args.keep_code_cache
    in_use_dirs = ProfileStorageService.profile_in_use_dirs()
    now = time.time()

    print(f"目标目录: {base_dir}")
    print(
        f"清理级别: {'HTTP 缓存 + Code Cache/GPU 缓存' if include_code_cache else '仅 HTTP 缓存'}"
        f"，模式: {'dry-run（不删除任何文件）' if args.dry_run else '实际删除'}"
    )
    print(
        f"判定口径: {'全部 profile' if args.all or explicit_profiles else f'闲置 >= {args.idle_seconds}s'}"
    )
    print()
    header = f"{'profile':<56}{'总占用':>12}{'可回收':>12}{'状态':>10}"
    print(header)
    print("-" * len(header))

    total_reclaimable = 0
    purge_targets: list[Path] = []
    for profile_dir in profiles:
        usage = ProfileStorageService.profile_disk_usage(profile_dir)
        plan = ProfileStorageService.plan_profile_purge(
            profile_dir,
            include_code_cache=include_code_cache,
            in_use_dirs=in_use_dirs,
        )
        total_reclaimable += plan.total_bytes

        idle_for = now - ProfileStorageService.last_activity_ts(profile_dir)
        if plan.in_use:
            status = "使用中"
        elif not plan.targets:
            status = "无缓存"
        elif not args.all and not explicit_profiles and idle_for < args.idle_seconds:
            status = "未闲置"
        else:
            status = "待清理"
            purge_targets.append(profile_dir)

        relative = str(profile_dir).replace(f"{base_dir}/", "")
        print(
            f"{relative:<56}{_human(usage)}{_human(plan.total_bytes)}{status:>10}"
        )

    print("-" * len(header))
    if args.dry_run:
        # 未闲置 / 使用中的 profile 不计入「本轮可回收」
        preview = sum(
            ProfileStorageService.plan_profile_purge(
                path, include_code_cache=include_code_cache, in_use_dirs=in_use_dirs
            ).total_bytes
            for path in purge_targets
        )
        print(f"可回收合计: {_human(preview).strip()}（未删除任何文件）")
        return 0

    total_freed = 0
    for profile_dir in purge_targets:
        result = ProfileStorageService.purge_profile(
            profile_dir,
            include_code_cache=include_code_cache,
            in_use_dirs=in_use_dirs,
        )
        if result.skipped:
            print(f"跳过 {profile_dir}: {result.skipped_reason}")
            continue
        total_freed += result.freed_bytes
    print(f"已释放: {_human(total_freed).strip()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
