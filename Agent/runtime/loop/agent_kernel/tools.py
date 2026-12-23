# -*- coding: utf-8 -*-
"""工具节点委托（批计划消费 + 恢复路径执行）。

职责分工（对应旧 ``tool_step`` 的搬迁）：

- **批级决策与并行执行**在 after_model 的批规划器（能力过滤、
  mutation_scope 互斥、收尾暂停、激活先行串行、调度批并行 + 失败取消
  兄弟）——plan 条目携带已固化的结果；
- 本中间件把 plan 条目回填为 ``ToolMessage``（模型可见文本与
  ``decode_history_messages`` 同口径；结构化字段随 artifact 供簿记结算）；
- ``kind == "scheduled"``（迁移/恢复位点：旧 pending_calls 映射，或批
  规划器提交前崩溃的现场）→ **整批** reconcile → 并行执行（旧 tool_step
  语义：兄弟调用不得早于整批对账启动）。并行的委托调用共享同一次批执行
  （首个到达者创建 Task，其余等待同一结果）——prior 用量只入账一次；
  崩溃重跑时 call 级回执保证恰好一次。

**fail-closed 边界**：无批计划的调用（内核装配错误/重放错位）一律抛
``VALIDATION_ERROR``，绝不直接执行；``ask_user`` 到达此处即装配错误
（ask 拦截中间件必须排在本中间件之前）。
"""

from __future__ import annotations

import asyncio
from typing import Any, Mapping

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage

from Agent.core.contracts import ErrorCode

from Agent.core.contracts import HarnessRuntimeError
from Agent.runtime.models.model import ToolCallRequest
from ..support import _deadline, _tool_result_from_dict, _tool_result_to_dict
from .adapter import ASK_USER_TOOL_NAME
from .execution import (
    build_tool_execution_context,
    execute_scheduled_batch,
    prior_round_usage,
    reconcile_journal_unknown,
    rendered_tool_content,
)

__all__ = ["ToolDelegateMiddleware"]


class ToolDelegateMiddleware(AgentMiddleware):
    """工具执行委托（必须排在 ask 拦截之后）。"""

    name = "tool_delegate"

    async def awrap_tool_call(self, request, handler):
        ctx = request.runtime.context
        rt = ctx.rt
        state = dict(request.state)
        call = request.tool_call
        name = str(call.get("name") or "")
        call_id = str(call.get("id") or "")
        if name == ASK_USER_TOOL_NAME:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.CHECKPOINT_FAILURE,
                message="ask_user 到达工具委托（中间件装配顺序错误）",
                run_id=ctx.run_id,
            )
        plan: dict[str, Any] = dict(state.get("batch_plan") or {})
        entry = plan.get(call_id)
        if not isinstance(entry, Mapping):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="工具调用缺少批级计划（内核装配错误），已停止执行",
                run_id=ctx.run_id,
            )
        if entry.get("kind") == "scheduled":
            task = getattr(ctx, "recovery_batch_task", None)
            if task is None:
                ctx.recovery_batch_task = task = asyncio.ensure_future(
                    self._run_recovery_batch(ctx, rt, state, plan))
            results, reuse_by_call = await task
            result, _reused = results[call_id]
            return ToolMessage(
                content=rendered_tool_content(result),
                tool_call_id=call_id, name=name,
                artifact={"result": _tool_result_to_dict(result),
                          **({"reused": True} if reuse_by_call.get(call_id) else {})},
            )
        result = _tool_result_from_dict(entry["result"])
        return self._tool_message(call_id, name, result)

    async def _run_recovery_batch(self, ctx, rt, state, plan):
        # 恢复路径与规划器同作用域（tool_step 阶段身份）。
        from .steps import (
            _lookup_task, _reject_disallowed_calls, _scope_stage,
            _stage_allowed_tools,
        )

        _scope_stage(ctx, state, "tool_step", int(state.get("tool_rounds", 0)))
        rt = ctx.rt
        # 恢复批次同样受阶段工具面约束（与 _plan_tool_batch 同源）：
        # 不仅传执行上下文，还要把阶段外调用改写成 reject 结果。
        effective_tools = _stage_allowed_tools(rt, _lookup_task(ctx))
        scheduled_ids = [cid for cid, e in plan.items()
                         if isinstance(e, Mapping) and e.get("kind") == "scheduled"]
        round_index = int(state.get("tool_rounds", 0))
        prior_events = rt.projector.list_after(ctx.run_id) if rt.tool_journal is not None else []
        emitted = {(e.type, e.payload.get("tool_call_id")) for e in prior_events
                   if e.payload.get("tool_round") == round_index}
        prior_usage = await prior_round_usage(ctx, round_index=round_index,
                                              prior_events=prior_events)
        call_objs = [
            ToolCallRequest(tool_call_id=cid,
                            name=str(plan[cid]["call"]["name"]),
                            arguments=dict(plan[cid]["call"].get("arguments") or {}))
            for cid in scheduled_ids
        ]
        tool_execution_context = build_tool_execution_context(
            ctx, state, deadline=_deadline(state),
            allowed_tool_names=effective_tools)
        # journal-unknown 对账必须先于能力拒绝：一条越权的写调用可能已经执行过，
        # 直接 reject 会把 unknown 结果掩盖成普通工具错误（与 planner 同序）。
        if rt.tool_journal is not None:
            for call in call_objs:
                await reconcile_journal_unknown(
                    ctx, call, state=dict(state), round_index=round_index,
                    tool_execution_context=tool_execution_context,
                    prior_usage=prior_usage)
        # 阶段外调用改写为 reject（与 planner 同源）；被拒调用也要有结果，
        # 否则委托层按 call_id 取结果会 KeyError。
        rejections = _reject_disallowed_calls(call_objs, effective_tools)
        if rejections:
            plan = {**plan, **rejections}
            scheduled_ids = [cid for cid, e in plan.items()
                             if isinstance(e, Mapping) and e.get("kind") == "scheduled"]
            call_objs = [call for call in call_objs if call.tool_call_id in scheduled_ids]
        reuse_by_call: dict = {}
        results = await execute_scheduled_batch(
            ctx, state, call_objs, round_index=round_index, emitted=emitted,
            tool_execution_context=tool_execution_context,
            prior_usage=prior_usage, reuse_by_call=reuse_by_call)
        for call_id, entry in rejections.items():
            results[call_id] = (_tool_result_from_dict(entry["result"]), False)
        return results, reuse_by_call

    @staticmethod
    def _tool_message(call_id: str, name: str, result) -> ToolMessage:
        return ToolMessage(
            content=rendered_tool_content(result),
            tool_call_id=call_id, name=name,
            artifact={"result": _tool_result_to_dict(result)},
        )
