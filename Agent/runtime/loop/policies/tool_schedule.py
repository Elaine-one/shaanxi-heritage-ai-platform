# -*- coding: utf-8 -*-
"""批级工具调度决策纯函数。

本模块提供以下调度决策：
- 阶段工具面（``stage_allowed_tools``）：运行期集合与任务声明白名单的
  唯一交集口径；
- ``mutation_scope`` 互斥与 finalization 门谓词（供 ``_plan_tool_batch``
  消费；journal/执行编排仍留在内核）；
- 规划激活技能声明（``PLANNING_ACTIVATION_SKILL_NAMES``）：集中声明触发
  规划上下文激活的技能名，供内核统一消费。

本模块是内核允许出现工具名/技能名字面量的策略位置。
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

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
