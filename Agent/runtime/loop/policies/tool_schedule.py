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

from Agent.runtime.tooling.tool_names import APPLY_TIMELINE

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
    """同批互斥的写入调用标识。

    普通工作稿编辑可串行对齐版本。预览绑定的提案必须单独提交，
    不能把它或同批其他编辑自动迁移到未经试算的新版本。
    """
    scopes: dict[str, list[Any]] = {}
    for call in calls:
        descriptor = get_descriptor(call.name)
        if descriptor and descriptor.mutation_scope:
            scopes.setdefault(descriptor.mutation_scope, []).append(call)
    if not any(call.name == APPLY_TIMELINE for call in scopes.get("working_plan", ())):
        scopes.pop("working_plan", None)
    return {call.tool_call_id for group in scopes.values()
            if len(group) > 1 for call in group}


def finalization_blocked(state, descriptor) -> bool:
    """任务收尾预留门：收尾期暂停 descriptor 未声明 ``finalization`` 的调用。

    收尾预留只暂停新的对外研究，不是版本冲突。
    """
    return bool(state.get("task_finalizing")) and bool(
        descriptor is not None and not descriptor.finalization)
