# -*- coding: utf-8 -*-
"""Heritage Agent v1.0 Thread / Transcript / Recovery State 边界（B02）。

所有权边界（决策 D-16）：
- ``ThreadMetadata`` / ``ThreadTranscript``：用户可见历史与审计真相源
  （正式规格 §3.1）；
- ``RecoveryState``：checkpointed graph continuation state，不是 Transcript
  存储（§3.2）；
- 两者是不同 owner；summary/compaction 只更新 Recovery State，绝不删除或
  改写 Full Transcript（§7.1）。

使用规则：
- 依赖方向为 ``threads → core.contracts``，单向；本包不得 import 旧业务模块
  （``Agent.agent``/``Agent.api``/``Agent.memory``/``Agent.services`` 等）；
- 生产持久化 backend 选型不在 B02 决定（以部署环境与 durability 测试为准，
  B03/B06）；内存实现仅测试用；
- 旧 Redis session/conversation 数据不读写；``session_id → thread_id``
  兼容映射属 B06/B07 迁移门。
"""

from .deletion import (
    DeletionStep,
    MemoryThreadDeletionCoordinator,
    ThreadDeletion,
    ThreadDeletionPlan,
)
from .memory_repository import InMemoryThreadRepository, InMemoryTranscriptRepository
from .models import MessageRole, ThreadMetadata, ThreadTranscript, TranscriptMessage
from .recovery import (
    MemoryRecoveryStore,
    RecoveryState,
    RecoveryStore,
    RecoveryStoreOwnershipError,
)
from .repository import ThreadRepository, TranscriptRepository

__all__ = [
    # 模型
    "MessageRole",
    "ThreadMetadata",
    "TranscriptMessage",
    "ThreadTranscript",
    # 仓储协议
    "ThreadRepository",
    "TranscriptRepository",
    "InMemoryThreadRepository",
    "InMemoryTranscriptRepository",
    # Recovery State
    "RecoveryState",
    "RecoveryStore",
    "RecoveryStoreOwnershipError",
    "MemoryRecoveryStore",
    # 删除语义
    "DeletionStep",
    "ThreadDeletionPlan",
    "ThreadDeletion",
    "MemoryThreadDeletionCoordinator",
]
