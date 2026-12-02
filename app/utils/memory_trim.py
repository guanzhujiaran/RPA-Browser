"""进程内存归还工具。

Python 对象全部释放之后，进程 RSS 往往仍停在历史高水位：CPython 的 pymalloc
arena 与 glibc 的 malloc 缓存都不一定马上还给内核。浏览器会话创建 / 关闭会产生
大量临时大对象（协议帧、指纹数据、截图二进制），高水位一旦抬起来就不会自己降。

会话销毁后调用一次 ``trim_free_memory()``，把**完全空闲**的页归还给 OS：
活跃会话正在用的内存不受影响（glibc 只回收空闲 chunk / 空 arena）。
"""

from __future__ import annotations

import ctypes
import sys
from ctypes.util import find_library

from loguru import logger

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
