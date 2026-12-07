"""签到奖励配置读写（app/data/sign_in_rewards.json）

回归背景：配置路径是运行期文件（`.gitignore` 的 `/app/data/*.json`），生产编排曾对
**单个文件**做 bind mount —— 宿主机文件不存在时 Docker 会把挂载点建成**目录**，
于是接口保存直接抛裸 ``IsADirectoryError`` → HTTP 500，前端只看到「保存失败」。
现在保存前显式校验目标类型，并把 ``OSError`` 转成带路径与原因的业务异常。
"""

import json
from pathlib import Path

import pytest

from app.models.common.exceptions.base_exception import (
    SignRewardConfigWriteException,
)
from app.services.membership.sign_reward_config_service import (
    SignRewardConfigService,
    build_default_config,
)


@pytest.fixture(autouse=True)
def _isolate_config_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """隔离全局类属性（配置文件路径 + mtime 缓存），避免污染真实配置文件。"""
    target = tmp_path / "sign_in_rewards.json"
    monkeypatch.setattr(SignRewardConfigService, "CONFIG_FILE", target)
    monkeypatch.setattr(SignRewardConfigService, "_cache", None)
    monkeypatch.setattr(SignRewardConfigService, "_cache_mtime", None)
    return target


async def test_save_into_directory_target_raises_readable_error(
    _isolate_config_file: Path,
) -> None:
    """目标路径是目录（单文件 bind mount 的故障形态）→ 明确业务异常，不是裸 OSError。"""
    _isolate_config_file.mkdir()

    with pytest.raises(SignRewardConfigWriteException) as excinfo:
        await SignRewardConfigService.save_config(build_default_config())

    assert excinfo.value.code == 500
    assert str(_isolate_config_file) in excinfo.value.msg
    assert "不是普通文件" in excinfo.value.msg


async def test_get_config_falls_back_when_target_is_directory(
    _isolate_config_file: Path,
) -> None:
    """读取侧同样不能崩：目录路径回落内置默认配置，且不尝试写回。"""
    _isolate_config_file.mkdir()

    config = await SignRewardConfigService.get_config()

    assert config == build_default_config()
    assert _isolate_config_file.is_dir()


async def test_save_creates_parent_dir_and_round_trips(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """首次启动（父目录与文件都不存在）能自动创建，保存后可按 mtime 重新加载。"""
    nested = tmp_path / "data" / "sign_in_rewards.json"
    monkeypatch.setattr(SignRewardConfigService, "CONFIG_FILE", nested)
    monkeypatch.setattr(SignRewardConfigService, "_cache", None)
    monkeypatch.setattr(SignRewardConfigService, "_cache_mtime", None)

    config = build_default_config()
    config.daily_reward_seconds = 123
    await SignRewardConfigService.save_config(config)

    assert nested.is_file()
    on_disk = json.loads(nested.read_text(encoding="utf-8"))
    assert on_disk["daily_reward_seconds"] == 123

    reloaded = await SignRewardConfigService.get_config()
    assert reloaded.daily_reward_seconds == 123
