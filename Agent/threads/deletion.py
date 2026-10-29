# -*- coding: utf-8 -*-
"""Thread 删除语义边界（正式规格 §3.4）。

删除 Thread 是**跨系统业务删除**，不是 cache 清理：必须使 Thread 对 owner
不可用、取消/阻止新的 Run、删除 Transcript 与 read model/retrieval
projection、清理 checkpoint 与 pending interaction，并重新评估/失效化不再
拥有任何有效 provenance 的记忆事实。

生产协调器见 ``Agent.runtime.thread_deletion``（D-37）；本模块保留 B02
语义边界与内存测试替身，不承担生产持久化清理。

B02 只落地删除语义的**边界与测试接口**：定义删除步骤枚举、计划模型与
协调协议；内存实现验证"删除涉及多个 owner（metadata/Transcript/Recovery）"
而非仅清 cache。跨系统清理的完整落地（含 L2/L3/向量索引/归档的真实清理与
外部系统协调）属 B07 及后续批次，不在 B02 实现。
"""

from __future__ import annotations

import threading
from datetime import datetime
from enum import Enum
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from Agent.core.contracts import utc_now

from .memory_repository import (
    InMemoryThreadRepository,
    InMemoryTranscriptRepository,
)
from .recovery import MemoryRecoveryStore

__all__ = [
    "DeletionStep",
    "ThreadDeletionPlan",
    "ThreadDeletion",
    "MemoryThreadDeletionCoordinator",
]


class DeletionStep(str, Enum):
    """Thread 删除必须执行的步骤（§3.4 语义清单，不得简化为仅清 cache）。"""

    INVALIDATE_THREAD = "invalidate_thread"          # 使 Thread 对 owner 不可用
    BLOCK_NEW_RUNS = "block_new_runs"                # 取消/阻止新的 Run
    DELETE_TRANSCRIPT = "delete_transcript"          # 删除 Transcript / read model / retrieval projection
    DELETE_RECOVERY = "delete_recovery"              # 清理 checkpoint 与 pending interaction
    RE_EVALUATE_MEMORY_PROVENANCE = "re_evaluate_memory_provenance"  # 重新评估依赖本 Thread 证据的记忆事实


class ThreadDeletionPlan(BaseModel):
    """一次 Thread 删除的计划（可追溯、可测试）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    thread_id: str = Field(min_length=1)
    steps: list[DeletionStep] = Field(description="待执行/已执行步骤")
    created_at: datetime = Field(default_factory=utc_now)
    executed_at: datetime | None = Field(default=None)


@runtime_checkable
class ThreadDeletion(Protocol):
    """Thread 删除协调协议。

    ``prepare`` 只产出计划（不执行）；``execute`` 执行计划并返回执行结果。
    生产实现必须扩展到 L2/L3/向量索引/归档等真实外部 owner（B07）。
    """

    def prepare(self, thread_id: str) -> ThreadDeletionPlan:
        """生成删除计划（列出全部步骤，不执行）。"""
        ...  # pragma: no cover

    def execute(self, thread_id: str) -> ThreadDeletionPlan:
        """执行删除并返回实际执行的计划。"""
        ...  # pragma: no cover


class MemoryThreadDeletionCoordinator:
    """内存删除协调器（测试替身）。

    在 B02 范围内落地三个 owner 的清理：Thread metadata 置 DELETED（不可用）、
    Transcript 仓储删除、Recovery Store 清理。真实的外部 owner（向量索引、
    L2 记忆、归档等）的清理由 B07 扩展，本实现会为缺失 owner 标记
    ``RE_EVALUATE_MEMORY_PROVENANCE`` 步骤并记录为未完成项。
    """

    def __init__(
        self,
        thread_repo: InMemoryThreadRepository,
        transcript_repo: InMemoryTranscriptRepository,
        recovery_store: MemoryRecoveryStore,
    ) -> None:
        self._thread_repo = thread_repo
        self._transcript_repo = transcript_repo
        self._recovery_store = recovery_store
        self._lock = threading.Lock()

    def prepare(self, thread_id: str) -> ThreadDeletionPlan:
        return ThreadDeletionPlan(
            thread_id=thread_id,
            steps=[
                DeletionStep.INVALIDATE_THREAD,
                DeletionStep.BLOCK_NEW_RUNS,
                DeletionStep.DELETE_TRANSCRIPT,
                DeletionStep.DELETE_RECOVERY,
                DeletionStep.RE_EVALUATE_MEMORY_PROVENANCE,
            ],
        )

    def execute(self, thread_id: str) -> ThreadDeletionPlan:
        with self._lock:
            metadata = self._thread_repo.get(thread_id)
            if metadata is None:
                raise ValueError(f"Thread 不存在: {thread_id}")

            # 1. INVALIDATE_THREAD + BLOCK_NEW_RUNS：状态置 DELETED（不可用）
            metadata.mark_deleted()
            self._thread_repo.update(metadata)

            # 2. DELETE_TRANSCRIPT：删除 Transcript（read model/projection 由 B07 扩展）
            self._transcript_repo.clear_thread(thread_id)

            # 3. DELETE_RECOVERY：清理 checkpoint/pending interaction
            self._recovery_store.clear(thread_id)

            # 4. RE_EVALUATE_MEMORY_PROVENANCE：B02 记录为待外部 owner 执行的步骤
            #    （真实记忆/索引清理属 B07）
            return ThreadDeletionPlan(
                thread_id=thread_id,
                steps=[
                    DeletionStep.INVALIDATE_THREAD,
                    DeletionStep.BLOCK_NEW_RUNS,
                    DeletionStep.DELETE_TRANSCRIPT,
                    DeletionStep.DELETE_RECOVERY,
                    DeletionStep.RE_EVALUATE_MEMORY_PROVENANCE,
                ],
                executed_at=utc_now(),
            )
