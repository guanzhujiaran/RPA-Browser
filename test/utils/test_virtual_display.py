"""虚拟显示（Xvfb）管理测试

覆盖两类现场问题：

1. 宿主重启 / 桌面会话退出后 `/tmp/.X11-unix/X0` 残留但没有 X server，
   `_display_alive` 必须真连一次 unix socket 才判为可用；
2. 容器 `docker restart` 时 Xvfb 被 SIGKILL，`/tmp/.X99-lock` 里留着上一轮容器的
   死 PID，导致新 Xvfb 直接以 "Server is already active for display 99" 退出。
   `ensure_virtual_display` 必须清掉残留 lock 并重试，失败时把 Xvfb 的 stderr 打进日志。

测试用 monkeypatch 把 socket / lock 路径改到 tmp_path（`/tmp` 在部分环境只读），
并用一个假的 Xvfb 脚本代替真实二进制（绑 unix socket 后 sleep）。
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest
from loguru import logger

from app.utils import virtual_display
from app.utils.virtual_display import (
    _display_alive,
    _display_lock_path,
    _display_socket_path,
    _pid_alive,
    _read_lock_pid,
)

# 假 Xvfb：argv[1] 是 display，环境变量控制 socket 目录与「哪些 display 启动失败」
_FAKE_XVFB_SOURCE = '''
import os
import socket
import sys
import time

display = sys.argv[1]
number = display.lstrip(":").split(".")[0]
fail_displays = [item for item in os.environ.get("FAKE_XVFB_FAIL_DISPLAYS", "").split(",") if item]

if display in fail_displays:
    sys.stderr.write(
        f"(EE) Fatal server error: (EE) Server is already active for display {number}\\n"
    )
    sys.stderr.flush()
    sys.exit(1)

server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind(os.path.join(os.environ["FAKE_XVFB_DIR"], f"X{number}"))
server.listen(1)
time.sleep(float(os.environ.get("FAKE_XVFB_SLEEP", "30")))
'''


def _dead_pid() -> int:
    """拿一个确定已经退出（且已被回收）的 PID"""
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


@pytest.fixture
def unix_dir(tmp_path, monkeypatch):
    """把 display socket 路径重定向到临时目录"""
    monkeypatch.setattr(
        virtual_display,
        "_display_socket_path",
        lambda display: str(tmp_path / f"X{display.lstrip(':').split('.')[0]}"),
    )
    return tmp_path


@pytest.fixture
def display_env(tmp_path, monkeypatch):
    """把 socket / lock 路径都重定向到临时目录，并屏蔽宿主 DISPLAY 与配置漂移"""
    monkeypatch.setattr(
        virtual_display,
        "_display_socket_path",
        lambda display: str(tmp_path / f"X{display.lstrip(':').split('.')[0]}"),
    )
    monkeypatch.setattr(
        virtual_display,
        "_display_lock_path",
        lambda display: str(tmp_path / f".X{display.lstrip(':').split('.')[0]}-lock"),
    )
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setattr(virtual_display.settings, "xvfb_display", ":99")
    monkeypatch.setattr(virtual_display.settings, "xvfb_max_attempts", 3)
    return tmp_path


@pytest.fixture
def fake_xvfb(tmp_path, monkeypatch):
    """用当前解释器跑一个假 Xvfb（bind + listen 后 sleep）"""
    script = tmp_path / "fake_xvfb.py"
    script.write_text(f"#!{sys.executable}\n{_FAKE_XVFB_SOURCE}", encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("FAKE_XVFB_DIR", str(tmp_path))
    monkeypatch.setenv("FAKE_XVFB_SLEEP", "20")
    monkeypatch.delenv("FAKE_XVFB_FAIL_DISPLAYS", raising=False)
    monkeypatch.setattr(virtual_display.shutil, "which", lambda _name: str(script))
    return str(script)


@pytest.fixture
def log_messages():
    """捕获 loguru 日志文本，用于断言「清理残留 / stderr 透出」"""
    messages: list[str] = []
    handler_id = logger.add(
        lambda message: messages.append(message.record["message"]),
        level="DEBUG",
    )
    try:
        yield messages
    finally:
        logger.remove(handler_id)


@pytest.fixture(autouse=True)
async def _stop_after_test():
    """用例结束停掉假 Xvfb，避免全局进程句柄串场"""
    try:
        yield
    finally:
        await virtual_display.stop_virtual_display()


class TestDisplaySocketPath:
    def test_display_to_socket_path(self):
        assert _display_socket_path(":0") == "/tmp/.X11-unix/X0"
        assert _display_socket_path(":99") == "/tmp/.X11-unix/X99"
        # `:99.0` 这种带 screen 的写法只取 display 号
        assert _display_socket_path(":99.0") == "/tmp/.X11-unix/X99"

    def test_display_to_lock_path(self):
        assert _display_lock_path(":99") == "/tmp/.X99-lock"
        # lock 路径与 socket 路径同一 display 号
        assert _display_lock_path(":99.0") == "/tmp/.X99-lock"
        assert _display_lock_path(":0") == "/tmp/.X0-lock"


class TestDisplayAlive:
    def test_missing_socket_is_dead(self, unix_dir):
        """socket 文件不存在 → 不可用"""
        assert _display_alive(":96") is False

    def test_stale_socket_file_is_dead(self, unix_dir):
        """socket 文件残留但没有 server 监听 → 必须判为不可用

        这正是宿主重启后的现场：文件还在，connect 会被拒绝。
        """
        (unix_dir / "X95").write_text("", encoding="utf-8")
        assert _display_alive(":95") is False

    def test_listening_socket_is_alive(self, unix_dir):
        """真正在 listen 的 unix socket → 可用"""
        import socket

        path = str(unix_dir / "X94")
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(path)
            server.listen(1)
            assert _display_alive(":94") is True
        finally:
            server.close()

    def test_bound_but_not_listening_is_dead(self, unix_dir):
        """socket 已 bind 但未 listen（没有 server 提供服务）→ 不可用"""
        import socket

        path = str(unix_dir / "X93")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(path)
            assert _display_alive(":93") is False
        finally:
            sock.close()


class TestLockHelpers:
    def test_read_lock_pid_from_real_lock_format(self, tmp_path):
        """Xvfb 写出的 lock 就是带前导空格的 PID"""
        lock = tmp_path / ".X99-lock"
        lock.write_text("     1234\n", encoding="utf-8")
        assert _read_lock_pid(str(lock)) == 1234

    def test_read_lock_pid_missing_or_invalid(self, tmp_path):
        assert _read_lock_pid(str(tmp_path / "not-exists")) is None
        empty = tmp_path / ".X98-lock"
        empty.write_text("", encoding="utf-8")
        assert _read_lock_pid(str(empty)) is None
        garbage = tmp_path / ".X97-lock"
        garbage.write_text("not-a-pid", encoding="utf-8")
        assert _read_lock_pid(str(garbage)) is None

    def test_pid_alive(self):
        assert _pid_alive(os.getpid()) is True
        assert _pid_alive(_dead_pid()) is False
        assert _pid_alive(0) is False


class TestEnsureVirtualDisplayRecovery:
    async def test_stale_lock_with_dead_pid_is_cleaned_then_started(
        self, display_env, fake_xvfb, log_messages
    ):
        """核心回归：容器 restart 留下的死 PID lock + 死 socket → 清理并成功拉起"""
        lock = display_env / ".X99-lock"
        lock.write_text(f"{_dead_pid()}\n", encoding="utf-8")
        (display_env / "X99").write_text("", encoding="utf-8")  # 死 socket

        display = await virtual_display.ensure_virtual_display()

        assert display == ":99"
        assert (display_env / "X99").exists()
        assert _display_alive(":99") is True
        assert not lock.exists(), "残留 lock 必须被删除，否则 Xvfb 会报 already active"
        joined = "\n".join(log_messages)
        assert "清理残留的 lock / socket" in joined
        assert "已启动虚拟显示" in joined

    async def test_garbage_lock_is_cleaned(self, display_env, fake_xvfb):
        """lock 内容不是合法 PID（写坏了）也不能卡住启动"""
        lock = display_env / ".X99-lock"
        lock.write_text("garbage", encoding="utf-8")

        assert await virtual_display.ensure_virtual_display() == ":99"
        assert not lock.exists()

    async def test_live_lock_owner_is_respected_and_display_switched(
        self, display_env, fake_xvfb, log_messages
    ):
        """lock 里的 PID 仍存活 → 认为是别的 X server 占用，换 :100 而不是硬删"""
        lock = display_env / ".X99-lock"
        lock.write_text(f"{os.getpid()}\n", encoding="utf-8")

        display = await virtual_display.ensure_virtual_display()

        assert display == ":100"
        assert lock.exists(), "存活进程的 lock 不能被删除"
        assert _display_alive(":100") is True
        assert "仍被存活进程占用" in "\n".join(log_messages)

    async def test_xvfb_nonzero_exit_logs_stderr_and_retries_next_display(
        self, display_env, fake_xvfb, monkeypatch, log_messages
    ):
        """Xvfb 在 :99 启动失败（非 0 退出）→ stderr 进日志 + 自动换 :100 重试"""
        monkeypatch.setenv("FAKE_XVFB_FAIL_DISPLAYS", ":99")
        lock = display_env / ".X99-lock"
        lock.write_text(f"{_dead_pid()}\n", encoding="utf-8")

        display = await virtual_display.ensure_virtual_display()

        assert display == ":100"
        assert _display_alive(":100") is True
        assert not (display_env / "X99").exists(), "失败 display 的残留要清掉"
        joined = "\n".join(log_messages)
        # 真实 stderr 必须出现在日志里（旧实现被 DEVNULL 吞掉，只剩 returncode=1）
        assert "returncode=1" in joined
        assert "Server is already active for display 99" in joined
        assert "改用 :100 重试" in joined

    async def test_all_displays_fail_returns_none_with_headful_warning(
        self, display_env, fake_xvfb, monkeypatch, log_messages
    ):
        """所有候选 display 都失败 → 返回 None，并明确提示 headful 起不来"""
        monkeypatch.setenv("FAKE_XVFB_FAIL_DISPLAYS", ":99,:100")
        monkeypatch.setattr(virtual_display.settings, "xvfb_max_attempts", 2)

        assert await virtual_display.ensure_virtual_display() is None
        joined = "\n".join(log_messages)
        assert "均启动失败" in joined
        assert "headful 浏览器将无法启动" in joined

    async def test_stop_cleans_lock_and_socket(
        self, display_env, fake_xvfb, log_messages
    ):
        """正常停机也要清 lock / socket，避免下次启动踩残留"""
        assert await virtual_display.ensure_virtual_display() == ":99"
        lock = display_env / ".X99-lock"
        lock.write_text("1234\n", encoding="utf-8")  # 模拟 Xvfb 自己写的 lock

        await virtual_display.stop_virtual_display()

        assert not lock.exists()
        assert not (display_env / "X99").exists()
        assert "已清理虚拟显示的 lock / socket" in "\n".join(log_messages)
