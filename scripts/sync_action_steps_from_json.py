#!/usr/bin/env python3
"""把动作 JSON 的 steps 同步进数据库（源动作 + 全部 Fork 副本）

为什么需要它
------------
动作 JSON（``actions/action_<action_id>_<name>.json``）是**唯一可读源头**，
而 RPA 执行时从数据库 ``compositeactionmodel.steps`` 读步骤。只改 JSON 不改 DB
等于没改；只改 DB 不改 JSON 则下次导出就丢。

与 ``import_action_from_json.py`` 的分工
----------------------------------------
- 那个脚本走 HTTP 接口（服务在跑时首选，含服务端校验与雪花 ID 生成）；
- 本脚本**直接连库**，用于服务不可用 / 维护窗口 / 需要同时处理 Fork 的场景。

行为
----
1. 先备份 JSON 原文件（``<file>.bak_<时间戳>``）；
2. 按 JSON 的 ``action_id`` 找源动作，再按 ``forked_from_id`` 递归找全部 Fork；
3. 静态校验（``workflow_step_adapter`` + ``PipelineBuilder.build``）通过后，
   把 JSON 的 ``steps`` / ``parameters_schema`` / ``input_vars`` / ``output_vars``
   / ``version`` 全量写入源动作与每个 Fork；
4. Fork 的 steps 若与源动作**本来就不同**（历史上被改写过动作引用 ID），
   默认跳过并告警，确认要覆盖时加 ``--force-forks``；
5. 重算源动作 ``content_hash``，Fork 继承上游并刷新 ``last_synced_hash``；
6. 回读数据库，逐字段与 JSON 比对，有差异以退出码 1 结束。

用法::

    uv run python scripts/sync_action_steps_from_json.py --dry-run
    uv run python scripts/sync_action_steps_from_json.py
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:  # 允许直接 `uv run python scripts/xxx.py`
    sys.path.insert(0, str(PROJECT_ROOT))

from loguru import logger  # noqa: E402
from sqlmodel import select  # noqa: E402

from app.models.database.workflow.models import CompositeActionModel  # noqa: E402
from app.models.execution.action_params import (  # noqa: E402
    _ensure_action_type,
    workflow_step_adapter,
)
from app.services.execution.pipeline import PipelineBuilder  # noqa: E402
from app.utils.action_content_hash import compute_content_hash_from_fields  # noqa: E402
from app.utils.depends.session_manager import (  # noqa: E402
    DatabaseSessionManager,
    engine,
)

#: 从 JSON 同步到数据库的字段（除 steps 外的语义字段）
_SYNCED_FIELDS: tuple[str, ...] = (
    "version",
    "parameters_schema",
    "input_vars",
    "output_vars",
)


@dataclass
class SyncReport:
    """同步结果（打印 + 断言用）"""

    roots: list[int] = field(default_factory=list)
    forks: list[int] = field(default_factory=list)
    skipped_forks: list[int] = field(default_factory=list)
    mismatches: list[str] = field(default_factory=list)


def _normalize(value) -> str:
    """稳定序列化（比对 JSON 与 DB 内容用）"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _load_json_steps(path: Path) -> tuple[int, dict]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise SystemExit(f"JSON 顶层应为对象: {path}")
    action_id = raw.get("action_id")
    if not isinstance(action_id, int):
        raise SystemExit(f"JSON 缺少 int 型 action_id: {path}")
    steps = raw.get("steps")
    if not isinstance(steps, list) or not steps:
        raise SystemExit(f"JSON 缺少非空 steps: {path}")
    return action_id, raw


def _validate_steps(steps: list) -> None:
    """落库前静态校验：结构能反序列化、Pipeline 能编译。"""
    normalized = _ensure_action_type(json.loads(json.dumps(steps)))
    nodes = [workflow_step_adapter.validate_python(step) for step in normalized]
    PipelineBuilder.build(nodes)


def _collect_family(
    models: list[CompositeActionModel], root_id: int
) -> list[CompositeActionModel]:
    """按 forked_from_id 递归收集 root 的全部 Fork。"""
    family: list[CompositeActionModel] = []
    frontier = [root_id]
    seen = {root_id}
    while frontier:
        current = frontier.pop()
        for model in models:
            if model.forked_from_id == current and model.id and model.id not in seen:
                seen.add(model.id)
                family.append(model)
                frontier.append(model.id)
    return family


async def sync(*, path: Path, dry_run: bool, force_forks: bool) -> SyncReport:
    action_id, raw = _load_json_steps(path)
    steps = raw["steps"]
    _validate_steps(steps)

    report = SyncReport()
    root_hash = compute_content_hash_from_fields(
        steps=steps,
        parameters_schema=raw.get("parameters_schema") or [],
        input_vars=raw.get("input_vars") or [],
        output_vars=raw.get("output_vars") or [],
    )

    async with DatabaseSessionManager.async_session() as session:
        result = await session.exec(select(CompositeActionModel))
        models: list[CompositeActionModel] = list(result.all())
        root = next((m for m in models if m.action_id == action_id), None)
        if root is None:
            raise SystemExit(f"数据库里没有 action_id={action_id} 的动作，无法同步")
        forks = _collect_family(models, root.id) if root.id else []

        print(
            f"[root] id={root.id} action_id={root.action_id} {root.name!r} "
            f"steps={len(root.steps or [])} -> {len(steps)}"
        )
        for field_name in _SYNCED_FIELDS:
            if field_name not in raw:
                continue
            before = getattr(root, field_name, None)
            after = raw[field_name]
            if _normalize(before) != _normalize(after):
                print(f"[root] {field_name}: 将更新")

        # 变更前快照：Fork 的步骤是否与源动作「本来就不同」要和旧值比
        root_steps_before = _normalize(root.steps)
        if root_steps_before != _normalize(steps):
            root.steps = copy.deepcopy(steps)
        for field_name in _SYNCED_FIELDS:
            if field_name in raw:
                setattr(root, field_name, copy.deepcopy(raw[field_name]))
        root.content_hash = root_hash
        root.last_synced_hash = root_hash
        report.roots.append(root.id or 0)

        for fork in forks:
            assert fork.id is not None
            fork_changed = _normalize(fork.steps) != root_steps_before
            if fork_changed and not force_forks:
                print(
                    f"[fork] id={fork.id} action_id={fork.action_id} 步骤与源动作不同"
                    "（可能改写过动作引用 ID），跳过；确认要覆盖请加 --force-forks"
                )
                report.skipped_forks.append(fork.id)
                continue
            print(
                f"[fork] id={fork.id} action_id={fork.action_id} {fork.name!r} "
                f"steps={len(fork.steps or [])} -> {len(steps)}"
            )
            fork.steps = copy.deepcopy(steps)
            for field_name in _SYNCED_FIELDS:
                if field_name in raw:
                    setattr(fork, field_name, copy.deepcopy(raw[field_name]))
            fork.content_hash = root_hash
            fork.last_synced_hash = root_hash
            report.forks.append(fork.id)

        if dry_run:
            await session.rollback()
            print("[dry-run] 已回滚，未写入任何变更")
            return report

        await session.commit()

    # ── 回读校验：DB 与 JSON 必须逐字段一致 ──
    async with DatabaseSessionManager.async_session() as session:
        result = await session.exec(
            select(CompositeActionModel).where(
                CompositeActionModel.id.in_([*report.roots, *report.forks])  # type: ignore[attr-defined]
            )
        )
        for model in result.all():
            if _normalize(model.steps) != _normalize(steps):
                report.mismatches.append(f"id={model.id} steps 与 JSON 不一致")
            if model.content_hash != root_hash:
                report.mismatches.append(f"id={model.id} content_hash 与源动作不一致")
            for field_name in _SYNCED_FIELDS:
                if field_name in raw and _normalize(
                    getattr(model, field_name, None)
                ) != _normalize(raw[field_name]):
                    report.mismatches.append(f"id={model.id} {field_name} 与 JSON 不一致")
    return report


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="把动作 JSON 的 steps 同步进数据库")
    parser.add_argument(
        "--file",
        default=str(PROJECT_ROOT / "actions" / "action_104682832_参与B站抽奖.json"),
        help="动作 JSON 路径",
    )
    parser.add_argument("--dry-run", action="store_true", help="只打印变更并回滚")
    parser.add_argument(
        "--force-forks",
        action="store_true",
        help="Fork 步骤与源动作不同时也强制覆盖",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    path = Path(args.file)
    if not path.is_file():
        raise SystemExit(f"找不到 JSON 文件: {path}")

    backup = path.with_name(f"{path.name}.bak_{time.strftime('%Y%m%d_%H%M%S')}")
    shutil.copy2(path, backup)
    print(f"[backup] JSON 已备份到 {backup}")

    async def _run() -> SyncReport:
        try:
            return await sync(
                path=path, dry_run=args.dry_run, force_forks=args.force_forks
            )
        finally:
            # 显式释放连接池，避免解释器退出时 aiomysql 在已关闭的 loop 上收尾
            await engine.dispose()

    report = asyncio.run(_run())

    print(
        f"[done] 源动作 {report.roots} / Fork {report.forks} / 跳过 Fork "
        f"{report.skipped_forks}"
    )
    if report.mismatches:
        print("[FAIL] 回读校验发现差异：")
        for item in report.mismatches:
            print(f"  - {item}")
        return 1
    if not args.dry_run:
        print("[OK] 回读校验通过：DB steps 与 JSON 完全一致")
    return 0


if __name__ == "__main__":
    logger.remove()
    raise SystemExit(main())
