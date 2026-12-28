"""
Runtime 模块 - LiveService 数据模型

定义 LiveService 等服务中使用的内部数据模型（dataclass）。
"""

from dataclasses import dataclass, field, field
from typing import Set
import time
from app.config import settings
from app.models.runtime.control import (
    BrowserStatusEnum,
    OperationPriority,
    BrowserCleanupPolicy,
    SessionLifecycleState,
)
from app.services.RPA_browser.browser_session_pool.session_pool_model import (
    WebRTCEnabledSession,
)


@dataclass
class BrowserSessionEntry:
    """浏览器会话条目"""

    mid: int
    browser_id: int
    browser_session: WebRTCEnabledSession
    active_connections: Set[str] = field(default_factory=set)
    last_activity: int = 0
    status: BrowserStatusEnum = BrowserStatusEnum.RUNNING
    is_manual_mode: bool = False
    current_operation_priority: OperationPriority = OperationPriority.NORMAL
    automation_paused_time: int = 0
    manual_operation_start_time: int = 0
    cleanup_policy: BrowserCleanupPolicy = field(default_factory=BrowserCleanupPolicy)
    created_at: int = field(default_factory=lambda: int(time.time()))
    lifecycle_state: SessionLifecycleState = SessionLifecycleState.ACTIVE
    expires_at: int | None = None
    # 自动化任务占用计数（>0 时禁止一切降级/关闭），见 §5.15
    pin_count: int = 0
    # 工作流执行占用：非空表示该会话有工作流在跑（见 §5.17 / 多页面并行计划书 §3）。
    # **同一浏览器允许多个工作流并行**，故这里是集合而非单值。
    # 与 pin_count 的区别：pin 无法区分「工作流执行」与「用户单步调试」（两者都会 pin），
    # 因此执行期互斥（有工作流运行时禁止调试、放行直播）必须依赖本字段。
    active_workflow_runs: set[str] = field(default_factory=set)
    # 工作流正在使用的页面（page id -> run_id 集合的等价反向记录）：
    # run_id -> {id(page)}，供直播画面 / 页面列表按页判断「工作流只读」。
    active_workflow_run_pages: dict[str, set[int]] = field(default_factory=dict)

    @property
    def workflow_run_id(self) -> str | None:
        """兼容读取：返回任意一个活跃 run_id（无则 None）。"""
        return next(iter(self.active_workflow_runs), None)
    # 闲置超时后进入宽限期的时间戳（用于「倒计时关实例」）
    terminate_scheduled_at: int | None = None
    # 真正开始执行终止（宽限期结束）的时间戳：用于检测 terminating 是否收敛
    terminating_since: int | None = None
    # 连续的回收失败次数：达到配置上限后直接强制清理，避免永久停留在 terminating
    cleanup_failures: int = 0

    @property
    def is_expired(self) -> bool:
        """检查会话是否已过期"""
        return int(time.time()) > self.expires_at if self.expires_at else False

    @property
    def idle_duration(self) -> int:
        """获取闲置时长（秒）"""
        return int(time.time()) - self.last_activity

    @property
    def is_idle(self) -> bool:
        """检查是否处于闲置状态（挂起时 status 置为 IDLE）"""
        return self.status == BrowserStatusEnum.IDLE

    @property
    def is_pinned(self) -> bool:
        """是否被自动化任务占用（占用期间禁止降级/关闭）"""
        return self.pin_count > 0

    @property
    def is_workflow_running(self) -> bool:
        """是否有工作流在跑（执行期禁止调试类接口；直播为只读拉流，不受影响）"""
        return bool(self.active_workflow_runs)

    @property
    def no_active_connections(self) -> bool:
        """检查是否没有活跃连接"""
        return len(self.active_connections) == 0

    @property
    def calculated_expires_at(self) -> int | None:
        """动态计算过期时间：基于清理策略和当前状态"""
        if self.expires_at:
            return self.expires_at

        current_time = int(time.time())
        policy = self.cleanup_policy
        calculated = None

        # 闲置关实例：一旦进入宽限期，以「宽限截止」作为临期时间
        if self.terminate_scheduled_at:
            calculated = (
                self.terminate_scheduled_at + settings.browser_session_terminate_grace
            )
        # 未进入宽限时，给出预计的关实例时间
        elif self.is_idle and self.no_active_connections:
            idle_expires = self.last_activity + policy.max_idle_time
            if calculated is None or idle_expires < calculated:
                calculated = idle_expires

        return calculated

    @property
    def browser_running(self) -> bool:
        """检查浏览器是否正在运行（委托给 browser_session）"""
        return not self.browser_session.is_closed

    @property
    def page_count(self) -> int:
        """获取页面数量（委托给 browser_session）"""
        try:
            return len(self.browser_session.browser_context.pages)
        except Exception:
            return 0


__all__ = [
    "BrowserSessionEntry",
]
