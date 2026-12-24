# -*- coding: utf-8 -*-
"""Thread / Transcript / Recovery State 边界。

所有权边界：
- ``ThreadMetadata`` / ``ThreadTranscript``：用户可见历史与审计真相源；
- ``RecoveryState``：checkpointed graph continuation state，不是 Transcript
  存储；
- 两者是不同 owner；会话摘要经 ``ConversationSummaryStore`` 写独立摘要
  存储（head 指针表 + 摘要正文表），Recovery State 只留 continuation
  引用；摘要/压缩路径绝不删除或改写 Full Transcript（Thread 删除是
  独立的业务删除路径）。

使用规则：
- 依赖方向为 ``threads → core.contracts``，单向；
- 生产持久化 backend 由 infrastructure 层实现；内存实现仅测试用；
- 不读写旧 Redis session/conversation 数据。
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
