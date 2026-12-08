"""
Runtime 模块 - 浏览器 API 模型

定义浏览器指纹和操作的 API 请求/响应模型。
"""

from typing import List
from pydantic import field_validator
from sqlmodel import Field, SQLModel
from app.models.base.base_sqlmodel import BasePaginationReq
from app.models.base.blank import BlankStringToNoneModel
from app.models.core.browser.fingerprint import (
    Int32,
    BaseBrowserId,
    BaseBrowserIdOptional,
    BaseUserMid,
    BaseFeedbackInfo,
    PlatformEnum,
    BrowserEnum,
    GPU_OVERRIDE_LAST_SUPPORTED_MAJOR,
    MIN_SCREEN_WIDTH,
    MAX_SCREEN_WIDTH,
    MIN_SCREEN_HEIGHT,
    MAX_SCREEN_HEIGHT,
    MIN_VIEWPORT_WIDTH,
    MAX_VIEWPORT_WIDTH,
    MIN_VIEWPORT_HEIGHT,
    MAX_VIEWPORT_HEIGHT,
)
from app.models.database.browser.info import UserBrowserInfoWithoutPlugin
from app.utils.http.proxy_utils import (
    DIRECT_PROXY_SERVER,
    POOL_PROXY_SERVER,
    is_direct_proxy,
    is_pool_proxy,
    normalize_proxy_bypass,
)
from botright.modules.proxy_manager import SplitError


# ========================
# 浏览器指纹相关请求参数
# ========================


class BrowserFingerprintCreateParams(SQLModel):
    """创建浏览器指纹参数"""

    fingerprint_int: Int32 | None = None
    is_desktop: bool = True
    fingerprint_real_version: str | None = Field(
        None,
        description="指定真实浏览器版本（须在 browser_exec_info 清单内）；不传则随机挑一条",
    )


def _canonical_enum_value(value, enum_cls, field_name: str):
    """把平台/浏览器取值归一到大写敏感无关的枚举成员上。

    这两列在库里是 MySQL ENUM（platformenum / browserenum），写成非法值会在
    落库时抛 1265 Data truncated（HTTP 500）；这里提前归一/拦截：
    - 空值（None / '' / 全空格）→ None（视为「未提供」）；
    - 大小写不同的合法值（前端传 edge，枚举成员是 Edge）→ 归一为枚举成员字面量；
    - 其余非法值 → ValueError，由 FastAPI 统一转成 400 参数校验失败。
    """
    if value is None:
        return None
    if isinstance(value, str):
        if not value.strip():
            return None
        for member in enum_cls:
            if member.value.lower() == value.strip().lower():
                return member.value
    raise ValueError(
        f"{field_name} 取值非法: {value!r}，可选值: {[m.value for m in enum_cls]}"
    )


class BrowserFingerprintEditableParams(BlankStringToNoneModel):
    """用户可编辑的浏览器指纹字段（update / upsert 共用）。

    入参归一由 BlankStringToNoneModel 统一完成：前端表单的空白字符串一律按「未提供」（None）处理，
    避免 ENUM 列写入 '' 报 1265、避免空串冲掉指纹生成器填好的默认值。
    服务层配合使用 exclude_none，即可保证「未提供」的字段不覆盖生成值/原有值。
    平台/浏览器额外做大小写无关的枚举校验。
    """

    fingerprint_int: Int32 | None = None
    fingerprint_platform: str | None = None
    fingerprint_platform_version: str | None = None
    fingerprint_browser: str | None = None
    fingerprint_brand_version: str | None = None
    fingerprint_real_version: str | None = None
    fingerprint_hardware_concurrency: int | None = None
    fingerprint_gpu_vendor: str | None = Field(
        None,
        description=f"GPU 厂商；仅 Chrome {GPU_OVERRIDE_LAST_SUPPORTED_MAJOR} 及以下内核生效，"
        f"更高版本由指纹种子决定实际 GPU",
    )
    fingerprint_gpu_renderer: str | None = Field(
        None,
        description=f"GPU 渲染器；仅 Chrome {GPU_OVERRIDE_LAST_SUPPORTED_MAJOR} 及以下内核生效，"
        f"更高版本由指纹种子决定实际 GPU",
    )
    lang: str | None = None
    accept_lang: str | None = None
    timezone: str | None = None
    proxy_server: str | None = None
    proxy_bypass: str | None = None
    custom_name: str | None = None

    # === 屏幕 / 窗口尺寸 ===
    # screen 是操作系统报告的屏幕分辨率；viewport 是页面可见区域（window.innerWidth）。
    # 两者不能随便填：headful 窗口外框固定占 8×131，必须保证
    # viewport + 外框 <= screen，否则 window.outerWidth/Height 会大于 screen，
    # 指纹检测一眼就能看穿。service 层会按「视口是上限」自动收敛。
    patchright_screen_width: int | None = Field(
        None,
        ge=MIN_SCREEN_WIDTH,
        le=MAX_SCREEN_WIDTH,
        description="屏幕宽度（screen.width），必须能容纳视口 + 浏览器窗口外框",
    )
    patchright_screen_height: int | None = Field(
        None,
        ge=MIN_SCREEN_HEIGHT,
        le=MAX_SCREEN_HEIGHT,
        description="屏幕高度（screen.height），必须能容纳视口 + 浏览器窗口外框",
    )
    patchright_viewport_width: int | None = Field(
        None,
        ge=MIN_VIEWPORT_WIDTH,
        le=MAX_VIEWPORT_WIDTH,
        description="页面视口宽度（window.innerWidth）；超过 screen 可容纳范围时自动收敛",
    )
    patchright_viewport_height: int | None = Field(
        None,
        ge=MIN_VIEWPORT_HEIGHT,
        le=MAX_VIEWPORT_HEIGHT,
        description="页面视口高度（window.innerHeight）；超过 screen 可容纳范围时自动收敛",
    )

    @field_validator("fingerprint_platform", mode="before")
    @classmethod
    def normalize_platform(cls, v):
        return _canonical_enum_value(v, PlatformEnum, "fingerprint_platform")

    @field_validator("fingerprint_browser", mode="before")
    @classmethod
    def normalize_browser(cls, v):
        return _canonical_enum_value(v, BrowserEnum, "fingerprint_browser")

    @field_validator("proxy_bypass", mode="before")
    @classmethod
    def normalize_bypass(cls, v):
        """归一化代理绕过列表（分号/空格 → 逗号），非法规则直接报 400。"""
        return normalize_proxy_bypass(v)


class BrowserFingerprintUpdateParams(BaseBrowserId, BrowserFingerprintEditableParams):
    """更新浏览器指纹参数"""


class BrowserFingerprintUpsertParams(
    BaseBrowserIdOptional, BrowserFingerprintEditableParams
):
    """创建或更新浏览器指纹参数 (upsert)"""

    # 覆盖基类字段以补出参文档（MCP 工具 schema 直接用这份 description）：
    # 不传 = 新建一个浏览器；传 = 更新该浏览器的指纹
    browser_id: int | str | None = Field(
        default=None,
        description="浏览器 id（雪花 id）；不传表示新建浏览器，传入表示更新该浏览器指纹",
    )

    @field_validator("proxy_server", mode="before")
    @classmethod
    def validate_proxy_server(cls, v: str):
        # 语义值不参与 host:port 校验：
        # "none" = 显式不使用代理；"pool" = 显式使用服务端默认代理（IPv6 代理池）
        if is_direct_proxy(v):
            return DIRECT_PROXY_SERVER
        if is_pool_proxy(v):
            return POOL_PROXY_SERVER
        if v is not None and v.strip():
            split_proxy = v.split(":")
            if len(split_proxy) == 2:
                ...
            elif len(split_proxy) == 3:
                if "@" in v:
                    helper = [_.split(":") for _ in v.split("@")]
                    split_proxy = [x for y in helper for x in y]
                    cls.split_helper(split_proxy, v)
                else:
                    raise SplitError(f"Proxy Format ({v}) isnt supported")
            elif len(split_proxy) == 4:
                cls.split_helper(split_proxy, v)
            else:
                raise SplitError(f"Proxy Format ({v}) isnt supported")
        return v

    @classmethod
    def split_helper(cls, split_proxy: List[str], proxy: str) -> None:
        """
        Helper function to split and parse the proxy string into its components.

        Args:
            split_proxy (List[str]): A list containing the components of the proxy string.
        """
        if not any(_.isdigit() for _ in split_proxy):
            raise SplitError("No ProxyPort could be detected")
        elif not split_proxy[3].isdigit():
            ...
        elif not split_proxy[3].isdigit():
            raise SplitError(f"Proxy Format ({proxy}) isnt supported")


class BrowserFingerprintQueryParams(BaseBrowserId):
    """查询浏览器指纹参数"""

    ...


class BrowserFingerprintDeleteParams(BaseBrowserId):
    """删除浏览器指纹参数"""

    ...


class BrowserFingerprintListParams(BasePaginationReq):
    """分页查询浏览器指纹参数"""

    ...


class BrowserFingerprintRenameParams(BlankStringToNoneModel):
    """重命名浏览器指纹参数（空白名按「未提供」处理）"""

    custom_name: str | None = None


# ========================
# 浏览器指纹相关响应
# ========================


class BrowserFingerprintCreateResp(BaseUserMid, BaseBrowserId):
    """创建浏览器指纹响应"""

    ...


class BrowserFingerprintUpdateResp(BaseUserMid, BaseBrowserId, BaseFeedbackInfo):
    """更新浏览器指纹响应"""

    ...


class BrowserFingerprintDeleteResp(BaseUserMid, BaseBrowserId, BaseFeedbackInfo):
    """删除浏览器指纹响应"""

    ...


class BrowserFingerprintRenameResp(BaseUserMid, BaseBrowserId, BaseFeedbackInfo):
    """重命名浏览器指纹响应"""

    custom_name: str | None = None


class BrowserFingerprintQueryResp(UserBrowserInfoWithoutPlugin):
    """查询浏览器指纹响应"""

    ...


class BrowserExecVersionInfo(SQLModel):
    """可选浏览器真实版本（数据源：browser_exec_info.json）

    前端「真实版本」下拉直接消费该模型；``full_version`` 是唯一可选值，
    ``major_version`` 供展示，``is_installed`` 用于提示二进制是否已落盘。
    """

    full_version: str = Field(..., description="真实版本（完整版本号，唯一可选值）")
    major_version: str = Field(..., description="主版本号")
    browser_ua: str = Field(..., description="与该版本二进制的 User-Agent")
    exec_name: str = Field(..., description="AppImage 文件名")
    is_installed: bool = Field(..., description="二进制是否已落盘")


# ========================
# 浏览器操作相关请求参数
# ========================


class BrowserOperationOpenUrlParams(BaseBrowserId):
    """打开浏览器URL参数"""

    url: str
    headless: bool = False


class BrowserOperationScreenshotParams(BaseBrowserId):
    """浏览器截图参数"""

    full_page: bool = True
    headless: bool = False
    image_type: str | None = "png"


class BrowserOperationReleaseParams(BaseBrowserId):
    """释放浏览器参数"""

    ...


# ========================
# 浏览器操作相关响应
# ========================


class BrowserOperationOpenUrlResp(SQLModel):
    """打开浏览器URL响应"""

    title: str | None = None
    current_url: str


class BrowserOperationScreenshotResp(SQLModel):
    """浏览器截图响应"""

    image_base64: str


class BrowserOperationReleaseResp(BaseUserMid, BaseBrowserId):
    """释放浏览器响应"""

    is_success: bool = True


__all__ = [
    # Fingerprint Params
    "BrowserFingerprintEditableParams",
    "BrowserFingerprintCreateParams",
    "BrowserFingerprintUpdateParams",
    "BrowserFingerprintUpsertParams",
    "BrowserFingerprintQueryParams",
    "BrowserFingerprintDeleteParams",
    "BrowserFingerprintListParams",
    "BrowserFingerprintRenameParams",
    # Fingerprint Resp
    "BrowserFingerprintCreateResp",
    "BrowserFingerprintUpdateResp",
    "BrowserFingerprintDeleteResp",
    "BrowserFingerprintRenameResp",
    "BrowserFingerprintQueryResp",
    "BrowserExecVersionInfo",
    # Operation Params
    "BrowserOperationOpenUrlParams",
    "BrowserOperationScreenshotParams",
    "BrowserOperationReleaseParams",
    # Operation Resp
    "BrowserOperationOpenUrlResp",
    "BrowserOperationScreenshotResp",
    "BrowserOperationReleaseResp",
]
