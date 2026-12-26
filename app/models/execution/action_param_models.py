"""操作参数模型（动作入参的强类型定义）

从 ``action_params`` 拆出。包含：

- 参数基类：``BaseActionParams`` / ``ElementTargetParams`` / ``ElementActionParams`` /
  ``MouseActionParams``（类级 ClassVar 声明变量契约，见 ``variable_specs``）；
- 元素定位器：``LocatorSpec``（策略 / 多命中选择 / 作用域 / 定位即等待）；
- 各内置操作的参数模型（``ClickParams`` ~ ``CompositeParams``）与联合类型
  ``AllActionParams``；
- ``BUILTIN_ACTION_PARAMS_MAP``：动作类型 → 参数模型的注册表。
"""

from __future__ import annotations

import ast
import json
import re
from typing import Any, ClassVar, Literal, Type

from pydantic import Field, field_validator, model_validator
from sqlmodel import SQLModel

from bili_common.models.notify import NotifyLevelEnum
from bili_common.models.push import PushChannelConfig

from app.models.database.workflow.resource_record import ResourceProcessStatus
from app.models.execution.condition_models import ConditionRule
from app.models.execution.enums import (
    ElementStateEnum,
    ElementStateKindEnum,
    FrameStallPolicyEnum,
    HttpBodyTypeEnum,
    HttpMethodEnum,
    KeyboardModifierEnum,
    LocatorPickEnum,
    LocatorStrategyEnum,
    MissingPolicyEnum,
    MouseButtonEnum,
    NavigateModeEnum,
    ScreenshotTypeEnum,
    SelectOptionByEnum,
    UrlPatternTypeEnum,
    WaitMatchEnum,
    WaitUntilEnum,
)
from app.models.execution.rpc_method_params import (
    GetAllLotteryRpcParams,
    GetChargeLotteryRpcParams,
    GetOfficialLotteryRpcParams,
    GetOthersLotDynListRpcParams,
    GetReserveLotteryRpcParams,
    GetTopicLotteryRpcParams,
)
from app.models.execution.system_services import RpcMethodName
from app.models.execution.variable_specs import VariableSpec

# 安全字段路径：点分隔标识符 + 数字索引方括号，禁止函数调用/运算符
_SAFE_DOTTED_PATH_RE = re.compile(
    r"[a-zA-Z_$][\w$]*((\.[a-zA-Z_$][\w$]*)|(\[\d+\]))*"
)


# region 操作参数


class Position(SQLModel):
    """坐标位置模型"""

    x: float = Field(description="X 坐标（像素）")
    y: float = Field(description="Y 坐标（像素）")


class ActionLogOption(SQLModel):
    """操作日志采集选项（通用参数，可挂在任意操作的 BaseActionParams 上）

    用户在执行参数中携带 log 字段即可声明该次执行的日志采集策略；
    自定义操作（ca_xxx）也可由其 CompositeActionModel 的 log_* 字段映射而来。
    """

    enabled: bool = Field(default=False, description="是否采集该操作的执行日志")
    debug: bool = Field(
        default=False,
        description=(
            "调试模式（用户级开关，见调度外壳计划书 §9.8）：强制全量采集——"
            "入参/结果/变量全记、成功也记、payload 不截断；"
            "由 action_logger._normalize_debug 归一化，保留期与普通日志一致"
        ),
    )
    record_params: bool = Field(default=True, description="是否记录变量替换后的入参")
    record_result: bool = Field(default=True, description="是否记录执行返回结果")
    record_variables: bool = Field(default=False, description="是否记录变量池快照")
    record_page_snapshot: bool = Field(
        default=False,
        description=(
            "是否记录报错时的页面关键元素快照（可交互元素的 tag/selector/文本摘要，"
            "站点无关）。仅在执行失败时采集，配合 only_on_error 排查「选择器未命中、"
            "验证码/弹窗状态」等页面态问题；体积受 max_payload_length 截断。"
        ),
    )
    only_on_error: bool = Field(default=False, description="仅在执行失败时记录")
    max_payload_length: int = Field(
        default=4000,
        description="params/result/variables 序列化后最大字符数，超出则截断；0 表示不限制",
    )
    retention_days: int = Field(default=30, description="日志保留天数，0 表示永久保留")


class BaseActionParams(SQLModel):
    """操作参数基类 - 所有操作参数模型继承此类

    变量契约（类级 ClassVar 声明，不进 model_json_schema、不参与 params 序列化）：
    - input_variables：动作运行时消费的 {{变量}} 清单（缺失会触发 TemplateResolveError）
    - output_variables：动作执行产出的变量槽位清单（对应 Result 模型字段）
    子类按需覆盖；未声明时由 compute_action_variable_contract 做 {{...}} 模板扫描兜底。
    """

    timeout: float = Field(
        default=30000,
        ge=0,
        le=300000,
        description="最大等待时间（毫秒），默认为 30000。传入 0 禁用超时",
    )
    log: ActionLogOption | None = Field(
        default=None,
        description="操作日志采集选项；为空时按 action 自有配置或服务端兜底决定",
    )

    #: 页面别名：指定该步骤在哪个页面执行（open_page 创建）；空 = 默认页 main
    page: str | None = Field(
        default=None,
        max_length=64,
        description=(
            "页面别名：指定该步骤在哪个页面执行（由 open_page 创建）；"
            "为空时使用默认页面 main"
        ),
    )

    input_variables: ClassVar[list[VariableSpec]] = []
    output_variables: ClassVar[list[VariableSpec]] = []


class LocatorSpec(SQLModel):
    """元素定位器（站点无关的通用定位描述）

    取代历史上的裸 ``selector: str``：一条 ``selector`` 只能表达「CSS 字符串」，
    真实动态页需要策略（text/role/testid）、多命中选择、定位即等待、父元素/iframe
    作用域。这里只描述**机制**，具体选择器取值仍然由动作 JSON 提供。

    典型用法::

        {"locator": {"value": ".side-toolbar__action.like", "pick": "first"}}
        {"locator": {"strategy": "text", "value": "关注", "exact": true}}
        {"locator": {"value": ".dyn-card", "pick": "nth", "nth": 2}}
        {"locator": {"value": "#pub button", "within": "bili-comments"}}
    """

    strategy: LocatorStrategyEnum = Field(
        default=LocatorStrategyEnum.CSS,
        description="定位策略：css/text/role/testid/label/placeholder/xpath",
    )
    value: str = Field(
        default="",
        max_length=500,
        description=(
            "定位取值：css 选择器 / 可见文本 / role 名 / xpath 表达式等，"
            "语义由 strategy 决定；支持 {{变量}} 模板"
        ),
    )
    exact: bool = Field(
        default=False,
        description="text/label/placeholder 是否精确匹配（默认包含匹配）",
    )
    has_text: str | None = Field(
        default=None,
        max_length=500,
        description="二次过滤：只保留内部包含该文本的命中元素（对应 locator.filter）",
    )
    pick: LocatorPickEnum | None = Field(
        default=None,
        description=(
            "多命中时的取值策略：strict/first/last/nth/all。"
            "留空按动作语义取默认值（单元素动作=strict，读取类动作=all）"
        ),
    )
    nth: int | None = Field(
        default=None,
        ge=0,
        le=1000,
        description="pick=nth 时取第几个命中元素（从 0 开始）",
    )
    state: ElementStateEnum = Field(
        default=ElementStateEnum.ATTACHED,
        description=(
            "定位前等待元素达到的状态（attached/visible/hidden/detached）。"
            "默认 attached：只等元素进 DOM，可操作性交给 Playwright 自动等待"
        ),
    )
    timeout_ms: float | None = Field(
        default=None,
        ge=0,
        le=300000,
        description="定位等待超时（毫秒）；留空沿用动作自身的 timeout",
    )
    within: str | None = Field(
        default=None,
        max_length=500,
        description=(
            "父元素限定（CSS）：先用该 CSS 找到父元素，再在其内部定位。"
            "用于「第 N 个条目内部」这类需要作用域的场景"
        ),
    )
    frame: str | None = Field(
        default=None,
        max_length=500,
        description="iframe 定位（CSS）：先进入该 iframe，再在其内部定位元素",
    )

    @model_validator(mode="after")
    def check_pick_nth(self) -> "LocatorSpec":
        """pick=nth 必须给出下标；其余策略忽略 nth，避免静默无效。"""
        if self.pick is LocatorPickEnum.NTH and self.nth is None:
            raise ValueError("pick=nth 时必须提供 nth（从 0 开始的下标）")
        return self


class ElementTargetParams(BaseActionParams):
    """带定位器的操作参数基类（定位器 + 候选优先级链）

    - ``locator``：主定位器；
    - ``fallbacks``：候选优先级链（主定位器 0 命中时依次尝试），表达
      「同一语义在不同页面结构下的多种写法」，**不是** CSS 逗号（逗号是并集语义，
      多命中会直接踩严格模式）。
    """

    locator: LocatorSpec | None = Field(
        default=None, description="元素定位器（定位策略/多命中选择/作用域/等待）"
    )
    fallbacks: list[LocatorSpec] = Field(
        default_factory=list,
        max_length=10,
        description="候选定位器优先级链：主定位器 0 命中时按顺序尝试",
    )

    @model_validator(mode="before")
    @classmethod
    def migrate_legacy_selector(cls, data: Any) -> Any:
        """把历史 ``{"selector": "..."}`` 入参就地转成 ``{"locator": {"value": ...}}``。

        JSON / 数据库已迁移到新结构，这里保留一层容错：老动作 JSON、老日志回放、
        外部调用方仍按 selector 传参时不会静默变成「没有定位器」。
        """
        if not isinstance(data, dict):
            return data
        if "selector" not in data:
            return data
        raw = data.get("selector")
        legacy = raw.strip() if isinstance(raw, str) else ""
        merged = {k: v for k, v in data.items() if k != "selector"}
        if legacy and not merged.get("locator"):
            merged["locator"] = {"value": legacy}
        return merged

    @model_validator(mode="after")
    def normalize_empty_locator(self) -> "ElementTargetParams":
        """``locator.value`` 为空的定位器等价于「没有定位器」。

        参数表单会为嵌套对象预填 ``{"value": ""}``（用户还没填选择器），
        这类空壳必须归一成 ``None``：否则 press / input / scroll 的
        「无定位器」分支（发给当前焦点、滚整个页面）会被一个空壳挡住。
        """
        if self.locator is not None and not self.locator.value.strip():
            self.locator = None
        return self


class ElementActionParams(ElementTargetParams):
    """必须操作到元素的动作参数（在定位器之外声明「元素缺失」语义）"""

    missing: MissingPolicyEnum = Field(
        default=MissingPolicyEnum.FAIL,
        description="所有候选定位器都没命中时：fail=失败（默认），ignore=按跳过处理",
    )


class MouseActionParams(ElementActionParams):
    """鼠标操作参数基类"""

    position: Position | None = Field(
        default=None, description="相对于元素 padding box 左上角的坐标位置"
    )
    modifiers: list[KeyboardModifierEnum] | None = Field(
        default=None, description="要按下的修饰键 (Alt/Control/Meta/Shift)"
    )
    force: bool = Field(default=False, description="是否绕过可操作性检查，默认为 false")

    @field_validator("position", mode="before")
    @classmethod
    def normalize_position(cls, v: Any) -> Any:
        """将 {"x": null, "y": null} 形式的空坐标转为 None，
        避免 Pydantic 构造 Position(x=None, y=None) 时因 float 不可为 None 而验证失败。"""
        if isinstance(v, dict) and v.get("x") is None and v.get("y") is None:
            return None
        return v


class ClickParams(MouseActionParams):
    """点击操作参数 - 对应 locator.click()"""

    button: MouseButtonEnum = Field(
        default=MouseButtonEnum.LEFT,
        description="要按下的鼠标按钮 (left/right/middle)，默认为 left",
    )
    click_count: int = Field(
        default=1, ge=1, le=3, description="点击次数，默认为 1。参见 UIEvent.detail"
    )
    delay: float = Field(
        default=0,
        ge=0,
        le=10000,
        description="mousedown 和 mouseup 之间等待的时间（毫秒），默认为 0",
    )
    trial: bool = Field(
        default=False, description="仅执行可操作性检查而不执行实际操作，默认为 false"
    )

    # ── 可操作性与耗时护栏（站点无关的通用机制，见 click_guard）──
    actionability_check: bool = Field(
        default=True,
        description=(
            "点击前用**不等待**的即时探测校验元素 visible + enabled，未满足直接判失败"
            "并给出可诊断原因（不做任何等待，避免元素本来就不存在时按超时空转）。"
            "force=true 时本项被忽略（force 语义就是跳过可操作性检查）"
        ),
    )
    frame_stall_policy: FrameStallPolicyEnum = Field(
        default=FrameStallPolicyEnum.FORCE,
        description=(
            "点击前探测到「页面未产帧」（rAF 不推进）时的策略："
            "force=跳过 actionability（rAF 无关）直接点并记 page_frame_stalled 告警；"
            "fail=直接判失败；ignore=不做帧探测"
        ),
    )
    frame_probe_window_ms: float = Field(
        default=300,
        ge=0,
        le=5000,
        description=(
            "帧探测窗口（毫秒）：窗口内 requestAnimationFrame 一次都没触发即判定未产帧；"
            "0 表示关闭帧探测"
        ),
    )
    frame_probe_ttl_seconds: float = Field(
        default=30,
        ge=0,
        le=3600,
        description=(
            "帧探测结果在**同一页面**上的有效期（秒）：一个 TTL 窗口内只探测一次，"
            "避免给每次快点击都加探测开销"
        ),
    )
    dispatch_event: bool = Field(
        default=False,
        description=(
            "坐标点击没有产生 click 事件（mousedown 与 mouseup 落在不同元素上，"
            "常见原因：点击瞬间页面懒加载重排）时，改用 "
            "locator.dispatch_event('click') 直接派发事件兜底：不带坐标、免疫重排。"
            "只在**没有 click 事件**时兜底，不会重复提交；默认 false"
        ),
    )


class InputParams(ElementActionParams):
    """输入操作参数 - 对应 locator.fill()

    ``locator`` 留空时**默认禁止**向当前焦点键入（page.keyboard.type）：
    页面存在 fixed header / 弹层或被遮挡时，按键会落到错误元素（历史事故：
    评论文本被输入到 B 站 header 搜索框）。确需全局键入时必须显式开启
    ``allow_keyboard_without_locator``。
    """

    value: str = Field(max_length=10000, description="要输入的文本内容")
    force: bool = Field(default=False, description="是否绕过可操作性检查，默认为 false")
    trim: bool = Field(
        default=False,
        description=(
            "输入前是否去除文本首尾空白（含换行/制表符）。"
            "用于评论、搜索词等「首尾空白无意义」的场景："
            "部分站点（如 B 站评论框）在文本以换行开头时会判定内容为空并拒绝提交，"
            "因此需要先规范化再输入。默认 false（保持旧行为）"
        ),
    )
    allow_keyboard_without_locator: bool = Field(
        default=False,
        description=(
            "没有 locator 时是否允许退化为 page.keyboard.type（向当前焦点键入）。"
            "默认 false：禁止无定位器的键盘输入，避免 fixed header 遮挡 / 页面重排时"
            "按键落到搜索框等错误元素。仅当动作明确需要给当前焦点输入时才置 true"
        ),
    )
    model_locator: LocatorSpec | None = Field(
        default=None,
        description=(
            "编辑器组件宿主定位器（可选）：输入后读取该元素上的内部模型属性，"
            "确认编辑器真的接收了内容。典型场景：fill 已把文本写进 DOM，但自定义"
            "编辑器（Web Component / 富文本）的内部模型仍为空，点击发布会被静默吞掉。"
            "留空则不校验内部模型。"
        ),
    )
    model_properties: list[str] = Field(
        default_factory=lambda: ["inputValue", "nodes"],
        max_length=10,
        description=(
            "编辑器内部模型属性名列表：优先按 inputValue 判定非空（字符串看长度），"
            "没有该属性时任一属性非空即视为模型非空（数组 / NodeList 看 length）。"
            "默认 inputValue / nodes"
        ),
    )
    model_fallback: bool = Field(
        default=True,
        description=(
            "内部模型为空时是否回退为真实键盘输入（清空后 press_sequentially）"
            "并重新校验。仅在配置 model_locator 时生效"
        ),
    )
    model_fallback_delay_ms: float = Field(
        default=10,
        ge=0,
        le=1000,
        description="回退键盘输入的逐字符间隔（毫秒），默认 10ms",
    )
    model_match_value: bool = Field(
        default=True,
        description=(
            "是否要求编辑器模型全文与输入 value 等价（去掉空白 / 换行 / 零宽字符后相等），"
            "而不只是「模型非空」。默认 true：模型里残留旧文本时原先的「非空」校验"
            "会误报成功，导致点击发布后被组件静默吞掉。模型只提供 nodes、读不到全文时"
            "自动退化为非空校验"
        ),
    )

    @model_validator(mode="after")
    def check_model_properties(self) -> "InputParams":
        """模型属性名必须是非空字符串，避免静默读不到任何东西。"""
        if any(not str(name).strip() for name in self.model_properties):
            raise ValueError("model_properties 中不允许出现空字符串")
        return self

    output_variables: ClassVar[list[VariableSpec]] = [
        VariableSpec(name="value_length", type="number", description="输入文本长度"),
        VariableSpec(
            name="model_ok",
            type="boolean",
            description=(
                "编辑器内部模型是否通过校验：非空且（能读到全文时）与输入 value 等价；"
                "未配置 model_locator 时恒为 true"
            ),
        ),
        VariableSpec(name="model_value", description="编辑器模型值预览（如 inputValue 前缀）"),
        VariableSpec(
            name="model_nodes_count", type="number", description="编辑器 nodes 集合长度"
        ),
        VariableSpec(
            name="model_fallback_used",
            type="boolean",
            description="内部模型为空时是否回退过真实键盘输入",
        ),
        VariableSpec(name="model_error", description="模型读取/校验失败原因"),
    ]


class NavigateParams(BaseActionParams):
    """导航操作参数

    ``mode`` 决定导航方式（见 ``NavigateModeEnum``）：

    - ``goto``：跳转到 ``url``，``url`` 必填，``wait_until`` 生效；
    - ``reload`` / ``back`` / ``forward``：复用当前页面的历史记录，``url`` 与
      ``wait_until`` 都会被忽略（Playwright 对应接口不接受它们）。

    历史 JSON 只写 ``url`` 时等价于 ``mode=goto``，校验与行为均保持不变。
    """

    mode: NavigateModeEnum = Field(
        default=NavigateModeEnum.GOTO,
        description="导航方式：goto=跳转 url；reload=刷新；back=后退；forward=前进",
    )
    url: str | None = Field(
        default=None,
        max_length=2048,
        description="要导航到的 URL 地址（仅 mode=goto 必填，其余模式忽略）",
    )
    wait_until: WaitUntilEnum = Field(
        default=WaitUntilEnum.LOAD, description="导航成功前的等待条件（仅 mode=goto 生效）"
    )
    timeout: float = Field(
        default=30000, ge=1000, le=300000, description="导航操作的超时时间（毫秒）"
    )

    @model_validator(mode="after")
    def check_url_required_for_goto(self) -> "NavigateParams":
        """mode=goto 时必须提供非空 url；其余模式不校验（url 会被忽略）。"""
        if self.mode is NavigateModeEnum.GOTO and not (self.url or "").strip():
            raise ValueError("mode=goto 时必须提供 url")
        return self


class NewPageParams(BaseActionParams):
    """新建页面操作参数"""

    url: str | None = Field(
        default=None, max_length=2048, description="新页面的初始 URL"
    )
    wait_until: WaitUntilEnum = Field(
        default=WaitUntilEnum.LOAD, description="导航等待条件（仅在提供 url 时生效）"
    )
    timeout: float = Field(
        default=30000,
        ge=1000,
        le=300000,
        description="导航超时时间（仅在提供 url 时生效）",
    )


class ScrollParams(ElementTargetParams):
    """滚动操作参数

    三种用法（见 ``docs/内置滚动动作参数扩展计划书.md``）：

    - **滚轮模式**：提供 ``x`` / ``y``（任一非 None）→ 分 ``steps`` 次调用
      ``page.mouse.wheel``，与站点无关，会正常触发懒加载 / IntersectionObserver；
    - **元素模式**：提供 ``locator`` → ``locator.scroll_into_view_if_needed()``
      （语义是「把该元素滚进视野」，多命中时按 ``first`` 处理）；
    - **兜底模式**：都不提供 → ``window.scrollTo(0, 0)``（滚回顶部，历史行为）。

    滚轮模式优先于 locator。
    """

    x: int | None = Field(
        default=None,
        ge=-100000,
        le=100000,
        description="水平滚动像素（正数向右）；提供 x/y 时走滚轮相对滚动，忽略 locator",
    )
    y: int | None = Field(
        default=None,
        ge=-100000,
        le=100000,
        description="垂直滚动像素（正数向下）；提供 x/y 时走滚轮相对滚动，忽略 locator",
    )
    steps: int = Field(
        default=1,
        ge=1,
        le=20,
        description="分几步滚完（1=一次到位）；多步+间隔更接近真人，逐步触发懒加载",
    )
    interval_ms: int = Field(
        default=200,
        ge=0,
        le=5000,
        description="滚轮模式下每步之间的间隔（毫秒）",
    )


class WaitParams(ElementTargetParams):
    """等待操作参数

    语义是「定位器命中一批元素，其中是否已有满足 `state` 的」：
    - `match` 缺省时，`visible`/`attached` 按 `any`（任一出现即满足），
      `hidden`/`detached` 按 `all`（全部消失才算消失）；
    - 定位器命中多个元素（如一条评论一个自定义元素）不会因 Playwright 严格模式报错，
      而是按上述范围等待；
    - 提供 `fallbacks` 时，「任一候选满足即返回」（出现类）/「所有候选都满足」（消失类）。

    注意：等待的目标状态是本模型的 `state`；``locator.state`` 在这里不参与定位前等待，
    避免「等什么状态」出现两个口径。
    """

    state: ElementStateEnum = Field(
        default=ElementStateEnum.VISIBLE,
        description="等待的元素状态 (visible/hidden/attached/detached)",
    )
    match: WaitMatchEnum | None = Field(
        default=None,
        description=(
            "多元素匹配范围：any=任一满足即返回，all=全部满足才返回；"
            "缺省时 visible/attached 按 any，hidden/detached 按 all"
        ),
    )


class HoverParams(MouseActionParams):
    """悬停操作参数 - 对应 locator.hover()"""

    pass


# region 键盘 / 元素状态 / 下拉 / URL 与响应级等待（第一批 + 第二批内置动作）
# 这些参数模型只描述「机制」（按键、读状态、选择、等待），站点差异一律由动作 JSON 表达。


class PressParams(ElementActionParams):
    """按键操作参数 - 对应 locator.press() 或 page.keyboard.press()

    ``locator`` 为空时把按键发给当前页面焦点（全局按键）；提供时先由 Playwright
    聚焦该元素再按键（``Locator.press`` 内部会聚焦，因此「先 focus 再按」是一步）。
    """


    key: str = Field(
        min_length=1,
        max_length=50,
        description=(
            "按键名，Playwright 语法：单键（Enter / Escape / Tab / ArrowDown）"
            "或组合键（Control+A / Shift+Enter）"
        ),
    )
    modifiers: list[KeyboardModifierEnum] | None = Field(
        default=None, description="要按下的修饰键 (Alt/Control/Meta/Shift)，与 key 组合使用"
    )

    output_variables: ClassVar[list[VariableSpec]] = [
        VariableSpec(name="pressed", type="boolean", description="是否成功按下按键"),
    ]


class ElementStateParams(ElementTargetParams):
    """元素状态读取参数（探针动作）

    ``kind`` 用枚举分流，输出固定为单个变量 ``state_value``：

    - ``attribute`` → str（取不到属性时为空串），需同时提供 ``attribute``；
    - ``input_value`` → str；
    - ``count`` → int；
    - ``visible`` / ``enabled`` → bool。

    ``missing`` 决定元素不存在时的语义：``ignore``（默认）按空值成功返回，
    便于当探针反复读取；``fail`` 直接失败，交由 retry / on_error 接管。

    ``timeout`` 是「等待元素出现（attached）」的最大时间，``0`` 表示不等待、
    立即读取（探针模式的常用取值）。
    """

    kind: ElementStateKindEnum = Field(
        default=ElementStateKindEnum.VISIBLE,
        description="读取类型：attribute/count/visible/enabled/input_value",
    )
    attribute: str = Field(
        default="",
        max_length=200,
        description="要读取的 HTML 属性名（仅在 kind=attribute 时必填）",
    )
    missing: MissingPolicyEnum = Field(
        default=MissingPolicyEnum.IGNORE,
        description="元素不存在时：ignore=按空值成功返回（默认），fail=直接失败",
    )
    timeout: float = Field(
        default=0,
        ge=0,
        le=300000,
        description=(
            "等待元素出现（attached）的最大时间（毫秒）；"
            "0=不等待立即读取（默认，探针模式）"
        ),
    )

    @model_validator(mode="after")
    def check_attribute_required(self) -> "ElementStateParams":
        """kind=attribute 时必须提供属性名，否则读不到任何有意义的值。"""
        if self.kind is ElementStateKindEnum.ATTRIBUTE and not self.attribute.strip():
            raise ValueError("kind=attribute 时必须提供 attribute")
        return self

    output_variables: ClassVar[list[VariableSpec]] = [
        VariableSpec(
            name="state_value",
            description=(
                "读取结果：attribute/input_value 为字符串，count 为整数，"
                "visible/enabled 为布尔；元素不存在且 missing=ignore 时为空值"
            ),
        ),
    ]


class SelectOptionParams(ElementActionParams):
    """原生下拉选择参数 - 对应 locator.select_option()

    ``by`` 决定 ``values`` 的解释方式：value / label / index。
    只支持原生 ``<select>``；自定义下拉（div 模拟）应使用 click 动作。
    """

    by: SelectOptionByEnum = Field(
        default=SelectOptionByEnum.VALUE,
        description="values 的解释方式：value=选项值，label=显示文本，index=从 0 开始的下标",
    )
    values: list[str] = Field(
        min_length=1,
        max_length=50,
        description="要选中的目标列表，至少 1 个；多个时按多选下拉处理",
    )

    @field_validator("values")
    @classmethod
    def check_values_not_blank(cls, v: list[str]) -> list[str]:
        """空串/纯空白没有任何选择意义，提前拦掉，避免 Playwright 报错难以定位。"""
        if any(not str(item).strip() for item in v):
            raise ValueError("values 中不允许出现空字符串")
        return v

    output_variables: ClassVar[list[VariableSpec]] = [
        VariableSpec(name="selected", type="array", description="实际选中的选项 value 列表"),
        VariableSpec(name="selected_count", type="number", description="实际选中的选项数量"),
    ]


class WaitForResponseParams(BaseActionParams):
    """等待 HTTP 响应参数 - 对应 page.expect_response()

    ⚠️ 与 ``wait`` 的语义**相反**：这里超时即**失败**（等不到响应说明请求没发出/没回来，
    继续往下走只会拿到过期状态），由 on_error / retry 接管。

    匹配口径：URL（glob 或 regex）命中即返回，**先命中先返回**；同一 URL 的多次请求
    （轮询、重试）无法区分先后，需要更精确时应把 ``url_pattern`` 写得更窄。

    **必须优先使用 ``trigger_locator``**：Playwright 的响应监听只对「注册之后到达」的
    响应生效，而 ``click`` 本身是重的（要等元素可点、滚动稳定、动画结束，实测动辄 2~3s），
    请求往往在 ``click`` 返回前就已回包。若把「点击」与「等响应」拆成两个步骤，
    监听注册时响应早已过去，只会等满 timeout。为此本动作支持在**等待窗口内**执行一次
    点击：先注册监听，再点 ``trigger_locator``，最后等响应，从根上消除这个竞态。

    ``trigger_locator`` 留空时退化为「纯等待」（兼容旧用法），只适用于请求由
    **其它异步来源**触发（如页面轮询、定时刷新）的场景。
    """

    url_pattern: str = Field(
        min_length=1,
        max_length=2048,
        description="响应 URL 的匹配式：glob 通配符或正则（由 pattern_type 决定）",
    )
    pattern_type: UrlPatternTypeEnum = Field(
        default=UrlPatternTypeEnum.GLOB, description="匹配方式：glob=通配符，regex=正则"
    )
    method: HttpMethodEnum | None = Field(
        default=None,
        description="只接受该 HTTP 方法的响应；为空时不限制方法",
    )
    include_body: bool = Field(
        default=False,
        description="是否读取响应体文本（默认不读，避免大响应拖慢与内存占用）",
    )
    trigger_locator: LocatorSpec | None = Field(
        default=None,
        description=(
            "在等待窗口内先点击的元素定位器（推荐：与等待合成一步，避免点击耗时"
            "吞掉响应导致监听注册过晚）；留空则只等待、不触发"
        ),
    )
    trigger_timeout: float = Field(
        default=15000,
        ge=1000,
        le=300000,
        description="trigger_locator 点击操作的超时时间（毫秒），仅在提供定位器时生效",
    )
    trigger_retries: int = Field(
        default=0,
        ge=0,
        le=5,
        description=(
            "触发点击后等不到匹配响应时的重试次数（默认 0=不重试）。"
            "每次重试都会**重新注册监听并再次点击** trigger_locator，"
            "用于覆盖「首次点击被页面吞掉 / 前端状态竞态导致没发请求」的偶发情况。"
            "注意：若站点允许重复提交同一操作，重试可能产生重复副作用，需由动作 JSON 显式开启"
        ),
    )
    trigger_retry_interval: float = Field(
        default=500,
        ge=0,
        le=30000,
        description="两次触发重试之间的等待（毫秒），仅 trigger_retries>0 时生效",
    )
    trigger_frame_stall_policy: FrameStallPolicyEnum = Field(
        default=FrameStallPolicyEnum.FORCE,
        description=(
            "触发点击迟迟不返回且确认「页面未产帧」时的策略，"
            "语义与 click 动作的 frame_stall_policy 一致"
        ),
    )
    trigger_dispatch_event: bool = Field(
        default=False,
        description=(
            "触发点击没有产生 click 事件（mousedown/mouseup 落在不同元素上）时，"
            "改用 locator.dispatch_event('click') 派发事件兜底，语义与 click 动作的 "
            "dispatch_event 一致。无坐标、免疫点击瞬间的布局重排；只在没有 click "
            "事件时兜底，不会重复提交"
        ),
    )
    trigger_model_locator: LocatorSpec | None = Field(
        default=None,
        description=(
            "触发点击前校验的编辑器组件宿主定位器（可选）：读取该元素上的内部模型"
            "属性，模型为空时直接判失败（editor_model_empty）且**不点击**，"
            "避免「DOM 有文本、编辑器模型为空」时发布被静默吞掉"
        ),
    )
    trigger_model_properties: list[str] = Field(
        default_factory=lambda: ["inputValue", "nodes"],
        max_length=10,
        description=(
            "触发前校验的编辑器模型属性名列表：优先按 inputValue 判定非空，"
            "没有该属性时任一属性非空即视为模型非空。默认 inputValue / nodes"
        ),
    )
    captcha_locator: LocatorSpec | None = Field(
        default=None,
        description=(
            "风控验证码定位器（可选）：点击前 / 点击后 / 等待超时前均探测，"
            "命中可见元素时立即判失败并标记 captcha_required，不再重试点击。"
            "选择器由动作 JSON 提供，动作本身不含任何站点判断"
        ),
    )
    failure_evidence: bool = Field(
        default=False,
        description=(
            "等待响应失败时是否采集现场证据（默认 false，保持旧行为）："
            "页面截图（落盘）、全量网络请求列表（不只匹配 pattern）、"
            "console / pageerror、document.activeElement 摘要，"
            "统一写入 ActionResult.logs 供排查「点击了但请求没发出」"
        ),
    )
    evidence_dir: str = Field(
        default="",
        max_length=500,
        description=(
            "失败截图保存目录（仅 failure_evidence=true 时生效）；"
            "留空使用服务端默认目录 app/logs/wait_for_response_evidence"
        ),
    )
    evidence_max_items: int = Field(
        default=30,
        ge=5,
        le=200,
        description=(
            "失败取证时全量请求 / 请求失败列表的最大记录条数（默认 30，"
            "超出只记录总数，避免日志无界膨胀）"
        ),
    )
    failure_streak_var: str | None = Field(
        default=None,
        max_length=64,
        description=(
            "连续失败计数器变量名（可选）：每次 action 以 request_not_sent 失败时 +1，"
            "成功或其它失败类型时清零。用于「连续 N 次请求未发出就熔断」"
        ),
    )
    failure_streak_threshold: int = Field(
        default=0,
        ge=0,
        le=20,
        description=(
            "熔断阈值（默认 0=不熔断）：failure_streak_var 达到该值时，"
            "把 circuit_open_var 置为 true；后续同变量作用域的调用直接失败、"
            "不再点击触发元素"
        ),
    )
    circuit_open_var: str | None = Field(
        default=None,
        max_length=64,
        description=(
            "熔断状态变量名（可选）：达到阈值时写入 true；"
            "该变量为 true 时本动作立即失败（request_not_sent_circuit_open），不再点击。"
            "动作 JSON 可用它作为循环 break_condition 提前结束剩余尝试"
        ),
    )
    timeout: float = Field(
        default=30000, ge=1000, le=300000, description="等待响应的超时时间（毫秒）"
    )

    @model_validator(mode="after")
    def check_trigger_model_properties(self) -> "WaitForResponseParams":
        """模型属性名必须是非空字符串，避免静默读不到任何东西。"""
        if any(not str(name).strip() for name in self.trigger_model_properties):
            raise ValueError("trigger_model_properties 中不允许出现空字符串")
        return self

    output_variables: ClassVar[list[VariableSpec]] = [
        VariableSpec(name="response_status", type="number", description="响应状态码"),
        VariableSpec(name="response_ok", type="boolean", description="状态码是否为 2xx"),
        VariableSpec(name="response_url", description="命中的响应 URL"),
        VariableSpec(
            name="response_text",
            description="响应体文本（include_body=true 时提供，超长截断到 20000 字符）",
        ),
        VariableSpec(
            name="response_code",
            type="number",
            description="响应体 JSON 中的业务码 code（可解析时提供）",
        ),
        VariableSpec(
            name="response_message", description="响应体 JSON 中的 message（可解析时提供）"
        ),
    ]


class WaitForUrlParams(BaseActionParams):
    """等待 URL 参数 - 对应 page.wait_for_url()

    超时即**失败**（URL 没变成预期值说明页面没走到该步骤，继续执行只会操作错页面）。
    """

    url_pattern: str = Field(
        min_length=1,
        max_length=2048,
        description="目标 URL 的匹配式：glob 通配符或正则（由 pattern_type 决定）",
    )
    pattern_type: UrlPatternTypeEnum = Field(
        default=UrlPatternTypeEnum.GLOB, description="匹配方式：glob=通配符，regex=正则"
    )
    timeout: float = Field(
        default=30000, ge=1000, le=300000, description="等待 URL 的超时时间（毫秒）"
    )

    output_variables: ClassVar[list[VariableSpec]] = [
        VariableSpec(name="matched_url", description="命中后的当前页面 URL"),
    ]


# endregion


class GetTextParams(ElementTargetParams):
    """获取元素文本参数 - 对应 locator.all_text_contents()

    两种读取方式：

    - **平铺**（默认，item_locator 为空）：把 ``locator`` 命中的每个元素的文本收集成列表
      （``locator.pick`` 留空时按 ``all`` 处理）；
    - **按条目**（提供 ``item_locator``）：先按它切出「条目」，再取每个条目内
      ``locator`` 命中的第一个文本，一个条目产生一条结果。条目级还能用 ``exclude_locator``
      剔除整条（例如条目内部出现某个标记节点时跳过该条）。

    结果同时给出拼接文本（text）和原始列表（items），列表可直接交给 random_pick 随机取一条。
    """

    separator: str = Field(
        default="\n",
        max_length=50,
        description="多条文本拼成 text 时的分隔符，默认为换行符",
    )
    item_locator: LocatorSpec | None = Field(
        default=None,
        description=(
            "条目定位器（可选）。提供时按条目分组读取：每个条目内只取 locator 的"
            "第一个匹配文本，一个条目一条结果。留空则直接收集 locator 的所有匹配"
        ),
    )
    exclude_locator: LocatorSpec | None = Field(
        default=None,
        description=(
            "条目排除定位器（可选，需配合 item_locator）。条目内部命中该定位器时"
            "整条跳过（如置顶标记节点）。留空表示不按节点排除"
        ),
    )
    exclude_text_locator: LocatorSpec | None = Field(
        default=None,
        description=(
            "条目排除文本的定位器（可选，需配合 item_locator）。取条目内该定位器的文本，"
            "与 exclude_text 完全一致（忽略首尾空白）时整条跳过。"
            "例如按用户名排除「UP 主本人的评论」"
        ),
    )
    exclude_text: str = Field(
        default="",
        max_length=500,
        description=(
            "条目排除文本（支持 {{变量}} 模板）。留空时该规则整体不启用，"
            "避免变量解析失败导致所有条目被误排除"
        ),
    )
    fail_on_empty: bool = Field(
        default=False,
        description=(
            "通用开关：选择器未命中或取到的文本为空时，是否把本次动作判为失败。"
            "默认 False（保持「取不到即空串」的既有语义，便于探测类用法）；"
            "需要「取不到必须显式报错」时置 True，失败会写入运行日志并计入失败数。"
        ),
    )

    output_variables: ClassVar[list[VariableSpec]] = [
        VariableSpec(name="text", description="多条文本按 separator 拼接后的内容"),
        VariableSpec(name="items", type="array", description="逐条文本列表（可交给 random_pick）"),
    ]


class GetWindowParams(BaseActionParams):
    """获取 window 属性参数 - 通过 page.evaluate 安全获取 window 对象属性"""

    property_path: str | None = Field(
        default=None,
        max_length=200,
        description="window 对象的属性路径，如 'location.href'、'document.title'、'innerWidth'。仅支持点分隔的标识符，不允许函数调用或运算符。与 object_name 二选一",
    )
    object_name: str | None = Field(
        default=None,
        max_length=200,
        description="window 对象名称，如 'location'、'navigator'。获取该对象后遍历所有字段，返回所有非 null 非 undefined 的值。与 property_path 二选一",
    )

    @field_validator("property_path")
    @classmethod
    def validate_property_path(cls, v: str | None) -> str | None:
        """安全校验：仅允许点分隔标识符和数字索引方括号，禁止函数调用"""
        if v is None:
            return v
        v = v.strip()
        if not v:
            raise ValueError("property_path 不能为空")
        # 允许：标识符 . 标识符 [数字] 的任意组合，禁止函数调用 () 及其他运算符
        if not _SAFE_DOTTED_PATH_RE.fullmatch(v):
            raise ValueError(
                f"property_path 格式不合法: '{v}'。仅支持点分隔的属性路径和数字索引，如 'location.href'、'modules[0].name'，不允许函数调用、运算符或变量索引"
            )
        return v

    @model_validator(mode="after")
    def check_one_of(self) -> "GetWindowParams":
        """确保 property_path 和 object_name 至少提供一个"""
        if self.property_path is None and self.object_name is None:
            raise ValueError("property_path 和 object_name 至少需要提供一个")
        return self


class ScreenshotParams(ElementTargetParams):
    """截图操作参数 - 对应 locator.screenshot() 或 page.screenshot()"""

    type: ScreenshotTypeEnum = Field(
        default=ScreenshotTypeEnum.PNG, description="截图格式 (png/jpeg)"
    )
    quality: int = Field(
        default=80,
        ge=1,
        le=100,
        description="JPEG 图片质量（1-100），仅在 type=jpeg 时有效",
    )
    full_page: bool = Field(
        default=False, description="是否截取整个可滚动页面（仅 page.screenshot 支持）"
    )
    omit_background: bool = Field(
        default=False,
        description="是否隐藏默认白色背景并截取透明背景（仅 png 格式支持）",
    )
    max_inline_bytes: int = Field(
        default=0,
        ge=0,
        description=(
            "base64 内联上限（字符数）。0 表示使用服务端配置；"
            "超过上限只返回 size，不再把 base64 放进结果（避免大图常驻内存）"
        ),
    )

    output_variables: ClassVar[list[VariableSpec]] = [
        VariableSpec(name="base64", description="Base64 编码的图片数据"),
        VariableSpec(name="size", type="number", description="图片大小(字节)"),
    ]


class LLMModelConfig(SQLModel):
    """LLM 备用模型配置（主模型失败时按顺序回退，各自独立额度池）"""

    model: str = Field(max_length=200, description="模型名称")
    server_url: str = Field(
        max_length=2048,
        description="API 服务器地址",
        # 供前端做通用 URL 校验（前端按 format 判断，不依赖具体字段名）
        json_schema_extra={"format": "uri"},
    )
    api_key: str = Field(max_length=500, description="API 密钥")


def _parse_model_configs(text: str) -> list[dict]:
    """把 JSON 数组文本解析成模型配置列表（兼容模板替换后的 Python repr）"""
    raw = text.strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        try:
            parsed = ast.literal_eval(raw)
        except (ValueError, SyntaxError) as exc:
            raise ValueError(f"不是合法的 JSON / 列表文本: {exc}") from exc
    if not isinstance(parsed, list):
        raise ValueError("必须是数组")
    return parsed


class LLMParams(BaseActionParams):
    """LLM 对话操作参数"""

    server_url: str = Field(max_length=2048, description="API 服务器地址")
    api_key: str = Field(max_length=500, description="API 密钥")
    model: str = Field(max_length=200, description="模型名称")
    prompt: str = Field(default="", max_length=100000, description="单轮对话 prompt")
    system_prompt: str = Field(default="", max_length=10000, description="系统提示词")
    temperature: float = Field(default=0.7, ge=0.0, le=2.0, description="温度参数 0-2")
    max_tokens: int = Field(
        default=2048, ge=1, le=100000, description="最大生成的 token 数"
    )
    timeout: float = Field(
        default=120000, ge=1000, le=600000, description="请求超时时间(毫秒)"
    )
    strip_whitespace: bool = Field(
        default=True,
        description=(
            "文本模式下是否去除输出内容首尾空白。"
            "模型经常在正文前后多输出换行/空格，直接写进变量会污染后续输入"
            "（例如评论以换行开头会被站点判为空内容而拒绝提交）"
        ),
    )
    max_content_length: int | None = Field(
        default=None,
        ge=1,
        le=100000,
        description=(
            "文本模式下输出内容的最大字符数；超出视为调用失败（交由 on_error 降级），"
            "用于拦截模型把思维链/说明书整段当答案输出的情况。None=不限制"
        ),
    )
    # 结构化输出
    response_schema: dict | None = Field(
        default=None,
        description="JSON Schema 定义，提供后将启用 LangChain structured output，返回符合 schema 的结构化数据",
    )
    # 备用模型（LangChain with_fallbacks）：主模型抛异常时按顺序回退
    fallbacks: list[LLMModelConfig] = Field(
        default_factory=list,
        description=(
            "备用模型列表（主模型失败时按顺序回退，见 docs/LLM模型回退计划书.md）；"
            "留空=只用主模型，行为与旧版一致"
        ),
    )

    #: 工作流变量注入的备用模型池（JSON 数组文本，通常写成 "{{llm_fallbacks}}"）
    #: 为什么不复用 `fallbacks`：模板字符串会先经过类型校验（详情接口、序列化路径），
    #: 列表字段拿到 "{{var}}" 会校验失败，前端也拿不到数组去渲染。
    fallbacks_json: str | None = Field(
        default=None,
        max_length=20000,
        description=(
            "备用模型池（JSON 数组文本，如 \"[{\\\"model\\\":...}]\"）；"
            "通常填 {{llm_fallbacks}} 由工作流变量注入，与 fallbacks 二选一（fallbacks 优先）"
        ),
    )

    # ── 失败/降级通知（默认关闭；开关在动作参数里，见 docs/通知动作与运行告警计划书.md §F）──
    error_notify_channel: Literal["off", "inbox", "push", "both"] = Field(
        default="off",
        description=(
            "失败/降级通知通道：off=不发（默认）/inbox=仅站内/push=仅站外/both=双通道；"
            "最终失败必发，降级需同时打开 error_notify_degraded"
        ),
    )
    error_notify_degraded: bool = Field(
        default=False,
        description=(
            "调用成功但发生降级时是否通知（备用模型接管 / 部分模型失败 / 有模型被冷却跳过）"
        ),
    )
    error_notify_cooldown_seconds: int = Field(
        default=1800,
        ge=0,
        le=86400,
        description="同一工作流+动作+通知类别的进程内去重窗口（秒）；0=不去重",
    )

    @field_validator("fallbacks", mode="before")
    @classmethod
    def _coerce_fallbacks(cls, value: Any):
        """兼容数组 / JSON 文本 / 模板替换后的 Python repr

        注意：动作 JSON 里若把 `fallbacks` 直接写成 `"{{llm_fallbacks}}"`，在校验阶段
        拿到的只是未解析的模板串——这里返回空列表（不报错），实际池子交给
        `fallbacks_json` 在运行时解析，避免详情接口/步骤反序列化直接失败。
        """
        if value is None:
            return []
        if isinstance(value, str):
            text = value.strip()
            if not text or "{{" in text:
                return []
            try:
                return _parse_model_configs(text)
            except ValueError:
                return []
        return value

    output_variables: ClassVar[list[VariableSpec]] = [
        VariableSpec(name="content", description="回复文本内容"),
        VariableSpec(name="structured_data", type="object", description="结构化输出数据（response_schema 提供时有效）"),
    ]


class FetchExternalDataParams(BaseActionParams):
    """获取外部数据操作参数 - RPC 模式（method_name）和 HTTP 模式（url）二选一，互斥

    HTTP 模式与 RPC 模式参数完全分离：
    - HTTP 模式：使用 url/method/headers/params/body_* 等 HTTP 专属字段
    - RPC 模式：每个 method_name 对应一个独立的强类型 SQLModel 参数字段
      （如 get_reserve_lottery_params），与 HTTP 的 params 字段互不影响，前端分开展示
    """

    method_name: RpcMethodName | None = Field(
        default=None,
        title="RPC 方法",
        description="RPC 方法名（StrEnum，从预设白名单中选择）。提供时走 RPC 模式。设为空值或 None 则走 HTTP 模式",
    )
    url: str | None = Field(
        default=None,
        max_length=4096,
        description="HTTP/HTTPS 请求地址（method_name 为空时必填，仅 HTTP 模式生效）",
    )
    method: HttpMethodEnum = Field(
        default=HttpMethodEnum.GET, description="HTTP 方法（仅 HTTP 模式生效）"
    )
    headers: dict[str, str] | None = Field(
        default=None, description="HTTP 附加请求头（仅 HTTP 模式生效）"
    )
    params: dict[str, str] | None = Field(
        default=None, description="HTTP URL 查询参数（仅 HTTP 模式生效）"
    )
    body_type: HttpBodyTypeEnum = Field(
        default=HttpBodyTypeEnum.NONE,
        description="HTTP 请求体类型: none=无, json=JSON, form=表单, raw=原始文本（仅 HTTP 模式生效）",
    )
    body_json: Any | None = Field(
        default=None,
        description="HTTP JSON 请求体（body_type=json 时生效，仅 HTTP 模式生效）",
    )
    body_form: dict[str, str] | None = Field(
        default=None,
        description="HTTP 表单请求体（body_type=form 时生效，仅 HTTP 模式生效）",
    )
    body_raw: str | None = Field(
        default=None,
        max_length=1000000,
        description="HTTP 原始文本请求体（body_type=raw 时生效，仅 HTTP 模式生效）",
    )
    raw_content_type: str | None = Field(
        default=None,
        max_length=200,
        description="HTTP 原始文本请求体的 Content-Type（body_type=raw 时生效，仅 HTTP 模式生效）",
    )
    follow_redirects: bool = Field(
        default=True, description="是否自动跟随重定向（仅 HTTP 模式生效）"
    )
    proxy: str | None = Field(
        default=None,
        max_length=500,
        description="HTTP/HTTPS/SOCKS 代理地址（仅 HTTP 模式生效）",
    )
    timeout: float = Field(
        default=30000, ge=1000, le=300000, description="请求超时时间（毫秒）"
    )
    # RPC 模式专用：每个 method_name 对应独立的强类型 SQLModel 参数字段，与 HTTP params 完全分离
    # 前端根据当前选中的 method_name 仅展示对应字段的表单，各方法参数相互独立
    get_reserve_lottery_params: GetReserveLotteryRpcParams | None = Field(
        default=None,
        description="get_reserve_lottery 方法请求参数（仅 RPC 模式且选择该方法时生效）",
    )
    get_official_lottery_params: GetOfficialLotteryRpcParams | None = Field(
        default=None,
        description="get_official_lottery 方法请求参数（仅 RPC 模式且选择该方法时生效）",
    )
    get_charge_lottery_params: GetChargeLotteryRpcParams | None = Field(
        default=None,
        description="get_charge_lottery 方法请求参数（仅 RPC 模式且选择该方法时生效）",
    )
    get_topic_lottery_params: GetTopicLotteryRpcParams | None = Field(
        default=None,
        description="get_topic_lottery 方法请求参数（仅 RPC 模式且选择该方法时生效）",
    )
    get_all_lottery_params: GetAllLotteryRpcParams | None = Field(
        default=None,
        description="get_all_lottery 方法请求参数（仅 RPC 模式且选择该方法时生效）",
    )
    get_others_lot_dyn_list_params: GetOthersLotDynListRpcParams | None = Field(
        default=None,
        description="get_others_lot_dyn_list 方法请求参数（仅 RPC 模式且选择该方法时生效）",
    )

    # ===== 取数去重（通用主资源处理记录，HTTP/RPC 两种模式均生效）=====
    dedupe: bool = Field(
        default=False,
        description=(
            "是否对返回列表做去重：开启后按 id_field 提取每项主 id，"
            "剔除当前工作流下已处理成功的资源，仅在工作流执行中可用"
        ),
    )
    resource_type: str | None = Field(
        default=None,
        max_length=64,
        description="去重资源类型命名空间（如 lottery/reserve_lottery，可自定义）；dedupe=true 时必填",
    )
    id_field: str | None = Field(
        default=None,
        max_length=200,
        description=(
            "从列表每项中提取主 id 的字段路径，点分隔支持嵌套与数字索引"
            "（如 lottery_id、data.id、items[0].id）；dedupe=true 时必填"
        ),
    )
    list_path: str | None = Field(
        default=None,
        max_length=200,
        description=(
            "当返回数据的列表不在顶层时，定位列表的字段路径"
            "（如 data.list、items[0].records）；留空表示返回 data 本身就是列表"
        ),
    )

    @model_validator(mode="after")
    def check_dedupe_fields(self) -> "FetchExternalDataParams":
        """dedupe 开启时必须提供 resource_type 与 id_field。"""
        if self.dedupe:
            missing = [
                name
                for name, val in (
                    ("resource_type", self.resource_type),
                    ("id_field", self.id_field),
                )
                if not val or not str(val).strip()
            ]
            if missing:
                raise ValueError(
                    "开启 dedupe 时必须提供: " + ", ".join(missing)
                )
        return self

    @field_validator("id_field", "list_path", "resource_type")
    @classmethod
    def validate_dotted_path(cls, v: str | None) -> str | None:
        """安全校验：仅允许点分隔标识符和数字索引方括号，禁止函数调用。"""
        if v is None:
            return v
        v = v.strip()
        if not v:
            return v
        if not _SAFE_DOTTED_PATH_RE.fullmatch(v):
            raise ValueError(
                f"字段路径格式不合法: '{v}'。仅支持点分隔属性路径和数字索引，"
                "如 'data.list'、'items[0].id'，不允许函数调用或变量索引"
            )
        return v

    @model_validator(mode="after")
    def check_mode_exclusive(self) -> "FetchExternalDataParams":
        """确保 method_name 和 url 至少提供一个，且两者互斥

        RpcMethodName.NONE（空值）等价于 None，表示不使用 RPC、走 HTTP 模式。
        """
        is_rpc = self.method_name is not None and self.method_name != RpcMethodName.NONE
        if not is_rpc and not self.url:
            raise ValueError(
                "必须提供 method_name（RPC 模式）或 url（HTTP 模式）中的一个"
            )
        if is_rpc and self.url:
            raise ValueError("method_name 和 url 互斥，不可同时提供")
        return self

    output_variables: ClassVar[list[VariableSpec]] = [
        VariableSpec(name="data", type="object", description="响应数据（JSON 解析结果，无法解析时为 None）"),
        VariableSpec(name="text", description="响应文本（原始字符串）"),
        VariableSpec(name="status_code", type="number", description="HTTP 状态码"),
    ]


class MarkResourceResultParams(BaseActionParams):
    """记录资源处理结果参数 - 配合「获取外部数据 + 去重」做幂等回写

    在工作流循环里处理完单个资源后调用：
        - success=true：记为成功，后续取数去重将默认跳过该资源；
        - success=false：记为失败，下次仍会被取数捞起重试（断点续跑）。
    作用域为 当前用户 + 当前工作流 + resource_type + resource_id（按工作流隔离）。
    """

    resource_type: str = Field(
        max_length=64,
        description="资源类型命名空间（需与取数去重的 resource_type 保持一致）",
    )
    resource_id: str = Field(
        max_length=128,
        description="资源业务主ID（支持 {{var}} 变量替换，如循环项的 {{loop_item.lottery_id}}）",
    )
    success: bool = Field(
        default=True, description="本次处理是否成功（true=成功去重，false=失败可重试）"
    )
    status: ResourceProcessStatus | None = Field(
        default=None,
        description=(
            "显式指定记录状态，优先于 success："
            "success=已处理成功、failed=失败可重试、"
            "skipped=终态跳过（如活动已结束，与 success 一样不再被取数捞起）"
        ),
    )
    fail_reason: str | None = Field(
        default=None,
        max_length=500,
        description="失败原因（success=false 时记录，成功时忽略）",
    )
    extra: dict[str, Any] | None = Field(
        default=None, description="附加快照信息（可选，存入记录的 extra 字段）"
    )


class RandomPickParams(BaseActionParams):
    """随机取值操作参数 - 从列表中等概率随机选取一个元素

    通用工具动作，封装 random.choice 的能力（不访问页面/数据库）。
    列表来源二选一：
        - items_var：指向变量池中某个列表的点路径（如 "comment_pool"、
          "last_output.data.list"），运行时从变量取值；
        - items：直接给常量列表（元素支持 {{var}} 模板替换）。
    优先使用 items_var；两者都为空时动作失败。
    """

    items_var: str = Field(
        default="",
        max_length=200,
        description="列表变量的点路径（如 comment_pool / last_output.data.list）",
    )
    items: list[str] = Field(
        default_factory=list,
        max_length=1000,
        description="常量列表（元素支持 {{var}} 模板）；items_var 为空时使用",
    )
    seed: int | None = Field(
        default=None,
        description="可选随机种子，传入则结果可复现（一般留空）",
    )

    output_variables: ClassVar[list[VariableSpec]] = [
        VariableSpec(name="value", description="随机选中的元素（统一转字符串）"),
        VariableSpec(name="index", type="number", description="选中元素在列表中的下标"),
    ]


class PrintParams(BaseActionParams):
    """打印参数操作参数 - 调试用，打印变量替换后的内容，不执行任何实际操作"""

    message: str = Field(
        default="",
        # 调试打印经常拼长文本（如整段评论列表 / LLM 原始输出），
        # 10000 上限会把「打印」这一步变成校验失败，反而掩盖真正的业务问题；
        # 实际落库长度由日志的 max_payload_length 控制，这里只做防失控兜底。
        max_length=50000,
        description="要打印的内容（支持 {{var}} 变量替换），执行时仅打印不执行其他操作",
    )
    dump_variables: bool = Field(
        default=False,
        description=(
            "是否把当前变量池整体打印出来（调试用）：会跳过可调用对象，"
            "长列表/字典只展开前 dump_max_items 项并标注总条数"
        ),
    )
    dump_max_items: int = Field(
        default=5,
        ge=0,
        le=100,
        description="每个列表/字典变量最多展开的条目数；0 表示只打印类型与长度",
    )
    dump_max_length: int = Field(
        default=2000,
        ge=200,
        le=20000,
        description="单个变量序列化后的最大字符数，超出截断",
    )
    notify: bool = Field(
        default=False,
        description=(
            "是否把本条打印内容同时投递为通知（站内系统通知 + 用户配置的外部推送）；"
            "默认 False=仅打印。开启后即时发送，走与 notify 动作相同的用户配置渠道与去重语义"
        ),
    )
    notify_title: str | None = Field(
        default=None,
        max_length=200,
        description="notify=True 时的通知标题；留空取打印内容首行前 80 字",
    )
    notify_level: NotifyLevelEnum = Field(
        default=NotifyLevelEnum.NORMAL,
        description="notify=True 时的通知级别：1 普通 / 2 重要 / 3 紧急",
    )
    notify_dedupe_key: str | None = Field(
        default=None,
        max_length=200,
        description="notify=True 时的去重键；留空用通知标题按天去重",
    )
    notify_once_per_day: bool = Field(
        default=True,
        description="notify=True 时按服务时区自然日去重，避免循环里刷屏",
    )


class NotifyParams(BaseActionParams):
    """发送通知参数（站内系统通知 + 外部推送，见 docs/通知动作与运行告警计划书.md）

    动作只做「发通知」这一通用机制，业务判断（什么时候该发）留给动作 JSON 的 if_else。
    """

    title: str = Field(
        max_length=200, description="通知标题（支持 {{变量}}，带运行唯一标识可避免被幂等吞掉）"
    )
    content: str = Field(
        default="", max_length=4000, description="通知正文（支持 {{变量}}）"
    )
    level: NotifyLevelEnum = Field(
        default=NotifyLevelEnum.NORMAL,
        description="通知级别：1 普通 / 2 重要 / 3 紧急（决定外部推送主题 [i]/[w]/[f]）",
    )
    jump_url: str | None = Field(
        default=None, max_length=1000, description="站内通知的跳转地址（前端路由）"
    )
    channel: Literal["both", "inbox", "push"] = Field(
        default="both", description="投递通道：both=两者都发 / inbox=仅站内 / push=仅外部推送"
    )
    dedupe_key: str | None = Field(
        default=None,
        max_length=200,
        description="去重键（同一 mid + key 在去重窗口内只发一次）；留空用 title",
    )
    once_per_day: bool = Field(
        default=True,
        description="按服务时区自然日去重：同一天内相同 key 只发一次，避免循环里刷屏",
    )
    push_config: PushChannelConfig | None = Field(
        default=None,
        description=(
            "动作自带的外部推送渠道配置（pushme/pushplus 等）；"
            "提供后直接使用该配置，不再读取用户 NotificationConfig"
        ),
    )


class ShuffleListParams(BaseActionParams):
    """打乱列表操作参数 - 原地随机打乱变量池中的一个列表

    列表来源 items_var 指向变量池中某个列表的点路径（如 lottery_pool、
    last_output.data.items）。打乱后原地写回该变量，并把打乱后的列表设为 last_output。
    """

    items_var: str = Field(
        description="列表变量的点路径（如 lottery_pool / last_output.data.items）",
        max_length=200,
    )
    seed: int | None = Field(
        default=None, description="可选随机种子，传入则结果可复现（一般留空）"
    )


class SortListParams(BaseActionParams):
    """列表排序操作参数 - 按指定字段对变量池中的列表排序

    列表来源 items_var 指向变量池中某个列表的点路径。排序后原地写回该变量，
    并把排序后的列表设为 last_output。
    """

    items_var: str = Field(
        description="列表变量的点路径（如 lottery_pool / last_output.data.items）",
        max_length=200,
    )
    field: str | None = Field(
        default=None,
        max_length=200,
        description=(
            "排序字段（点路径，如 repostCount、extra_info.likeCount）；"
            "留空时按元素本身排序"
        ),
    )
    order: Literal["asc", "desc"] = Field(
        default="desc", description="排序方向: asc 升序 / desc 降序"
    )
    numeric: bool = Field(
        default=True, description="是否按数值排序（字段值无法转数值时按 0 处理）"
    )


class PickLineParams(BaseActionParams):
    """按行随机取值操作参数 - 从一段多行文本中随机取一条

    通用工具动作（不访问页面/数据库）：把 text_var 指向的文本按换行切分、
    过滤空行后随机取一条，写入 variables[output_var]。
    """

    text_var: str = Field(
        default="",
        max_length=200,
        description="多行文本的变量点路径（如 dyn_comments / last_output.text）",
    )
    output_var: str = Field(
        default="picked_line",
        max_length=50,
        description="取到的行写入的变量名（供后续步骤 {{var}} 引用）",
    )
    seed: int | None = Field(
        default=None, description="可选随机种子，传入则结果可复现（一般留空）"
    )


class LoopParams(BaseActionParams):
    """循环控制流操作参数

    循环来源 (loop_source)：
        - fixed_count: 固定次数循环，使用 count 字段
        - variable: 从变量获取 items 列表，使用 loop_items_var 字段
        - expression: 通过表达式计算 items，使用 loop_items_expr 字段

    参数映射 (param_mapping)：
        将循环项的字段映射到循环体内步骤的参数。
        例如 { "locator.value": "loop_item.name", "url": "loop_item.link" }
        表示将当前循环项的 name 字段值注入到子步骤的 locator.value，
        link 字段值注入到 url 参数。

        映射源路径支持点分隔嵌套访问，如 "loop_item.user.profile.id"。
        也支持引用循环索引 "loop_index"。

    循环名称 (name)：
        可选的展示名，用于运行消息 / 进度条里标识「这个循环在干什么」。
        支持 {{变量}} 模板且**每轮按当前作用域解析**（此时 loop_item /
        loop_index 已就绪），如 "处理 {{loop_item.title}}" 在第 3 轮展示为
        「处理 某某的动态」；变量缺失时保留字面量，不影响循环执行。
        留空时回落 action_id（"loop"），与历史行为一致。
    """

    # ── 循环名称（可选，展示用；支持 {{变量}} 模板逐轮解析）──
    name: str | None = Field(
        default=None,
        max_length=200,
        description=(
            "循环显示名称（支持 {{变量}} 模板，如 '处理 {{loop_item.title}}'），"
            "用于运行消息 / 进度中标识本循环在做什么；留空回落 'loop'"
        ),
    )

    # ── 循环来源配置 ──
    loop_source: Literal["fixed_count", "variable", "expression", "json_list"] = Field(
        default="fixed_count",
        description="循环来源: fixed_count=固定次数, variable=从变量获取items, expression=表达式, json_list=直接传入JSON列表",
    )
    count: int = Field(
        default=1,
        ge=1,
        le=10000,
        description="固定循环次数（loop_source=fixed_count 时使用）",
    )
    loop_items_var: str | None = Field(
        default=None,
        max_length=200,
        description="循环项变量引用（loop_source=variable 时使用），如 'previous_output.items'",
    )
    loop_items_expr: str | None = Field(
        default=None,
        max_length=500,
        description="循环项表达式（loop_source=expression 时使用）",
    )
    loop_items_json: list[Any] | None = Field(
        default=None,
        description="直接传入的 JSON 列表（loop_source=json_list 时使用），支持任意嵌套结构",
    )

    # ── 循环变量命名 ──
    loop_item_var: str = Field(
        default="loop_item",
        max_length=50,
        description="当前循环项在作用域中的变量名",
    )
    loop_index_var: str = Field(
        default="loop_index",
        max_length=50,
        description="当前循环索引在作用域中的变量名",
    )

    # ── 参数映射（可选）──
    param_mapping: dict[str, str] | None = Field(
        default=None,
        description="参数映射: { 目标参数名: 源字段路径 }。源路径基于循环项，支持点分隔嵌套访问",
    )

    # ── 每轮固定间隔（成功/失败都生效，类似 finally）──
    iteration_wait_seconds: float | str | None = Field(
        default=None,
        description=(
            "每轮循环结束后的固定等待秒数（成功与失败都等待，类似 finally）；"
            "0 / 留空表示不等待。用于控制整批节奏、降低连续操作触发的风控。"
            "可写成 {{工作流变量}} 模板（如 '{{loop_iteration_wait_seconds}}'），"
            "由**工作流变量**在运行时赋值——节奏属于工作流配置，改变量即可，"
            "不必改动作；变量缺失时回落服务端默认值"
        ),
    )

    @field_validator("iteration_wait_seconds", mode="before")
    @classmethod
    def _normalize_iteration_wait(cls, value: object) -> float | str | None:
        """数字字符串归一成数字，保留 ``{{...}}`` 模板，非法值直接拒绝。

        ``loop_iteration_wait_seconds`` 允许两种写法（数字 / 模板），必须在这里
        收口，避免脏值一路带到引擎的 ``float()`` 上才炸。
        """
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            seconds = float(value)
        else:
            text = str(value).strip()
            if "{{" in text:
                return text
            if not text:
                return None
            try:
                seconds = float(text)
            except ValueError as exc:
                raise ValueError(
                    f"iteration_wait_seconds 应为秒数或 {{变量}} 模板，实际为 {value!r}"
                ) from exc
        if seconds < 0 or seconds > 600:
            raise ValueError("iteration_wait_seconds 必须在 0~600 秒之间")
        return seconds

    # ── 通用护栏（与站点/业务无关，见 docs/长跑运行内存加固计划书.md §3.5）──
    # 留空（None）时回落服务端配置 workflow_loop_default_max_*；0 = 不限制。
    # 超限时循环收口并记 WARNING，按本步骤的 on_error 策略决定判失败还是容忍。
    max_iterations: int | None = Field(
        default=None,
        ge=0,
        description=(
            "通用护栏：单次循环最多执行轮次；留空用服务端配置，0 = 不限制。"
            "防止循环条件写错 / 数据源异常膨胀导致无限跑"
        ),
    )
    max_duration_seconds: float | None = Field(
        default=None,
        ge=0,
        description=(
            "通用护栏：单次循环最长运行秒数；留空用服务端配置，0 = 不限制。"
            "长循环超过该时长即收口（不是等待，而是中止循环）"
        ),
    )

    # ── 循环体 ──
    loopBranch: list["WorkflowStep"] | None = Field(
        default=None, description="循环分支步骤"
    )

    # ── 控制条件 ──
    break_condition: ConditionRule | None = Field(
        default=None,
        description="break 条件规则（结构化条件），每次迭代开始前评估，为真时跳出整个循环",
    )
    continue_condition: ConditionRule | None = Field(
        default=None,
        description="continue 条件规则（结构化条件），每次迭代开始前评估，为真时跳过当前迭代",
    )

    # 向后兼容旧字段
    loop_count: int | None = Field(
        default=None, exclude=True, description="[已废弃] 使用 count + loop_source"
    )
    loop_while: str | None = Field(
        default=None, exclude=True, description="[已废弃] 使用 break_condition"
    )
    items: list[Any] | None = Field(
        default=None, exclude=True, description="[已废弃] 使用 loop_items_var"
    )
    loop_var: str | None = Field(
        default=None, exclude=True, description="[已废弃] 使用 loop_item_var"
    )


class IfElseParams(BaseActionParams):
    """条件分支控制流操作参数

    条件二选一：
    - `condition`：结构化条件（只能与字面量比较，如 `field == true`）；
    - `expression`：表达式条件（AST 白名单，不做 eval），支持**变量之间**比较，
      如 `self_nickname in latest_comment_user`。
    """

    condition: ConditionRule | None = Field(
        default=None, description="条件规则（结构化条件，不使用 eval）；与 expression 二选一"
    )
    expression: str | None = Field(
        default=None,
        max_length=500,
        description=(
            "表达式条件（AST 白名单，无 eval）：可引用变量名做比较，"
            "如 `self_nickname in latest_comment_user`；与 condition 二选一"
        ),
    )
    TrueBranch: list["WorkflowStep"] | None = Field(
        default=None, description="真分支步骤"
    )
    FalseBranch: list["WorkflowStep"] | None = Field(
        default=None, description="假分支步骤"
    )

    @model_validator(mode="after")
    def _validate_condition_source(self) -> "IfElseParams":
        has_rule = self.condition is not None
        has_expr = bool(self.expression and self.expression.strip())
        if has_rule and has_expr:
            raise ValueError("condition（结构化条件）与 expression（表达式）互斥")
        if not has_rule and not has_expr:
            raise ValueError("必须提供 condition 或 expression 之一")
        return self


class CompositeParams(BaseActionParams):
    """复合操作参数"""

    steps: list["WorkflowStep"] = Field(
        default_factory=list, description="复合操作步骤"
    )


# ─────────────── 多页面 / 并行（见 docs/多页面并行执行计划书.md） ───────────────


class OpenPageParams(BaseActionParams):
    """按别名打开新页面。

    页面数达到 ``browser_max_pages_per_context`` 时**等待空位**（不会关闭任何
    已有页面），等待超时返回可读业务错误。
    """

    name: str = Field(
        max_length=64,
        description="页面别名（后续步骤用 params.page 引用），同一运行内唯一",
    )
    url: str | None = Field(
        default=None, max_length=2048, description="新页面初始 URL（可选）"
    )
    wait_until: WaitUntilEnum = Field(
        default=WaitUntilEnum.LOAD, description="导航等待条件（仅在提供 url 时生效）"
    )
    nav_timeout: float = Field(
        default=30000, ge=1000, le=300000, description="导航超时（毫秒）"
    )
    acquire_timeout: float = Field(
        default=60,
        ge=0,
        le=3600,
        description="页面已满时等待空位的最长时间（秒）",
    )

    output_variables: ClassVar[list[VariableSpec]] = [
        VariableSpec(name="page_alias", description="新页面别名"),
    ]


class ClosePageParams(BaseActionParams):
    """关闭页面（按别名或按页面索引，二选一）。

    - ``name``：工作流里 ``open_page`` 打开的别名页，运行结束时由 ``close_owned``
      兜底清理，工作流内显式关闭可提前释放容量；
    - ``page_index``：与 ``/pages/list`` 下发的索引一致，供手动 / 调试场景关闭
      某个标签页（该页被工作流别名占用时拒绝关闭，避免砸掉正在跑的页面）。
    """

    name: str | None = Field(
        default=None, max_length=64, description="要关闭的页面别名（不能是 main）"
    )
    page_index: int | None = Field(
        default=None,
        ge=0,
        description="要关闭的页面索引（0 基，与页面列表一致）；与 name 二选一",
    )

    @model_validator(mode="after")
    def check_target(self) -> "ClosePageParams":
        if self.name is None and self.page_index is None:
            raise ValueError("必须提供 name 或 page_index 之一")
        # 与 page_registry.DEFAULT_PAGE_ALIAS 一致；模型层不反向依赖服务层，故写字面量
        if self.name == "main":
            raise ValueError("不能关闭默认页面 main")
        return self


class SwitchPageParams(BaseActionParams):
    """激活指定索引的页面（``bring_to_front``）。

    页面索引与 ``/pages/list`` 下发的一致（0 基）；索引越界或目标页已关闭时
    返回可读业务错误，不做静默兜底。
    """

    page_index: int = Field(
        ge=0, description="目标页面索引（0 基，与页面列表一致）"
    )


class ParallelBranch(SQLModel):
    """并行分支定义。"""

    name: str = Field(
        max_length=64, description="分支名（日志前缀与变量命名空间），同层唯一"
    )
    page: str | None = Field(
        default=None,
        max_length=64,
        description="该分支默认页面别名；分支内步骤未显式指定 page 时使用",
    )
    steps: list["WorkflowStep"] = Field(
        default_factory=list, description="分支内顺序执行的步骤"
    )
    export: list[str] = Field(
        default_factory=list,
        description="分支结束后要导出到父作用域的变量名（避免并发写冲突）",
    )


class ParallelParams(BaseActionParams):
    """多个分支并行执行（每个分支可绑定独立页面）。"""

    branches: list[ParallelBranch] = Field(
        default_factory=list, description="并行分支列表"
    )
    on_branch_error: Literal["continue", "abort"] = Field(
        default="continue",
        description="单个分支失败时的策略：continue=其它分支继续跑完；abort=取消其余分支",
    )




AllActionParams = (
    ClickParams
    | InputParams
    | NavigateParams
    | NewPageParams
    | ScrollParams
    | WaitParams
    | HoverParams
    | GetTextParams
    | GetWindowParams
    | ScreenshotParams
    | LLMParams
    | FetchExternalDataParams
    | MarkResourceResultParams
    | RandomPickParams
    | PrintParams
    | ShuffleListParams
    | SortListParams
    | PickLineParams
    | NotifyParams
    | LoopParams
    | IfElseParams
    | CompositeParams
    | OpenPageParams
    | ClosePageParams
    | SwitchPageParams
    | ParallelParams
    | PressParams
    | WaitForResponseParams
    | ElementStateParams
    | SelectOptionParams
    | WaitForUrlParams
)

# endregion


# endregion

# 动作类型 → 参数模型注册表。
# key 为 BuiltinActionType 成员的 value 字符串（StrEnum 与其 value 哈希相等，
# 故 ``MAP.get(BuiltinActionType.CLICK)`` 与 ``MAP.get("click")`` 等价）；
# 刻意不用枚举作 key：本模块若 import builtin_action_types，会与枚举上的
# params_model 属性形成循环导入。新增动作时需与此处保持一一对应。
BUILTIN_ACTION_PARAMS_MAP: dict[str, Type[AllActionParams]] = {
    "click": ClickParams,
    "input": InputParams,
    "scroll": ScrollParams,
    "wait": WaitParams,
    "hover": HoverParams,
    "get_text": GetTextParams,
    "get_window": GetWindowParams,
    "navigate": NavigateParams,
    "new_page": NewPageParams,
    "screenshot": ScreenshotParams,
    "llm": LLMParams,
    "fetch_external_data": FetchExternalDataParams,
    "mark_resource_result": MarkResourceResultParams,
    "random_pick": RandomPickParams,
    "print": PrintParams,
    "shuffle_list": ShuffleListParams,
    "sort_list": SortListParams,
    "pick_line": PickLineParams,
    "notify": NotifyParams,
    "loop": LoopParams,
    "if_else": IfElseParams,
    "composite": CompositeParams,
    "open_page": OpenPageParams,
    "close_page": ClosePageParams,
    "switch_page": SwitchPageParams,
    "parallel": ParallelParams,
    "press": PressParams,
    "wait_for_response": WaitForResponseParams,
    "element_state": ElementStateParams,
    "select_option": SelectOptionParams,
    "wait_for_url": WaitForUrlParams,
}
