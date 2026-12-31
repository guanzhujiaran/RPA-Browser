"""
工作流定时调度（调度外壳的调度侧）

把「启用 + 定时 / 随机触发 + 已指定浏览器」的工作流注册进全局 apscheduler，
并在启动时按库重建全部任务。

两种调度方式二选一（由 ``trigger_type`` 决定）：
    - ``cron``：按 5 段 cron 表达式（分 时 日 月 周）周期触发；
    - ``random``：每日在配置的时间段内随机挑选一个时刻触发一次（避开固定整点特征），
      每次触发后重新随机下一次时刻。

约定：
    - 任务ID 固定为 ``workflow:{workflow_id}``，便于幂等地增量同步
    - 调度回调内的异常全部收敛，绝不打断调度器线程
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict

from apscheduler.triggers.cron import CronTrigger
from loguru import logger

from app.models.database.workflow.models import UserWorkflow
from app.scheduler_manager import scheduler_manager_ist
from app.services.execution.crud_service import workflow_crud_svr
from app.services.execution.workflow_runner import launch_workflow_run
from app.models.database.workflow.models import WorkflowRunTriggerEnum

JOB_ID_PREFIX = "workflow:"

#: 随机触发的预设时间段（左闭右开，小时 0~24）
RANDOM_SCOPE_HOURS: dict[str, tuple[int, int]] = {
    "full_day": (0, 24),
    "morning": (6, 12),
    "afternoon": (12, 18),
    "evening": (18, 24),
}
RANDOM_SCOPE_CUSTOM = "custom"
#: 手动指定下次运行时间写入 trigger_config 的一次性覆盖键（本地 naive ISO 字符串）
MANUAL_NEXT_RUN_CONFIG_KEY = "manual_next_run"
#: 手动指定的下次运行时间必须晚于当前时间的分钟数
MANUAL_NEXT_RUN_MIN_MINUTES = 5


@dataclass(frozen=True, slots=True)
class RandomWindow:
    """每日随机运行时间段（左闭右开，小时制 0~24）"""

    start_hour: int
    end_hour: int

    def contains(self, moment: datetime) -> bool:
        """判断某个时刻是否落在该时间段内"""
        return self.start_hour <= moment.hour < self.end_hour


@dataclass(frozen=True, slots=True)
class RandomSchedulePlan:
    """随机调度的下一次执行计划"""

    next_run: datetime
    #: True 表示落库时间已经过去（服务停机错过），需要尽快补跑一次
    is_catch_up: bool = False


def _is_hour_value(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 24


def resolve_random_window(trigger_config: Any) -> RandomWindow | None:
    """从触发配置解析随机时间段；配置缺失或非法返回 None（唯一解析入口）"""
    config: Dict[str, Any] = trigger_config or {}
    scope = config.get("random_scope")
    if not isinstance(scope, str):
        return None
    if scope in RANDOM_SCOPE_HOURS:
        start_hour, end_hour = RANDOM_SCOPE_HOURS[scope]
        return RandomWindow(start_hour=start_hour, end_hour=end_hour)
    if scope != RANDOM_SCOPE_CUSTOM:
        return None
    start_hour = config.get("start_hour")
    end_hour = config.get("end_hour")
    if not _is_hour_value(start_hour) or not _is_hour_value(end_hour):
        return None
    if start_hour >= end_hour:
        return None
    return RandomWindow(start_hour=start_hour, end_hour=end_hour)


def validate_random_config(trigger_config: Any) -> str | None:
    """校验随机触发配置；返回错误信息（None 表示通过）"""
    config: Dict[str, Any] = trigger_config or {}
    scope = config.get("random_scope")
    if not isinstance(scope, str) or not scope:
        return "随机触发需要提供 trigger_config.random_scope"
    if scope in RANDOM_SCOPE_HOURS:
        return None
    if scope != RANDOM_SCOPE_CUSTOM:
        allowed = "/".join([*RANDOM_SCOPE_HOURS, RANDOM_SCOPE_CUSTOM])
        return f"不支持的随机时间段: {scope}（仅支持 {allowed}）"
    start_hour = config.get("start_hour")
    end_hour = config.get("end_hour")
    if not _is_hour_value(start_hour) or not _is_hour_value(end_hour):
        return "自定义随机时间段需要提供 0~24 的整数 start_hour / end_hour"
    if start_hour >= end_hour:
        return "自定义随机时间段的起始小时必须小于结束小时"
    return None


def to_local_naive(value: datetime) -> datetime:
    """把可能带时区的 datetime 统一换算为本地 naive（与库内时间口径一致）"""
    return value.astimezone().replace(tzinfo=None) if value.tzinfo is not None else value


def parse_manual_next_run(trigger_config: Any) -> datetime | None:
    """解析 trigger_config 中一次性手动指定的下次运行时间；缺失或非法返回 None"""
    raw = (trigger_config or {}).get(MANUAL_NEXT_RUN_CONFIG_KEY)
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return to_local_naive(datetime.fromisoformat(raw.strip()))
    except ValueError:
        return None


def validate_manual_next_run(
    next_run: datetime, now: datetime | None = None
) -> str | None:
    """校验手动指定的下次运行时间；返回错误信息（None 表示通过）"""
    now = now or datetime.now()
    earliest = now + timedelta(minutes=MANUAL_NEXT_RUN_MIN_MINUTES)
    if to_local_naive(next_run) <= earliest:
        return f"下次运行时间必须晚于当前时间 {MANUAL_NEXT_RUN_MIN_MINUTES} 分钟以上"
    return None


def pick_random_run_time(
    window: RandomWindow, now: datetime | None = None
) -> datetime:
    """在随机时间段内挑选下一个触发时刻（严格晚于 now，分钟粒度）

    候选为「今天剩余可用分钟」+「明天的完整时间段分钟」，按分钟数加权均匀抽取，
    因此不会因为今天已过一段时间而偏向后半天。
    """
    now = now or datetime.now()
    minutes_total = (window.end_hour - window.start_hour) * 60
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today_first = day_start + timedelta(hours=window.start_hour)
    today_last = today_first + timedelta(minutes=minutes_total - 1)

    # 今日至少留出 1 分钟余量，避免刚注册就立刻触发
    earliest_today = max(today_first, now + timedelta(minutes=1)).replace(
        second=0, microsecond=0
    )
    today_count = (
        int((today_last - earliest_today).total_seconds() // 60) + 1
        if earliest_today <= today_last
        else 0
    )
    pick = random.randrange(today_count + minutes_total)
    if pick < today_count:
        return earliest_today + timedelta(minutes=pick)
    tomorrow_first = day_start + timedelta(days=1, hours=window.start_hour)
    return tomorrow_first + timedelta(minutes=pick - today_count)


def plan_random_next_run(
    persisted_next_run: datetime | None,
    window: RandomWindow,
    now: datetime | None = None,
) -> RandomSchedulePlan:
    """计算随机调度的下一次执行计划（重启恢复的唯一决策入口）

    - 已落库且在未来的时间且仍在当前时间段内：原样复用，保证服务重启后
      仍按之前随机好的时间「准时」运行，不会每次重启都重新随机；
    - 已落库但已经过期（服务停机期间错过）：立刻补跑一次（is_catch_up=True），
      运行回调里再重新随机下一次；
    - 未落库 / 已不在当前时间段（配置被修改）：重新随机。
    """
    now = now or datetime.now()
    if persisted_next_run is not None and window.contains(persisted_next_run):
        if persisted_next_run > now:
            return RandomSchedulePlan(next_run=persisted_next_run)
        return RandomSchedulePlan(next_run=now, is_catch_up=True)
    return RandomSchedulePlan(next_run=pick_random_run_time(window, now))



def job_id_of(workflow_id: int) -> str:
    """工作流对应的调度任务ID（APScheduler job_id 为字符串标识）"""
    return f"{JOB_ID_PREFIX}{workflow_id}"


def extract_cron(workflow: UserWorkflow) -> str | None:
    """从工作流触发配置中提取 cron 表达式"""
    config: Dict[str, Any] = workflow.trigger_config or {}
    cron = config.get("cron")
    if isinstance(cron, str) and cron.strip():
        return cron.strip()
    return None


def validate_cron(cron_expression: str) -> bool:
    """校验 5 段 cron 表达式是否可解析"""
    if not cron_expression:
        return False
    try:
        build_cron_trigger(cron_expression)
        return True
    except Exception:  # noqa: BLE001
        return False


def build_cron_trigger(cron_expression: str) -> CronTrigger:
    """按 5 段表达式构造 CronTrigger（与 SchedulerManager.add_cron_job 语义一致）"""
    parts = cron_expression.split()
    if len(parts) != 5:
        raise ValueError(f"Invalid cron expression: {cron_expression}")
    minute, hour, day, month, day_of_week = parts
    return CronTrigger(
        minute=minute, hour=hour, day=day, month=month, day_of_week=day_of_week
    )


def compute_next_run(
    cron_expression: str, now: datetime | None = None
) -> datetime | None:
    """推导下次触发时间（仅用于展示 / 排障，失败返回 None）

    注意：apscheduler 返回带时区的 datetime，而库内其余时间字段均为本地 naive，
    这里统一转换为本地 naive，避免存储与展示口径不一致。
    """
    try:
        trigger = build_cron_trigger(cron_expression)
        next_run = trigger.get_next_fire_time(None, now or datetime.now())
        if next_run is None:
            return None
        if next_run.tzinfo is not None:
            next_run = next_run.astimezone().replace(tzinfo=None)
        return next_run
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            f"[WorkflowScheduler] 推导下次运行时间失败: {cron_expression}, {exc}"
        )
        return None


def has_target_browser(workflow: UserWorkflow) -> bool:
    """是否配置了执行目标浏览器（多浏览器列表优先，回落到单浏览器）

    导入的分享 JSON / Fork 副本可能只有 ``browser_ids`` 而没有 ``browser_id``，
    此时同样应该注册定时任务（运行时由 ``launch_workflow_run`` 展开为每个浏览器一次运行）。
    """
    if workflow.browser_id:
        return True
    return any(browser_id for browser_id in (workflow.browser_ids or []))


def is_schedulable(workflow: UserWorkflow) -> bool:
    """是否应注册调度任务：启用 + 定时/随机触发 + 触发配置可解析 + 已指定浏览器

    被管理端下架封禁的工作流恒为不可调度（见 docs/rpa-内容下架封禁计划书.md）。
    """
    if workflow.is_banned:
        return False
    if not workflow.is_enabled:
        return False
    if not has_target_browser(workflow):
        return False
    if workflow.trigger_type == "random":
        return resolve_random_window(workflow.trigger_config) is not None
    if workflow.trigger_type != "cron":
        return False
    cron = extract_cron(workflow)
    return bool(cron) and validate_cron(cron or "")


def remove_workflow_job(workflow_id: str) -> bool:
    """移除工作流的调度任务（不存在时静默成功）"""
    job_id = job_id_of(workflow_id)
    try:
        scheduler_manager_ist.remove_job(job_id)
        return True
    except Exception:  # noqa: BLE001 - 任务不存在 / 调度器未启动
        logger.debug(f"[WorkflowScheduler] 无需移除任务: {job_id}")
        return False


def _register_date_job(workflow: UserWorkflow, next_run: datetime) -> None:
    """为工作流注册一次性任务（随机触发 / 手动指定下次运行时间共用）

    ``misfire_grace_time=None``：事件循环短暂繁忙 / 进程刚恢复时也照常补跑，
    避免随机触发点因几秒延迟被调度器直接丢弃。
    """
    scheduler_manager_ist.add_date_job(
        func=run_workflow_job,
        run_date=next_run,
        id=job_id_of(workflow.workflow_id),
        name=f"工作流: {workflow.name}",
        replace_existing=True,
        misfire_grace_time=None,
        kwargs={"workflow_id": workflow.workflow_id},
    )


async def _clear_manual_next_run(workflow: UserWorkflow) -> UserWorkflow:
    """清除 trigger_config 中的一次性手动指定标记，返回同步后的工作流对象"""
    config = dict(workflow.trigger_config or {})
    config.pop(MANUAL_NEXT_RUN_CONFIG_KEY, None)
    updated = await workflow_crud_svr.update(id=workflow.id, trigger_config=config)
    if updated is not None:
        return updated
    workflow.trigger_config = config
    return workflow


async def set_manual_next_run(workflow: UserWorkflow, next_run: datetime) -> datetime:
    """手动指定下一次运行时间并落库 / 重注册一次性调度任务

    对 cron 与 random 工作流都是「一次性覆盖」：到点执行后分别恢复 cron 周期 /
    按随机时间段重新抽取；服务重启时由 ``sync_workflow_job`` 复用该时间。

    Raises:
        ValueError: 时间不满足「晚于当前时间 5 分钟以上」
    """
    next_run = to_local_naive(next_run)
    error = validate_manual_next_run(next_run)
    if error:
        raise ValueError(error)
    config = dict(workflow.trigger_config or {})
    config[MANUAL_NEXT_RUN_CONFIG_KEY] = next_run.isoformat()
    _register_date_job(workflow, next_run)
    await workflow_crud_svr.update(id=workflow.id, trigger_config=config)
    await workflow_crud_svr.update_run_state(id=workflow.id, next_run_at=next_run)
    logger.info(
        f"[WorkflowScheduler] 手动设置下次运行时间: {workflow.workflow_id} -> {next_run}"
    )
    return next_run


async def _sync_random_workflow_job(workflow: UserWorkflow) -> bool:
    """同步随机触发工作流的一次性调度任务

    手动指定时间 / 已落库且在未来的 ``next_run_at`` 直接复用（重启不重新随机）；
    停机期间已错过的 ``next_run_at`` 会立刻补跑；其余情况重新随机并落库。
    """
    window = resolve_random_window(workflow.trigger_config)
    if window is None:
        return False
    manual = parse_manual_next_run(workflow.trigger_config)
    if manual is not None:
        now = datetime.now()
        if manual > now:
            _register_date_job(workflow, manual)
            if manual != workflow.next_run_at:
                await workflow_crud_svr.update_run_state(id=workflow.id, next_run_at=manual)
            return True
        # 手动指定时间已在停机期间错过：与常规随机调度一致，启动后立刻补跑一次；
        # 落库保持原值，由回调清除覆盖标记并重新随机下一次后统一刷新
        logger.info(
            f"[WorkflowScheduler] 手动指定的随机计划在服务停机期间错过，启动后补跑一次: "
            f"{workflow.workflow_id} (原定 {manual})"
        )
        _register_date_job(workflow, now)
        return True
    plan = plan_random_next_run(workflow.next_run_at, window)
    next_run = plan.next_run
    try:
        _register_date_job(workflow, next_run)
    except Exception as exc:  # noqa: BLE001
        logger.error(
            f"[WorkflowScheduler] 注册随机调度任务失败: {workflow.workflow_id}, {exc}"
        )
        return False
    if plan.is_catch_up:
        # 补跑时刻立即触发，落库保持原值由回调重随机后统一刷新，
        # 避免「注册任务 → 立即触发 → 旧值回写」的竞态
        logger.info(
            f"[WorkflowScheduler] 随机计划在服务停机期间错过，启动后补跑一次: "
            f"{workflow.workflow_id} (原定 {workflow.next_run_at})"
        )
    elif next_run != workflow.next_run_at:
        await workflow_crud_svr.update_run_state(id=workflow.id, next_run_at=next_run)
    return True


async def reroll_random_next_run(workflow: UserWorkflow) -> datetime:
    """手动重新随机下一次运行时间并落库 / 重注册调度任务

    Raises:
        ValueError: 随机时间段配置缺失或非法
    """
    window = resolve_random_window(workflow.trigger_config)
    if window is None:
        raise ValueError("随机触发时间段配置缺失或非法")
    now = datetime.now()
    next_run = pick_random_run_time(window, now)
    if MANUAL_NEXT_RUN_CONFIG_KEY in (workflow.trigger_config or {}):
        workflow = await _clear_manual_next_run(workflow)
    _register_date_job(workflow, next_run)
    await workflow_crud_svr.update_run_state(id=workflow.id, next_run_at=next_run)
    logger.info(
        f"[WorkflowScheduler] 手动重新随机下次运行时间: {workflow.workflow_id} -> {next_run}"
    )
    return next_run


async def sync_workflow_job(workflow: UserWorkflow) -> bool:
    """按工作流当前配置同步调度任务（注册或移除），并刷新 next_run_at

    Returns:
        True 表示当前处于「已注册调度任务」状态
    """
    if not is_schedulable(workflow):
        remove_workflow_job(workflow.workflow_id)
        if workflow.next_run_at is not None:
            await workflow_crud_svr.update_run_state(id=workflow.id, next_run_at=None)
        return False

    if workflow.trigger_type == "random":
        return await _sync_random_workflow_job(workflow)

    manual = parse_manual_next_run(workflow.trigger_config)
    if manual is not None:
        if manual > datetime.now():
            _register_date_job(workflow, manual)
            if manual != workflow.next_run_at:
                await workflow_crud_svr.update_run_state(id=workflow.id, next_run_at=manual)
            return True
        # 手动指定时间已在停机期间错过：清理标记，回到常规 cron 周期
        workflow = await _clear_manual_next_run(workflow)

    cron = extract_cron(workflow) or ""
    next_run = compute_next_run(cron)
    try:
        scheduler_manager_ist.add_cron_job(
            func=run_workflow_job,
            cron_expression=cron,
            id=job_id_of(workflow.workflow_id),
            name=f"工作流: {workflow.name}",
            replace_existing=True,
            kwargs={"workflow_id": workflow.workflow_id},
        )
    except Exception as exc:  # noqa: BLE001
        logger.error(
            f"[WorkflowScheduler] 注册定时任务失败: {workflow.workflow_id}, {exc}"
        )
        return False

    if next_run != workflow.next_run_at:
        await workflow_crud_svr.update_run_state(id=workflow.id, next_run_at=next_run)
    return True


async def disable_workflow_schedule(workflow: UserWorkflow) -> bool:
    """关闭工作流的定期执行（停用 + 移除调度任务）。

    用于「停止工作流」：用户点停止后，除立刻中断本次运行外，还要让随后的 cron
    触发不再拉起新运行（见 ``docs/工作流停止计划书.md`` §3.2）。

    为什么改 ``is_enabled`` 而不是只 ``remove_job``：调度任务在服务启动
    （``register_all_workflow_jobs``）与任意工作流 ``update`` 时都会按 ``is_enabled``
    重新注册，只删 job 会在重启 / 保存后复活。

    Returns:
        True 表示本次确实关闭了定时执行；False 表示该工作流本来就没有定时执行。
    """
    if not workflow.is_enabled:
        return False
    if workflow.trigger_type == "cron":
        if not extract_cron(workflow):
            return False
    elif workflow.trigger_type == "random":
        if resolve_random_window(workflow.trigger_config) is None:
            return False
    else:
        return False

    updated = await workflow_crud_svr.update(id=workflow.id, is_enabled=False)
    if updated is None:
        logger.warning(
            f"[WorkflowScheduler] 停用工作流失败，定时任务保持原状: {workflow.workflow_id}"
        )
        return False

    await sync_workflow_job(updated)
    logger.info(
        f"[WorkflowScheduler] 用户停止工作流，已关闭定期执行: {workflow.workflow_id}"
    )
    return True


async def register_all_workflow_jobs() -> int:
    """启动时按库重建全部工作流定时任务

    返回成功注册的任务数。DB / 调度器异常只告警，不阻塞服务启动。
    """
    try:
        workflows = await workflow_crud_svr.list_scheduling()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[WorkflowScheduler] 读取待调度工作流失败，跳过注册: {exc}")
        return 0

    registered = 0
    for workflow in workflows:
        if await sync_workflow_job(workflow):
            registered += 1
    logger.info(f"✅ 工作流定时任务注册完成: {registered}/{len(workflows)} 个已注册")
    return registered


async def run_workflow_job(workflow_id: str) -> None:
    """调度回调：执行一次工作流

    apscheduler 回调，禁止抛出异常；运行结束后刷新 next_run_at。
    """
    try:
        workflow = await workflow_crud_svr.get_by_workflow_id(workflow_id)
        if not workflow:
            logger.warning(f"[WorkflowScheduler] 工作流不存在，移除任务: {workflow_id}")
            remove_workflow_job(workflow_id)
            return

        if not workflow.is_enabled:
            logger.info(
                f"[WorkflowScheduler] 工作流已停用，跳过本次执行: {workflow_id}"
            )
            return

        # 一次性手动指定时间已触发：先清除覆盖标记，再恢复原调度方式
        had_manual_override = MANUAL_NEXT_RUN_CONFIG_KEY in (workflow.trigger_config or {})
        if had_manual_override:
            workflow = await _clear_manual_next_run(workflow)

        # 随机触发：先重新随机并落库下一次时间，再拉起本次运行，
        # 保证即使本次运行启动过程异常，也不会在下次重启时被误判为「错过」而重复补跑
        if workflow.trigger_type == "random":
            window = resolve_random_window(workflow.trigger_config)
            if window is not None and workflow.is_enabled:
                next_run = pick_random_run_time(window, datetime.now())
                _register_date_job(workflow, next_run)
                await workflow_crud_svr.update_run_state(
                    id=workflow.id, next_run_at=next_run
                )
        else:
            cron = extract_cron(workflow)
            if cron:
                if had_manual_override:
                    # 手动覆盖曾把 cron job 替换成一次性 date job，这里恢复 cron 周期
                    await sync_workflow_job(workflow)
                else:
                    await workflow_crud_svr.update_run_state(
                        id=workflow.id, next_run_at=compute_next_run(cron)
                    )

        # 异步启动：立即返回 run_id，执行在后台 task 中进行，不阻塞调度线程
        run_id = await launch_workflow_run(
            workflow, trigger_source=WorkflowRunTriggerEnum.SCHEDULE
        )
        logger.info(f"[WorkflowScheduler] 已启动定时运行: run={run_id}")
    except Exception as exc:  # noqa: BLE001 - 调度回调必须吞异常
        logger.exception(
            f"[WorkflowScheduler] 定时执行工作流异常: {workflow_id}, {exc}"
        )


__all__ = [
    "JOB_ID_PREFIX",
    "RANDOM_SCOPE_HOURS",
    "RANDOM_SCOPE_CUSTOM",
    "MANUAL_NEXT_RUN_CONFIG_KEY",
    "MANUAL_NEXT_RUN_MIN_MINUTES",
    "RandomWindow",
    "RandomSchedulePlan",
    "job_id_of",
    "extract_cron",
    "validate_cron",
    "build_cron_trigger",
    "compute_next_run",
    "resolve_random_window",
    "validate_random_config",
    "pick_random_run_time",
    "plan_random_next_run",
    "to_local_naive",
    "parse_manual_next_run",
    "validate_manual_next_run",
    "set_manual_next_run",
    "reroll_random_next_run",
    "has_target_browser",
    "is_schedulable",
    "remove_workflow_job",
    "sync_workflow_job",
    "disable_workflow_schedule",
    "register_all_workflow_jobs",
    "run_workflow_job",
]
