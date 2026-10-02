# -*- coding: utf-8 -*-
"""Harness 执行环子包。

承载受控执行循环：``ControlledLoop`` 门面、LangGraph ``StateGraph`` 骨架
（``graph_loop``）、Run 内消息历史投影（``model_history``）与单模型阶段
执行器（``controlled_model_stage``）。

边界：checkpoint、事件投影、模型协议与 provider、工具执行机制仍在上一级
``Agent.runtime``；本包不引入新的外部依赖，只组织既有机制。
"""

from __future__ import annotations

import importlib

from .graph_loop import (
    LoopGraphState,
    LoopRuntimeContext,
    build_loop_graph,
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

#: 惰性导出表（与 ``Agent.runtime`` 同一约定：名字 → 子模块）。
_LAZY_EXPORTS: dict[str, str] = {
    # 反向边必须惰性：``controlled_model_stage`` 需要 ``model_provider``，而
    # ``model_provider`` 需要本包的叶子模块 ``model_history``。若在此急切导入，
    # 则当 ``model_provider`` 作为首个 runtime 子模块被导入时，包初始化会回头
    # 取尚未定义的 ``ProviderRuntimeModel``，抛"partially initialized module"。
    # 该环只在"首导入"时暴露，被其它模块先行导入的顺序掩盖，故配子进程守卫。
    "complete_model_stage": "controlled_model_stage",
}


def __getattr__(name: str):
    """按名惰性加载子模块并缓存；未登记的名字报 AttributeError（不静默）。"""
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(f".{module_name}", __name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(__all__)
