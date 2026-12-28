"""
Runtime 模块 - 实时控制模型

定义浏览器实时控制相关的枚举、请求和响应模型。
"""

from bili_common.models import StrEnumAutoDoc
from pydantic import computed_field
from sqlmodel import SQLModel, Field
from typing import Any, Dict, Optional
import time
from app.config import settings
from app.models.runtime.launch_queue import (
    BrowserMemoryEstimatorStatus,
    LaunchQueueStateEnum,
    LaunchQueueTypeEnum,
    MemorySnapshot,
)


class BrowserStatusEnum(StrEnumAutoDoc):
    """浏览器状态枚举"""

    RUNNING = "running"  # 正常运行中
    PAUSED = "paused"  # 人工操作中，自动任务暂停
    IDLE = "idle"  # 闲置状态
    STOPPED = "stopped"  # 已停止
    ERROR = "error"  # 错误状态


class OperationPriority(StrEnumAutoDoc):
    """操作优先级"""

    LOW = "low"  # 低优先级，可被中断
    NORMAL = "normal"  # 普通优先级
    HIGH = "high"  # 高优先级
    CRITICAL = "critical"  # 关键优先级，不可中断


class BrowserStatus(SQLModel):
    """浏览器状态信息"""

    mid: int
    browser_id: int
    status: BrowserStatusEnum = Field(default=BrowserStatusEnum.RUNNING)
    active_connections: int = Field(default=0, description="活跃连接数")
    last_activity: int
    is_manual_mode: bool = Field(default=False, description="是否处于人工操作模式")
    current_operation_priority: OperationPriority = Field(
        default=OperationPriority.NORMAL
    )


class LiveControlCommand(SQLModel):
    """实时控制命令"""

    type: str
    params: dict
    timestamp: int
    priority: OperationPriority = Field(default=OperationPriority.NORMAL)
    require_manual_mode: bool = Field(default=False, description="是否需要手动模式")
    interrupt_automation: bool = Field(default=True, description="是否中断自动化任务")


class ManualOperationRequest(SQLModel):
    """人工操作请求"""

    operation_type: str
    priority: OperationPriority = Field(default=OperationPriority.HIGH)
    reason: str | None = Field(None, description="操作原因")
    estimated_duration: int | None = Field(None, description="预计持续时间（秒）")


class AutomationResumeRequest(SQLModel):
    """自动化恢复请求"""

    force: bool = Field(default=False, description="是否强制恢复")
    reason: str | None = Field(None, description="恢复原因")


class BrowserCleanupPolicy(SQLModel):
    """浏览器清理策略"""

    max_idle_time: int = Field(
        default_factory=lambda: settings.browser_session_max_idle_time,
        description="最大闲置时间（秒）",
    )
    cleanup_interval: int = Field(
        default_factory=lambda: settings.browser_session_cleanup_interval,
        description="清理检查间隔（秒）",
    )


class SessionLifecycleState(StrEnumAutoDoc):
    """会话生命周期状态"""

    INITIALIZING = "initializing"
    ACTIVE = "active"
    IDLE = "idle"
    SUSPENDING = "suspending"
    TERMINATING = "terminating"
    TERMINATED = "terminated"


class BrowserSessionStatus(SQLModel):
    """浏览器会话状态响应"""

    session_exists: bool = Field(description="会话是否存在")
    browser_running: bool = Field(description="浏览器是否正在运行")
    lifecycle_state: SessionLifecycleState = Field(description="会话生命周期状态")
    active_connections: int = Field(default=0, description="活跃连接数")
    video_streaming: bool = Field(default=False, description="是否正在视频流（已废弃）")
    manual_mode: bool = Field(default=False, description="是否为手动模式")
    created_at: int = Field(description="会话创建时间")
    expires_at: int | None = Field(None, description="会话过期时间")
    # 闲置生命周期（见 docs/be-message-统一计划书.md §5.15）：
    # 必须落在本「响应模型」上；若只加在内部 BrowserSessionStatusData，
    # FastAPI 按 response_model 序列化时会把这些字段丢弃，前端拿不到。
    idle_seconds: int = Field(default=0, description="闲置时长（秒）")
    is_pinned: bool = Field(
        default=False, description="是否被自动化任务占用（pin，占用期间不回收）"
    )
    pending_termination_at: int | None = Field(
        default=None, description="待关闭的宽限截止时间戳（闲置超时进入宽限期后非空）"
    )
    # 启动内存队列（内存不足时按 VIP / 普通队列排队）
    in_launch_queue: bool = Field(default=False, description="是否处于启动队列中")
    queue_state: LaunchQueueStateEnum | None = Field(
        default=None, description="排队状态：queued=排队等待，launching=已放行启动中"
    )
    queue_type: LaunchQueueTypeEnum | None = Field(
        default=None, description="所在队列：vip / normal"
    )
    queue_position: int | None = Field(
        default=None, description="同队列中的排位（1 起）"
    )
    queue_waiting_seconds: int = Field(default=0, description="已排队等待时长（秒）")


class CreateSessionResponse(SQLModel):
    """创建会话响应"""

    success: bool
    session_id: str
    browser_started: bool
    status: str = Field(
        default="running", description="浏览器会话状态：running / queued"
    )
    created_at: int
    expires_at: int | None = Field(None, description="会话过期时间")
    message: str | None = Field(None, description="详细信息")
    # 启动内存队列（内存不足时进入排队，前端可据此展示「排队中，前面还有 N 位」）
    queued: bool = Field(default=False, description="是否因内存不足进入启动队列排队")
    queue_type: LaunchQueueTypeEnum | None = Field(
        default=None, description="所在队列：vip / normal"
    )
    queue_position: int | None = Field(
        default=None, description="同队列中的排位（1 起）"
    )


class BrowserLaunchQueueStatusResponse(SQLModel):
    """浏览器启动队列状态（排队进度查询）

    同时给出「全局队列水位」与「当前会话排位」两部分：
    前端既可展示本会话排在第几位，也可展示服务器繁忙程度。
    """

    # ── 全局队列（服务器视角）──
    enabled: bool = Field(description="是否启用内存准入排队；false 时不会排队")
    vip_waiting: int = Field(default=0, description="VIP 队列等待数")
    normal_waiting: int = Field(default=0, description="普通用户队列等待数")
    launching: int = Field(default=0, description="已放行、正在启动的浏览器数")
    max_wait_seconds: int = Field(
        default=0, description="排队最大等待时长（秒），超时后启动请求作废；0 表示不限"
    )
    max_instances: int = Field(
        default=0, description="浏览器实例数上限（运行中+启动中）；0 表示仅按内存限制"
    )
    memory: MemorySnapshot = Field(description="当前系统内存快照")
    browser_memory: BrowserMemoryEstimatorStatus = Field(
        description="浏览器单实例内存实测估算（准入预留额度的来源）"
    )

    # ── 当前会话（用户视角）──
    in_queue: bool = Field(
        default=False, description="当前会话是否在启动队列中（含排队中与已放行启动中）"
    )
    queue_state: LaunchQueueStateEnum | None = Field(
        default=None, description="排队状态：queued=排队等待，launching=已放行启动中"
    )
    queue_type: LaunchQueueTypeEnum | None = Field(
        default=None, description="所在队列：vip / normal"
    )
    queue_position: int | None = Field(
        default=None, description="同队列中的排位（1 起），前方还有 position-1 位"
    )
    queue_waiting_seconds: int = Field(default=0, description="已排队等待时长（秒）")
    estimated_wait_seconds: int | None = Field(
        default=None,
        description=(
            "当前会话预计还需等待时长(秒)，按「前方人数 × 放行节奏」估算（见计划书 §5.17）；"
            "已放行时为 0；null 表示当前不在启动队列中。属粗略参考值，不是承诺"
        ),
    )
    estimate_reliable: bool = Field(
        default=False,
        description=(
            "估算是否可信：true=实测样本充足且当前名额已释放；"
            "false=样本不足或内存长期未释放，实际可能更久"
        ),
    )


class CloseSessionResponse(SQLModel):
    """关闭会话响应"""

    success: bool = Field(description="关闭是否成功")
    session_id: str = Field(description="会话ID")
    browser_id: int = Field(description="浏览器实例ID")
    mid: int = Field(description="用户ID")
    closed_at: int = Field(description="关闭时间戳")
    message: str = Field(description="响应消息")

    @property
    def browser_id_str(self) -> str:
        return str(self.browser_id)

    @property
    def mid_str(self) -> str:
        return str(self.mid)


class BrowserIdParam(SQLModel):
    """包含browser_id的基础请求模型"""

    browser_id: str = Field(description="浏览器实例ID")


class ScreenshotRequest(SQLModel):
    """截图请求"""

    browser_id: str = Field(description="浏览器实例ID")
    quality: int = Field(default=80, ge=1, le=100, description="图片质量 (1-100)")


class BrowserStatusRequest(SQLModel):
    """浏览器状态请求"""

    browser_id: str = Field(description="浏览器实例ID")


class NavigateRequest(SQLModel):
    """导航请求"""

    url: str = Field(description="目标URL")


class JavaScriptExecuteRequest(SQLModel):
    """JavaScript执行请求"""

    browser_id: str = Field(description="浏览器实例ID")
    code: str = Field(description="JavaScript代码")


class BrowserClickRequest(SQLModel):
    """浏览器点击请求"""

    browser_id: str = Field(description="浏览器实例ID")
    x: float = Field(description="X坐标相对位置 (0.0-1.0)")
    y: float = Field(description="Y坐标相对位置 (0.0-1.0)")
    button: str = Field(default="left", description="鼠标按钮: left, middle, right")
    double: bool = Field(default=False, description="是否双击")
    wait_after: int = Field(default=0, description="点击后等待时间(毫秒)")


class JavaScriptExecuteWithParamsRequest(SQLModel):
    """带参数的JavaScript执行请求"""

    browser_id: str = Field(description="浏览器实例ID")
    code: str = Field(description="JavaScript代码")
    timeout: int = Field(default=5000, description="执行超时时间(毫秒)")


class ForceReleaseRequest(SQLModel):
    """强制释放浏览器请求"""

    browser_id: str = Field(description="浏览器实例ID")


class CreateSessionWithBrowserIdRequest(SQLModel):
    """包含browser_id的创建会话请求"""

    browser_id: str = Field(description="浏览器实例ID")


class ManualOperationWithBrowserIdRequest(ManualOperationRequest):
    """包含browser_id的人工操作请求"""

    browser_id: str = Field(description="浏览器实例ID")


class AutomationResumeWithBrowserIdRequest(AutomationResumeRequest):
    """包含browser_id的自动化恢复请求"""

    browser_id: str = Field(description="浏览器实例ID")


class BrowserCleanupPolicyRequest(SQLModel):
    """设置清理策略请求"""

    browser_id: str = Field(description="浏览器实例ID")
    policy: BrowserCleanupPolicy = Field(description="清理策略配置")


class LiveControlCommandWithBrowserId(LiveControlCommand):
    """包含browser_id的实时控制命令"""

    browser_id: str = Field(description="浏览器实例ID")


class BrowserOperationRequest(SQLModel):
    """浏览器操作请求"""

    browser_id: str = Field(description="浏览器实例ID")


# ============ 响应模型 ============


class ManualOperationResponse(SQLModel):
    """人工操作响应"""

    success: bool = Field(description="操作是否成功")
    operation_id: str = Field(description="操作ID")
    browser_id: int = Field(description="浏览器实例ID")
    operation_type: str = Field(description="操作类型")
    priority: str = Field(description="操作优先级")
    started_at: int = Field(description="开始时间戳")
    message: str = Field(description="响应消息")

    @property
    def browser_id_str(self) -> str:
        return str(self.browser_id)


class AutomationResumeResponse(SQLModel):
    """自动化恢复响应"""

    success: bool = Field(description="恢复是否成功")
    browser_id: int = Field(description="浏览器实例ID")
    resumed_at: int = Field(description="恢复时间戳")
    operation_id: str | None = Field(None, description="关联的操作ID")
    message: str = Field(description="响应消息")

    @property
    def browser_id_str(self) -> str:
        return str(self.browser_id)


class OperationStatusResponse(SQLModel):
    """操作状态响应"""

    browser_id: int = Field(description="浏览器实例ID")
    is_manual_mode: bool = Field(description="是否为手动操作模式")
    active_connections: int = Field(description="活跃连接数")
    last_activity: int = Field(description="最后活动时间")
    current_operation: dict = Field(description="当前操作信息")
    priority: str = Field(description="当前优先级")

    @property
    def browser_id_str(self) -> str:
        return str(self.browser_id)


class BrowserInfoResponse(SQLModel):
    """浏览器信息响应"""

    browser_id: int = Field(description="浏览器实例ID")
    pages: list = Field(description="页面列表")
    plugins: list = Field(description="插件状态")
    connections: int = Field(description="连接数")
    manual_operation: dict = Field(description="手动操作状态")
    session_info: dict = Field(description="会话信息")

    @property
    def browser_id_str(self) -> str:
        return str(self.browser_id)


class SystemStatisticsResponse(SQLModel):
    """系统统计响应"""

    total_sessions: int = Field(description="总会话数")
    active_sessions: int = Field(description="活跃会话数")
    idle_sessions: int = Field(description="闲置会话数")
    total_active_connections: int = Field(description="总活跃连接数")
    manual_mode_sessions: int = Field(description="手动模式会话数")
    video_streaming_sessions: int = Field(description="视频流会话数（已废弃）")
    uptime: int = Field(description="系统运行时间（秒）")
    timestamp: int = Field(description="统计时间戳")


class CleanupPolicyResponse(SQLModel):
    """清理策略响应"""

    success: bool = Field(description="设置是否成功")
    browser_id: int = Field(description="浏览器实例ID")
    message: str = Field(description="响应消息")
    policy: BrowserCleanupPolicy = Field(description="设置的清理策略")

    @property
    def browser_id_str(self) -> str:
        return str(self.browser_id)


class SystemCleanupResponse(SQLModel):
    """系统清理响应"""

    success: bool = Field(description="清理是否成功")
    message: str = Field(description="响应消息")
    cleaned_sessions: int = Field(description="清理的会话数")
    cleaned_resources: int = Field(description="清理的资源数")
    statistics: SystemStatisticsResponse = Field(description="清理后的统计信息")


class ForceReleaseResponse(SQLModel):
    """强制释放响应"""

    success: bool = Field(description="释放是否成功")
    browser_id: int = Field(description="浏览器实例ID")
    message: str = Field(description="响应消息")
    released_at: int = Field(description="释放时间戳")

    @property
    def browser_id_str(self) -> str:
        return str(self.browser_id)


class SystemHealthCheckResponse(SQLModel):
    """系统健康检查响应"""

    status: str = Field(description="整体状态: healthy, degraded, unhealthy")
    timestamp: int = Field(description="检查时间戳")
    checks: dict = Field(description="各组件检查结果")
    uptime: int | None = Field(None, description="系统运行时间（秒）")
    error: str | None = Field(None, description="错误信息（如果有）")


# LiveService 返回的具体模型


class BrowserInfoData(SQLModel):
    """浏览器信息数据"""

    browser_context: dict = Field(description="浏览器上下文信息")
    plugins: dict = Field(description="插件信息")
    session: dict = Field(description="会话信息")


class PageInfo(SQLModel):
    """页面信息模型"""

    index: int = Field(description="页面索引（从0开始，可能变化）")
    url: str = Field(description="页面URL")
    title: str = Field(description="页面标题")
    is_closed: bool = Field(default=False, description="是否已关闭")
    workflow_running: bool = Field(
        default=False,
        description="是否有工作流正在操作该页面（页面级只读，禁止手动直接操作）",
    )


class PagesListResponse(SQLModel):
    """页面列表响应模型"""

    pages: list[PageInfo] = Field(default_factory=list, description="页面列表")

    @computed_field
    @property
    def pages_count(self) -> int:
        return len(self.pages)


class ManualOperationResult(SQLModel):
    """手动操作结果"""

    success: bool = Field(description="是否成功")
    message: str = Field(description="操作消息")
    status: str = Field(description="操作状态")
    priority: str = Field(description="优先级")
    start_time: int = Field(description="开始时间")


class AutomationResult(SQLModel):
    """自动化恢复结果"""

    success: bool = Field(description="是否成功")
    message: str = Field(description="操作消息")
    status: str = Field(description="操作状态")
    resume_time: int = Field(description="恢复时间")


class OperationStatusData(SQLModel):
    """操作状态数据"""

    status: str = Field(description="状态")
    is_manual_mode: bool = Field(description="是否手动模式")
    current_priority: str = Field(description="当前优先级")
    active_connections: int = Field(description="活跃连接数")
    last_activity: int = Field(description="最后活动时间")
    manual_operation_duration: int = Field(description="手动操作持续时间")


class SessionStatisticsData(SQLModel):
    """会话统计数据"""

    total_sessions: int = Field(description="总会话数")
    status_distribution: Dict[str, int] = Field(
        default_factory=dict, description="状态分布"
    )
    manual_mode_sessions: int = Field(description="手动模式会话数")
    total_active_connections: int = Field(description="总活跃连接数")
    session_timeout: int = Field(description="会话超时时间")
    cleanup_interval: int = Field(description="清理间隔")


class CreateSessionData(SQLModel):
    """创建会话数据"""

    success: bool = Field(description="是否成功")
    session_id: str = Field(description="会话ID")
    browser_started: bool = Field(description="浏览器是否启动")
    created_at: int = Field(description="创建时间")
    expires_at: int | None = Field(None, description="过期时间")
    message: str | None = Field(None, description="消息")
    error: str | None = Field(None, description="错误信息")
    error_code: int | None = Field(None, description="失败时的业务错误码")
    # 启动内存队列
    queued: bool = Field(default=False, description="是否因内存不足进入启动队列排队")
    queue_type: LaunchQueueTypeEnum | None = Field(
        default=None, description="所在队列：vip / normal"
    )
    queue_position: int | None = Field(
        default=None, description="同队列中的排位（1 起）"
    )


class BrowserSessionViewerData(SQLModel):
    """观看者摘要（随会话状态一并下发，供归属者判断「是谁在看」）

    多观看者并发直播，见 docs/rpa-多观看者并发直播计划书.md §2.7。
    随会话状态 SSE 推送，前端因此**无需再轮询** `/webrtc/status` 取观看者列表。

    ⚠️ 刻意**不含** `idle_seconds` / `last_activity` 等每次请求都在变的字段：
    它们会破坏状态签名去重（`LiveService._STATUS_SIGNATURE_FIELDS`），
    让 SSE 退化成逐秒推送。
    """

    viewer_id: str = Field(description="观看者标识")
    stream_key: str = Field(description="信令键")
    page_index: int = Field(description="订阅的页面索引")
    state: str = Field(description="该连接的流状态")
    paused: bool = Field(False, description="本端是否暂停出帧（只影响本端）")
    level: str = Field("", description="本端用户档位")
    effective_level: str = Field("", description="本端生效档位")
    client_ip: str = Field("", description="客户端 IP（网关解析 nginx 头后注入）")
    client_device: str = Field("", description="设备描述，如「Windows · Chrome 126」")
    client_device_type: str = Field(
        "",
        description="设备类型稳定码：desktop / mobile / tablet（文案由前端 i18n 出）",
    )
    client_browser_version: str = Field(
        "", description="浏览器大版本，如 126（结构化，供前端单独展示）"
    )
    client_ip_region: str = Field(
        "",
        description="IP 属地，如「浙江 杭州」（be-message GeoIP RPC 解析；失败为空串）",
    )
    client_ip_isp: str = Field(
        "",
        description=(
            "IP 运营商（ASN 组织名，GeoLite2-ASN 原值，**英文**，"
            "如 `China Unicom Shanghai network`；与属地同一次 RPC 返回，失败为空串）"
        ),
    )
    connected_at: int = Field(0, description="接入时间（Unix 秒）")


class BrowserSessionStatusData(SQLModel):
    """浏览器会话状态数据"""

    session_exists: bool = Field(description="会话是否存在")
    browser_running: bool = Field(description="浏览器是否运行")
    lifecycle_state: SessionLifecycleState = Field(description="生命周期状态")
    active_connections: int = Field(description="活跃连接数")
    video_streaming: bool = Field(description="是否视频流中")
    viewer_count: int = Field(
        0,
        description="当前观看者连接数（多观看者并发直播，见 docs/rpa-多观看者并发直播计划书.md）",
    )
    viewers: list["BrowserSessionViewerData"] = Field(
        default_factory=list,
        description=(
            "观看者摘要列表（已排除监管管理员观看者，见计划书 §2.7）；"
            "随会话状态 SSE 下发，前端据此展示「谁在看」而无需轮询 /webrtc/status"
        ),
    )
    manual_mode: bool = Field(description="是否手动模式")
    created_at: int = Field(description="创建时间")
    expires_at: int | None = Field(None, description="过期时间")
    status: str = Field(description="状态")
    cleanup_policy: BrowserCleanupPolicy = Field(
        default_factory=BrowserCleanupPolicy, description="清理策略"
    )
    message: str = Field(description="状态消息")
    screen_width: int = Field(description="屏幕宽度")
    screen_height: int = Field(description="屏幕高度")
    viewport_width: int = Field(description="视口宽度")
    viewport_height: int = Field(description="视口高度")
    # 闲置生命周期（见 §5.15）
    idle_seconds: int = Field(0, description="闲置时长（秒）")
    is_pinned: bool = Field(
        False, description="是否被自动化任务占用（pin，占用期间不回收）"
    )
    pending_termination_at: int | None = Field(
        None, description="待关闭的宽限截止时间戳（闲置超时进入宽限期后非空）"
    )
    # 启动内存队列（内存不足时按 VIP / 普通队列排队）
    in_launch_queue: bool = Field(False, description="是否处于启动队列中")
    queue_state: LaunchQueueStateEnum | None = Field(
        None, description="排队状态：queued=排队等待，launching=已放行启动中"
    )
    queue_type: LaunchQueueTypeEnum | None = Field(
        None, description="所在队列：vip / normal"
    )
    queue_position: int | None = Field(None, description="同队列中的排位（1 起）")
    queue_waiting_seconds: int = Field(0, description="已排队等待时长（秒）")


class JavaScriptExecutionResult(SQLModel):
    """JavaScript执行结果"""

    success: bool = Field(description="执行是否成功")
    result: Any = Field(None, description="执行结果")
    error: str | None = Field(None, description="错误信息")
    execution_time: int = Field(description="执行时间(毫秒)")
    risks: list | None = Field(None, description="安全风险列表")


class ModelInfo(SQLModel):
    """模型信息"""

    status: str = Field(description="模型状态")
    device: str = Field(description="运行设备")
    model_dir: str = Field(description="模型目录")


class ChineseClickPredictionDetail(SQLModel):
    """中文点击预测详情"""

    coordinates: list = Field(description="预测坐标列表")
    bounding_boxes: list = Field(description="检测到的边界框")
    matches: list = Field(description="匹配结果")
    ans_boxes: list = Field(description="答案框")
    question_boxes: list = Field(description="问题框")
    debug_info: dict = Field(description="调试信息")


__all__ = [
    "BrowserStatusEnum",
    "OperationPriority",
    "BrowserStatus",
    "LiveControlCommand",
    "ManualOperationRequest",
    "AutomationResumeRequest",
    "BrowserCleanupPolicy",
    "SessionLifecycleState",
    "BrowserSessionStatus",
    "CreateSessionResponse",
    "CloseSessionResponse",
    "BrowserIdParam",
    "ScreenshotRequest",
    "BrowserStatusRequest",
    "NavigateRequest",
    "JavaScriptExecuteRequest",
    "BrowserClickRequest",
    "JavaScriptExecuteWithParamsRequest",
    "ForceReleaseRequest",
    "CreateSessionWithBrowserIdRequest",
    "ManualOperationWithBrowserIdRequest",
    "AutomationResumeWithBrowserIdRequest",
    "BrowserCleanupPolicyRequest",
    "LiveControlCommandWithBrowserId",
    "BrowserOperationRequest",
    "ManualOperationResponse",
    "AutomationResumeResponse",
    "OperationStatusResponse",
    "BrowserInfoResponse",
    "SystemStatisticsResponse",
    "CleanupPolicyResponse",
    "SystemCleanupResponse",
    "ForceReleaseResponse",
    "SystemHealthCheckResponse",
    "BrowserInfoData",
    "ManualOperationResult",
    "AutomationResult",
    "OperationStatusData",
    "SessionStatisticsData",
    "CreateSessionData",
    "BrowserSessionStatusData",
    "JavaScriptExecutionResult",
    "ModelInfo",
    "ChineseClickPredictionDetail",
    "PageInfo",
    "PagesListResponse",
]
