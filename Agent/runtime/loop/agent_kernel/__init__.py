# -*- coding: utf-8 -*-
"""T2A 执行内核：``create_agent`` 承载的受控执行图。

构成（对应关系见各模块 docstring）：

- :class:`RuntimeModelChatAdapter` —— provider ``RuntimeModel`` 的 LC 适配
  （语义请求不走 LC 消息；system 仍由 provider 装配，P0-8 单一来源）；
- :class:`AgentStepsMiddleware` —— 模型前结算/装配 + 模型后投影/分支
  （旧 context_step/ask_user/model_step 的语义搬迁）；
- :class:`AskInterceptMiddleware` —— ask_user 合成调用的挂起/恢复
  （零副作用 + fail-closed，P0 六条件 3/4/6）；
- :class:`ToolDelegateMiddleware` —— 工具执行委托（批计划消费 + journal
  化执行，P0-5 形态）。

中间件顺序是**语义约束**：ask 拦截必须在工具委托之前（否则合成问答调用
会到达委托并 fail-closed）。

阶段回执（model_step/context_step 事务）与恢复位点判定（节点名映射）
由本包与 ``loop.py`` 门面共同承载（P0 条件 5）。
"""

from __future__ import annotations

from langchain.agents import create_agent
from langgraph.checkpoint.base import BaseCheckpointSaver

from ..agent_state import AgentLoopState
from .adapter import ASK_USER_TOOL_NAME, RuntimeModelChatAdapter, response_to_ai_message, response_view_from_message
from .ask import AskInterceptMiddleware
from .context import KernelContext
from .spill import apply_tool_spill
from .steps import AgentStepsMiddleware
from .tools import ToolDelegateMiddleware

__all__ = [
    "build_agent_loop_graph",
    "KernelContext",
    "RuntimeModelChatAdapter",
    "AgentStepsMiddleware",
    "AskInterceptMiddleware",
    "ToolDelegateMiddleware",
    "ASK_USER_TOOL_NAME",
    "apply_tool_spill",
    "response_to_ai_message",
    "response_view_from_message",
]


def build_agent_loop_graph(*, checkpointer: BaseCheckpointSaver) -> tuple:
    """编译新执行图；返回 ``(graph, adapter)``。

    门面每次 ``run()`` 前把当次 :class:`KernelContext` 注入 ``adapter.kernel``
    并作为 ``ainvoke(..., context=ctx)`` 传入（两处指向同一实例；中间件经
    ``runtime.context`` 读取，适配器经实例字段读取——LC 模型调用路径拿不到
    Runtime 对象）。
    """
    adapter = RuntimeModelChatAdapter()
    graph = create_agent(
        model=adapter,
        tools=[],  # 工具 schema 由 provider 层装配；执行全部经委托中间件
        system_prompt=None,  # 单一 system 来源（P0-8）
        state_schema=AgentLoopState,
        middleware=[AgentStepsMiddleware(), AskInterceptMiddleware(), ToolDelegateMiddleware()],
        checkpointer=checkpointer,
    )
    return graph, adapter
