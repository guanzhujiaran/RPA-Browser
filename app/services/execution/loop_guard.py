"""循环通用护栏（轮次 / 时长上限）。

内置动作必须通用：这里**只数轮次和墙钟时长**，不含任何站点 / 域名 / 业务判断。
业务节奏、跳过条件仍由动作 JSON（break/continue 条件、on_error）表达。

为什么要护栏：批量循环动辄跑十几小时（523 轮 × 2min），一旦循环条件写错或数据源
异常膨胀，运行会无限膨胀——堆、swap、操作日志一起涨。护栏触发时循环收口并记一条
WARNING，由调用方按自身 ``on_error`` 策略决定「容忍继续」还是「判失败」
（见 docs/长跑运行内存加固计划书.md §3.5）。

默认 0 = 不限制，存量工作流行为完全不变；需要时可用动作参数
（``max_iterations`` / ``max_duration_seconds``）或服务端配置开启。
"""

from __future__ import annotations

import time

from loguru import logger

from app.config import settings


class LoopLimitGuard:
    """单层循环的护栏状态（一次循环实例一个，不跨轮共享）。

    Args:
        max_iterations: 最多执行轮次；<=0 表示不限制。
        max_duration_seconds: 最长运行秒数；<=0 表示不限制。
        name: 循环显示名（仅用于日志，便于定位是哪一层循环被收口）。
    """

    def __init__(
        self,
        *,
        max_iterations: int = 0,
        max_duration_seconds: float = 0.0,
        name: str = "",
    ) -> None:
        self.max_iterations = max(0, int(max_iterations or 0))
        self.max_duration_seconds = max(0.0, float(max_duration_seconds or 0))
        self.name = name or "loop"
        self._started_at = time.monotonic()
        #: 命中护栏后的可读原因（None = 未命中）
        self.tripped_reason: str | None = None

    @property
    def enabled(self) -> bool:
        """是否配置了任一上限（都关时调用方可以完全跳过检查）。"""
        return self.max_iterations > 0 or self.max_duration_seconds > 0

    @property
    def elapsed_seconds(self) -> float:
        return max(0.0, time.monotonic() - self._started_at)

    def check(self, executed: int) -> str | None:
        """检查是否已超限（幂等：一旦命中就固定同一个原因）。

        Args:
            executed: 已执行（进入体内）的轮次。

        Returns:
            命中时返回原因文案，否则 None。命中会记一条 WARNING（只记一次）。
        """
        if self.tripped_reason is not None:
            return self.tripped_reason
        if self.max_iterations > 0 and executed >= self.max_iterations:
            self.tripped_reason = (
                f"已执行 {executed} 轮，达到上限 max_iterations={self.max_iterations}"
            )
        elif (
            self.max_duration_seconds > 0
            and self.elapsed_seconds >= self.max_duration_seconds
        ):
            self.tripped_reason = (
                f"已运行 {self.elapsed_seconds:.0f}s，"
                f"达到上限 max_duration_seconds={self.max_duration_seconds:.0f}s"
            )
        if self.tripped_reason is not None:
            logger.warning(
                f"[LoopGuard] 循环「{self.name}」被护栏收口：{self.tripped_reason}"
            )
        return self.tripped_reason


def build_loop_guard(
    *,
    max_iterations: int | None,
    max_duration_seconds: float | None,
    name: str = "",
) -> LoopLimitGuard:
    """按「动作参数 > 服务端默认」组装护栏（None / 0 都视为未设置）。"""
    effective_iterations = (
        int(max_iterations or 0)
        if max_iterations is not None
        else int(settings.workflow_loop_default_max_iterations or 0)
    )
    effective_duration = (
        float(max_duration_seconds or 0.0)
        if max_duration_seconds is not None
        else float(settings.workflow_loop_default_max_duration_seconds or 0.0)
    )
    return LoopLimitGuard(
        max_iterations=effective_iterations,
        max_duration_seconds=effective_duration,
        name=name,
    )


__all__ = ["LoopLimitGuard", "build_loop_guard"]
