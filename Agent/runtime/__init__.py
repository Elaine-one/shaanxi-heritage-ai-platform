# -*- coding: utf-8 -*-
"""Harness runtime 包入口。

项目自有 Harness 运行时：Run 生命周期、受控执行循环、工具生命周期、事件
投影与显式依赖注入。主要依赖 ``core.contracts/threads/knowledge/domain``；
``context ↔ runtime`` 双向为架构守卫登记的唯一例外；``prompts`` 为内容包
依赖。
公开名字按需惰性加载（见 ``_LAZY_EXPORTS``），避免仅导入 core 契约时连带
加载 langgraph/httpx。

运行形态：

- ``PersistentHeritageHarness``：持久化 Run 生命周期、pending interaction、
  Thread 守卫与事件流，进程重建后可读回与续传；
- ``HeritageHarness`` 协议 / ``InMemoryHeritageHarness`` 内存实现，仅测试/本地验证；
- 循环骨架由 ``langchain.agents`` 的 ``create_agent`` 内核承载（``loop.agent_kernel``），interaction
  挂起现场落 durable checkpointer，resume 从挂起点恢复同一轮执行；执行中
  的 Run 跨进程继续执行仍未实现。
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

#: 惰性导出表：名字 -> 所属子模块（保持既有 re-export 面逐名不变）。
#: runtime 直接依赖 langgraph（checkpoint/内核），personalization 亦经
#: ``AsyncSqliteStore`` 接触 langgraph.store；httpx 另被 infrastructure、
#: api_v1、bootstrap、tools/web_research_tools 直接使用。惰性化使仅导入
#: core 错误契约的调用方不再连带加载厂商 SDK。
_LAZY_EXPORTS: dict[str, str] = {
    "CHECKPOINT_DB_ENV": "checkpointing.checkpoint",
    "checkpoint_thread_id": "checkpointing.checkpoint",
    "open_sqlite_checkpointer": "checkpointing.checkpoint",
    "resolve_checkpoint_db": "checkpointing.checkpoint",
    "assemble_run_context": "session.context_binding",
    "build_context_request": "session.context_binding",
    "default_context_assembler": "session.context_binding",
    "default_transcript_resolver": "session.context_binding",
    "resolve_allowed_tools": "session.context_binding",
    "retrieve_run_knowledge": "session.context_binding",
    "HarnessRuntimeError": "execution.errors",
    "RuntimeEventProjector": "execution.events",
    "ThreadRunGuard": "execution.guard",
    "HeritageHarness": "execution.harness",
    "InMemoryHeritageHarness": "execution.harness",
    "RunRecord": "execution.harness",
    "ControlledLoop": "loop.loop",
    "LoopResult": "loop.loop",
    "ModelRequest": "models.model",
    "ModelResponse": "models.model",
    "RuntimeModel": "models.model",
    "ToolCallRequest": "models.model",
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
    "PersistentHeritageHarness": "execution.persistent_harness",
    "AgentProfilePolicy": "execution.profile",
    "default_workbench_policy": "execution.profile",
    "heritage_qa_policy": "execution.profile",
    "PersistedRun": "execution.run_lifecycle",
    "RunLifecycleStore": "execution.run_lifecycle",
    "InvalidTransitionError": "execution.states",
    "RunStateMachine": "execution.states",
    "StaticToolCatalog": "tooling.tool_catalog",
    "AsyncTool": "tooling.tools",
    "InMemoryPermissionProvider": "tooling.tools",
    "PermissionProvider": "tooling.tools",
    "ToolExecutor": "tooling.tools",
    "ToolResult": "tooling.tools",
    "InteractionRequest": "execution.types",
    "interaction_expired": "execution.types",
    "RecoverySnapshot": "execution.types",
    "ResumeInteractionCommand": "execution.types",
    "RunHandle": "execution.types",
    "RunSnapshot": "execution.types",
    "StartRunCommand": "execution.types",
}

if TYPE_CHECKING:  # 静态解析用（IDE/类型检查器），运行期不执行
    from .checkpointing.checkpoint import (
        CHECKPOINT_DB_ENV,
        checkpoint_thread_id,
        open_sqlite_checkpointer,
        resolve_checkpoint_db,
    )
    from .session.context_binding import (
        assemble_run_context,
        build_context_request,
        default_context_assembler,
        default_transcript_resolver,
        resolve_allowed_tools,
        retrieve_run_knowledge,
    )
    from .execution.errors import (
        HarnessRuntimeError,
    )
    from .execution.events import (
        RuntimeEventProjector,
    )
    from .execution.guard import (
        ThreadRunGuard,
    )
    from .execution.harness import (
        HeritageHarness,
        InMemoryHeritageHarness,
        RunRecord,
    )
    from .loop.loop import (
        ControlledLoop,
        LoopResult,
    )
    from .models.model import (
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
    from .execution.persistent_harness import (
        PersistentHeritageHarness,
    )
    from .execution.profile import (
        AgentProfilePolicy,
        default_workbench_policy,
        heritage_qa_policy,
    )
    from .execution.run_lifecycle import (
        PersistedRun,
        RunLifecycleStore,
    )
    from .execution.states import (
        InvalidTransitionError,
        RunStateMachine,
    )
    from .tooling.tool_catalog import (
        StaticToolCatalog,
    )
    from .tooling.tools import (
        AsyncTool,
        InMemoryPermissionProvider,
        PermissionProvider,
        ToolExecutor,
        ToolResult,
    )
    from .execution.types import (
        InteractionRequest,
        RecoverySnapshot,
        ResumeInteractionCommand,
        RunHandle,
        RunSnapshot,
        StartRunCommand,
        interaction_expired,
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
