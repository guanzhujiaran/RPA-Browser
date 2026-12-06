"""循环每轮冷却（`iteration_wait_seconds`）的可配置化测试

背景：冷却秒数过去只能写死在动作 JSON 里，各循环写法还不统一——配了的循环
按固定值等，没配的会被引擎把循环体尾部 wait 随机放大到 10~30s，同一套动作里
节奏忽快忽慢，还会把单轮耗时顶到 4 分钟以上。

现在口径：
    1. 动作 JSON 写 ``{{变量}}`` 模板，运行时按**工作流变量**取值
       （工作流设置里改变量即可调节奏，不必改动作）；
    2. 写数字仍然有效（向后兼容），变量缺失/非法时回落服务端默认值；
    3. 只要「显式配置了冷却」（数字或模板），引擎就**不再**随机放大尾部 wait。
"""

from __future__ import annotations

import pytest

from app.models.execution.action_params import LoopParams
from app.services.execution.pipeline import (
    LoopStep,
    Pipeline,
    _coerce_seconds,
    _parse_iteration_wait,
)
from app.services.execution.scope import Scope

TEMPLATE = "{{loop_iteration_wait_seconds}}"


# ────────────────────────── 参数模型校验 ──────────────────────────


def test_loop_params_accepts_template():
    params = LoopParams.model_validate({"iteration_wait_seconds": TEMPLATE})

    assert params.iteration_wait_seconds == TEMPLATE


def test_loop_params_normalizes_numeric_string():
    assert LoopParams.model_validate({"iteration_wait_seconds": "5"}).iteration_wait_seconds == 5.0


def test_loop_params_rejects_non_numeric():
    with pytest.raises(ValueError):
        LoopParams.model_validate({"iteration_wait_seconds": "五秒"})


def test_loop_params_rejects_out_of_range():
    with pytest.raises(ValueError):
        LoopParams.model_validate({"iteration_wait_seconds": 601})


# ────────────────────────── 构建期解析 ──────────────────────────


@pytest.mark.parametrize(
    ("raw", "literal", "template"),
    [
        (TEMPLATE, 0.0, TEMPLATE),
        (5, 5.0, ""),
        ("5", 5.0, ""),
        (0, 0.0, ""),
        (None, 0.0, ""),
        ("", 0.0, ""),
        ("abc", 0.0, ""),
    ],
)
def test_parse_iteration_wait(raw, literal, template):
    assert _parse_iteration_wait(raw) == (literal, template)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(5, 5.0), (" 5 ", 5.0), ("", None), (None, None), ("{{x}}", None), (-1, None), (True, None)],
)
def test_coerce_seconds(raw, expected):
    assert _coerce_seconds(raw) == expected


# ────────────────────────── 运行时解析 ──────────────────────────


def _loop(**kwargs) -> LoopStep:
    return LoopStep(action_id="loop", name="测试循环", **kwargs)


def test_template_resolved_from_workflow_variable():
    """工作流变量赋值 → 按变量走"""
    scope = Scope({"loop_iteration_wait_seconds": 8})

    assert _loop(iteration_wait_template=TEMPLATE).resolve_iteration_wait(scope) == 8.0


def test_template_from_string_variable():
    scope = Scope({"loop_iteration_wait_seconds": "2.5"})

    assert _loop(iteration_wait_template=TEMPLATE).resolve_iteration_wait(scope) == 2.5


def test_missing_variable_falls_back_to_server_default():
    """变量没配：回落服务端默认值（0 = 不额外等待），不报错"""
    loop = _loop(iteration_wait_template=TEMPLATE)

    assert loop.resolve_iteration_wait(Scope({})) == 0.0


def test_missing_variable_falls_back_to_literal():
    loop = _loop(iteration_wait_seconds=3.0, iteration_wait_template=TEMPLATE)

    assert loop.resolve_iteration_wait(Scope({})) == 3.0


def test_invalid_value_falls_back_without_raising():
    scope = Scope({"loop_iteration_wait_seconds": "很长"})

    assert _loop(iteration_wait_template=TEMPLATE).resolve_iteration_wait(scope) == 0.0


def test_literal_config_still_works():
    assert _loop(iteration_wait_seconds=2.0).resolve_iteration_wait(Scope({})) == 2.0


# ────────────────────────── 与随机冷却的互斥 ──────────────────────────


def test_template_config_disables_random_tail_wait():
    """配了模板就算「显式配置」：不能再叠加 10~30s 随机冷却"""
    body = Pipeline([])
    body.steps.append(_wait_step(timeout_ms=3000))
    loop = _loop(iteration_wait_template=TEMPLATE, loop_items_var="items")

    assert loop.has_iteration_wait_config is True
    assert loop._randomize_trailing_wait(body) == 0.0
    assert (body.steps[-1].params or {}).get("timeout") == 3000


def test_unconfigured_loop_still_randomizes():
    body = Pipeline([])
    body.steps.append(_wait_step(timeout_ms=3000))
    loop = _loop(loop_items_var="items")

    randomized = loop._randomize_trailing_wait(body)

    assert 10 <= randomized <= 30


def _wait_step(timeout_ms: int):
    from app.services.execution.pipeline import AtomicStep

    return AtomicStep(action_id="wait", params={"timeout": timeout_ms})
