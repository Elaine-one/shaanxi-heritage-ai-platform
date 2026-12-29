# -*- coding: utf-8 -*-
"""BudgetFinalizer：最终上下文投影的唯一预算校验/报告出口。

职责边界：
- 校验对象是**最终投影后的 sections**（``ConversationContextModel._prepare``
  的最终 compose 产物）；初装配（``PriorityContextAssembler``）仍保留自身
  的 per-source/total 裁剪，两者不重复执行裁剪。
- 以"断言不超预算 + 报告"方式挂入（不改初装配裁剪行为）：超限只记
  结构化日志并返回 ``within=False`` 的报告，**不抛错、不裁剪**——最终
  超窗仍由 provider 预检（``CONTEXT_OVERFLOW``）按既有路径收束。
- ``budget_report`` 供 ``context_status`` 观测接入（各源 token、总量与
  预算余量），当前仅内部函数/日志，不扩事件 schema。

limit 口径：传入 **窗口可用量**（``ContextBudgetSpec.
available_tokens = 窗口−预留输出−安全余量``，经
``ConversationContextPolicy.available_tokens``），与 provider 预检同源。
最终投影在初装配（受 ``assembly_tokens`` 约束）之上合法叠加会话窗口/技能
资产/运行摘要，用初装配预算断言会把正常输入误报为超限。
"""

from __future__ import annotations

import logging
from collections import defaultdict
from typing import Any, Mapping

from Agent.core.contracts import ContextOutput
from Agent.runtime.models.token_estimation import estimate_wire_tokens

__all__ = ["budget_report", "finalize_budget"]

_LOG = logging.getLogger(__name__)


def budget_report(context: ContextOutput, *, limit: int) -> dict[str, Any]:
    """对最终 sections 生成分源 token 报告（观测口径，不做裁剪）。

    ``total_tokens`` 重算口径与会话层投影一致（``estimate_wire_tokens``，
    同源多段求和）；``limit`` 为窗口可用量（``ContextBudgetSpec.
    available_tokens``，经 ``ConversationContextPolicy.available_tokens``
    传入，与 provider 预检同源）。
    """
    per_source: dict[str, int] = defaultdict(int)
    recomputed = 0
    for section in context.sections:
        text = str(section.get("text") or "")
        if not text:
            continue
        tokens = estimate_wire_tokens(text)
        recomputed += tokens
        key = str(section.get("source") or "unknown")
        per_source[key] += tokens
    return {
        "total_tokens": recomputed,
        "reported_total_tokens": context.total_tokens,
        "limit_tokens": int(limit),
        "within": recomputed <= int(limit),
        "per_source_tokens": dict(sorted(per_source.items())),
    }


def finalize_budget(context: ContextOutput, *, limit: int,
                    origin: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """断言最终 sections 不超总预算；超限记结构化日志（行为不变）。

    返回 ``budget_report`` 结果；``origin``（thread/run 等定位信息）只进
    日志字段，不进入事件。
    """
    report = budget_report(context, limit=limit)
    if not report["within"]:
        _LOG.warning(
            "context budget exceeded (origin=%s): total=%s limit=%s per_source=%s",
            dict(origin or {}), report["total_tokens"], report["limit_tokens"],
            report["per_source_tokens"])
    return report
