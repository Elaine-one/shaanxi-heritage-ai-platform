# -*- coding: utf-8 -*-
"""ask_user 合成调用的挂起/恢复拦截（P0-2c 形态 + 六条件 3/4/6）。

- 挂起：``wrap_tool_call`` 对合成 ``ask_user`` 调用直接 ``interrupt``——
  本钩子**零副作用**（interrupt 之前不执行任何写操作；交互事件与状态
  落账在 after_model 的 ask 分支完成，该钩子节点在 resume 时不重跑，
  P0-2 实测），满足六条件 6「interrupt 前零副作用」。
- 恢复：``interrupt`` 返回用户答案 → 以 ToolMessage 回填（LC 配对）；
  答案的**权威消费**在下一个模型前钩子（读 ``ctx.resume_answer``），
  与迁移现场同一入口。
- fail-closed（六条件 4）：``ask_user`` 到达时 state 无交互现场 → 抛
  ``CHECKPOINT_FAILURE``（绝不静默完成）；本中间件是 ask_user 的唯一
  合法处理者，工具委托中间件再见到它即装配错误。
"""

from __future__ import annotations

import asyncio
from typing import Any, Mapping

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.types import interrupt

from Agent.core.contracts import ErrorCode

from Agent.runtime.errors import HarnessRuntimeError
from ..graph_loop import _answer_text
from .adapter import ASK_USER_TOOL_NAME

__all__ = ["AskInterceptMiddleware"]


class AskInterceptMiddleware(AgentMiddleware):
    """ask_user 挂起/恢复（必须排在工具委托中间件之前）。"""

    name = "ask_intercept"

    async def awrap_tool_call(self, request, handler):
        call = request.tool_call
        if str(call.get("name") or "") != ASK_USER_TOOL_NAME:
            return await handler(request)  # 非问答调用 → 链上下一中间件
        state = request.state
        ctx = request.runtime.context
        payload = state.get("interaction")
        if not isinstance(payload, Mapping):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.CHECKPOINT_FAILURE,
                message="ask_user 调用缺少交互现场（内核装配错误）",
                run_id=ctx.run_id,
            )
        # 唯一副作用是 interrupt 本身；resume 时本钩子重跑，interrupt 直接
        # 返回答案（答案经由门面注入的 ctx.resume_answer 被模型前钩子消费）。
        answer = interrupt(dict(payload))
        return ToolMessage(
            content=_answer_text(answer),
            tool_call_id=str(call.get("id") or ""),
            name=ASK_USER_TOOL_NAME,
        )
