# -*- coding: utf-8 -*-
"""批级工具调度决策纯函数。

本模块提供以下调度决策：
- 阶段工具面（``stage_allowed_tools``）：运行期集合与任务声明白名单的
  唯一交集口径；
- 保存窗口（``SAVE_WINDOW_TOOLS``/``save_window_active``/
  ``narrow_to_save_window``）：域策略声明的收窄工具面——"先保存再研究"
  只看 owner 状态（有无工作版本）与剩余墙钟，不是固定轮次；
- ``mutation_scope`` 互斥与 finalization 门谓词（供 ``_plan_tool_batch``
  消费；journal/执行编排仍留在内核）；
- 规划激活技能声明（``PLANNING_ACTIVATION_SKILL_NAMES``）：集中声明触发
  规划上下文激活的技能名，供内核统一消费。

本模块是内核允许出现工具名/技能名字面量的策略位置。
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from typing import Any

from Agent.core.contracts import utc_now
from Agent.core.contracts.tool_names import START_PLANNING_TOOL, UPDATE_DRAFT_TOOL
from Agent.runtime.tooling.tool_names import EDIT_TOOL_NAMES, READ_WORKING_DRAFT

#: 保存窗口可用的工具面：编辑、读取当前工作稿、提问与收藏。
#: 规划已激活且尚无任何工作版本、墙钟已过半时，研究类工具暂时收起，
#: 先把已经掌握的内容保存成可继续编辑的行程，再恢复研究补齐细节。
#: 这不是固定轮次：只看 owner 状态（有无工作版本）与本 Run 剩余墙钟。
SAVE_WINDOW_TOOLS = frozenset({
    *EDIT_TOOL_NAMES,
    START_PLANNING_TOOL,
    UPDATE_DRAFT_TOOL,
    READ_WORKING_DRAFT,
    "ask_user",
    "get_favorites",
    # 发现入口不占研究预算；若一并隐藏，先 start_planning 尚未加载技能的
    # Run 在保存窗口会连编辑工具（延迟披露）都看不到，无法保存第一版。
    "load_skill",
    "search_tools",
})

#: load_skill 成功返回这些技能名 → 规划上下文激活。
#: 集中常量声明；后续可由技能元数据 ``activates_planning`` 承载。
PLANNING_ACTIVATION_SKILL_NAMES = frozenset({"travel-planning", "plan-revision"})


def stage_allowed_tools(rt, task) -> tuple[str, ...] | None:
    """将运行期可用工具收窄到任务阶段白名单。

    返回 None 表示没有额外限制，返回空元组表示拒绝全部工具。
    """
    allowed = getattr(rt, "allowed_tools", None)
    stage = tuple(getattr(task, "allowed_tools", ()) or ()) if task is not None else ()
    if not stage:
        return allowed
    if allowed is None:
        # 运行期不限制时，阶段白名单就是唯一限制（不能因为 None 而放行全量）。
        return stage
    return tuple(name for name in allowed if name in stage)


def save_window_active(rt, state: Mapping[str, Any], deadline) -> bool:
    """是否进入“先保存再研究”窗口（仅无任务的规划且零工作版本）。"""
    # 任务（报告/其他 TaskContract）有自己的阶段白名单与收尾预留；保存窗口
    # 只服务普通规划轮，不能把报告阶段的保存工具隐藏掉。
    if state.get("task_policy_key"):
        return False
    if not state.get("planning_active") or state.get("planning_has_revision"):
        return False
    wall = float(getattr(getattr(rt, "limits", None), "wall_clock_deadline_seconds", 0) or 0)
    if wall <= 0:
        return False
    try:
        remaining = (deadline - utc_now()).total_seconds()
    except (TypeError, ValueError):
        return False
    return remaining <= wall * 0.5


def narrow_to_save_window(allowed, *, active: bool):
    """保存窗口内的工具面；窗口外原样返回（不增加任何限制）。"""
    if not active:
        return allowed
    if allowed is None:
        return tuple(sorted(SAVE_WINDOW_TOOLS))
    return tuple(sorted(set(allowed) & SAVE_WINDOW_TOOLS))


def conflicting_parallel_ids(calls: Iterable[Any],
                             get_descriptor: Callable[[str], Any]) -> set[str]:
    """非 working_plan 的 ``mutation_scope`` 同批互斥：冲突调用 id 集合。

    working_plan 同批多个写调用由执行段串行链式应用（服务端对齐版本），
    不进入互斥。
    """
    scopes: dict[str, list[Any]] = {}
    for call in calls:
        descriptor = get_descriptor(call.name)
        if (descriptor and descriptor.mutation_scope
                and descriptor.mutation_scope != "working_plan"):
            scopes.setdefault(descriptor.mutation_scope, []).append(call)
    return {call.tool_call_id for group in scopes.values()
            if len(group) > 1 for call in group}


def finalization_blocked(state, descriptor) -> bool:
    """任务收尾预留门：收尾期暂停 descriptor 未声明 ``finalization`` 的调用。

    收尾预留只暂停新的对外研究，不是版本冲突。
    """
    return bool(state.get("task_finalizing")) and bool(
        descriptor is not None and not descriptor.finalization)
