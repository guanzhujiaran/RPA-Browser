"""操作结果模型（动作执行产出的强类型定义）

从 ``action_params`` 拆出。包含：

- 各内置操作的结果模型（``ClickResult`` ~ ``CompositeResult``）与联合类型
  ``AllActionResult``；
- ``BUILTIN_ACTION_RESULT_MAP``：动作类型 → 结果模型的注册表。
"""

from __future__ import annotations

from typing import Any, Type

from pydantic import Field
from sqlmodel import SQLModel

from app.models.database.workflow.resource_record import ResourceProcessStatus


# region 操作结果模型


class ClickResult(SQLModel):
    """点击操作结果"""

    clicked: bool = Field(default=True, description="是否点击成功")


class InputResult(SQLModel):
    """输入操作结果"""

    value_length: int = Field(default=0, description="输入文本长度")
    model_ok: bool = Field(
        default=True,
        description=(
            "编辑器内部模型是否非空（仅在配置 model_locator 时校验）；"
            "默认 true 表示未做模型校验"
        ),
    )
    model_value: str = Field(
        default="",
        description=(
            "编辑器模型值（优先 inputValue 全文，最长 10000 字符；读不到全文时为预览）"
        ),
    )
    model_nodes_count: int = Field(
        default=-1, description="编辑器模型 nodes 集合长度（未读取到时为 -1）"
    )
    model_fallback_used: bool = Field(
        default=False, description="模型为空时是否回退过真实键盘输入"
    )
    model_error: str = Field(
        default="", description="编辑器模型读取/校验失败原因（成功时为空）"
    )


class ScrollResult(SQLModel):
    """滚动操作结果"""

    scrolled: bool = Field(default=True, description="是否滚动成功")


class WaitResult(SQLModel):
    """等待操作结果"""

    element_found: bool = Field(default=True, description="是否等待到了目标元素")


class HoverResult(SQLModel):
    """悬停操作结果"""

    hovered: bool = Field(default=True, description="是否悬停成功")


class GetTextResult(SQLModel):
    """获取元素文本结果（text 在前，保持既有 output_vars 映射不变）"""

    text: str = Field(default="", description="多条文本按 separator 拼接后的内容")
    items: list[str] = Field(
        default_factory=list,
        description="逐条文本列表（按条目读取时一个条目一条），可直接给 random_pick 使用",
    )


class GetWindowResult(SQLModel):
    """获取 window 属性结果"""

    value: str = Field(default="", description="属性的字符串值（property_path 模式）")
    values: dict[str, str] = Field(
        default_factory=dict, description="对象所有字段的非空值（object_name 模式）"
    )


class PressResult(SQLModel):
    """按键操作结果"""

    pressed: bool = Field(default=True, description="是否成功按下按键")


class ElementStateResult(SQLModel):
    """元素状态读取结果（固定单一输出变量 state_value）"""

    state_value: str | int | bool = Field(
        default="",
        description=(
            "读取结果：attribute/input_value 为字符串，count 为整数，visible/enabled 为布尔；"
            "元素不存在且 missing=ignore 时为空串 / 0 / False"
        ),
    )
    state_type: str = Field(
        default="string",
        description="state_value 的实际类型（string/number/boolean），便于下游判断",
    )


class SelectOptionResult(SQLModel):
    """下拉选择结果"""

    selected: list[str] = Field(
        default_factory=list, description="实际选中的选项 value 列表"
    )
    selected_count: int = Field(default=0, description="实际选中的选项数量")


class WaitForResponseResult(SQLModel):
    """等待 HTTP 响应结果"""

    response_status: int = Field(default=0, description="响应状态码")
    response_ok: bool = Field(default=False, description="状态码是否为 2xx")
    response_url: str = Field(default="", description="命中的响应 URL")
    response_text: str = Field(
        default="", description="响应体文本（include_body=true 时提供，超长截断）"
    )
    response_code: int | None = Field(
        default=None,
        description="响应体 JSON 中的业务码 code（可解析时提供，如 -111）",
    )
    response_message: str = Field(
        default="", description="响应体 JSON 中的 message（可解析时提供）"
    )


class WaitForUrlResult(SQLModel):
    """等待 URL 结果"""

    matched_url: str = Field(default="", description="命中后的当前页面 URL")


class NavigateResult(SQLModel):
    """导航操作结果"""

    status: int = Field(
        default=0,
        description=(
            "HTTP 状态码；0 表示本次导航没有可读取的 HTTP 响应"
            "（mode=reload/back/forward 属于复用当前历史，一律为 0）"
        ),
    )


class NewPageResult(SQLModel):
    """新建页面操作结果"""

    page_created: bool = Field(default=False, description="页面是否创建成功")
    page_count: int = Field(default=0, description="当前页面数")
    page_index: int | None = Field(
        default=None, description="新页面索引（0 基，与页面列表一致）"
    )
    status: int | None = Field(default=None, description="HTTP 状态码")


class SwitchPageResult(SQLModel):
    """切换（激活）页面操作结果"""

    page_index: int = Field(default=0, description="已激活的页面索引（0 基）")
    url: str = Field(default="", description="目标页面 URL")
    title: str = Field(default="", description="目标页面标题")


class ScreenshotResult(SQLModel):
    """截图操作结果"""

    format: str = Field(default="png", description="截图格式")
    size: int = Field(default=0, description="图片大小(字节)")
    base64: str = Field(default="", description="Base64 编码的图片数据")
    omitted: bool = Field(
        default=False,
        description="base64 是否因超出内联上限而未返回（此时仅有 size）",
    )


class LLMResult(SQLModel):
    """LLM 操作结果"""

    content: str = Field(default="", description="回复文本内容")
    role: str = Field(default="assistant", description="角色")
    model: str = Field(default="", description="实际使用的模型名称")
    usage: dict = Field(default_factory=dict, description="token 使用量")
    # 结构化输出
    is_structured: bool = Field(default=False, description="是否为结构化输出模式")
    fallback_used: bool = Field(
        default=False, description="是否因主模型失败而回退到了备用模型"
    )
    structured_data: dict | None = Field(
        default=None, description="结构化输出数据（response_schema 提供时有效）"
    )


class FetchExternalDataResult(SQLModel):
    """获取外部数据操作结果"""

    status_code: int = Field(default=0, description="HTTP 状态码")
    data: Any | None = Field(
        default=None,
        description="响应数据（JSON 解析后的字典/列表，无法解析时为 None）",
    )
    text: str = Field(default="", description="响应文本（原始字符串）")
    headers: dict[str, str] = Field(
        default_factory=dict, description="响应头（键值对）"
    )
    url: str = Field(default="", description="最终请求 URL（可能经过重定向）")
    elapsed: float = Field(default=0.0, description="请求耗时（秒）")
    is_json: bool = Field(default=False, description="响应体是否为 JSON 格式")


class MarkResourceResultResult(SQLModel):
    """记录资源处理结果操作结果"""

    recorded: bool = Field(default=True, description="是否已写入记录")
    resource_type: str = Field(default="", description="资源类型")
    resource_id: str = Field(default="", description="资源主ID")
    success: bool = Field(default=True, description="记录的处理结果")
    status: ResourceProcessStatus = Field(
        default=ResourceProcessStatus.SUCCESS, description="写入的记录状态"
    )
    process_count: int = Field(
        default=0, description="写入后该资源的累计处理次数"
    )


class RandomPickResult(SQLModel):
    """随机取值操作结果"""

    value: str = Field(default="", description="随机选中的元素（统一转字符串）")
    index: int = Field(default=-1, description="选中元素在列表中的下标")
    total: int = Field(default=0, description="列表长度")


class PrintResult(SQLModel):
    """打印操作结果"""

    message: str = Field(default="", description="打印的内容")
    notified: bool = Field(default=False, description="是否同时投递了通知")


class NotifyResult(SQLModel):
    """通知操作结果"""

    deduped: bool = Field(default=False, description="是否因去重被跳过")
    inbox_sent: bool = Field(default=False, description="站内系统通知是否投递成功")
    push_sent: bool = Field(default=False, description="外部推送是否投递成功")


class ShuffleListResult(SQLModel):
    """打乱列表操作结果"""

    total: int = Field(default=0, description="打乱后的列表长度")


class SortListResult(SQLModel):
    """列表排序操作结果"""

    total: int = Field(default=0, description="排序后的列表长度")


class PickLineResult(SQLModel):
    """按行随机取值操作结果"""

    value: str = Field(default="", description="随机选中的一行文本")
    total: int = Field(default=0, description="切分并过滤空行后的行数")


class LoopResult(SQLModel):
    """循环操作结果"""
    iterations: int = Field(default=0, description="迭代次数")
    total_results: int = Field(default=0, description="总结果数")
    details: list[dict] = Field(default_factory=list, description="详细结果")
    results: list[dict] = Field(default_factory=list, description="结果列表")
    message: str | None = Field(default=None, description="提示消息")
    was_broken: bool = Field(
        default=False, description="是否由 break_condition 触发中断"
    )
    was_continued: bool = Field(
        default=False, description="是否由 continue_condition 触发跳过"
    )


class IfElseResult(SQLModel):
    """条件分支操作结果"""

    branch_taken: str = Field(default="", description="执行的分支")
    results: list[dict] = Field(default_factory=list, description="分支结果")
    branch: str = Field(default="", description="分支名称")
    executed: bool = Field(default=False, description="是否已执行")
    message: str | None = Field(default=None, description="提示消息")


class CompositeResult(SQLModel):
    """复合操作结果"""

    total_steps: int = Field(default=0, description="总步骤数")
    success_count: int = Field(default=0, description="成功步骤数")
    results: list[dict] = Field(default_factory=list, description="各步骤结果")


AllActionResult = (
    ClickResult
    | InputResult
    | ScrollResult
    | WaitResult
    | HoverResult
    | GetTextResult
    | GetWindowResult
    | NavigateResult
    | NewPageResult
    | SwitchPageResult
    | ScreenshotResult
    | LLMResult
    | FetchExternalDataResult
    | MarkResourceResultResult
    | RandomPickResult
    | PrintResult
    | ShuffleListResult
    | SortListResult
    | PickLineResult
    | NotifyResult
    | LoopResult
    | IfElseResult
    | CompositeResult
    | PressResult
    | ElementStateResult
    | SelectOptionResult
    | WaitForResponseResult
    | WaitForUrlResult
)

# endregion

# 动作类型 → 结果模型注册表。key 为 BuiltinActionType 成员的 value 字符串
# （StrEnum 与其 value 哈希相等，枚举查询等价命中）；不用枚举作 key 的原因
# 同 action_param_models：避免与 builtin_action_types 形成循环导入。
BUILTIN_ACTION_RESULT_MAP: dict[str, Type[AllActionResult]] = {
    "click": ClickResult,
    "input": InputResult,
    "scroll": ScrollResult,
    "wait": WaitResult,
    "hover": HoverResult,
    "get_text": GetTextResult,
    "get_window": GetWindowResult,
    "navigate": NavigateResult,
    "new_page": NewPageResult,
    "switch_page": SwitchPageResult,
    "screenshot": ScreenshotResult,
    "llm": LLMResult,
    "fetch_external_data": FetchExternalDataResult,
    "mark_resource_result": MarkResourceResultResult,
    "random_pick": RandomPickResult,
    "print": PrintResult,
    "shuffle_list": ShuffleListResult,
    "sort_list": SortListResult,
    "pick_line": PickLineResult,
    "notify": NotifyResult,
    "loop": LoopResult,
    "if_else": IfElseResult,
    "composite": CompositeResult,
    "press": PressResult,
    "element_state": ElementStateResult,
    "select_option": SelectOptionResult,
    "wait_for_response": WaitForResponseResult,
    "wait_for_url": WaitForUrlResult,
}
