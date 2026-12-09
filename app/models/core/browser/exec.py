"""
Core 模块 - 浏览器执行信息模型

定义浏览器执行路径等信息。
"""

import os
import select
import subprocess
import threading
import time
from typing import List
from app.config import settings
from loguru import logger
from pydantic import TypeAdapter
from sqlmodel import SQLModel
from pydantic import computed_field


# AppImage 一次性解包目录后缀，以及包内 chromium 的相对路径
APPIMAGE_EXTRACTED_SUFFIX = ".squashfs-root"
APPIMAGE_INNER_EXEC_RELATIVE_PATH = ("opt", "ungoogled-chromium", "chrome")
# 运行期下载的 AppImage 文件名后缀（扫描「拿哪个包试挂」时用）
APPIMAGE_FILE_SUFFIX = ".AppImage"

#: 开启 ``--fingerprint`` 的 **canvas 伪装** 会导致 renderer 必崩的浏览器版本。
#:
#: - ``150.0.7871.186``：``--fingerprint`` 下页面调用 WebGL ``readPixels()``
#:   （canvas >= 4x4）会 100% 崩溃渲染进程；实测崩溃点在 canvas 伪装路径
#:   （``--disable-spoofing=canvas`` 可规避，``--disable-spoofing=gpu`` 无效）。
#:   上游 issue：https://github.com/adryfish/fingerprint-chromium/issues/115
#:
#: 规避方式：**保留** ``--fingerprint=<seed>``（平台 / 硬件并发 / WebGL / audio /
#: 字体 / clientRects 仍按种子伪装），只额外下发 ``--disable-spoofing=canvas``。
#: 代价：canvas 哈希退回真实宿主渲染（跨 profile 相同），WebGL 等其余指纹不变。
CANVAS_SPOOF_UNSAFE_VERSIONS: frozenset[str] = frozenset({"150.0.7871.186"})


def disables_canvas_spoof(version: str | None) -> bool:
    """该版本启动时是否必须关闭 canvas 伪装（规避 readPixels 崩溃）。"""
    return (version or "").strip() in CANVAS_SPOOF_UNSAFE_VERSIONS

# /proc/self/status 的 CapEff 里 CAP_SYS_ADMIN 对应的位（21）
_CAP_SYS_ADMIN_BIT = 21

# 真实 FUSE 探测的超时（秒）：正常 AppImage 挂上只要几十毫秒，
# 超时说明卡在 mount(2)（被拦截 / 无响应），按「不可用」处理
APPIMAGE_MOUNT_PROBE_TIMEOUT_SECONDS = 5.0

# 探测结果进程内缓存：key = AppImage 绝对路径，value = 能否 FUSE 挂载。
# 每个进程只对同一个 AppImage 真挂一次，避免每次建会话都付一次探测开销。
_MOUNT_PROBE_RESULTS: dict[str, bool] = {}
# 并发探测会互相打断（同一份 AppImage 的挂载点 / 进程树），串行化
_MOUNT_PROBE_LOCK = threading.Lock()


def _has_cap_sys_admin() -> bool:
    """当前进程是否持有 CAP_SYS_ADMIN（容器内 cap_add: SYS_ADMIN 才有）

    仅用于日志排查：这一位存在只是 FUSE 挂载的必要条件，不是充分条件
    （docker 默认 AppArmor/seccomp 仍可能在 mount(2) 处拦下来）。
    """
    try:
        with open("/proc/self/status", encoding="utf-8") as f:
            for line in f:
                if line.startswith("CapEff:"):
                    return bool(int(line.split()[1], 16) >> _CAP_SYS_ADMIN_BIT & 1)
    except OSError:
        return False
    return False


def _is_type2_appimage(path: str) -> bool:
    """是否 type2 AppImage（只有 type2 才有 squashfs 挂载 / --appimage-mount）"""
    if not os.path.isfile(path):
        return False
    try:
        with open(path, "rb") as f:
            header = f.read(16)
    except OSError:
        return False
    return header[:4] == b"\x7fELF" and header[8:11] == b"AI\x02"


def _read_mount_point(
    process: subprocess.Popen[bytes], timeout: float
) -> str | None:
    """在超时内从 `--appimage-mount` 的 stdout 读到挂载点目录，读不到返回 None

    AppImage 的 type2 runtime 挂载成功后会把挂载点写到 stdout 并常驻等待；
    挂载失败（`Cannot mount AppImage` / `fuse: mount failed`）则直接退出，
    此时管道 EOF，返回 None。
    """
    if process.stdout is None:
        return None
    deadline = time.monotonic() + timeout
    buffer = b""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        ready, _, _ = select.select([process.stdout], [], [], remaining)
        if not ready:
            return None
        chunk = os.read(process.stdout.fileno(), 4096)
        if not chunk:  # 进程已退出 = 挂载失败
            return None
        buffer += chunk
        candidate = buffer.decode("utf-8", "replace").strip()
        # 挂载点不一定带换行，直接以「目录已存在」为准
        if candidate and os.path.isdir(candidate):
            return candidate


def _stop_probe_process(process: subprocess.Popen[bytes] | None) -> str:
    """结束探测进程并返回 stderr 摘要（用于失败日志）

    优先 SIGTERM：AppImage runtime 收到后自己 umount，不会像 SIGKILL
    那样把挂载点留在「Transport endpoint is not connected」状态。
    """
    if process is None:
        return ""
    try:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=5)
    except (subprocess.TimeoutExpired, ProcessLookupError):
        try:
            process.kill()
            process.wait(timeout=5)
        except (subprocess.TimeoutExpired, ProcessLookupError):
            pass
    stderr_tail = ""
    try:
        if process.stderr is not None:
            stderr_tail = process.stderr.read().decode("utf-8", "replace").strip()
    except (OSError, ValueError):
        stderr_tail = ""
    for stream in (process.stdout, process.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
    return stderr_tail


def _probe_appimage_mount(appimage_path: str) -> bool:
    """对 AppImage 试跑 `--appimage-mount`，真的挂上才算可用

    `--appimage-mount` 只挂 squashfs 不启动 chromium，代价极小；这是唯一能确认
    「mount(2) 没被 AppArmor / seccomp / 设备权限拦下」的方式，
    比只看 /dev/fuse 存在 + CapEff 更可靠。
    """
    if not _is_type2_appimage(appimage_path):
        logger.warning(f"AppImage 不存在或不是 type2 格式，跳过 FUSE 探测: {appimage_path}")
        return False
    process: subprocess.Popen[bytes] | None = None
    try:
        process = subprocess.Popen(
            [appimage_path, "--appimage-mount"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        mount_point = _read_mount_point(process, APPIMAGE_MOUNT_PROBE_TIMEOUT_SECONDS)
    except OSError as e:
        logger.warning(f"AppImage FUSE 探测无法启动: {appimage_path} ({e})")
        return False
    finally:
        stderr_tail = _stop_probe_process(process)

    if mount_point:
        logger.info(f"FUSE 挂载探测通过，可直接运行 AppImage 本体: {appimage_path}")
        return True
    logger.warning(
        f"FUSE 挂载探测失败，回落 --appimage-extract 解包产物: {appimage_path}"
        f"（cap_sys_admin={_has_cap_sys_admin()}，"
        f"stderr={stderr_tail[-300:] or '无输出'}）"
    )
    return False


def _first_installed_appimage() -> str | None:
    """chrome 目录里第一个可试挂的 AppImage（调用方没指定具体包时用）"""
    directory = settings.chromium_executable_dir
    if not directory or not os.path.isdir(directory):
        return None
    for name in sorted(os.listdir(directory)):
        if not name.endswith(APPIMAGE_FILE_SUFFIX):
            continue
        candidate = os.path.join(directory, name)
        if _is_type2_appimage(candidate):
            return candidate
    return None


def can_run_appimage_directly(appimage_path: str | None = None) -> bool:
    """当前环境能否直接执行 AppImage（= 能否真的 FUSE 挂载）

    type2 AppImage 运行时会自己挂载 squashfs，前提是 /dev/fuse 存在且具备挂载权限：
    - 宿主机 / VS Code 调试环境：/dev/fuse + setuid 的 fusermount → 直接执行 AppImage 本体；
    - 容器：compose 里挂 `/dev/fuse`、`cap_add: SYS_ADMIN`，且 security_opt
      `apparmor=unconfined`（docker 默认 profile 会拦 mount(2)）；
    - 任何一项不满足（含 AppArmor/seccomp 拦截）→ 退回 `--appimage-extract` 的解包产物。

    只做「真实可挂载」判定：对具体 AppImage 试跑 `--appimage-mount`，挂上才算可用。
    探测结果按 AppImage 路径进程内缓存，不会每次都试挂。

    Args:
        appimage_path: 待探测的 AppImage；不传时取 chrome 目录下第一个可试挂的包
    """
    if not os.path.exists("/dev/fuse"):
        return False
    target = appimage_path or _first_installed_appimage()
    if target is None:
        # 一个 AppImage 都没有：无法真实探测，此时也没有可执行的东西
        return False
    with _MOUNT_PROBE_LOCK:
        cached = _MOUNT_PROBE_RESULTS.get(target)
        if cached is not None:
            return cached
        result = _probe_appimage_mount(target)
        _MOUNT_PROBE_RESULTS[target] = result
        return result


class BrowserExecInfoModel(SQLModel):
    browser_ua: str
    download_url: str
    full_version: str
    exec_name: str

    @computed_field
    @property
    def major_version(self) -> str:
        """主版本号（与 ``browser_ua`` 里的 ``Chrome/<major>.0.0.0`` 对齐）"""
        return self.full_version.split(".", 1)[0]

    @computed_field
    @property
    def appimage_path(self) -> str:
        """AppImage 本体路径：下载 / 校验 / 安装判断均以此为准"""
        return os.path.join(settings.chromium_executable_dir, self.exec_name)

    @computed_field
    @property
    def is_installed(self) -> bool:
        """二进制是否已落盘（AppImage 本体或解包产物）"""
        return os.path.isfile(self.appimage_path) or os.path.isfile(
            self.extracted_exec_path
        )

    @computed_field
    @property
    def extracted_appimage_dir(self) -> str:
        """AppImage 一次性解包目录（`--appimage-extract` 的产物）"""
        return self.appimage_path + APPIMAGE_EXTRACTED_SUFFIX

    @computed_field
    @property
    def extracted_exec_path(self) -> str:
        """解包后可直接执行的 chromium（不依赖 FUSE / AppRun）"""
        return os.path.join(
            self.extracted_appimage_dir, *APPIMAGE_INNER_EXEC_RELATIVE_PATH
        )

    @computed_field
    @property
    def exec_path(self) -> str:
        """启动用可执行文件路径

        真实探测到能 FUSE 挂载时一律直接用 AppImage 本体（宿主机 / 给了
        /dev/fuse + SYS_ADMIN + `apparmor=unconfined` 的容器）；
        探测失败才用 `--appimage-extract` 的解包产物。
        解包目录可能是历史遗留（早期没给容器 FUSE 能力时留下的），
        这里以当前环境的真实挂载能力为准，不让它把启动方式顶回去。
        """
        if can_run_appimage_directly(self.appimage_path):
            return self.appimage_path
        if os.path.isfile(self.extracted_exec_path):
            return self.extracted_exec_path
        return self.appimage_path


BrowserExecInfoModels = TypeAdapter(List[BrowserExecInfoModel])


__all__ = [
    "CANVAS_SPOOF_UNSAFE_VERSIONS",
    "BrowserExecInfoModel",
    "BrowserExecInfoModels",
    "can_run_appimage_directly",
    "disables_canvas_spoof",
]
