"""
Core 模块 - 浏览器执行信息模型

定义浏览器执行路径等信息。
"""

import os
import shutil
from typing import List
from app.config import settings
from pydantic import TypeAdapter
from sqlmodel import SQLModel
from pydantic import computed_field


# AppImage 一次性解包目录后缀，以及包内 chromium 的相对路径
APPIMAGE_EXTRACTED_SUFFIX = ".squashfs-root"
APPIMAGE_INNER_EXEC_RELATIVE_PATH = ("opt", "ungoogled-chromium", "chrome")


# /proc/self/status 的 CapEff 里 CAP_SYS_ADMIN 对应的位（21）
_CAP_SYS_ADMIN_BIT = 21


def _has_cap_sys_admin() -> bool:
    """当前进程是否持有 CAP_SYS_ADMIN（容器内 cap_add: SYS_ADMIN 才有）

    libfuse 在没有 fusermount 时会直接调 mount(2)，这需要 CAP_SYS_ADMIN；
    容器里即使用了 setuid 的 fusermount，缺这个能力同样挂不上。
    """
    try:
        with open("/proc/self/status", encoding="utf-8") as f:
            for line in f:
                if line.startswith("CapEff:"):
                    return bool(int(line.split()[1], 16) >> _CAP_SYS_ADMIN_BIT & 1)
    except OSError:
        return False
    return False


def can_run_appimage_directly() -> bool:
    """当前环境能否直接执行 AppImage（= 能否 FUSE 挂载）

    type2 AppImage 运行时会自己挂载 squashfs，前提是 /dev/fuse 存在且具备挂载权限：
    - 宿主机 / VS Code 调试环境：/dev/fuse + setuid 的 fusermount → 直接执行 AppImage 本体；
    - 容器：compose 里挂 `/dev/fuse` 且 `cap_add: SYS_ADMIN`（见 docker-compose.yml），
      否则退回 `--appimage-extract` 的解包产物。
    """
    if not os.path.exists("/dev/fuse"):
        return False
    if _has_cap_sys_admin():
        return True
    return bool(shutil.which("fusermount") or shutil.which("fusermount3"))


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

        能 FUSE 挂载时一律直接用 AppImage 本体（宿主机 / 带了 /dev/fuse +
        SYS_ADMIN 的容器）；否则才用 `--appimage-extract` 的解包产物。
        解包目录可能是历史遗留（早期没给容器 FUSE 能力时留下的），
        这里以当前环境能力为准，不让它把启动方式顶回去。
        """
        if can_run_appimage_directly():
            return self.appimage_path
        if os.path.isfile(self.extracted_exec_path):
            return self.extracted_exec_path
        return self.appimage_path


BrowserExecInfoModels = TypeAdapter(List[BrowserExecInfoModel])


__all__ = [
    "BrowserExecInfoModel",
    "BrowserExecInfoModels",
    "can_run_appimage_directly",
]
