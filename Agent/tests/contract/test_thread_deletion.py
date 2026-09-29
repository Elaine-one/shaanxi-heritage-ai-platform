# -*- coding: utf-8 -*-
"""Thread 删除语义边界测试（正式规格 §3.4）。

核心断言：删除 Thread 是跨 owner 的业务删除，**不是**仅清理 cache——
内存协调器必须同时作用于 Thread metadata、Transcript 与 Recovery State，
并记录记忆 provenance 重评估步骤。
"""

import pytest

from Agent.core.contracts import ThreadStatus, new_message_id, new_thread_id
from Agent.threads import (
    DeletionStep,
    InMemoryThreadRepository,
    InMemoryTranscriptRepository,
    MemoryRecoveryStore,
    MemoryThreadDeletionCoordinator,
    MessageRole,
    RecoveryState,
    ThreadMetadata,
    TranscriptMessage,
)


class TestDeletionPlan:
    """计划模型：列出全部步骤，不执行。"""

    def test_prepare_returns_full_step_set(self):
        tid = new_thread_id()
        repo, tr, store = InMemoryThreadRepository(), InMemoryTranscriptRepository(), MemoryRecoveryStore()
        repo.create(ThreadMetadata(thread_id=tid, user_id="u1"))
        coord = MemoryThreadDeletionCoordinator(repo, tr, store)
        plan = coord.prepare(tid)
        assert set(plan.steps) == {
            DeletionStep.INVALIDATE_THREAD,
            DeletionStep.BLOCK_NEW_RUNS,
            DeletionStep.DELETE_TRANSCRIPT,
            DeletionStep.DELETE_RECOVERY,
            DeletionStep.RE_EVALUATE_MEMORY_PROVENANCE,
        }
        # prepare 不执行
        assert repo.get(tid).status is ThreadStatus.ACTIVE
        assert tr.get_thread(tid) is None or tr.get_thread(tid).message_count == 0

    def test_execute_unknown_thread_raises(self):
        coord = MemoryThreadDeletionCoordinator(
            InMemoryThreadRepository(), InMemoryTranscriptRepository(), MemoryRecoveryStore(),
        )
        with pytest.raises(ValueError, match="不存在"):
            coord.execute(new_thread_id())


class TestDeletionSemantics:
    """删除必须是跨 owner 清理，而非仅清 cache。"""

    def _seed(self):
        tid = new_thread_id()
        repo = InMemoryThreadRepository()
        repo.create(ThreadMetadata(thread_id=tid, user_id="u1"))
        tr = InMemoryTranscriptRepository()
        tr.append(TranscriptMessage(
            message_id=new_message_id(), thread_id=tid, sequence=1,
            role=MessageRole.USER, content="你好"))
        store = MemoryRecoveryStore()
        store.save(tid, RecoveryState(thread_id=tid, current_plan_id="plan-x"))
        return tid, repo, tr, store

    def test_delete_touches_metadata_transcript_and_recovery(self):
        """删除必须同时置 DELETED、删 Transcript、删 Recovery——不是清缓存。"""
        tid, repo, tr, store = self._seed()
        coord = MemoryThreadDeletionCoordinator(repo, tr, store)
        result = coord.execute(tid)

        assert repo.get(tid).status is ThreadStatus.DELETED
        assert repo.get(tid).deleted_at is not None
        assert tr.get_thread(tid) is None, "Transcript 已删除"
        assert store.load(tid) is None, "Recovery State 已清理"
        assert result.executed_at is not None
        assert DeletionStep.RE_EVALUATE_MEMORY_PROVENANCE in result.steps

    def test_delete_does_not_affect_other_thread(self):
        tid, repo, tr, store = self._seed()
        other = new_thread_id()
        repo.create(ThreadMetadata(thread_id=other, user_id="u1"))
        tr.append(TranscriptMessage(
            message_id=new_message_id(), thread_id=other, sequence=1,
            role=MessageRole.USER, content="另一个 Thread"))
        store.save(other, RecoveryState(thread_id=other, current_plan_id="p-other"))

        MemoryThreadDeletionCoordinator(repo, tr, store).execute(tid)

        assert repo.get(other).status is ThreadStatus.ACTIVE
        assert tr.get_thread(other).message_count == 1
        assert store.load(other).current_plan_id == "p-other"

    def test_metadata_mark_deleted_is_not_cache_clear(self):
        """显式断言：删除线程 ≠ 仅把 metadata 标为不可见（必须清 Transcript/Recovery）。"""
        tid, repo, tr, store = self._seed()
        coord = MemoryThreadDeletionCoordinator(repo, tr, store)
        coord.execute(tid)
        # 若仅 mark_deleted（清缓存式），Transcript 与 Recovery 仍会残留——此处必须为空。
        assert tr.list_messages(tid) == []
        assert store.load(tid) is None
