"""
截图类 Action - Screenshot
"""

from typing import Dict, Any, List

import base64
import time
from loguru import logger

from app.config import settings
from app.services.execution.actions.base import ActionResult, BaseAction, register_action_class
from app.models.execution.action_params import ScreenshotParams, ScreenshotResult
from app.models.execution.enums import LocatorPickEnum
from app.models.database.workflow.models import BuiltinActionType
from app.services.execution.locator import resolve_target


class ScreenshotAction(BaseAction[ScreenshotParams]):
    """截图操作"""

    action_id: BuiltinActionType = BuiltinActionType.SCREENSHOT
    action_type: BuiltinActionType = BuiltinActionType.SCREENSHOT
    params: ScreenshotParams

    @classmethod
    def new_action(
        cls,
        *,
        mid: int,
        page,
        variables: Dict,
        params: ScreenshotParams | None = None,
        timeout: int = 30000,
        input_vars: Dict | None = None,
        output_vars: List[str] | None = None,
        action_name: str | None = None,
    ):
        safe_params = cls._convert_params(params or {})
        kwargs = {
            "action_id": cls.action_id,
            "action_type": cls.action_type,
            "mid": mid,
            "page": page,
            "params": safe_params,
            "timeout": timeout,
            "input_vars": input_vars or {},
            "output_vars": output_vars or [],
            "variables": variables or {},
        }
        if action_name is not None:
            kwargs["_action_name"] = action_name
        return cls(**kwargs)

    @staticmethod
    def _encode_inline(image_bytes: bytes, limit: int) -> str:
        """按上限决定是否把截图内联成 base64（超限返回空串，仅回 size）。

        为什么要限制：base64 会随 ``last_output`` / 步骤结果活到本次运行结束，
        调试模式下还会写进操作日志；全页 PNG 动辄几十 MB，多页面并行时
        明显顶高进程堆。上限按「编码后长度」判断，超限时直接不编码，
        避免为了丢弃又先分配一份 base64。
        """
        effective_limit = limit or settings.screenshot_max_inline_bytes
        if effective_limit > 0:
            encoded_len = 4 * ((len(image_bytes) + 2) // 3)
            if encoded_len > effective_limit:
                logger.warning(
                    f"[ScreenshotAction] 截图 {len(image_bytes)} 字节，"
                    f"base64 约 {encoded_len} 字符超过内联上限 {effective_limit}，"
                    f"仅返回 size"
                )
                return ""
        return base64.b64encode(image_bytes).decode()

    async def _execute(self) -> ActionResult[ScreenshotResult]:
        start_time = time.time()

        valid, error_msg, validated_params = self.validate_params_with_model(
            self.params
        )
        if not valid:
            return ActionResult(
                success=False,
                error=error_msg,
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )

        locator_spec = validated_params.locator
        img_type = str(validated_params.type)
        quality = validated_params.quality
        full_page = validated_params.full_page
        omit_background = validated_params.omit_background
        timeout = validated_params.timeout

        try:
            # 构建 screenshot 参数字典（符合 Playwright API）
            screenshot_params = {"type": img_type}

            # JPEG 格式需要 quality 参数
            if img_type.lower() in ["jpeg", "jpg"]:
                screenshot_params["quality"] = quality

            # omit_background 仅 png 格式支持
            if img_type.lower() == "png" and omit_background:
                screenshot_params["omit_background"] = omit_background

            if timeout != 30000:
                screenshot_params["timeout"] = timeout

            if locator_spec is not None:
                # Locator.screenshot() 不支持 full_page 参数
                target = await resolve_target(
                    self.page,
                    locator_spec,
                    validated_params.fallbacks,
                    timeout_ms=timeout,
                    default_pick=LocatorPickEnum.STRICT,
                )
                logger.info(
                    f"[ScreenshotAction] 元素截图参数: {screenshot_params} "
                    f"命中={target.description}"
                )
                image_bytes = await target.locator.screenshot(**screenshot_params)
            else:
                # Page.screenshot() 支持 full_page 参数
                if full_page:
                    screenshot_params["full_page"] = full_page

                logger.info(f"[ScreenshotAction] 页面截图参数: {screenshot_params}")
                image_bytes = await self.page.screenshot(**screenshot_params)

            image_size = len(image_bytes)
            image_base64 = self._encode_inline(
                image_bytes, validated_params.max_inline_bytes
            )
            # 二进制副本用完即丢：编码后同时留着 bytes 与 base64 等于双份占用
            del image_bytes

            return ActionResult(
                success=True,
                data={
                    "format": img_type,
                    "size": image_size,
                    "base64": image_base64,
                    "omitted": image_base64 == "" and image_size > 0,
                },
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )

        except Exception as e:
            logger.error(f"[ScreenshotAction] 截图操作执行异常: {e}")
            return ActionResult(
                success=False,
                error=str(e),
                execution_time=time.time() - start_time,
                action_id=self.metadata.id,
                action_name=self.metadata.name,
            )


# 自注册进内置动作注册表（base 的依赖倒置槽位，供控制流策略层按 action_id 查找）

register_action_class(ScreenshotAction)
