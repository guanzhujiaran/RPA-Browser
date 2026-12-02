"""虚拟显示（Xvfb）管理

RPA 浏览器必须以有头（headful）模式运行才能让目标网站认为是正常浏览器：
headless 模式会在 navigator.webdriver、屏幕/窗口尺寸、插件列表等维度被识别。
而服务器上没有物理显示器，headful 会直接失败（Missing X server or $DISPLAY），
因此这里用 Xvfb 提供一块虚拟屏幕——浏览器仍然是完整有头模式，只是画面不显示出来。

容器 `docker restart` 时 Xvfb 会被 SIGKILL，容器可写层里会留下
`/tmp/.X99-lock` 与 `/tmp/.X11-unix/X99`（lock 里是上一轮容器已不存在的 PID）。
Xvfb 看到 lock 就直接以 "Server is already active for display 99" 退出，
所以这里必须能在启动前判定「lock 残留」并清掉，必要时换 display 号重试。
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
from contextlib import suppress
from dataclasses import dataclass

from loguru import logger

from app.config import settings

_xvfb_process: asyncio.subprocess.Process | None = None
_xvfb_display: str | None = None
# Xvfb 输出（stderr 已合并到 stdout）的消费任务：持续读走管道，避免写满阻塞 Xvfb
_xvfb_output_task: asyncio.Task[None] | None = None
# 失败时打日志用的最后若干行输出
_XVFB_OUTPUT_TAIL_LINES = 20

# 等待 Xvfb 就绪：最多 100 次 × 0.1s = 10s
_READY_POLL_TIMES = 100
_READY_POLL_INTERVAL = 0.1


@dataclass(frozen=True)
class _DisplayPaths:
    """同一个 display 号关联的 socket / lock 文件路径"""

    display: str
    socket: str
    lock: str

    @classmethod
    def of(cls, display: str) -> "_DisplayPaths":
        """按 display 号派生路径，如 :99 -> /tmp/.X11-unix/X99 + /tmp/.X99-lock"""
        return cls(
            display=display,
            socket=_display_socket_path(display),
            lock=_display_lock_path(display),
        )


def _display_number(display: str) -> str:
    """`:99` / `:99.0` -> `99`"""
    return display.lstrip(":").split(".")[0]


def _display_socket_path(display: str) -> str:
    """Xvfb 的 unix socket 路径，如 :99 -> /tmp/.X11-unix/X99"""
    return f"/tmp/.X11-unix/X{_display_number(display)}"


def _display_lock_path(display: str) -> str:
    """Xvfb 的 lock 文件路径，如 :99 -> /tmp/.X99-lock（与 socket 同一 display 号）"""
    return f"/tmp/.X{_display_number(display)}-lock"


def _display_alive(display: str) -> bool:
    """探测某个 X display 是否真的可用。

    不能只看 `DISPLAY` 环境变量 / socket 文件是否**存在**：宿主重启、桌面会话退出后，
    `/tmp/.X11-unix/X0` 这类 socket 文件常常残留下来，但后面已经没有 X server。
    此时如果直接复用，有头浏览器会在一个死掉的 display 上启动：进程起来后立刻退出，
    Playwright 拿到的 context 没有任何页面（`browser_context.pages` 为空），
    上层 `is_closed` 判定为已关闭，报「浏览器在创建过程中被关闭，请重试」。

    因此这里真连一次 unix socket：能连上才认为 server 活着。
    """
    import socket as _socket

    sock = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    sock.settimeout(1.0)
    try:
        sock.connect(_display_socket_path(display))
        return True
    except OSError:
        return False
    finally:
        with suppress(Exception):
            sock.close()


def _read_lock_pid(lock_path: str) -> int | None:
    """读取 lock 文件里记录的 PID；文件不存在 / 内容非法时返回 None

    Xvfb 写出的 lock 内容就是启动它的进程 PID（形如 `     1234\\n`）。
    """
    try:
        with open(lock_path, encoding="utf-8", errors="ignore") as lock_file:
            content = lock_file.read(64).strip()
    except OSError:
        return None
    if not content:
        return None
    try:
        return int(content.split()[0])
    except (IndexError, ValueError):
        return None


def _pid_alive(pid: int) -> bool:
    """PID 是否仍然存活（僵尸进程视为已退出，非 linux 环境退化为 kill 0 探测）"""
    if pid <= 0:
        return False
    if os.path.isdir("/proc"):
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8", errors="ignore") as stat_file:
                stat_content = stat_file.read()
        except OSError:
            return False
        # /proc/<pid>/stat: `pid (comm) state ...`，comm 里可能有空格，按最后一个 ')' 切
        fields = stat_content.rsplit(")", 1)[-1].split()
        return bool(fields) and fields[0] != "Z"
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _remove_display_files(paths: _DisplayPaths) -> list[str]:
    """删除 lock / socket，返回实际删掉的路径（供日志）"""
    removed: list[str] = []
    for path in (paths.lock, paths.socket):
        if not os.path.exists(path):
            continue
        with suppress(OSError):
            os.remove(path)
            removed.append(path)
    return removed


def _release_residual_display(paths: _DisplayPaths) -> bool:
    """清理上一轮进程/容器留下的 display 残留。

    返回 False 表示 lock 里的 PID 仍然存活：说明该 display 被别的 X server 占用，
    调用方应换下一个 display 号，而不是硬删别人的 lock。
    """
    lock_pid = _read_lock_pid(paths.lock)
    if lock_pid is not None and _pid_alive(lock_pid):
        logger.warning(
            f"虚拟显示 {paths.display} 仍被存活进程占用"
            f"（lock={paths.lock}, pid={lock_pid}），跳过该 display"
        )
        return False

    removed = _remove_display_files(paths)
    if removed:
        logger.warning(
            f"清理残留的 lock / socket（lock_pid={lock_pid}）：{', '.join(removed)}"
        )
    return True


async def _pump_xvfb_output(
    process: asyncio.subprocess.Process, sink: list[str]
) -> None:
    """持续消费 Xvfb 的输出（stderr 已重定向到 stdout），只保留最后 N 行

    Xvfb 的报错流并不固定：lock 冲突写 stderr，参数非法写 stdout，
    所以这里两路合并后统一收集；同时把管道读空，避免缓冲区写满卡死 Xvfb。
    """
    stream = process.stdout
    if stream is None:
        return
    try:
        while True:
            chunk = await stream.readline()
            if not chunk:
                return
            sink.append(chunk.decode("utf-8", errors="replace").rstrip())
            del sink[:-_XVFB_OUTPUT_TAIL_LINES]
    except (OSError, ValueError, asyncio.CancelledError):
        return


async def _await_output_pump(pump: asyncio.Task[None] | None, timeout: float = 2.0) -> None:
    """等输出泵读到 EOF（Xvfb 已退出时）；超时则取消，避免留下悬挂任务"""
    if pump is None:
        return
    try:
        await asyncio.wait_for(pump, timeout=timeout)
    except asyncio.TimeoutError:
        # 进程卡住没退出：取消读任务，别让它在停机流程里悬挂
        pump.cancel()
        with suppress(Exception):
            await pump
    except Exception:
        return


def _format_output(output: list[str]) -> str:
    """把收集到的 Xvfb 输出拼成一行日志（无输出时给出明确占位）"""
    text = "\n".join(output).strip()
    return text or "<无输出>"


async def _start_xvfb(xvfb_executable: str, display: str) -> bool:
    """在指定 display 上启动 Xvfb；成功返回 True（调用方负责换号重试）"""
    global _xvfb_process, _xvfb_display, _xvfb_output_task

    paths = _DisplayPaths.of(display)
    os.makedirs(os.path.dirname(paths.socket), exist_ok=True)

    # 复用已存在**且仍然存活**的同名 Xvfb（上次进程残留 / 手动启动的）
    if os.path.exists(paths.socket) and _display_alive(display):
        os.environ["DISPLAY"] = display
        logger.info(f"复用已存在的虚拟显示: DISPLAY={display}")
        return True

    # socket 不存在或已死：lock 可能是上一轮容器留下的，必须先处理掉，
    # 否则 Xvfb 会以 "Server is already active for display N" 直接退出
    if not _release_residual_display(paths):
        return False

    output: list[str] = []
    process = await asyncio.create_subprocess_exec(
        xvfb_executable,
        display,
        "-screen",
        "0",
        settings.xvfb_screen,
        "-nolisten",
        "tcp",
        # 失败时必须能看到 Xvfb 的真实报错，DEVNULL 会把它吞掉只剩 returncode；
        # stderr 合并进 stdout 统一收集（两类报错落在不同流上）
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    pump = asyncio.create_task(_pump_xvfb_output(process, output))

    # 等待 Xvfb 就绪（socket 可连），避免浏览器启动时 X server 还没起来
    for _ in range(_READY_POLL_TIMES):
        if process.returncode is not None:
            await _await_output_pump(pump)
            logger.error(
                f"Xvfb 启动失败并退出: display={display}, "
                f"returncode={process.returncode}, "
                f"output={_format_output(output)}"
            )
            _remove_display_files(paths)
            return False
        if _display_alive(display):
            break
        await asyncio.sleep(_READY_POLL_INTERVAL)
    else:
        logger.error(
            f"Xvfb 启动超时（{_READY_POLL_TIMES * _READY_POLL_INTERVAL:.0f}s 内 {display} 不可连接）"
        )
        with suppress(ProcessLookupError):
            process.kill()
        with suppress(Exception):
            await asyncio.wait_for(process.wait(), timeout=5)
        await _await_output_pump(pump)
        logger.error(f"Xvfb 输出: {_format_output(output)}")
        _remove_display_files(paths)
        return False

    _xvfb_process = process
    _xvfb_display = display
    _xvfb_output_task = pump
    os.environ["DISPLAY"] = display
    logger.info(
        f"已启动虚拟显示 Xvfb {display} ({settings.xvfb_screen})，DISPLAY={display}"
    )
    return True


def _candidate_displays(base_display: str) -> list[str]:
    """候选 display 号：从配置值开始递增（:99 -> :100 -> :101，最多 xvfb_max_attempts 个）"""
    attempts = max(1, settings.xvfb_max_attempts)
    base_number = _display_number(base_display)
    if not base_number.isdigit():
        # 非 `:N` 形式无法递增，只尝试原本的 display
        logger.warning(f"xvfb_display={base_display} 不是 `:N` 形式，仅尝试该 display")
        return [base_display]
    start = int(base_number)
    return [f":{start + offset}" for offset in range(attempts)]


async def ensure_virtual_display() -> str | None:
    """确保进程拥有可用的 X DISPLAY，返回生效的 DISPLAY 值（失败返回 None）"""
    current_display = os.environ.get("DISPLAY")
    if not settings.xvfb_enabled:
        return current_display or None

    if not sys.platform.startswith("linux"):
        return current_display or None

    if current_display:
        if _display_alive(current_display):
            logger.info(f"检测到可用的显示环境，跳过 Xvfb: DISPLAY={current_display}")
            return current_display
        # DISPLAY 有值但连不上（宿主重启 / 桌面会话退出后 socket 残留）：
        # 继续走 Xvfb 分支，不能直接复用这个死 display
        logger.warning(
            f"DISPLAY={current_display} 不可用（X server 已退出，socket 可能残留），"
            "回退为自建 Xvfb"
        )

    xvfb_executable = shutil.which("Xvfb")
    if not xvfb_executable:
        logger.warning(
            "未检测到 Xvfb，headful 浏览器将无法启动。"
            "请执行 `sudo apt install -y xvfb` 安装，或将 xvfb_enabled 设为 False 并改用 headless 模式"
        )
        return None

    candidates = _candidate_displays(settings.xvfb_display)
    for index, display in enumerate(candidates):
        if await _start_xvfb(xvfb_executable, display):
            return display
        if index < len(candidates) - 1:
            logger.warning(
                f"Xvfb 在 display {display} 上启动失败，清理后改用 "
                f"{candidates[index + 1]} 重试"
            )

    logger.error(
        f"Xvfb 在候选 display {candidates} 上均启动失败，headful 浏览器将无法启动"
        "（创建浏览器会话会报 Missing X server or $DISPLAY）"
    )
    return None


async def stop_virtual_display() -> None:
    """停止由本进程启动的 Xvfb，并清理 lock / socket 残留"""
    global _xvfb_process, _xvfb_display, _xvfb_output_task
    process, display, pump = _xvfb_process, _xvfb_display, _xvfb_output_task
    _xvfb_process = None
    _xvfb_display = None
    _xvfb_output_task = None

    if process is not None and process.returncode is None:
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except (asyncio.TimeoutError, ProcessLookupError):
            # terminate 没生效（或进程已消失）：补一次 kill，避免留下占用 display 的进程
            logger.warning(f"Xvfb {display} 未在 5 秒内退出，强制 kill")
            with suppress(ProcessLookupError):
                process.kill()
            with suppress(Exception):
                await asyncio.wait_for(process.wait(), timeout=5)

    await _await_output_pump(pump)

    if display:
        removed = _remove_display_files(_DisplayPaths.of(display))
        if removed:
            logger.info(f"已清理虚拟显示的 lock / socket: {', '.join(removed)}")


__all__ = ["ensure_virtual_display", "stop_virtual_display"]
