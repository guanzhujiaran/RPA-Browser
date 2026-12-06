"""浏览器 profile 磁盘占用治理。

只处理「删掉没有副作用」的缓存目录（HTTP 缓存 / 字节码缓存 / GPU 着色器缓存 / 指标文件），
登录态与站点数据（Cookies / Local Storage / IndexedDB / Service Worker / History 等）
一律不动 —— 那条路径属于 ``browser_data_service`` 的业务语义。

背景与验收见 ``docs/浏览器profile磁盘占用优化计划书.md``：

- 单 profile 实测 ``Default/Cache`` 1.4 GB（147k 小文件）+ ``Default/Code Cache`` 293 MB，
  占 ``user_data_dir`` 的 97%，而真正的登录态只有几 MB；
- Chromium 不设磁盘上限时长跑会话会一直涨，被 SIGKILL 回收时缓存索引也不会收敛。

两级清理：

1. ``purge_profile``（``include_code_cache=False``）：会话关闭后清 HTTP 缓存，保留 Code Cache
   （JS 字节码直接影响起页速度）；
2. ``sweep_idle_profiles``：闲置 profile 清全部可丢弃缓存（含 Code Cache / GPU 缓存）。
"""

from __future__ import annotations

import asyncio
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from loguru import logger

from app.config import settings

#: 一个 profile 目录下「按 Chrome profile 再分一层」的状态目录（Default / Profile 1 …）
_STATE_DIR_GLOBS: tuple[str, ...] = (
    "Default",
    "Profile *",
    "Guest Profile",
    "System Profile",
)

#: 一级缓存：HTTP / 媒体缓存，删掉只影响下次加载速度
_HTTP_CACHE_DIRS: tuple[str, ...] = ("Cache", "Media Cache", "Application Cache")

#: 二级缓存：JS / WASM 字节码，删掉会让下次起页重新编译
_CODE_CACHE_DIRS: tuple[str, ...] = ("Code Cache",)

#: 二级缓存：GPU 相关（每个 Chrome profile 一份）
_STATE_GPU_CACHE_DIRS: tuple[str, ...] = (
    "GPUCache",
    "DawnGraphiteCache",
    "DawnWebGPUCache",
    "ShaderCache",
    "GrShaderCache",
)

#: 二级缓存：user_data_dir 根目录下的 GPU / 崩溃 / 指标产物
_ROOT_CACHE_DIRS: tuple[str, ...] = (
    "GrShaderCache",
    "ShaderCache",
    "GPUPersistentCache",
    "GraphiteDawnCache",
    "Crashpad",
)

#: 二级缓存：根目录下按通配符命中的指标预分配文件
_ROOT_CACHE_GLOBS: tuple[str, ...] = ("BrowserMetrics*.pma", "BrowserMetrics*.pma.tmp")

#: 判断 profile「多久没被写过」的探测点：只看少量元数据文件，
#: 不去 walk 十几万缓存文件（目录 mtime 不会随内部文件写入变化，必须取文件 mtime）。
_ACTIVITY_MARKERS: tuple[tuple[str, ...], ...] = (
    (),
    ("Default",),
    ("Default", "Cookies"),
    ("Default", "History"),
    ("Default", "Preferences"),
    ("Default", "Network", "Cookies"),
)

_USER_DATA_DIR_SWITCH = "--user-data-dir="


@dataclass(frozen=True, slots=True)
class CachePurgePlan:
    """单个 profile 的清理计划（dry-run 也走这里）。"""

    profile_dir: str
    targets: tuple[str, ...]
    total_bytes: int
    total_entries: int
    in_use: bool


@dataclass(frozen=True, slots=True)
class ProfilePurgeResult:
    """单个 profile 的清理结果。"""

    profile_dir: str
    freed_bytes: int = 0
    removed_entries: int = 0
    removed_paths: int = 0
    skipped_reason: str | None = None

    @property
    def skipped(self) -> bool:
        return self.skipped_reason is not None


@dataclass(frozen=True, slots=True)
class CacheSweepSummary:
    """一轮闲置 profile 扫描的汇总。"""

    scanned_profiles: int
    purged_profiles: tuple[ProfilePurgeResult, ...]
    freed_bytes: int
    skipped_in_use: int
    skipped_fresh: int
    dry_run: bool = False


def _iter_state_dirs(profile_dir: Path) -> tuple[Path, ...]:
    """返回 profile 下所有 Chrome 状态目录（Default / Profile N …）。"""
    state_dirs: list[Path] = []
    for pattern in _STATE_DIR_GLOBS:
        if "*" in pattern:
            state_dirs.extend(sorted(profile_dir.glob(pattern)))
        else:
            candidate = profile_dir / pattern
            if candidate.is_dir():
                state_dirs.append(candidate)
    return tuple(path for path in state_dirs if path.is_dir())


def _measure(path: Path) -> tuple[int, int]:
    """统计路径占用的字节数与文件数（目录递归，符号链接不跟随）。"""
    try:
        if path.is_symlink() or path.is_file():
            return path.stat().st_size, 1
    except OSError:
        return 0, 0
    if not path.is_dir():
        return 0, 0

    total_bytes = 0
    total_entries = 0
    stack: list[Path] = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        else:
                            total_bytes += entry.stat(follow_symlinks=False).st_size
                            total_entries += 1
                    except OSError:
                        continue
        except OSError:
            continue
    return total_bytes, total_entries


def _remove(path: Path) -> int:
    """删除文件或目录，返回成功删除的顶层路径数（失败不影响其它目标）。"""
    try:
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
            return 1
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
            return 0 if path.exists() else 1
    except OSError as exc:
        logger.debug(f"删除缓存失败（忽略）: {path}, error: {exc}")
    return 0


def _process_user_data_dirs() -> frozenset[str]:
    """扫描 /proc，收集所有 Chromium 进程当前占用的 user_data_dir（realpath）。"""
    in_use: set[str] = set()
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return frozenset()
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        for part in raw.split(b"\0"):
            if not part.startswith(_USER_DATA_DIR_SWITCH.encode()):
                continue
            value = part[len(_USER_DATA_DIR_SWITCH) :].decode(errors="ignore").strip()
            if value:
                in_use.add(os.path.realpath(value))
    return frozenset(in_use)


def _last_activity_ts(profile_dir: Path) -> float:
    """profile 最近一次活动时间：取少量元数据文件 mtime 的较大值。

    只取 ``max`` 会漏「目录 mtime 变新但内部文件未写」之外的情况，因此固定看几个
    必然随会话变动的文件（Cookies / History / Preferences）；全部缺失时退回目录 mtime。
    """
    latest = 0.0
    for parts in _ACTIVITY_MARKERS:
        candidate = profile_dir.joinpath(*parts) if parts else profile_dir
        try:
            latest = max(latest, candidate.stat().st_mtime)
        except OSError:
            continue
    return latest


class ProfileStorageService:
    """浏览器 profile 可丢弃缓存的统计与清理。"""

    #: 会话关闭后触发的异步清理任务（asyncio 只持弱引用，必须自己保活）
    _PENDING_PURGES: set[asyncio.Task[None]] = set()

    # ============ 计划 / 统计 ============

    @classmethod
    def plan_profile_purge(
        cls,
        profile_dir: str | Path,
        *,
        include_code_cache: bool,
        in_use_dirs: frozenset[str] | None = None,
    ) -> CachePurgePlan:
        """生成单个 profile 的清理计划（不删除任何东西）。

        Args:
            profile_dir: profile 根目录（``user_data_dir/{mid}/{browser_id}``）
            include_code_cache: 是否把 Code Cache / GPU 缓存也计入（闲置清扫用）
            in_use_dirs: 已被占用的 profile realpath 集合；``None`` 时现场扫描 /proc
        """
        target = Path(profile_dir)
        resolved = os.path.realpath(target)
        in_use = (
            _process_user_data_dirs() if in_use_dirs is None else in_use_dirs
        )
        is_in_use = resolved in in_use

        paths: list[Path] = []
        for state_dir in _iter_state_dirs(target):
            for name in _HTTP_CACHE_DIRS:
                paths.append(state_dir / name)
            if include_code_cache:
                for name in _CODE_CACHE_DIRS + _STATE_GPU_CACHE_DIRS:
                    paths.append(state_dir / name)
        if include_code_cache:
            for name in _ROOT_CACHE_DIRS:
                paths.append(target / name)
            for pattern in _ROOT_CACHE_GLOBS:
                paths.extend(sorted(target.glob(pattern)))

        existing = tuple(str(path) for path in paths if path.exists())
        total_bytes = 0
        total_entries = 0
        for path in existing:
            size, entries = _measure(Path(path))
            total_bytes += size
            total_entries += entries
        return CachePurgePlan(
            profile_dir=resolved,
            targets=existing,
            total_bytes=total_bytes,
            total_entries=total_entries,
            in_use=is_in_use,
        )

    @staticmethod
    def profile_disk_usage(profile_dir: str | Path) -> int:
        """profile 目录的完整占用（含登录态，供诊断脚本展示）。"""
        return _measure(Path(profile_dir))[0]

    @staticmethod
    def last_activity_ts(profile_dir: str | Path) -> float:
        """profile 最近一次活动时间（秒级时间戳，供诊断脚本判定闲置）。"""
        return _last_activity_ts(Path(profile_dir))

    @staticmethod
    def profile_in_use_dirs() -> frozenset[str]:
        """当前被 Chromium 进程占用的 profile 目录（realpath）。"""
        return _process_user_data_dirs()

    # ============ 清理 ============

    @classmethod
    def purge_profile(
        cls,
        profile_dir: str | Path,
        *,
        include_code_cache: bool,
        in_use_dirs: frozenset[str] | None = None,
        dry_run: bool = False,
    ) -> ProfilePurgeResult:
        """清理单个 profile 的可丢弃缓存（同步，供线程池调用）。

        调用前会确认该 profile 没有被任何 Chromium 进程占用（``--user-data-dir`` 命中），
        避免与新会话启动竞争。
        """
        resolved = os.path.realpath(profile_dir)
        if not Path(resolved).is_dir():
            return ProfilePurgeResult(
                profile_dir=resolved, skipped_reason="profile 不存在"
            )

        plan = cls.plan_profile_purge(
            resolved, include_code_cache=include_code_cache, in_use_dirs=in_use_dirs
        )
        if plan.in_use:
            return ProfilePurgeResult(profile_dir=resolved, skipped_reason="使用中")
        if not plan.targets:
            return ProfilePurgeResult(profile_dir=resolved, skipped_reason="无可清理缓存")
        if dry_run:
            return ProfilePurgeResult(
                profile_dir=resolved,
                freed_bytes=plan.total_bytes,
                removed_entries=plan.total_entries,
            )

        removed_paths = 0
        for raw_path in plan.targets:
            removed_paths += _remove(Path(raw_path))
        return ProfilePurgeResult(
            profile_dir=resolved,
            freed_bytes=plan.total_bytes if removed_paths else 0,
            removed_entries=plan.total_entries,
            removed_paths=removed_paths,
        )

    @classmethod
    async def purge_profile_async(
        cls,
        profile_dir: str | Path,
        *,
        include_code_cache: bool,
        in_use_dirs: frozenset[str] | None = None,
        dry_run: bool = False,
    ) -> ProfilePurgeResult:
        """``purge_profile`` 的线程池封装（删除 14 万文件不能阻塞事件循环）。"""
        return await asyncio.to_thread(
            cls.purge_profile,
            profile_dir,
            include_code_cache=include_code_cache,
            in_use_dirs=in_use_dirs,
            dry_run=dry_run,
        )

    # ============ 会话关闭后的异步清理 ============

    @classmethod
    def schedule_close_purge(cls, profile_dir: str | Path) -> None:
        """会话关闭后异步清 HTTP 缓存（不阻塞关闭链路）。

        失败只记 debug：缓存本身就是可丢弃数据，不能因为清理失败影响会话回收。
        """
        if not settings.browser_profile_cache_purge_on_close:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # 事件循环已关闭（进程退出中）：交给下次启动的闲置扫描兜底
            return
        task = loop.create_task(cls._purge_after_close(Path(profile_dir)))
        cls._PENDING_PURGES.add(task)
        task.add_done_callback(cls._PENDING_PURGES.discard)

    @classmethod
    async def _purge_after_close(cls, profile_dir: Path) -> None:
        try:
            # 关闭是异步的：renderer / gpu 子进程可能晚几百毫秒才退出，
            # 它们同样带着 --user-data-dir。这里轮询等进程彻底消失再清，
            # 否则「刚关完就因为进程还在被判使用中」会让清理永远不生效。
            resolved = os.path.realpath(str(profile_dir))
            for _ in range(10):
                if resolved not in _process_user_data_dirs():
                    break
                await asyncio.sleep(0.3)
            result = await cls.purge_profile_async(
                profile_dir, include_code_cache=False
            )
            if result.freed_bytes:
                logger.info(
                    f"🧹 会话关闭清理缓存: {result.profile_dir}, "
                    f"释放 {result.freed_bytes / 1024 / 1024:.1f} MB"
                )
        except Exception as exc:  # noqa: BLE001 - 清理失败不影响会话回收
            logger.debug(f"会话关闭清理缓存失败（忽略）: {profile_dir}, error: {exc}")

    # ============ 闲置 profile 批量清扫 ============

    @classmethod
    def sweep_idle_profiles(
        cls,
        base_dir: str | Path,
        *,
        idle_seconds: int,
        in_use_dirs: frozenset[str] | None = None,
        include_code_cache: bool = True,
        dry_run: bool = False,
        force: bool = False,
        limit: int = 0,
    ) -> CacheSweepSummary:
        """扫描 ``{base}/{mid}/{browser_id}``，清理闲置 profile 的可丢弃缓存。

        Args:
            base_dir: ``user_data_dir`` 根目录
            idle_seconds: 最近活动时间超过该值的 profile 才清理
            in_use_dirs: 额外视为「使用中」的目录（活跃会话），与 /proc 结果合并
            include_code_cache: 是否连 Code Cache / GPU 缓存一起清
            dry_run: 只统计，不删除
            force: 忽略闲置时长（手动工具用）
            limit: 最多处理多少个 profile（0 = 不限制）
        """
        root = Path(base_dir)
        if not root.is_dir():
            return CacheSweepSummary(0, (), 0, 0, 0, dry_run=dry_run)

        busy = set(_process_user_data_dirs())
        if in_use_dirs:
            busy.update(os.path.realpath(path) for path in in_use_dirs)

        now = time.time()
        results: list[ProfilePurgeResult] = []
        scanned = 0
        skipped_in_use = 0
        skipped_fresh = 0
        freed_bytes = 0

        for mid_dir in sorted(root.iterdir()):
            if not mid_dir.is_dir():
                continue
            for profile_dir in sorted(mid_dir.iterdir()):
                if not profile_dir.is_dir():
                    continue
                if limit and len(results) >= limit:
                    break
                scanned += 1
                resolved = os.path.realpath(profile_dir)
                if resolved in busy:
                    skipped_in_use += 1
                    continue
                if not force and now - _last_activity_ts(profile_dir) < idle_seconds:
                    skipped_fresh += 1
                    continue
                result = cls.purge_profile(
                    profile_dir,
                    include_code_cache=include_code_cache,
                    in_use_dirs=busy,
                    dry_run=dry_run,
                )
                if result.skipped:
                    continue
                results.append(result)
                freed_bytes += result.freed_bytes

        return CacheSweepSummary(
            scanned_profiles=scanned,
            purged_profiles=tuple(results),
            freed_bytes=freed_bytes,
            skipped_in_use=skipped_in_use,
            skipped_fresh=skipped_fresh,
            dry_run=dry_run,
        )

    @classmethod
    async def sweep_idle_profiles_async(
        cls,
        base_dir: str | Path,
        *,
        idle_seconds: int,
        in_use_dirs: frozenset[str] | None = None,
        include_code_cache: bool = True,
        dry_run: bool = False,
        force: bool = False,
        limit: int = 0,
    ) -> CacheSweepSummary:
        """``sweep_idle_profiles`` 的线程池封装。"""
        return await asyncio.to_thread(
            cls.sweep_idle_profiles,
            base_dir,
            idle_seconds=idle_seconds,
            in_use_dirs=in_use_dirs,
            include_code_cache=include_code_cache,
            dry_run=dry_run,
            force=force,
            limit=limit,
        )


__all__ = [
    "CachePurgePlan",
    "CacheSweepSummary",
    "ProfilePurgeResult",
    "ProfileStorageService",
]
