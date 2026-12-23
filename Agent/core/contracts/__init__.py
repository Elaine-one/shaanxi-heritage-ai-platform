# -*- coding: utf-8 -*-
"""Heritage Agent v1.0 核心契约公共导入面。

本包集中定义 canonical ID、状态枚举、Runtime Event、Harness Error、运行时
限制配置、Context 契约、最小 capability 协议与内存测试替身。

使用规则：
- 跨层共享的类型与错误契约从 ``Agent.core.contracts`` 导入；
- 本包不依赖 ``Agent.api_v1``/``Agent.runtime``/``Agent.infrastructure``，
  导入期不读取环境、不创建外部客户端；
- 具体存储与会话生命周期实现在基础设施包，模型 provider 在 runtime 边界；
  它们均由组合根显式注入。
"""

from .context import (
    AssemblyBudget,
    ContextAssembler,
    ContextOutput,
    ContextRequest,
    ContextSource,
    MessageReference,
    ResolvedTranscriptMessage,
    SummaryReference,
    TranscriptContextResolver,
    TranscriptResolutionError,
)
from .enums import (
    ArtifactStatus,
    ErrorCode,
    EventType,
    InteractionStatus,
    RevisionStatus,
    RunStatus,
    ThreadStatus,
)
from .errors import HarnessError, HarnessRuntimeError, StorageDataError, http_status_for
from .evidence import EvidenceStatus, KnowledgeEvidence
from .events import RuntimeEvent, utc_now
from .identities import (
    ID_PATTERN,
    new_artifact_id,
    new_draft_id,
    new_report_operation_id,
    new_interaction_id,
    new_message_id,
    new_plan_id,
    new_revision_id,
    new_run_id,
    new_thread_id,
    validate_id,
)
from .limits import (
    CHECKPOINT_DB_ENV,
    RUNTIME_LIMIT_ENV_KEYS,
    RuntimeLimitsConfig,
    RuntimeLimitsError,
    for_testing,
    load_runtime_limits,
    validate_runtime_limits,
)
from .memory import UserMemoryFact
from .memory_impl import InMemoryCheckpointProvider, InMemoryRuntimeEventStore
from .protocols import (
    CheckpointProvider,
    CheckpointRecord,
    HarnessDependencies,
    ModelFactory,
    ProbeOutcome,
    RuntimeEventStore,
    ToolCatalog,
    ToolDescriptor,
)

__all__ = [
    # 枚举
    "EventType",
    "ErrorCode",
    "RunStatus",
    "ThreadStatus",
    "InteractionStatus",
    "RevisionStatus",
    "ArtifactStatus",
    # 错误
    "HarnessError",
    "HarnessRuntimeError",
    "StorageDataError",
    "http_status_for",
    "EvidenceStatus",
    "KnowledgeEvidence",
    "UserMemoryFact",
    "CHECKPOINT_DB_ENV",
    # 事件
    "RuntimeEvent",
    "utc_now",
    # ID
    "ID_PATTERN",
    "validate_id",
    "new_thread_id",
    "new_run_id",
    "new_interaction_id",
    "new_plan_id",
    "new_revision_id",
    "new_artifact_id",
    "new_message_id",
    "new_draft_id",
    "new_report_operation_id",
    # 配置
    "RUNTIME_LIMIT_ENV_KEYS",
    "RuntimeLimitsConfig",
    "RuntimeLimitsError",
    "load_runtime_limits",
    "validate_runtime_limits",
    "for_testing",
    # 协议
    "CheckpointProvider",
    "CheckpointRecord",
    "ProbeOutcome",
    "RuntimeEventStore",
    "ToolCatalog",
    "ToolDescriptor",
    "ModelFactory",
    "HarnessDependencies",
    # Context 契约（唯一公共归属，显式导出）
    "ContextSource",
    "MessageReference",
    "SummaryReference",
    "ContextRequest",
    "ContextOutput",
    "AssemblyBudget",
    "ContextAssembler",
    # 内存测试替身
    "InMemoryCheckpointProvider",
    "InMemoryRuntimeEventStore",
]
