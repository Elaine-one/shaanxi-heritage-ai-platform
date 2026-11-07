# -*- coding: utf-8 -*-
"""报告生成意图判定（工具授权边界；runtime 层无 tools 依赖）。

报告工具（begin_report_task / save_travel_report）只允许由**报告卡**或
**明确的生成请求**触发。判定从 tools 层下沉到这里，使 harness 能在
组装工具面时复用同一判据：没有报告意图的 Run 里这两个工具**本来就
不可调用**（调用会被拒绝），其 schema 常驻每步输入纯属浪费。

只做一件事：``explicit_report_request`` 的正则判定（保守、宁漏不误）
与 ``report_intent_allowed`` 的组合。不承载任何业务状态。
"""
from __future__ import annotations

import re
from typing import Any, Mapping

__all__ = [
    "REPORT_SAVE_TOOL", "REPORT_TASK_TOOL", "REPORT_TOOL_NAMES",
    "explicit_report_request", "report_intent_allowed",
]

REPORT_SAVE_TOOL = "save_travel_report"
REPORT_TASK_TOOL = "begin_report_task"
#: 仅由报告意图触发、无意图时不可调用的工具——工具面组装据此收窄。
REPORT_TOOL_NAMES = frozenset({REPORT_TASK_TOOL, REPORT_SAVE_TOOL})

#: 报告只允许由**报告卡**或**明确的生成请求**触发。
_REPORT_NOUN = r"(攻略|报告|行程单|路书)"
_REPORT_VERB = r"(生成|制作|做|出|更新|重新生成|整理成|导成|来一份|给我一份|要一份)"
_REPORT_NEGATIVE = re.compile(
    r"(不要|不用|别|先不|暂时不|不需要).{0,6}(生成|制作|做|出|更新)")
_REPORT_QUESTION = re.compile(
    r"(怎么|如何|为什么|能不能|可不可以|可以吗|是否|要不要|吗|呢)")
_REPORT_REQUEST = re.compile(
    rf"(?:{_REPORT_VERB}.{{0,24}}{_REPORT_NOUN}"
    rf"|{_REPORT_NOUN}.{{0,24}}{_REPORT_VERB}"
    rf"|(?:帮我|给我|我要|我想要).{{0,24}}{_REPORT_NOUN})")


def explicit_report_request(text: str) -> bool:
    """用户原话是否是明确的报告生成请求（保守判定，宁漏不误）。

    允许："帮我生成攻略" / "给我出一份行程单" / "更新一下攻略"。
    不允许："帮我安排一下" / "怎么生成攻略" / "不要生成攻略" / "继续"。
    问句只有在带"帮我/给我/我要/我想要"时才当作请求（"能帮我生成攻略吗"）。
    """
    text = str(text or "").strip()
    if not text or _REPORT_NEGATIVE.search(text):
        return False
    if not _REPORT_REQUEST.search(text):
        return False
    if _REPORT_QUESTION.search(text) and not re.search(
            r"(帮我|给我|我要|我想要)", text):
        return False
    return True


def report_intent_allowed(execution_context: Mapping[str, Any] | None) -> bool:
    """报告卡动作或用户原话的显式生成请求，二者之一即允许。"""
    context = execution_context or {}
    return bool(context.get("report_action")) or explicit_report_request(
        str(context.get("_user_input") or ""))
