"""内容治理模型：管理端对动作 / 工作流的全量巡检与下架封禁。

对应计划书：``docs/rpa-内容下架封禁计划书.md``

- 管理端列表 / 详情：跨作者查看全部动作与工作流（不按 mid 归属过滤）；
- 封禁 / 解封：请求体只带业务主键（``action_id`` / ``workflow_id``，雪花 int）
  与原因，响应回吐资源归属与当前封禁状态，便于前端统一弹窗复用；
- 出新字段的时间一律按项目规范用秒级时间戳（``OptionalUnixTime``）。
"""

from __future__ import annotations

from pydantic import Field
from sqlmodel import SQLModel

from bili_common.core.time_utils import OptionalUnixTime
from bili_common.models import StrEnumAutoDoc

from app.models.base.base_sqlmodel import BasePaginationReq
from app.models.workflow.enums import SortBy, SortOrder


class ContentBanTargetType(StrEnumAutoDoc):
    """内容治理目标资源类型"""

    ACTION = "action"  # 自定义动作（CompositeActionModel）
    WORKFLOW = "workflow"  # 工作流（UserWorkflow）


# region ============ 管理端动作列表 ============


class ActionAdminListRequest(BasePaginationReq):
    """管理端动作列表请求（root 全量视图）"""

    name: str | None = Field(default=None, description="按名称模糊搜索")
    mid: int | None = Field(default=None, description="按作者 mid 过滤")
    is_public: bool | None = Field(default=None, description="按公开状态过滤")
    is_enabled: bool | None = Field(default=None, description="按启用状态过滤")
    is_banned: bool | None = Field(default=None, description="按封禁状态过滤")
    sort_by: SortBy = Field(default=SortBy.UPDATED_AT, description="排序字段")
    sort_order: SortOrder = Field(default=SortOrder.DESC, description="排序方向")


class ActionAdminListItemResponse(SQLModel):
    """管理端动作列表项（附带作者 mid 与封禁状态）"""

    id: int = Field(description="表主键")
    action_id: int = Field(description="动作业务主键（雪花 int）")
    mid: str = Field(default="", description="作者 mid")
    name: str
    version: str = "1.0.0"
    content_hash: str = ""
    action_type: str
    description: str = ""
    icon_series: int = 0
    icon_id: int = 0
    steps_count: int = 0
    tags: list[str] = Field(default_factory=list)
    is_enabled: bool = True
    is_public: bool = False
    is_banned: bool = False
    ban_reason: str = ""
    banned_at: OptionalUnixTime = None
    banned_by: str | None = None
    likes_count: int = 0
    reports_count: int = 0
    is_verified: bool = False
    forks_count: int = 0
    forked_from_id: int | None = None
    created_at: OptionalUnixTime = None
    updated_at: OptionalUnixTime = None


# endregion


# region ============ 封禁 / 解封 ============


class ActionBanRequest(SQLModel):
    """管理端封禁动作请求"""

    action_id: int = Field(description="动作业务主键（雪花 int）")
    reason: str = Field(
        min_length=1,
        max_length=500,
        description="封禁原因（必填：会随下架通知发给作者）",
    )
    notify: bool = Field(default=True, description="是否向作者发送站内通知")


class ActionUnbanRequest(SQLModel):
    """管理端解除动作封禁请求"""

    action_id: int = Field(description="动作业务主键（雪花 int）")
    reason: str = Field(
        default="", max_length=500, description="解封说明（可选，会随通知发给作者）"
    )
    notify: bool = Field(default=True, description="是否向作者发送站内通知")


class WorkflowBanRequest(SQLModel):
    """管理端封禁工作流请求"""

    workflow_id: int = Field(description="工作流业务主键（雪花 int）")
    reason: str = Field(
        min_length=1,
        max_length=500,
        description="封禁原因（必填：会随下架通知发给作者）",
    )
    notify: bool = Field(default=True, description="是否向作者发送站内通知")


class WorkflowUnbanRequest(SQLModel):
    """管理端解除工作流封禁请求"""

    workflow_id: int = Field(description="工作流业务主键（雪花 int）")
    reason: str = Field(
        default="", max_length=500, description="解封说明（可选，会随通知发给作者）"
    )
    notify: bool = Field(default=True, description="是否向作者发送站内通知")


class ContentBanResultResponse(SQLModel):
    """封禁 / 解封结果（动作与工作流共用）"""

    target_type: ContentBanTargetType
    target_id: int = Field(description="资源业务主键（雪花 int）")
    mid: str = Field(default="", description="资源作者 mid")
    name: str = ""
    is_banned: bool
    is_enabled: bool
    is_public: bool
    ban_reason: str = ""
    banned_at: OptionalUnixTime = None
    banned_by: str | None = None
    notified: bool = Field(default=False, description="站内通知是否发送成功")


# endregion


__all__ = [
    "ContentBanTargetType",
    "ActionAdminListRequest",
    "ActionAdminListItemResponse",
    "ActionBanRequest",
    "ActionUnbanRequest",
    "WorkflowBanRequest",
    "WorkflowUnbanRequest",
    "ContentBanResultResponse",
]
