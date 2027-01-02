# -*- coding: utf-8 -*-
"""工具回执账本：构建单轮 ``EditRoundFact`` 并交给领域 reducer。

内核只负责“存/取/交 reducer”：目标如何从调用提取、失败如何分类、
``working_receipts`` 如何被覆盖消解都在
``Agent.domain.planning_draft.edit_outcome``；本模块负责：

- 优先消费工具回执的结构化 ``edit_receipt``（成功在 ``content``、
  失败在 ``details``，见 ``core.contracts.tool_receipts``）；
- 缺失该字段的回执（测试替身或恢复现场重放）由领域
  ``build_round_fact`` 按同一目标口径推导（目标提取与失败分类均在
  domain，两条路径结果一致）；
- checkpoint 存量现场的 ``working_receipts`` 记录由 reducer 兼容读入
  （读取存量键、写入当前 schema，不引入常驻双轨）。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from Agent.core.contracts.tool_receipts import EDIT_RECEIPT_KEY
from Agent.runtime.tooling.tool_names import PREVIEW_TIMELINE
from Agent.domain.planning_draft.edit_outcome import (
    build_round_fact,
    reduce_requirements_review,
    reduce_round,
)

# 恢复时的核对回执与正常工具轮共用领域归并规则。
__all__ = ["reduce_requirements_review", "reduce_round_receipts"]


def reduce_round_receipts(receipts: Mapping[str, Any] | None,
                          calls: Sequence[Any], results: Sequence[Any], *,
                          rejected_ids, edit_tools: frozenset[str],
                          planning_tools: frozenset[str],
                          read_tool: str) -> dict[str, Any]:
    """结算一轮（未被执行门拒绝的）工具结果，返回新的 ``working_receipts``。

    被拒绝的调用从未执行，不计作真实编辑回执（与既有内核一致）。
    """
    facts = []
    participants = edit_tools | planning_tools | {read_tool, PREVIEW_TIMELINE}
    for call, result in zip(calls, results):
        if call.tool_call_id in rejected_ids or call.name not in participants:
            continue
        content = result.content if isinstance(result.content, Mapping) else {}
        if call.name == PREVIEW_TIMELINE and (
                result.name != call.name or result.tool_call_id != call.tool_call_id):
            continue
        error_text = str(result.error_message or result.error_code or "")[:300]
        structured = None
        if result.ok:
            structured = content.get(EDIT_RECEIPT_KEY)
        else:
            details = result.details if isinstance(result.details, Mapping) else {}
            structured = details.get(EDIT_RECEIPT_KEY)
            # 预检失败仍反馈给模型自纠，未执行的请求不计入编辑记录。
            if (details.get("executed") is False or not result.attempt_count) and not result.reconciled and not structured:
                continue
        # 结构化 edit_receipt 优先；旧形态回执（无该字段）由领域兜底
        # 推导——目标取自调用参数、失败分类取自领域错误码口径，与既有
        # 内核语义逐例等价（两条路径同一 build_round_fact）。
        facts.append(build_round_fact(
            call_id=call.tool_call_id, tool=call.name, ok=result.ok,
            arguments=dict(call.arguments or {}), content=content,
            error_text=error_text, details=result.details,
            structured_receipt=(structured
                                if isinstance(structured, Mapping) and structured
                                else None)))
    return reduce_round(receipts, facts, edit_tools=edit_tools,
                        planning_tools=planning_tools, read_tool=read_tool)
