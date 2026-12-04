"""进程内存归还工具。

Python 对象全部释放之后，进程 RSS 往往仍停在历史高水位：CPython 的 pymalloc
arena 与 glibc 的 malloc 缓存都不一定马上还给内核。浏览器会话创建 / 关闭会产生
大量临时大对象（协议帧、指纹数据、截图二进制），高水位一旦抬起来就不会自己降。

两个调用时机（见 docs/长跑运行内存加固计划书.md §3.4）：
1. 会话销毁后（``session_pool_model.release_browser_refs``）；
2. 每次工作流 run 收口后（:func:`trim_free_memory_after_run`）与低频周期任务的
   压力回收（:func:`trim_memory_if_pressured`）——长循环跑十几小时时，只靠会话销毁
   是完全不触发的，heap 只涨不还。

活跃会话正在用的内存不受影响（glibc 只回收空闲 chunk / 空 arena）。
"""

from __future__ import annotations

import ctypes
import gc
import os
import sys
from ctypes.util import find_library

from loguru import logger

from app.config import settings

#: 进程内只解析一次 libc 句柄；None 表示当前平台没有 malloc_trim
_LIBC: ctypes.CDLL | None = None
_LIBC_RESOLVED = False


def _malloc_trim() -> bool:
    """调用 glibc 的 ``malloc_trim(0)``（失败/不支持返回 False）。"""
    global _LIBC, _LIBC_RESOLVED
    if not _LIBC_RESOLVED:
        _LIBC_RESOLVED = True
        if sys.platform.startswith("linux"):
            try:
                name = find_library("c") or "libc.so.6"
                libc = ctypes.CDLL(name)
                libc.malloc_trim.argtypes = [ctypes.c_size_t]
                libc.malloc_trim.restype = ctypes.c_int
                _LIBC = libc
            except (OSError, AttributeError) as exc:  # noqa: BLE001 - 非 glibc 环境
                logger.debug(f"malloc_trim 不可用（忽略）: {exc}")
                _LIBC = None
    if _LIBC is None:
        return False
    try:
        return bool(_LIBC.malloc_trim(0))
    except Exception as exc:  # noqa: BLE001 - 任何异常都不该影响回收链路
        logger.debug(f"malloc_trim 调用失败（忽略）: {exc}")
        return False


def trim_free_memory() -> bool:
    """把进程内空闲的内存页归还给 OS。

    幂等、轻量（glibc 内部遍历空闲 chunk），适合放在会话关闭 / 运行结束这类
    低频路径上。返回是否真的执行了 trim（非 Linux 环境为 False）。
    """
    trimmed = _malloc_trim()
    if trimmed:
        logger.debug("已归还空闲内存页（malloc_trim）")
    return trimmed


def current_rss_bytes() -> int | None:
    """当前进程常驻内存（RSS）字节数；非 Linux / 读取失败返回 None。

    读 ``/proc/self/statm`` 的第 2 个字段（resident pages）——比解析
    ``/proc/self/status`` 便宜，也不会被 ``VmSwap`` 等行干扰。
    """
    try:
        with open("/proc/self/statm", encoding="ascii") as handle:
            resident_pages = int(handle.read().split()[1])
        return resident_pages * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError, AttributeError) as exc:  # noqa: BLE001
        logger.debug(f"读取进程 RSS 失败（忽略）: {exc}")
        return None


def trim_free_memory_after_run() -> bool:
    """一次工作流 run 收口后的内存归还（``gc.collect()`` + ``malloc_trim``）。

    长跑循环里每轮都会产生大量临时对象（页面快照、接口响应、变量池深拷贝），
    循环引用只能靠 gc 回收；回收完再把空闲页还给 OS，避免堆高水位只涨不还。
    本函数只做「收口后的一次性动作」，绝不影响业务结果。
    """
    try:
        collected = gc.collect()
    except Exception as exc:  # noqa: BLE001 - gc 失败不影响收口
        logger.debug(f"gc.collect 失败（忽略）: {exc}")
        collected = 0
    trimmed = trim_free_memory()
    logger.debug(
        f"运行收口内存归还: 回收对象={collected}, 已 trim={trimmed}, "
        f"rss={current_rss_bytes()}"
    )
    return trimmed


async def trim_memory_if_pressured() -> bool:
    """低频周期任务：仅当 RSS 超过阈值时做一次 ``gc.collect()`` + ``malloc_trim``。

    为什么加阈值：``gc.collect()`` 会短暂停顿整个事件循环；空闲时每 5 分钟空转一次
    没有收益。阈值由 ``workflow_memory_trim_rss_threshold_mb`` 控制（0 = 每次都回收）。

    Returns:
        True 表示本次确实执行了回收。
    """
    threshold_mb = int(settings.workflow_memory_trim_rss_threshold_mb or 0)
    rss = current_rss_bytes()
    if rss is None:
        # 拿不到 RSS（非 Linux）时按「不回收」处理，避免误触发高频 gc
        return False
    if threshold_mb > 0 and rss < threshold_mb * 1024 * 1024:
        return False
    logger.info(
        f"[MemoryTrim] 进程 RSS {rss / 1024 / 1024:.0f}MB 超过阈值 "
        f"{threshold_mb}MB，执行回收"
    )
    return trim_free_memory_after_run()


__all__ = [
    "current_rss_bytes",
    "trim_free_memory",
    "trim_free_memory_after_run",
    "trim_memory_if_pressured",
]
