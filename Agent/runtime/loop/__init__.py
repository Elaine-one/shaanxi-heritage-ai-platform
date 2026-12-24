# -*- coding: utf-8 -*-
"""Harness 执行环子包。

承载受控执行循环：``ControlledLoop`` 门面（内部由 ``create_agent`` 内核
``agent_kernel`` 承载）与 Run 内消息历史投影（``model_history``）。

边界：checkpoint、事件投影、模型协议与 provider、工具执行机制仍在上一级
``Agent.runtime``；本包不引入新的外部依赖，只组织既有机制。
"""

from __future__ import annotations

from .agent_state import AgentLoopState, initial_agent_state
from .loop import ControlledLoop, LoopResult
from .model_history import (
    assistant_entry,
    decode_history_messages,
    history_from_state,
    interaction_entry,
    legacy_entries,
    tool_exchange_entry,
)
from .support import LoopRuntimeContext, interaction_from_value

__all__ = [
    # 门面
    "ControlledLoop",
    "LoopResult",
    # 状态 schema
    "AgentLoopState",
    "initial_agent_state",
    # 内核运行时上下文（原 graph_loop 迁入）
    "LoopRuntimeContext",
    "interaction_from_value",
    # Run 内历史投影
    "history_from_state",
    "decode_history_messages",
    "assistant_entry",
    "interaction_entry",
    "tool_exchange_entry",
    "legacy_entries",
]
