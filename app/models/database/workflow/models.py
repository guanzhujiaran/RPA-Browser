"""
Core 模块 - 工作流数据库模型

定义工作流、自定义操作、用户插件等数据库模型。
"""

from bili_common.models import StrEnumAutoDoc
from app.models.execution.action_params import WorkflowStep
from app.models.execution.action_params import BuiltinActionType
from typing import Any, Dict, List
from datetime import datetime
from pydantic import field_validator
from sqlalchemy import BIGINT, Column, JSON, Index
from pydantic import NaiveDatetime
from sqlmodel import SQLModel, Field


class TriggerType(StrEnumAutoDoc):
    """触发类型"""

    MANUAL = "manual"  # 手动触发
    SCHEDULED = "scheduled"  # 定时触发
    EVENT = "event"  # 事件触发


class ErrorHandlingEnum(StrEnumAutoDoc):
    """错误处理策略"""

    STOP = "stop"
    CONTINUE = "continue"
    ROLLBACK = "rollback"


class ExecutionStatus(StrEnumAutoDoc):
    """执行状态"""

    PENDING = "pending"
    QUEUED = "queued"  # 已受理，排队等待同浏览器前序运行结束（见 docs/同浏览器工作流排队计划书.md）
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"


class WorkflowRunStatusEnum(StrEnumAutoDoc):
    """工作流运行状态"""

    QUEUED = "queued"  # 已受理，排队等待同浏览器前序运行结束（见 docs/同浏览器工作流排队计划书.md）
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    INTERRUPTED = "interrupted"  # 进程重启/宕机导致未正常结束（启动时由残留 RUNNING 收口）
    CANCELLED = "cancelled"  # 用户在运行中手动点击「停止」


class WorkflowRunTriggerEnum(StrEnumAutoDoc):
    """工作流运行触发来源"""

    MANUAL = "manual"  # 用户点击「立即运行」
    SCHEDULE = "schedule"  # 定时调度触发


# region ============ 社区资源基类 ============


class CommunityResourceBase(SQLModel):
    """社区资源基类 - mid 字段：数据库存储为 str，运行时使用 int"""

    mid: str = Field(max_length=255, index=True, description="当前所有者用户ID")
    original_mid: str = Field(
        max_length=255, index=True, description="最初创建者用户ID"
    )
    is_enabled: bool = Field(default=True)
    is_public: bool = Field(default=False, description="是否公开")
    likes_count: int = Field(default=0, description="点赞数")
    reports_count: int = Field(default=0, description="举报数")
    is_verified: bool = Field(default=False, description="是否经过官方验证")
    forks_count: int = Field(default=0, description="被 Fork 次数")
    forked_from_id: int | None = Field(default=None, description="Fork 来源的资源ID")
    # === Fork 上游同步（详见 docs/fork-上游同步计划书.md） ===
    last_synced_at: NaiveDatetime | None = Field(
        default=None,
        description="最近一次同步时上游的 updated_at；None = 需要同步上游",
    )
    auto_sync_upstream: bool = Field(
        default=False, description="是否开启上游自动同步（仅 Fork 资源有意义）"
    )
    local_steps_modified: bool = Field(
        default=False, description="同步后用户是否修改过 steps（True 时自动同步跳过）"
    )
    # === 内容治理（管理端下架封禁） ===
    # 与作者自行「停用」（is_enabled）语义分离：封禁只能由管理端解封，
    # 用户侧的启停 / 编辑 / 公开 / Fork / 运行入口一律拒绝被封禁资源。
    is_banned: bool = Field(
        default=False,
        index=True,
        description="是否已被管理端下架封禁（作者不可自行恢复，只能由管理端解封）",
    )
    ban_reason: str = Field(
        default="", max_length=500, description="封禁原因（下架通知与用户侧展示）"
    )
    banned_at: NaiveDatetime | None = Field(default=None, description="封禁时间")
    banned_by: str | None = Field(
        default=None,
        max_length=255,
        description="执行封禁的管理员 mid（root 为字符串形式）",
    )
    created_at: NaiveDatetime = Field(default_factory=datetime.now)
    updated_at: NaiveDatetime = Field(default_factory=datetime.now)

    @field_validator("mid", "original_mid", mode="before")
    @classmethod
    def validate_mid(cls, v: Any) -> int:
        """将 str 类型的 mid 转换为 int"""
        if isinstance(v, str):
            return int(v)
        return v

    @field_validator("mid", "original_mid", mode="wrap")
    @classmethod
    def serialize_mid_to_str(cls, v: Any, handler: Any) -> str:
        """将 mid 转换为 str 用于数据库存储"""
        validated = handler(v)
        if isinstance(validated, int):
            return str(validated)
        return validated


# region ============ 数据库模型 ============


class CompositeActionModel(CommunityResourceBase, table=True):
    """
    复合动作表

    用户定义的、可复用的动作组合（类似函数）。
    """

    __table_args__ = (Index("idx_user_action_name_unique", "mid", "name", unique=True),)

    id: int | None = Field(
        default=None,
        primary_key=True,
    )
    action_id: int = Field(
        sa_type=BIGINT,
        index=True,
        unique=True,
        description="操作唯一标识（雪花 int，由应用层生成）",
    )
    name: str = Field(max_length=200, description="显示名称")
    version: str = Field(
        default="1.0.0",
        max_length=50,
        description="作者声明的语义化版本（服务端不自动递增，仅原样保存）",
    )
    content_hash: str = Field(
        default="",
        max_length=64,
        description=(
            "语义内容指纹：steps + parameters_schema + input_vars + output_vars 的 sha256；"
            "空串 = 未计算（存量数据）。Fork/同步时继承上游值而非重算，"
            "详见 docs/动作版本与内容指纹计划书.md"
        ),
    )
    action_type: BuiltinActionType = Field(
        default=BuiltinActionType.COMPOSITE, description="操作类型"
    )
    parameters_schema: List[Dict] = Field(
        default_factory=list, sa_column=Column(JSON), description="参数定义JSON"
    )
    steps: List[WorkflowStep] = Field(
        default_factory=list,
        sa_column=Column(JSON),
        description=("步骤列表，每个元素为 WorkflowStep 结构"),
    )
    is_composite: bool = Field(default=True, description="是否为组合动作")
    description: str = Field(default="", max_length=500, description="动作描述")
    # === 展示图标（后端只存两个 int，语义与映射完全由前端决定） ===
    # 约定：icon_series=0 或 icon_id=0 表示「默认图标」；
    # 前端遇到未支持的系列/编号一律回落到默认图标，后端不做语义校验。
    icon_series: int = Field(
        default=0,
        ge=0,
        le=999999,
        description="图标系列编号（0 表示默认图标；仅做 int 范围兜底，语义由前端决定）",
    )
    icon_id: int = Field(
        default=0,
        ge=0,
        le=99999999,
        description="图标在系列内的编号（0 表示默认图标；仅做 int 范围兜底，语义由前端决定）",
    )
    input_vars: List[Dict] = Field(
        default_factory=list, sa_column=Column(JSON), description="输入变量定义"
    )
    output_vars: List[str] = Field(
        default_factory=list, sa_column=Column(JSON), description="输出变量名称列表"
    )
    forked_from_id: int | None = Field(
        default=None,
        foreign_key="compositeactionmodel.id",
        description="Fork 来源的操作ID",
    )
    last_synced_hash: str = Field(
        default="",
        max_length=64,
        description=(
            "Fork 同步快照：上次同步时上游的 content_hash；"
            "与上游 content_hash 不等即表示「上游有新版本」"
        ),
    )
    timeout: int = Field(default=30000, description="超时时间(毫秒)")
    retry_on_error: bool = Field(default=False)
    retry_times: int = Field(default=0)
    retry_delay: float = Field(default=1.0)

    # === 操作日志采集配置（随 action 一起增删改，无需单独设置） ===
    log_enabled: bool | None = Field(
        default=None,
        description="是否采集该操作的执行日志（None=未设置，听从工作流/项目开关）",
    )
    log_debug: bool | None = Field(
        default=None,
        description=(
            "调试模式（None=未设置；True=强制全量采集：入参/结果/变量全记、"
            "成功也记、payload 不截断，见调度外壳计划书 §9.8）"
        ),
    )
    log_record_params: bool = Field(
        default=True, description="是否记录变量替换后的入参"
    )
    log_record_result: bool = Field(default=True, description="是否记录执行返回结果")
    log_record_variables: bool = Field(default=False, description="是否记录变量池快照")
    log_record_page_snapshot: bool = Field(
        default=False, description="是否记录报错时的页面关键元素快照"
    )
    log_only_on_error: bool = Field(default=False, description="仅在执行失败时记录")
    log_max_payload_length: int = Field(
        default=4000,
        description="params/result/variables 序列化后最大字符数，超出则截断",
    )
    log_retention_days: int = Field(
        default=30, description="日志保留天数，0 表示永久保留"
    )


class TagModel(SQLModel, table=True):
    """标签表（多对多）"""

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(unique=True, max_length=100, index=True)


class CompositeActionTagLink(SQLModel, table=True):
    """复合操作-标签多对多关联表"""

    composite_action_id: int = Field(
        foreign_key="compositeactionmodel.id", primary_key=True
    )
    tag_id: int = Field(foreign_key="tagmodel.id", primary_key=True)


class UserWorkflow(CommunityResourceBase, table=True):
    """用户工作流表 - 定时任务调度配置

    工作流是「调度外壳」：只持有一个 custom_action_id（引用共享的复合操作）、
    触发配置与执行目标浏览器，不持有步骤（步骤在 CompositeActionModel.steps）。
    """

    __table_args__ = (
        Index("idx_user_workflow_name_unique", "mid", "name", unique=True),
    )

    id: int | None = Field(
        primary_key=True,
    )
    workflow_id: int = Field(
        sa_type=BIGINT,
        index=True,
        unique=True,
        description="工作流唯一标识（雪花 int，由应用层生成）",
    )
    name: str = Field(max_length=200, description="显示名称")
    custom_action_id: int | None = Field(
        default=None,
        sa_type=BIGINT,
        index=True,
        description="要执行的自定义动作ID（雪花 int，多对一共享，工作流不得改写该动作）",
    )
    description: str = Field(default="", max_length=500)
    forked_from_id: int | None = Field(
        default=None, foreign_key="userworkflow.id", description="Fork 来源的工作流ID"
    )
    browser_id: int | None = Field(
        default=None,
        sa_type=BIGINT,
        index=True,
        description="执行目标浏览器ID（定时触发必填）",
    )
    trigger_type: str = Field(
        default="manual",
        max_length=50,
        description="触发类型: manual/cron/random（定时与每日随机二选一）",
    )
    trigger_config: Dict = Field(
        default_factory=dict,
        sa_column=Column(JSON),
        description=(
            '触发配置：cron 时为 {"cron": "*/5 * * * *"}；random 时为 '
            '{"random_scope": "full_day|morning|afternoon|evening|custom"}，'
            "custom 另带 start_hour/end_hour（0~24）"
        ),
    )
    last_run_at: NaiveDatetime | None = Field(default=None, description="上次运行结束时间")
    last_run_status: str | None = Field(
        default=None, max_length=20, description="上次运行状态: running/success/failed"
    )
    # 上次运行的可数结果快照：卡片不再展示「成功/失败」结论，只展示
    # 「成功循环 N 轮」（有资源记录）或「成功 N 步」（纯步骤工作流）。
    last_run_success_count: int = Field(
        default=0, description="上次运行成功步骤数（纯步骤工作流的展示口径）"
    )
    last_run_total: int = Field(default=0, description="上次运行步骤总数")
    last_run_resource_total: int = Field(
        default=0, description="上次运行处理的资源总数（>0 = 批量循环口径）"
    )
    last_run_resource_success: int = Field(
        default=0, description="上次运行资源成功数（= 成功循环轮次）"
    )
    next_run_at: NaiveDatetime | None = Field(
        default=None, description="下次计划运行时间（由 cron 推导，仅供展示）"
    )
    # === 运行通知开关「通道 × 时机」2×2 矩阵
    # （见 docs/通知动作与运行告警计划书.md §E；结束 = 成功/失败/停止）
    notify_inbox_on_start: bool = Field(
        default=False, description="站内通知：工作流开始执行时是否发送"
    )
    notify_inbox_on_end: bool = Field(
        default=True, description="站内通知：工作流结束时是否发送（成功/失败/停止）"
    )
    notify_push_on_start: bool = Field(
        default=False, description="站外推送：工作流开始执行时是否发送"
    )
    notify_push_on_end: bool = Field(
        default=True, description="站外推送：工作流结束时是否发送（成功/失败/停止）"
    )
    # === 旧字段（通道混合，已废弃）：仅为兼容旧读方保留，写入时置为两通道取或 ===
    notify_on_start: bool = Field(
        default=False,
        description="【已废弃】开始通知，改用 notify_inbox_on_start / notify_push_on_start",
    )
    notify_on_end: bool = Field(
        default=True,
        description="【已废弃】结束通知，改用 notify_inbox_on_end / notify_push_on_end",
    )
    # === 执行日志开关（三态：None=未设置听从工作流/项目开关，True/False=显式开/关） ===
    log_enabled: bool | None = Field(
        default=None, description="工作流执行时是否记录步骤级操作日志"
    )
    # === 执行日志调试模式（三态：None=未设置；True=强制全量采集，见调度外壳计划书 §9.8） ===
    log_debug: bool | None = Field(
        default=None,
        description=(
            "调试模式：开启后本次运行强制全量采集（入参/结果/变量全记、"
            "成功也记、payload 不截断），与 log_enabled 独立——debug 隐含开启"
        ),
    )
    #: 调试模式到期时间：仅在 log_debug 由非 True → True 时写入 now + N 天；
    #: 到期由每日 04:00 清理任务归零。None = 未开启 / 不自动关闭。
    log_debug_until: NaiveDatetime | None = Field(
        default=None, description="调试模式到期时间（到期后自动关闭 log_debug）"
    )
    # === 重启恢复开关（默认关闭：恢复是「至少一次」语义，可能重复外部副作用） ===
    resume_on_restart: bool = Field(
        default=False,
        description="服务重启/异常退出后是否自动恢复本次被中断的运行（至少一次语义）",
    )
    # === 多浏览器执行 ===
    browser_ids: list[int] | None = Field(
        default=None,
        sa_column=Column(JSON),
        description="执行目标浏览器ID列表；为空时回落到 browser_id（单浏览器）",
    )
    concurrent_exec: bool = Field(
        default=False,
        description="多浏览器时是否并发执行（False=按列表顺序串行，一个浏览器跑完再跑下一个）",
    )
    # === 输入变量值 ===
    variables: Dict = Field(
        default_factory=dict,
        sa_column=Column(JSON),
        description=(
            "工作流级输入变量值 {name: value}：运行期覆盖被引用动作声明的变量默认值"
            "（变量定义不落库，始终以动作契约/声明为准）"
        ),
    )


class WorkflowRunRecord(SQLModel, table=True):
    """工作流运行记录 - 一次运行的聚合视图

    步骤级明细仍落在 ActionLogRecord（source=workflow + workflow_id，
    由 ExecutionEngine.execute_steps 自动写入，按 execution_id 下钻，其值恒等于本表 run_id）；
    本表只记录「一次运行」的汇总，不依赖 action 的 log_enabled 配置。

    执行批次ID 不再单独存列：工作流运行里 `execution_id == run_id`，重复落库只会
    产生两份同值数据（历史上确实冗余存过一列，已随迁移删除）。
    """

    __table_args__ = (
        Index("idx_workflow_run_workflow_started", "workflow_id", "started_at"),
        Index("idx_workflow_run_mid_started", "mid", "started_at"),
        # 计费心跳按「RUNNING + SCHEDULE」扫描；browser_id + RUNNING 用于跨进程并发防护
        Index("idx_workflow_run_status_trigger", "status", "trigger_source"),
        Index("idx_workflow_run_browser_status", "browser_id", "status"),
        {"extend_existing": True},
    )

    id: int | None = Field(default=None, primary_key=True)
    run_id: str = Field(
        max_length=64, unique=True, index=True, description="运行唯一标识"
    )
    workflow_id: int = Field(
        sa_type=BIGINT, index=True, description="关联工作流ID（雪花 int）"
    )
    mid: str = Field(max_length=255, index=True, description="触发者用户ID")
    browser_id: int = Field(
        default=0,
        sa_type=BIGINT,
        index=True,
        description="执行目标浏览器ID（雪花 int）",
    )
    trigger_source: WorkflowRunTriggerEnum = Field(
        default=WorkflowRunTriggerEnum.MANUAL, description="触发来源"
    )
    status: WorkflowRunStatusEnum = Field(
        default=WorkflowRunStatusEnum.RUNNING, index=True, description="运行状态"
    )
    total: int = Field(default=0, description="步骤总数")
    success_count: int = Field(default=0, description="成功步骤数")
    failed_count: int = Field(default=0, description="失败步骤数")
    error_message: str | None = Field(
        default=None, max_length=2000, description="失败原因"
    )
    duration_ms: float = Field(default=0.0, description="总耗时(毫秒)")
    started_at: NaiveDatetime = Field(
        default_factory=datetime.now, index=True, description="开始时间"
    )
    finished_at: NaiveDatetime | None = Field(default=None, description="结束时间")
    notified: bool = Field(default=False, description="结束通知（外部推送）是否已发送")
    # === 运行期进度（SSE 推送 + 重启恢复检查点） ===
    completed_steps: int = Field(
        default=0, description="已完成步骤数（运行中实时递增，即恢复检查点）"
    )
    current_step_index: int = Field(
        default=0, description="当前步骤在顶层步骤列表中的下标（0 基）"
    )
    current_step_name: str = Field(
        default="", max_length=200, description="当前/最近执行的步骤显示名"
    )
    loop_action_name: str = Field(
        default="", max_length=200, description="当前循环步骤显示名（非循环为空）"
    )
    loop_index: int = Field(
        default=0, description="当前循环轮次（1 基，0 表示尚未进入循环）"
    )
    loop_total: int = Field(
        default=0, description="当前循环总轮次；0 = 未知（condition 循环）"
    )
    # 第二条进度条：当前这一轮的循环体内动作进度
    loop_body_completed: int = Field(
        default=0, description="本轮循环体内已完成动作数"
    )
    loop_body_total: int = Field(
        default=0, description="本轮循环体动作总数（0=非循环/未知）"
    )
    loop_body_step_name: str = Field(
        default="", max_length=200, description="本轮循环体内当前动作名"
    )
    progress_updated_at: NaiveDatetime | None = Field(
        default=None, description="最近一次进度上报时间（心跳，用于判断卡死）"
    )
    # === 重启断点恢复 ===
    resumable: bool = Field(
        default=False, description="本次运行被中断后是否允许恢复（用户停止/执行失败不可恢复）"
    )
    resume_of: str | None = Field(
        default=None, max_length=64, description="恢复来源的运行 ID（首次运行/自动恢复）"
    )
    resume_count: int = Field(default=0, description="连续恢复次数（防重启死循环）")
    checkpoint_step: int = Field(
        default=0, description="中断时的步骤检查点（= 中断瞬间的 completed_steps）"
    )
    settled_seconds: int | None = Field(
        default=None,
        description=(
            "时长结算标记（秒）：None=未结算；心跳预扣与最终结算累加，"
            "非 None 表示已结算（幂等依据，见计划书 §8）"
        ),
    )
    # === 资源级结果快照（见 docs/通知动作与运行告警计划书.md §D5.1）===
    # 运行记录原本只存步骤口径，会出现「18/18 步骤成功」却 status=failed 的展示矛盾；
    # 终态落库时把资源四元组与失败分类固化，列表 / 详情无需再 join 资源表。
    resource_total: int = Field(default=0, description="本次运行处理的资源总数")
    resource_success: int = Field(default=0, description="资源处理成功数")
    resource_failed: int = Field(
        default=0, description="资源处理失败数（含可重试软失败）"
    )
    resource_skipped: int = Field(default=0, description="资源终态跳过数")
    resource_soft_failed: int = Field(
        default=0, description="可重试软失败数（不参与运行结论降级）"
    )
    resource_fatal_failed: int = Field(
        default=0, description="致命资源失败数（运行结论的实际判据）"
    )


class WorkflowRecord(SQLModel, table=True):
    """
    工作流记录表 - 简化设计

    核心变化：
    - 只允许一个 action_id 入口
    - 不再支持嵌套的 steps 结构
    - 通过 crontab 表达式支持周期运行
    """

    __table_args__ = (
        Index("idx_workflow_user_name_unique", "mid", "name", unique=True),
        {"extend_existing": True},
    )

    id: int | None = Field(default=None, primary_key=True)
    workflow_id: int = Field(
        sa_type=BIGINT, index=True, unique=True, description="工作流唯一标识（雪花 int）"
    )
    name: str = Field(max_length=200, description="显示名称")
    description: str = Field(default="", max_length=500)

    # 单一入口
    entry_action_id: int = Field(
        sa_type=BIGINT,
        description="入口动作ID（雪花 int，引用复合动作表）",
    )

    # 运行时参数模板
    params_template: Dict = Field(
        default_factory=dict,
        sa_column=Column(JSON),
        description="参数模板，支持 {{变量}} 语法",
    )

    # 周期运行配置
    trigger_type: TriggerType = Field(
        default=TriggerType.MANUAL, description="触发类型"
    )
    crontab_expression: str | None = Field(
        default=None,
        max_length=100,
        description="Crontab 表达式（如 '0 8 * * *' 表示每天8点）",
    )
    is_scheduled: bool = Field(default=False, description="是否启用周期调度")

    # 元数据
    tags: List[str] = Field(default_factory=list, sa_column=Column(JSON))

    # 输入输出定义
    input: Dict = Field(
        default_factory=dict, sa_column=Column(JSON), description="输入变量（全局变量）"
    )
    output: List[str] = Field(
        default_factory=list, sa_column=Column(JSON), description="输出变量名列表"
    )

    # 所有权
    mid: str = Field(max_length=255, index=True)

    # 状态
    is_enabled: bool = Field(default=True)
    is_public: bool = Field(default=False)

    # 社区功能
    likes_count: int = Field(default=0)
    reports_count: int = Field(default=0)
    is_verified: bool = Field(default=False)
    forks_count: int = Field(default=0)
    forked_from_id: int | None = Field(default=None, foreign_key="workflowrecord.id")

    # 错误处理
    on_error: ErrorHandlingEnum = Field(default=ErrorHandlingEnum.STOP)
    max_retries: int = Field(default=0)

    author: str = Field(..., max_length=100)
    version: str = Field(default="1.0.0", max_length=50)

    # 时间戳
    created_at: NaiveDatetime = Field(default_factory=datetime.now)
    updated_at: NaiveDatetime = Field(default_factory=datetime.now)
