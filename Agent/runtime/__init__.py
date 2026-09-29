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
from .errors import HarnessRuntimeError
from .events import RuntimeEventProjector
from .guard import ThreadRunGuard
from .harness import HeritageHarness, InMemoryHeritageHarness, RunRecord
from .loop import ControlledLoop, LoopResult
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
from .persistent_harness import PersistentHeritageHarness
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
from .states import InvalidTransitionError, RunStateMachine
from .tool_catalog import StaticToolCatalog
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
    # 错误
    "HarnessRuntimeError",
    # 事件投影
    "RuntimeEventProjector",
    # 状态机与守卫
    "RunStateMachine",
    "InvalidTransitionError",
    "ThreadRunGuard",
    # 模型与工具
    "RuntimeModel",
    "ModelRequest",
    "ModelResponse",
    "ToolCallRequest",
    # 模型 provider 边界（B07-C7；默认不启用，见模块 docstring）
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
    "AsyncTool",
    "PermissionProvider",
    "InMemoryPermissionProvider",
    "ToolExecutor",
    "ToolResult",
    "StaticToolCatalog",
    # 循环
    "ControlledLoop",
    "LoopResult",
    # 执行现场 checkpoint（B07-C23）
    "checkpoint_thread_id",
    "open_sqlite_checkpointer",
    "resolve_checkpoint_db",
    "CHECKPOINT_DB_ENV",
    # Run 期上下文组装与能力筛选接线（B07-C4/C5）
    "assemble_run_context",
    "build_context_request",
    "resolve_allowed_tools",
    "retrieve_run_knowledge",
    "default_context_assembler",
    "default_transcript_resolver",
    # Agent Profile 能力策略（B07-C5）
    "AgentProfilePolicy",
    "default_workbench_policy",
    "heritage_qa_policy",
    # Harness
    "HeritageHarness",
    "InMemoryHeritageHarness",
    "PersistentHeritageHarness",
    "RunRecord",
    # Run 生命周期持久化端口
    "PersistedRun",
    "RunLifecycleStore",
    "RUN_KIND_GENERATION",
    # 类型
    "StartRunCommand",
    "StartGenerationCommand",
    "ResumeInteractionCommand",
    "InteractionRequest",
    "RunHandle",
    "RunSnapshot",
    "RecoverySnapshot",
]
