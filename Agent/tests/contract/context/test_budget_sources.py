# -*- coding: utf-8 -*-
"""上下文预算单一来源契约。

1. AST 字面量守卫：上下文装配/投影/压缩层生产代码不得再出现
   16000/4000/24000/8000/8192/16384/32768/96000 等预算字面量——
   唯一白名单是 ``runtime/models/token_estimation.py``（resolve/driver
   函数所在）。
2. 四层预算数值来源唯一：会话/Run 策略缺省档与 ``from_spec(spec(None))``
   完全同值；``from_window`` 是 ``from_spec(resolve(...))`` 的薄包装。

范围说明：kernel 任务/段预算（``runtime/loop/policies/budget.py`` 等）
属于内核执行预算，不在上下文四层守卫范围内。
"""

import ast
from pathlib import Path

import pytest

from Agent.core.contracts import AssemblyBudget
from Agent.runtime.execution.run_context import RunContextPolicy
from Agent.runtime.models.token_estimation import (
    ContextBudgetSpec,
    derive_compaction_output_tokens,
    derive_run_layer_budgets,
    resolve_context_budgets,
)
from Agent.runtime.session.conversation_context import ConversationContextPolicy

_AGENT_ROOT = Path(__file__).resolve().parents[3]

#: 预算字面量黑名单（上下文四层；唯一白名单 = token_estimation.py）。
_BUDGET_LITERALS = frozenset({16000, 4000, 24000, 8000, 8192, 16384, 32768, 96000})

#: 守卫范围：上下文装配/投影/压缩层的生产模块（相对 Agent/ 路径）。
_GUARDED_MODULES = (
    "runtime/session/conversation_context.py",
    "runtime/session/planning_model.py",
    "runtime/session/context_binding.py",
    "runtime/execution/run_context.py",
    "context/step_context.py",
    "context/v1_context.py",
    "context/transcript_resolver.py",
    "context/budgets.py",
    "context/prepared.py",
    "bootstrap/composition.py",
)

_WHITELIST = {"runtime/models/token_estimation.py"}


def _int_literals(path: Path) -> set[int]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    values: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, int):
            values.add(node.value)
        elif (isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub)
              and isinstance(node.operand, ast.Constant)
              and isinstance(node.operand.value, int)):
            values.add(-node.operand.value)
    return values


@pytest.mark.parametrize("rel", _GUARDED_MODULES)
def test_no_budget_literals_outside_single_source(rel):
    path = _AGENT_ROOT / rel
    if not path.exists():
        pytest.skip(f"模块不存在（守卫清单先行）：{rel}")
    assert rel not in _WHITELIST
    offending = sorted(_int_literals(path) & _BUDGET_LITERALS)
    assert not offending, (
        f"{rel} 出现预算字面量 {offending}：上下文预算唯一来源是 "
        "runtime/models/token_estimation.py（resolve_context_budgets 及其"
        "纯派生函数），请在策略层改为 from_spec/工厂派生")


def test_token_estimation_is_the_whitelisted_source():
    assert _BUDGET_LITERALS <= _int_literals(_AGENT_ROOT / "runtime/models/token_estimation.py")


def _fields(policy) -> dict:
    return {name: getattr(policy, name)
            for name in policy.__dataclass_fields__}


def test_conversation_policy_defaults_equal_spec_none():
    spec = resolve_context_budgets(None)
    assert _fields(ConversationContextPolicy()) == _fields(
        ConversationContextPolicy.from_spec(spec))


def test_run_policy_defaults_equal_spec_none():
    spec = resolve_context_budgets(None)
    assert _fields(RunContextPolicy()) == _fields(RunContextPolicy.from_spec(spec))


@pytest.mark.parametrize("window,reserved", [
    (200000, None), (200000, 8192), (960000, 16384), (33000, 12288),
])
def test_from_window_is_from_spec_of_resolve(window, reserved):
    spec = resolve_context_budgets(window, reserved_output_tokens=reserved)
    kwargs = {} if reserved is None else {"reserved_output_tokens": reserved}
    assert _fields(ConversationContextPolicy.from_window(window, **kwargs)) == _fields(
        ConversationContextPolicy.from_spec(spec))
    assert _fields(RunContextPolicy.from_window(window, **kwargs)) == _fields(
        RunContextPolicy.from_spec(spec))


def test_spec_derivation_matches_legacy_formulas():
    """派生函数与原独立公式逐值一致（重构等价锚）。"""
    window, reserved = 200000, 16384
    spec = resolve_context_budgets(window, reserved_output_tokens=reserved)
    available = spec.available_tokens
    run = derive_run_layer_budgets(spec.context_window_tokens, available)
    # 会话层摘要输出与 Run 层 completion 同公式（原 min(8192, max(1024, available//4))）。
    assert run["completion_tokens"] == derive_compaction_output_tokens(available)
    assert spec.recent_tokens == min(4000, spec.history_tokens // 4)
    assert run["retain_tokens"] == min(8000, run["history_tokens"] // 3)
    assert run["summary_input_tokens"] == min(24000, available)
    assert run["skill_tokens"] == min(8000, available)
    # 预留字段默认 0（不计入预算扣减，行为不变）。
    assert spec.tool_surface_tokens == 0 and spec.fixed_notes_tokens == 0


def test_assembly_budget_construction_from_spec_only():
    """AssemblyBudget 的唯一构造点 = spec.assembly_tokens（装配接线口径）。"""
    spec = resolve_context_budgets(200000)
    budget = AssemblyBudget(total_tokens=spec.assembly_tokens, per_source_tokens={})
    assert budget.total_tokens == spec.assembly_tokens


def test_spec_fields_are_frozen():
    spec = resolve_context_budgets(200000)
    with pytest.raises(Exception):
        spec.history_tokens = 1  # type: ignore[misc]
    assert isinstance(spec, ContextBudgetSpec)
