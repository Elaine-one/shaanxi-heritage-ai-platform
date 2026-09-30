# -*- coding: utf-8 -*-
"""Harness 执行环子包。

承载受控执行循环：``ControlledLoop`` 门面、LangGraph ``StateGraph`` 骨架
（``graph_loop``）、Run 内消息历史投影（``model_history``）与单模型阶段
执行器（``controlled_model_stage``）。

边界：checkpoint、事件投影、模型协议与 provider、工具执行机制仍在上一级
``Agent.runtime``；本包不引入新的外部依赖，只组织既有机制。
"""

from __future__ import annotations

from .controlled_model_stage import complete_model_stage
from .graph_loop import (
    LoopGraphState,
    LoopRuntimeContext,
    build_loop_graph,
    execute_graph,
    initial_state,
    interaction_from_value,
    resume_command,
)
from .loop import ControlledLoop, LoopResult
from .model_history import (
    assistant_entry,
    decode_history_messages,
    history_from_state,
    interaction_entry,
    legacy_entries,
    tool_exchange_entry,
)

__all__ = [
    # 门面
    "ControlledLoop",
    "LoopResult",
    # 图骨架
    "LoopGraphState",
    "LoopRuntimeContext",
    "build_loop_graph",
    "execute_graph",
    "initial_state",
    "resume_command",
    "interaction_from_value",
    # Run 内历史投影
    "history_from_state",
    "decode_history_messages",
    "assistant_entry",
    "interaction_entry",
    "tool_exchange_entry",
    "legacy_entries",
    # 单模型阶段执行器
    "complete_model_stage",
]
