# -*- coding: utf-8 -*-
"""对话执行图的装配入口。

模型适配器转换协议，系统提示只由供应方适配层装配一次。步骤中间件在模型
调用边界结算用量并更新上下文。交互拦截必须先于工具委托，否则等待回答的
请求会被当成外部调用。节点名也用于定位检查点，改图时需同步检查恢复映射。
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
        system_prompt=None,  # 单一 system 来源
        state_schema=AgentLoopState,
        middleware=[AgentStepsMiddleware(), AskInterceptMiddleware(), ToolDelegateMiddleware()],
        checkpointer=checkpointer,
    )
    return graph, adapter
