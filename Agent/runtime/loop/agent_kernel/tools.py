# -*- coding: utf-8 -*-
"""工具执行委托（P0-5 已验证形态：``wrap_tool_call`` → 既有 ``ToolExecutor``）。

批级**决策**由 after_model 的批规划完成（能力过滤、mutation_scope 互斥、
收尾暂停、激活先行）；本中间件按批计划执行：

- ``reject`` / ``activation``：返回批计划里已固化的结果（不重复执行、
  不重复发事件——事件已在规划时投影）；
- ``scheduled``：reconcile journal-unknown → journal 化执行
  （preflight/权限/schema/超时/重试全走既有 executor），结果以
  ``ToolMessage.artifact`` 携带结构化字段（ok/error_code/duration/
  reconciled/reused）——模型前钩子的簿记结算从 artifact 读取，崩溃恢复
  后仍可结算。

**fail-closed 边界**：无批计划的调用（内核装配错误/重放错位）一律抛
``VALIDATION_ERROR``，绝不直接执行；``ask_user`` 到达此处即装配错误
（ask 拦截中间件必须排在本中间件之前）。

P0 报告风险 7 的生产约束落点：所有执行都经本委托做 typed 映射；executor
的异常被 ``execute_one`` 归一为 ToolResult，journal 错误以
``HarnessRuntimeError`` 穿透（门面统一捕获）——没有裸异常静默路径。
"""

from __future__ import annotations

import asyncio
from typing import Any, Mapping

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.types import Command

from Agent.core.contracts import ErrorCode, EventType

from Agent.runtime.errors import HarnessRuntimeError
from Agent.runtime.model import ToolCallRequest
from ..graph_loop import _deadline, _tool_result_from_dict, _tool_result_to_dict
from .adapter import ASK_USER_TOOL_NAME
from .execution import (
    build_tool_execution_context,
    execute_journaled_call,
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
        if entry.get("kind") in ("reject", "activation"):
            result = _tool_result_from_dict(entry["result"])
            return ToolMessage(content=rendered_tool_content(result),
                               tool_call_id=call_id, name=name)
        # scheduled：reconcile → journal 化执行 → 结构化结果随 artifact 回填
        round_index = int(state.get("tool_rounds", 0))
        rt = ctx.rt
        prior_events = rt.projector.list_after(ctx.run_id) if rt.tool_journal is not None else []
        emitted = {(e.type, e.payload.get("tool_call_id")) for e in prior_events
                   if e.payload.get("tool_round") == round_index}
        prior_usage = await prior_round_usage(ctx, round_index=round_index,
                                              prior_events=prior_events)
        call_obj = ToolCallRequest(tool_call_id=call_id, name=name,
                                   arguments=dict(call.get("args") or {}))
        tool_execution_context = build_tool_execution_context(
            ctx, state, deadline=_deadline(state))
        if rt.tool_journal is not None:
            await reconcile_journal_unknown(ctx, call_obj, state=state,
                round_index=round_index, tool_execution_context=tool_execution_context,
                prior_usage=prior_usage)
        reuse_box: list[str] = []
        result = await execute_journaled_call(ctx, call_obj, state=state,
            round_index=round_index, emitted=emitted,
            tool_execution_context=tool_execution_context, reuse_box=reuse_box)
        return Command(update={
            "messages": [ToolMessage(
                content=rendered_tool_content(result),
                tool_call_id=call_id, name=name,
                artifact={"result": _tool_result_to_dict(result),
                          "reused": bool(reuse_box)},
            )],
        })
