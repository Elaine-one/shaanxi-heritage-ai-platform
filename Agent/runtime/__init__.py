# -*- coding: utf-8 -*-
"""Heritage Agent v1.0 Harness Runtime（B03）。

项目自有 Harness 的最小运行时：Run 生命周期、受控执行循环、工具生命周期、
事件投影与显式依赖注入。依赖方向为 ``runtime → core.contracts + threads``，
单向；本包不 import 旧业务模块（``Agent.agent``/``Agent.api``/
``Agent.memory``/``Agent.services`` 等）。

B03 提供**内存运行时**（仅测试/本地验证，不满足生产 durability）；B07-C2
持久化接线提供 ``PersistentHeritageHarness``（Run 生命周期/状态机/pending
interaction/Thread 守卫持久化于 ``RunLifecycleStore``，进程重建后经真实
Harness 路径可读回）。B07-C23 起循环骨架由 LangGraph ``StateGraph`` 承载
（``graph_loop``），interaction 挂起现场落 durable checkpointer
（``checkpoint``），resume 从挂起点恢复同一轮执行；执行中 Run 的跨进程
继续执行仍未实现（见模块 docstring durability 边界）。
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

#: 惰性导出表：名字 -> 所属子模块（保持既有 re-export 面逐名不变）。
#: runtime 是唯一接触 langgraph/httpx 的包，惰性化后 domain/infrastructure
#: 仅导入 core 错误契约时不再连带加载厂商 SDK。
_LAZY_EXPORTS: dict[str, str] = {
    "CHECKPOINT_DB_ENV": "checkpoint",
    "checkpoint_thread_id": "checkpoint",
    "open_sqlite_checkpointer": "checkpoint",
    "resolve_checkpoint_db": "checkpoint",
    "assemble_run_context": "context_binding",
    "build_context_request": "context_binding",
    "default_context_assembler": "context_binding",
    "default_transcript_resolver": "context_binding",
    "resolve_allowed_tools": "context_binding",
    "retrieve_run_knowledge": "context_binding",
    "HarnessRuntimeError": "errors",
    "RuntimeEventProjector": "events",
    "ThreadRunGuard": "guard",
    "HeritageHarness": "harness",
    "InMemoryHeritageHarness": "harness",
    "RunRecord": "harness",
    "ControlledLoop": "loop.loop",
    "LoopResult": "loop.loop",
    "ModelRequest": "model",
    "ModelResponse": "model",
    "RuntimeModel": "model",
    "ToolCallRequest": "model",
    "CANONICAL_LLM_ENV_KEYS": "model_provider",
    "CanonicalLlmConfig": "model_provider",
    "CanonicalLlmConfigError": "model_provider",
    "ModelCallMessage": "model_provider",
    "ModelCallRequest": "model_provider",
    "ModelCallResult": "model_provider",
    "ModelInteractionRequest": "model_provider",
    "ModelProvider": "model_provider",
    "ModelProviderCapabilities": "model_provider",
    "ModelProviderFailureError": "model_provider",
    "ModelProviderFailureKind": "model_provider",
    "ModelStreamDone": "model_provider",
    "ModelStreamTextDelta": "model_provider",
    "ModelStreamToolCall": "model_provider",
    "ModelTokenUsage": "model_provider",
    "ModelToolCall": "model_provider",
    "ModelToolSpec": "model_provider",
    "OpenAICompatibleProvider": "model_provider",
    "OpenAICompatibleTransport": "model_provider",
    "ProviderRuntimeModel": "model_provider",
    "accumulate_stream_events": "model_provider",
    "build_canonical_production_model": "model_provider",
    "load_canonical_llm_config": "model_provider",
    "PersistentHeritageHarness": "persistent_harness",
    "AgentProfilePolicy": "profile",
    "default_workbench_policy": "profile",
    "heritage_qa_policy": "profile",
    "RUN_KIND_GENERATION": "run_lifecycle",
    "PersistedRun": "run_lifecycle",
    "RunLifecycleStore": "run_lifecycle",
    "InvalidTransitionError": "states",
    "RunStateMachine": "states",
    "StaticToolCatalog": "tool_catalog",
    "AsyncTool": "tools",
    "InMemoryPermissionProvider": "tools",
    "PermissionProvider": "tools",
    "ToolExecutor": "tools",
    "ToolResult": "tools",
    "InteractionRequest": "types",
    "interaction_expired": "types",
    "RecoverySnapshot": "types",
    "ResumeInteractionCommand": "types",
    "RunHandle": "types",
    "RunSnapshot": "types",
    "StartGenerationCommand": "types",
    "StartRunCommand": "types",
}

if TYPE_CHECKING:  # 静态解析用（IDE/类型检查器），运行期不执行
    from .checkpoint import (
        CHECKPOINT_DB_ENV,
        checkpoint_thread_id,
        open_sqlite_checkpointer,
        resolve_checkpoint_db,
    )
    from .context_binding import (
        assemble_run_context,
        build_context_request,
        default_context_assembler,
        default_transcript_resolver,
        resolve_allowed_tools,
        retrieve_run_knowledge,
    )
    from .errors import (
        HarnessRuntimeError,
    )
    from .events import (
        RuntimeEventProjector,
    )
    from .guard import (
        ThreadRunGuard,
    )
    from .harness import (
        HeritageHarness,
        InMemoryHeritageHarness,
        RunRecord,
    )
    from .loop.loop import (
        ControlledLoop,
        LoopResult,
    )
    from .model import (
        ModelRequest,
        ModelResponse,
        RuntimeModel,
        ToolCallRequest,
    )
    from .model_provider import (
        CANONICAL_LLM_ENV_KEYS,
        CanonicalLlmConfig,
        CanonicalLlmConfigError,
        ModelCallMessage,
        ModelCallRequest,
        ModelCallResult,
        ModelInteractionRequest,
        ModelProvider,
        ModelProviderCapabilities,
        ModelProviderFailureError,
        ModelProviderFailureKind,
        ModelStreamDone,
        ModelStreamTextDelta,
        ModelStreamToolCall,
        ModelTokenUsage,
        ModelToolCall,
        ModelToolSpec,
        OpenAICompatibleProvider,
        OpenAICompatibleTransport,
        ProviderRuntimeModel,
        accumulate_stream_events,
        build_canonical_production_model,
        load_canonical_llm_config,
    )
    from .persistent_harness import (
        PersistentHeritageHarness,
    )
    from .profile import (
        AgentProfilePolicy,
        default_workbench_policy,
        heritage_qa_policy,
    )
    from .run_lifecycle import (
        RUN_KIND_GENERATION,
        PersistedRun,
        RunLifecycleStore,
    )
    from .states import (
        InvalidTransitionError,
        RunStateMachine,
    )
    from .tool_catalog import (
        StaticToolCatalog,
    )
    from .tools import (
        AsyncTool,
        InMemoryPermissionProvider,
        PermissionProvider,
        ToolExecutor,
        ToolResult,
    )
    from .types import (
        InteractionRequest,
        RecoverySnapshot,
        ResumeInteractionCommand,
        RunHandle,
        RunSnapshot,
        StartGenerationCommand,
        StartRunCommand,
    )

__all__ = [
    "CHECKPOINT_DB_ENV",
    "checkpoint_thread_id",
    "open_sqlite_checkpointer",
    "resolve_checkpoint_db",
    "assemble_run_context",
    "build_context_request",
    "default_context_assembler",
    "default_transcript_resolver",
    "resolve_allowed_tools",
    "retrieve_run_knowledge",
    "HarnessRuntimeError",
    "RuntimeEventProjector",
    "ThreadRunGuard",
    "HeritageHarness",
    "InMemoryHeritageHarness",
    "RunRecord",
    "ControlledLoop",
    "LoopResult",
    "ModelRequest",
    "ModelResponse",
    "RuntimeModel",
    "ToolCallRequest",
    "CANONICAL_LLM_ENV_KEYS",
    "CanonicalLlmConfig",
    "CanonicalLlmConfigError",
    "ModelCallMessage",
    "ModelCallRequest",
    "ModelCallResult",
    "ModelInteractionRequest",
    "ModelProvider",
    "ModelProviderCapabilities",
    "ModelProviderFailureError",
    "ModelProviderFailureKind",
    "ModelStreamDone",
    "ModelStreamTextDelta",
    "ModelStreamToolCall",
    "ModelTokenUsage",
    "ModelToolCall",
    "ModelToolSpec",
    "OpenAICompatibleProvider",
    "OpenAICompatibleTransport",
    "ProviderRuntimeModel",
    "accumulate_stream_events",
    "build_canonical_production_model",
    "load_canonical_llm_config",
    "PersistentHeritageHarness",
    "AgentProfilePolicy",
    "default_workbench_policy",
    "heritage_qa_policy",
    "RUN_KIND_GENERATION",
    "PersistedRun",
    "RunLifecycleStore",
    "InvalidTransitionError",
    "RunStateMachine",
    "StaticToolCatalog",
    "AsyncTool",
    "InMemoryPermissionProvider",
    "PermissionProvider",
    "ToolExecutor",
    "ToolResult",
    "InteractionRequest",
    "interaction_expired",
    "RecoverySnapshot",
    "ResumeInteractionCommand",
    "RunHandle",
    "RunSnapshot",
    "StartGenerationCommand",
    "StartRunCommand",
]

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
