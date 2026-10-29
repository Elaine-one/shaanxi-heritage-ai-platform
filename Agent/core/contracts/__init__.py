# -*- coding: utf-8 -*-
"""Heritage Agent v1.0 核心契约与基础设施（B01）。

本包是 B01 的唯一新增生产边界：canonical ID、状态枚举、Runtime Event、
Harness Error、运行时限制配置、最小 capability 协议与内存测试替身。

使用规则：
- 所有 v1.0 批次应从 ``Agent.core.contracts`` 导入这些契约；
- 本包不得 import 旧业务模块（``Agent.agent``/``Agent.api``/``Agent.memory``/
  ``Agent.services`` 等），保持单向依赖；
- 完整 Harness 运行时属 B03；Transcript/Recovery repository 属 B02；
  Context/Compaction 语义属 B04；Plan/Revision/Artifact 领域属 B05。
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
from .errors import HarnessError, HarnessRuntimeError, http_status_for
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
    RUNTIME_LIMIT_ENV_KEYS,
    RuntimeLimitsConfig,
    RuntimeLimitsError,
    for_testing,
    load_runtime_limits,
    validate_runtime_limits,
)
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
    "http_status_for",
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
    # Context 契约（B04 唯一公共归属，显式导出）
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
