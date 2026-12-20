"""
浏览器操作日志 CRUD 服务

仅保留日志记录的写入与查询：
    ActionLogCrudService — 日志记录的写入、查询、删除、清空、统计、过期清理

（采集「是否启用 / 采集哪些字段」已直接落到 action 的基础配置上，
 自定义操作见 CompositeActionModel 的 log_* 字段，内置操作见 settings.action_log_*，
 不再有独立的采集配置表。）
"""

import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import List

from loguru import logger
from sqlalchemy import case, text
from sqlalchemy import delete as sa_delete
from sqlalchemy.orm import load_only
from sqlmodel import func, select

from app.config import settings
from app.models.database.log.models import (
    ActionLogRecord,
    ActionLogSourceEnum,
    ActionLogStatusEnum,
)
from app.models.log.models import ActionLogStatsItem, ActionLogStatsResponse
from app.utils.db_retention import trim_table_to_row_cap
from app.utils.depends.session_manager import DatabaseSessionManager


# 列表 / 链路查询只加载的轻量字段：排除 params/result_data/variables/logs 等大 JSON 列。
# 这些列单行可达数百 KB，若随列表分页一次性读取并下发，滚动加载几页就能撑爆响应体；
# 完整字段只在「按 log_id 取单条详情」时回表读取。
_SUMMARY_FIELDS = (
    "id",
    "log_id",
    "mid",
    "execution_id",
    "parent_execution_id",
    "depth",
    "action_id",
    "action_name",
    "action_type",
    "source",
    "workflow_id",
    "browser_id",
    "session_id",
    "page_url",
    "status",
    "success",
    "error_message",
    "execution_time",
    "started_at",
    "finished_at",
)

# 转成 ORM 映射属性（load_only 需要映射属性而非字符串）
_SUMMARY_LOAD = tuple(getattr(ActionLogRecord, name) for name in _SUMMARY_FIELDS)

# === 操作日志表空间空洞回收（通用机制，表名固定为日志表本身）===
_TABLESPACE_TABLE = "actionlogrecord"
_TABLESPACE_RECLAIM_LOCK_NAME = "rpa_action_log_tablespace_reclaim_owner"
# 进程内非阻塞互斥 + MySQL GET_LOCK 跨连接/跨实例互斥
_TABLESPACE_RECLAIM_PROCESS_LOCK = threading.Lock()
# 上次检查的墙钟时间（秒），用于按 action_log_tablespace_reclaim_interval 节流
_last_tablespace_reclaim_check_at: float = 0.0

_TABLESPACE_STAT_SQL = text(
    """
    SELECT DATA_LENGTH AS data_bytes,
           DATA_FREE   AS free_bytes
    FROM information_schema.TABLES
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = :table_name
    """
)
_FILE_PER_TABLE_SQL = text("SHOW VARIABLES LIKE 'innodb_file_per_table'")


@dataclass(frozen=True, slots=True)
class TablespaceReclaimResult:
    """一次 actionlogrecord 表空间检查 / 回收的结果。"""

    skipped_reason: str = ""
    checked: bool = False
    is_reclaimed: bool = False
    data_length_bytes: int = 0
    data_free_bytes: int = 0
    data_free_pct: float = 0.0
    reclaimed_bytes: int = 0
    error: str = ""

    @property
    def is_skipped(self) -> bool:
        return bool(self.skipped_reason) and not self.error


def _should_reclaim_tablespace(
    data_length_bytes: int,
    data_free_bytes: int,
    max_free_pct: float,
    min_free_bytes: int,
) -> bool:
    """空洞占比与绝对值同时达到阈值时才值得整表重建。"""
    if data_free_bytes <= 0:
        return False
    total = data_length_bytes + data_free_bytes
    free_pct = (data_free_bytes / total * 100) if total else 0.0
    return data_free_bytes >= min_free_bytes and free_pct >= max_free_pct


class ActionLogCrudService:
    """操作日志记录 CRUD"""

    @staticmethod
    async def create(record: ActionLogRecord) -> ActionLogRecord:
        async with DatabaseSessionManager.async_session() as session:
            session.add(record)
            await session.commit()
            await session.refresh(record)
            return record

    @staticmethod
    async def create_idempotent(record: ActionLogRecord) -> ActionLogRecord | None:
        """幂等落库：`log_id` 已存在则跳过，返回 None；否则插入并返回记录。

        供 MQ 消费端使用：日志队列是 at-least-once 投递（崩溃重投 / 重复投递），
        以 `log_id` 唯一键做幂等，避免重复记录。
        """
        async with DatabaseSessionManager.async_session() as session:
            existing = await session.exec(
                select(ActionLogRecord.id).where(
                    ActionLogRecord.log_id == record.log_id
                )
            )
            if existing.first() is not None:
                return None
            # 清掉可能残留的主键（重试时 record 可能已带 id），交由自增分配
            record.id = None
            session.add(record)
            await session.commit()
            await session.refresh(record)
            return record

    @staticmethod
    def _build_filters(
        mid: int | str,
        *,
        action_id: str | None = None,
        execution_id: str | None = None,
        workflow_id: str | None = None,
        browser_id: str | None = None,
        source: ActionLogSourceEnum | None = None,
        status: ActionLogStatusEnum | None = None,
        success: bool | None = None,
        keyword: str | None = None,
        started_after: datetime | None = None,
        started_before: datetime | None = None,
        execution_id_prefix: bool = False,
    ) -> list:
        conditions: list = [ActionLogRecord.mid == str(mid)]
        if action_id:
            conditions.append(ActionLogRecord.action_id == str(action_id))
        if execution_id:
            if execution_id_prefix:
                # 只读查询允许前缀匹配：UI 上展示的是 run_id 前 8 位，
                # 用户按看到的短 id 筛选也要能命中（完整 id 同样是自身前缀）。
                # ⚠️ 删除（clear）必须保持精确匹配，避免一次删掉多个批次。
                conditions.append(
                    ActionLogRecord.execution_id.like(  # type: ignore[attr-defined]
                        f"{execution_id.strip()}%"
                    )
                )
            else:
                conditions.append(ActionLogRecord.execution_id == execution_id)
        if workflow_id:
            conditions.append(ActionLogRecord.workflow_id == str(workflow_id))
        if browser_id:
            conditions.append(ActionLogRecord.browser_id == str(browser_id))
        if source:
            conditions.append(ActionLogRecord.source == source)
        if status:
            conditions.append(ActionLogRecord.status == status)
        if success is not None:
            conditions.append(ActionLogRecord.success == success)
        if keyword:
            like = f"%{keyword}%"
            conditions.append(
                ActionLogRecord.action_name.like(like)  # type: ignore[attr-defined]
                | ActionLogRecord.action_id.like(like)  # type: ignore[attr-defined]
                | ActionLogRecord.error_message.like(like)  # type: ignore[attr-defined]
            )
        if started_after:
            conditions.append(ActionLogRecord.started_at >= started_after)
        if started_before:
            conditions.append(ActionLogRecord.started_at <= started_before)
        return conditions

    @classmethod
    async def count(cls, mid: int | str, **filters) -> int:
        # 只读统计：execution_id 允许前缀匹配，与列表口径一致
        filters.setdefault("execution_id_prefix", True)
        conditions = cls._build_filters(mid, **filters)
        async with DatabaseSessionManager.async_session() as session:
            result = await session.exec(
                select(func.count(ActionLogRecord.id)).where(*conditions)
            )
            return result.one()

    @classmethod
    async def list(
        cls,
        mid: int | str,
        *,
        skip: int = 0,
        limit: int = 20,
        order_desc: bool = True,
        **filters,
    ) -> List[ActionLogRecord]:
        # 只读列表：execution_id 允许前缀匹配（UI 展示的是短 id）
        filters.setdefault("execution_id_prefix", True)
        conditions = cls._build_filters(mid, **filters)
        order_col = (
            ActionLogRecord.id.desc()
            if order_desc  # type: ignore[attr-defined]
            else ActionLogRecord.id.asc()  # type: ignore[attr-defined]
        )
        async with DatabaseSessionManager.async_session() as session:
            # 两步查询（主键优先，回表取行），且外层不带 ORDER BY：
            # params/result_data/variables/logs 是 JSON 大列（单行可达 ~1MB，本库
            # 实测 result_data 最大 830KB），而本项目 MySQL 的 sort_buffer_size
            # 被刻意压到 128K。只要这些 JSON 列进入 filesort 的排序元组（即
            # `... ORDER BY id DESC` 的同时 SELECT 了 JSON 列），单行就超过缓冲，
            # 必然抛 1038 Out of sort memory。
            # 因此先在只含 id 的子查询里完成过滤 + 分页 + 排序（排序对象只有整数，
            # 任何执行计划都不会溢出缓冲），再由外层按主键回表；回表不带 ORDER BY，
            # 最终顺序在 Python 侧按 id 还原。
            # 回表时用 load_only 只取轻量字段：大 JSON 列既不必读、也不必下发。
            page_ids = (
                select(ActionLogRecord.id)
                .where(*conditions)
                .order_by(order_col)
                .offset(skip)
                .limit(limit)
                .subquery()
            )
            result = await session.exec(
                select(ActionLogRecord)
                .options(load_only(*_SUMMARY_LOAD))
                .join(page_ids, ActionLogRecord.id == page_ids.c.id)
            )
            rows = list(result.all())
        rows.sort(key=lambda r: r.id or 0, reverse=order_desc)
        return rows

    @staticmethod
    async def get_by_log_id(mid: int | str, log_id: str) -> ActionLogRecord | None:
        async with DatabaseSessionManager.async_session() as session:
            result = await session.exec(
                select(ActionLogRecord).where(
                    ActionLogRecord.mid == str(mid),
                    ActionLogRecord.log_id == log_id,
                )
            )
            return result.first()

    @staticmethod
    async def list_by_execution(
        mid: int | str, execution_id: str
    ) -> List[ActionLogRecord]:
        """按执行批次拉取完整链路（按写入顺序升序）

        只加载轻量字段（load_only），大 JSON 列不在链路视图里下发；
        完整字段按 log_id 走单条详情接口。

        不在 SQL 侧 `ORDER BY id`：该查询若带上 params/result_data/
        variables/logs 等 JSON 大列，这些列会进入 filesort 排序元组，
        单行体量超过 sort_buffer_size(128K) 直接抛 1038。改为取出后按 id 在
        Python 侧排序，语义不变。
        """
        async with DatabaseSessionManager.async_session() as session:
            result = await session.exec(
                select(ActionLogRecord)
                .options(load_only(*_SUMMARY_LOAD))
                .where(
                    ActionLogRecord.mid == str(mid),
                    ActionLogRecord.execution_id == execution_id,
                )
            )
            rows = list(result.all())
        rows.sort(key=lambda r: r.id or 0)
        return rows

    @staticmethod
    async def delete_by_log_ids(mid: int | str, log_ids: List[str]) -> int:
        if not log_ids:
            return 0
        async with DatabaseSessionManager.async_session() as session:
            result = await session.exec(
                sa_delete(ActionLogRecord).where(
                    ActionLogRecord.mid == str(mid),
                    ActionLogRecord.log_id.in_(log_ids),  # type: ignore[attr-defined]
                )
            )
            await session.commit()
            return result.rowcount or 0

    @classmethod
    async def clear(cls, mid: int | str, **filters) -> int:
        """按条件批量清理日志"""
        conditions = cls._build_filters(mid, **filters)
        async with DatabaseSessionManager.async_session() as session:
            result = await session.exec(sa_delete(ActionLogRecord).where(*conditions))
            await session.commit()
            return result.rowcount or 0

    @classmethod
    async def stats(
        cls,
        mid: int | str,
        *,
        days: int = 0,
        action_id: str | None = None,
        execution_id: str | None = None,
        workflow_id: str | None = None,
        browser_id: str | None = None,
        source: ActionLogSourceEnum | None = None,
        status: ActionLogStatusEnum | None = None,
        success: bool | None = None,
        keyword: str | None = None,
    ) -> ActionLogStatsResponse:
        """按 action 聚合统计执行情况

        筛选口径必须与列表接口一致（同一组 `_build_filters` 条件），否则顶部概览
        会和列表总数对不上 —— 例如按批次下钻时统计仍吐全量数据。
        `days<=0` 表示不限时间（列表默认也不限时间）。
        """
        conditions = cls._build_filters(
            mid,
            action_id=action_id,
            execution_id=execution_id,
            workflow_id=workflow_id,
            browser_id=browser_id,
            source=source,
            status=status,
            success=success,
            keyword=keyword,
            execution_id_prefix=True,
        )
        if days > 0:
            conditions.append(
                ActionLogRecord.started_at >= datetime.now() - timedelta(days=days)
            )
        async with DatabaseSessionManager.async_session() as session:
            result = await session.exec(
                select(
                    ActionLogRecord.action_id,
                    ActionLogRecord.action_name,
                    func.count(ActionLogRecord.id),
                    # ⚠️ 不能用 func.sum(success)：SQLAlchemy 会把聚合结果的类型
                    # 推导成入参列的 Boolean，MySQL 方言再按 Boolean 处理返回值，
                    # 非零和会被折成 True（int 化后恒为 1），表现为「每个 action 成功 1 条」。
                    # 用 case 显式转成整数，聚合类型才是 INTEGER。
                    func.sum(
                        case((ActionLogRecord.success.is_(True), 1), else_=0)
                    ),
                    func.avg(ActionLogRecord.execution_time),
                )
                .where(*conditions)
                .group_by(ActionLogRecord.action_id, ActionLogRecord.action_name)
                .order_by(func.count(ActionLogRecord.id).desc())
            )
            rows = result.all()

        items: list[ActionLogStatsItem] = []
        total, total_success = 0, 0
        for row_action_id, action_name, cnt, success_cnt, avg_time in rows:
            count_value = int(cnt or 0)
            success_value = int(success_cnt or 0)
            total += count_value
            total_success += success_value
            items.append(
                ActionLogStatsItem(
                    action_id=row_action_id,
                    action_name=action_name or "",
                    total=count_value,
                    success=success_value,
                    failed=count_value - success_value,
                    avg_execution_time=round(float(avg_time or 0.0), 4),
                )
            )

        return ActionLogStatsResponse(
            days=days,
            total=total,
            success=total_success,
            failed=total - total_success,
            items=items,
        )

    @staticmethod
    async def cleanup_expired() -> int:
        """按服务端默认保留天数清理过期日志，返回清理条数

        由 `app/setup.py` 的周期任务（`action_log_cleanup`）调度；
        内部消化所有异常（DB 不可用等），失败仅告警并返回 0，绝不打断调度器。
        """
        retention = settings.action_log_default_retention_days
        if not retention or retention <= 0:
            return 0
        cutoff = datetime.now() - timedelta(days=int(retention))
        deleted = 0
        try:
            async with DatabaseSessionManager.async_session() as session:
                res = await session.exec(
                    sa_delete(ActionLogRecord).where(
                        ActionLogRecord.started_at < cutoff
                    )
                )
                await session.commit()
                deleted = res.rowcount or 0
        except Exception as exc:  # noqa: BLE001 - 清理失败不打断调度
            logger.warning(f"[ActionLog] 过期日志清理失败: {exc}")
            return 0
        if deleted:
            logger.info(
                f"[ActionLog] 已清理 {deleted} 条超过 {retention} 天的操作日志"
            )
        return deleted

    @staticmethod
    async def enforce_row_cap() -> int:
        """执行日志表固定行数上限（`action_log_max_rows`），返回删除条数。

        时间窗口（`action_log_default_retention_days`）只管「多旧」，管不住「窗口内写多少」；
        这里按 `started_at` 从旧到新删除，保留最新 max_rows 行，防止单日重负载把表写爆。
        """
        max_rows = int(settings.action_log_max_rows or 0)
        if max_rows <= 0:
            return 0
        try:
            deleted = await trim_table_to_row_cap(
                model=ActionLogRecord,
                order_column="started_at",
                max_rows=max_rows,
                batch_size=settings.record_cap_delete_batch_size,
                label="ActionLog",
            )
        except Exception as exc:  # noqa: BLE001 - 清理失败不打断调度
            logger.warning(f"[ActionLog] 行数上限清理失败: {exc}")
            return 0
        return deleted

    @staticmethod
    async def reclaim_tablespace(
        *, force: bool = False
    ) -> TablespaceReclaimResult:
        """按阈值回收 actionlogrecord 的 InnoDB 空洞（单实例、失败只告警）。

        流程：``ANALYZE TABLE`` → 读 ``information_schema.TABLES`` 的
        ``DATA_LENGTH`` / ``DATA_FREE`` → 占比与绝对值同时达阈值且
        ``innodb_file_per_table=ON`` 时执行 ``ALTER TABLE ... FORCE``。
        内部消化所有异常并按现有日志分级（成功 WARNING、失败 ERROR + 推送），
        绝不向调度器抛异常。
        """
        global _last_tablespace_reclaim_check_at

        if not settings.action_log_tablespace_reclaim_enabled:
            return TablespaceReclaimResult(skipped_reason="表空间回收开关已关闭")
        interval = int(settings.action_log_tablespace_reclaim_interval or 0)
        now = time.time()
        if (
            not force
            and interval > 0
            and _last_tablespace_reclaim_check_at > 0
            and now - _last_tablespace_reclaim_check_at < interval
        ):
            return TablespaceReclaimResult(
                skipped_reason=f"距上次检查不足 {interval} 秒"
            )
        if not _TABLESPACE_RECLAIM_PROCESS_LOCK.acquire(blocking=False):
            return TablespaceReclaimResult(
                skipped_reason="进程内已有回收任务在运行"
            )
        try:
            _last_tablespace_reclaim_check_at = now
            try:
                result = await ActionLogCrudService._reclaim_tablespace_locked()
            except Exception as exc:  # noqa: BLE001 - 失败只告警不打断调度
                result = TablespaceReclaimResult(
                    checked=True,
                    error=f"{exc.__class__.__name__}: {exc}",
                )
            if result.error:
                logger.error(
                    f"[ActionLog] actionlogrecord 表空间回收失败：{result.error}"
                )
                await ActionLogCrudService._push_tablespace_reclaim_alert(result)
            elif result.checked:
                logger.warning(
                    f"[ActionLog] actionlogrecord 表空间检查完成："
                    f"data_length={result.data_length_bytes} "
                    f"data_free={result.data_free_bytes} "
                    f"free_pct={result.data_free_pct:.1f}% "
                    f"reclaimed={result.reclaimed_bytes} "
                    f"is_reclaimed={result.is_reclaimed} "
                    f"skip_reason={result.skipped_reason or '-'}"
                )
            else:
                logger.info(
                    f"[ActionLog] actionlogrecord 表空间回收跳过："
                    f"{result.skipped_reason or '-'}"
                )
            return result
        finally:
            _TABLESPACE_RECLAIM_PROCESS_LOCK.release()

    @staticmethod
    async def _reclaim_tablespace_locked() -> TablespaceReclaimResult:
        """在进程锁内执行回收；跨实例用 MySQL GET_LOCK 再互斥一次。"""
        min_free_bytes = int(
            float(settings.action_log_tablespace_min_free_gb or 0) * (1024**3)
        )
        max_free_pct = float(settings.action_log_tablespace_max_free_pct or 0)
        lock_wait_timeout = max(
            1, int(settings.action_log_tablespace_lock_wait_timeout or 30)
        )
        async with DatabaseSessionManager.engine.connect() as conn:
            got_lock = (
                await conn.execute(
                    text("SELECT GET_LOCK(:name, 0)"),
                    {"name": _TABLESPACE_RECLAIM_LOCK_NAME},
                )
            ).scalar()
            await conn.commit()
            if not got_lock:
                return TablespaceReclaimResult(
                    skipped_reason="其他实例正在回收 actionlogrecord 表空间"
                )
            try:
                await conn.execute(text(f"ANALYZE TABLE `{_TABLESPACE_TABLE}`"))
                await conn.commit()
                row = (
                    await conn.execute(
                        _TABLESPACE_STAT_SQL,
                        {"table_name": _TABLESPACE_TABLE},
                    )
                ).mappings().first()
                await conn.commit()
                if row is None:
                    return TablespaceReclaimResult(
                        checked=True, skipped_reason="表不存在"
                    )
                data_length = int(row["data_bytes"] or 0)
                data_free = int(row["free_bytes"] or 0)
                total = data_length + data_free
                free_pct = (data_free / total * 100) if total else 0.0
                if not _should_reclaim_tablespace(
                    data_length, data_free, max_free_pct, min_free_bytes
                ):
                    return TablespaceReclaimResult(
                        checked=True,
                        data_length_bytes=data_length,
                        data_free_bytes=data_free,
                        data_free_pct=free_pct,
                        skipped_reason=(
                            f"空洞 {free_pct:.1f}% / "
                            f"{data_free / (1024**3):.2f}GB 未达阈值"
                            f"（{max_free_pct}% / "
                            f"{min_free_bytes / (1024**3):.2f}GB）"
                        ),
                    )
                fpt_rows = (await conn.execute(_FILE_PER_TABLE_SQL)).all()
                await conn.commit()
                if not fpt_rows or str(fpt_rows[0][1]).upper() != "ON":
                    return TablespaceReclaimResult(
                        checked=True,
                        data_length_bytes=data_length,
                        data_free_bytes=data_free,
                        data_free_pct=free_pct,
                        skipped_reason="innodb_file_per_table=OFF，重建不会释放磁盘",
                    )
                await conn.execute(
                    text(f"SET SESSION lock_wait_timeout = {lock_wait_timeout}")
                )
                await conn.commit()
                started_at = time.perf_counter()
                await conn.execute(
                    text(f"ALTER TABLE `{_TABLESPACE_TABLE}` FORCE")
                )
                await conn.commit()
                elapsed = time.perf_counter() - started_at
                after = (
                    await conn.execute(
                        _TABLESPACE_STAT_SQL,
                        {"table_name": _TABLESPACE_TABLE},
                    )
                ).mappings().first()
                await conn.commit()
                after_total = 0
                if after is not None:
                    after_total = int(after["data_bytes"] or 0) + int(
                        after["free_bytes"] or 0
                    )
                reclaimed = max(0, total - after_total) if after is not None else 0
                logger.warning(
                    f"[ActionLog] ALTER TABLE `{_TABLESPACE_TABLE}` FORCE 完成，"
                    f"耗时 {elapsed:.2f}s，回收 {reclaimed / (1024**3):.2f}GB"
                )
                return TablespaceReclaimResult(
                    checked=True,
                    is_reclaimed=True,
                    data_length_bytes=data_length,
                    data_free_bytes=data_free,
                    data_free_pct=free_pct,
                    reclaimed_bytes=reclaimed,
                )
            finally:
                try:
                    await conn.execute(
                        text("SELECT RELEASE_LOCK(:name)"),
                        {"name": _TABLESPACE_RECLAIM_LOCK_NAME},
                    )
                    await conn.commit()
                except Exception as exc:  # noqa: BLE001 释放锁失败不掩盖主结果
                    logger.warning(f"[ActionLog] 释放表空间回收锁失败：{exc}")

    @staticmethod
    async def _push_tablespace_reclaim_alert(
        result: TablespaceReclaimResult,
    ) -> None:
        """回收失败推送告警；推送自身失败只记 WARNING。"""
        try:
            from app.services.message.push_msg import send_error

            await send_error(
                content=(
                    "actionlogrecord 表空间回收失败\n"
                    f"data_length={result.data_length_bytes} "
                    f"data_free={result.data_free_bytes} "
                    f"free_pct={result.data_free_pct:.1f}% "
                    f"error={result.error}"
                ),
                subject="操作日志表空间回收失败",
            )
        except Exception as exc:  # noqa: BLE001 推送失败不影响调度
            logger.warning(f"[ActionLog] 表空间回收告警推送失败：{exc}")

    @staticmethod
    async def cleanup() -> int:
        """周期清理总入口：过期清理 → 行数上限 → 表空间空洞回收。"""
        expired = await ActionLogCrudService.cleanup_expired()
        capped = await ActionLogCrudService.enforce_row_cap()
        await ActionLogCrudService.reclaim_tablespace()
        return expired + capped


action_log_crud_svr = ActionLogCrudService()
