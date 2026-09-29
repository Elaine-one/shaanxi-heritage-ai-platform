# -*- coding: utf-8 -*-
"""Plan / PlanRevision 领域契约测试（正式规格 §3.3 / D-03/D-19）。

覆盖：canonical ID、owner/thread 归属、payload 递归不可变、状态机合法/非法
转换、preview/approve/commit/reject/discard 职责、乐观并发冲突。
"""

import pytest
from pydantic import ValidationError

from Agent.core.contracts import (
    ErrorCode,
    RevisionStatus,
    new_plan_id,
    new_revision_id,
    new_thread_id,
)
from Agent.domain import (
    InMemoryPlanRepository,
    Plan,
    PlanRevision,
    RevisionStateMachine,
)
from Agent.runtime import HarnessRuntimeError


def _pid() -> str:
    return new_plan_id()


def _tid() -> str:
    return new_thread_id()


def _rid() -> str:
    return new_revision_id()


class TestCanonicalAndOwner:
    """canonical ID 校验与 owner/thread 归属。"""

    def test_noncanonical_revision_id_rejected(self):
        with pytest.raises(ValidationError):
            PlanRevision(revision_id="rev-x", plan_id=_pid(), thread_id=_tid(),
                         payload={}, created_by_user_id="u1")

    def test_noncanonical_plan_id_rejected(self):
        with pytest.raises(ValidationError):
            Plan(plan_id="plan-x", thread_id=_tid(), owner_user_id="u1")

    def test_plan_thread_canonical(self):
        with pytest.raises(ValidationError):
            Plan(plan_id=_pid(), thread_id="not-a-thread", owner_user_id="u1")

    def test_cross_thread_revision_rejected(self):
        """add_revision 的 revision.thread_id 必须与 plan.thread_id 一致。"""
        repo = InMemoryPlanRepository()
        pid, tid_a, tid_b = _pid(), _tid(), _tid()
        repo.create_plan(pid, tid_a, "u1")
        rev = PlanRevision(revision_id=_rid(), plan_id=pid, thread_id=tid_b,
                           payload={}, created_by_user_id="u1")
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.add_revision(rev, "u1")
        assert exc.value.code is ErrorCode.PLAN_REVISION_CONFLICT

    def test_cross_user_access_forbidden(self):
        repo = InMemoryPlanRepository()
        pid, tid = _pid(), _tid()
        repo.create_plan(pid, tid, "owner")
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.get_plan(pid, "intruder")
        assert exc.value.code is ErrorCode.THREAD_FORBIDDEN


class TestRevisionImmutability:
    """payload 递归不可变、外部修改不泄漏、JSON roundtrip。"""

    def test_payload_recursive_immutable(self):
        payload = {"itinerary": {"days": 3}, "heritages": ["皮影戏"]}
        rev = PlanRevision(revision_id=_rid(), plan_id=_pid(), thread_id=_tid(),
                           payload=payload, created_by_user_id="u1")
        payload["itinerary"]["days"] = 5  # 外部修改不泄漏
        assert rev.payload["itinerary"]["days"] == 3
        with pytest.raises(TypeError):
            rev.payload["itinerary"]["days"] = 6  # 嵌套不可写

    def test_payload_json_roundtrip(self):
        rev = PlanRevision(revision_id=_rid(), plan_id=_pid(), thread_id=_tid(),
                           payload={"days": 3}, created_by_user_id="u1")
        dumped = rev.model_dump(mode="json")
        rebuilt = PlanRevision.model_validate(dumped)
        assert rebuilt.payload == {"days": 3}
        with pytest.raises(TypeError):
            rebuilt.payload["days"] = 9


class TestRevisionStateMachine:
    """状态机合法/非法转换、terminal 不回退。"""

    def test_legal_flow(self):
        assert RevisionStateMachine.transition(
            RevisionStatus.CANDIDATE, RevisionStatus.PREVIEW) is RevisionStatus.PREVIEW
        assert RevisionStateMachine.transition(
            RevisionStatus.PREVIEW, RevisionStatus.APPROVED) is RevisionStatus.APPROVED
        assert RevisionStateMachine.transition(
            RevisionStatus.APPROVED, RevisionStatus.COMMITTED) is RevisionStatus.COMMITTED

    def test_edit_requested_cycle(self):
        assert RevisionStateMachine.transition(
            RevisionStatus.PREVIEW, RevisionStatus.EDIT_REQUESTED) is RevisionStatus.EDIT_REQUESTED
        assert RevisionStateMachine.transition(
            RevisionStatus.EDIT_REQUESTED, RevisionStatus.PREVIEW) is RevisionStatus.PREVIEW

    def test_reject_then_discard(self):
        assert RevisionStateMachine.transition(
            RevisionStatus.PREVIEW, RevisionStatus.REJECTED) is RevisionStatus.REJECTED
        assert RevisionStateMachine.transition(
            RevisionStatus.REJECTED, RevisionStatus.DISCARDED) is RevisionStatus.DISCARDED

    @pytest.mark.parametrize(
        "current,target",
        [
            (RevisionStatus.CANDIDATE, RevisionStatus.COMMITTED),  # 跳过 preview/approve
            (RevisionStatus.APPROVED, RevisionStatus.PREVIEW),     # 回退
            (RevisionStatus.COMMITTED, RevisionStatus.DISCARDED),  # terminal 回退
            (RevisionStatus.DISCARDED, RevisionStatus.CANDIDATE),
            (RevisionStatus.CANDIDATE, RevisionStatus.APPROVED),   # 跳过 preview
        ],
    )
    def test_illegal_transitions(self, current, target):
        with pytest.raises(HarnessRuntimeError) as exc:
            RevisionStateMachine.transition(current, target)
        assert exc.value.code is ErrorCode.PLAN_REVISION_CONFLICT


class TestRepositoryWorkflow:
    """preview/approve/commit/reject/discard 职责边界 + 乐观并发。"""

    def _repo_with_plan(self):
        repo = InMemoryPlanRepository()
        pid, tid = _pid(), _tid()
        repo.create_plan(pid, tid, "u1")
        return repo, pid, tid

    def _add_candidate(self, repo, pid, tid):
        rev = PlanRevision(revision_id=_rid(), plan_id=pid, thread_id=tid,
                           payload={"days": 3}, created_by_user_id="u1")
        repo.add_revision(rev, "u1")
        return rev

    def test_commit_requires_approved(self):
        repo, pid, tid = self._repo_with_plan()
        rev = self._add_candidate(repo, pid, tid)
        repo.transition_status(pid, rev.revision_id, RevisionStatus.PREVIEW, "u1")
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.commit(pid, rev.revision_id, expected_base_revision_id=None,
                        actor_user_id="u1")
        assert exc.value.code is ErrorCode.PLAN_REVISION_CONFLICT

    def test_optimistic_conflict_on_stale_base(self):
        """过期 base：commit 时当前 committed 与 expected 不一致 → 冲突。"""
        repo, pid, tid = self._repo_with_plan()
        # 先提交一个 committed
        rev1 = self._add_candidate(repo, pid, tid)
        repo.transition_status(pid, rev1.revision_id, RevisionStatus.PREVIEW, "u1")
        repo.transition_status(pid, rev1.revision_id, RevisionStatus.APPROVED, "u1")
        repo.commit(pid, rev1.revision_id, expected_base_revision_id=None,
                    actor_user_id="u1")
        # 第二个 candidate 基于过期 base（假设 base=None，但实际已 committed）
        rev2 = self._add_candidate(repo, pid, tid)
        repo.transition_status(pid, rev2.revision_id, RevisionStatus.PREVIEW, "u1")
        repo.transition_status(pid, rev2.revision_id, RevisionStatus.APPROVED, "u1")
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.commit(pid, rev2.revision_id, expected_base_revision_id=None,
                        actor_user_id="u1")
        assert exc.value.code is ErrorCode.PLAN_REVISION_CONFLICT

    def test_duplicate_commit_conflict(self):
        repo, pid, tid = self._repo_with_plan()
        rev = self._add_candidate(repo, pid, tid)
        repo.transition_status(pid, rev.revision_id, RevisionStatus.PREVIEW, "u1")
        repo.transition_status(pid, rev.revision_id, RevisionStatus.APPROVED, "u1")
        repo.commit(pid, rev.revision_id, expected_base_revision_id=None,
                    actor_user_id="u1")
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.commit(pid, rev.revision_id, expected_base_revision_id=None,
                        actor_user_id="u1")
        assert exc.value.code is ErrorCode.PLAN_REVISION_CONFLICT

    def test_discard_does_not_touch_committed(self):
        """reject→discard 不影响 committed revision；Plan 保持 committed 引用。"""
        repo, pid, tid = self._repo_with_plan()
        rev1 = self._add_candidate(repo, pid, tid)
        repo.transition_status(pid, rev1.revision_id, RevisionStatus.PREVIEW, "u1")
        repo.transition_status(pid, rev1.revision_id, RevisionStatus.APPROVED, "u1")
        committed = repo.commit(pid, rev1.revision_id,
                                expected_base_revision_id=None, actor_user_id="u1")
        # 新 candidate → reject → discard
        rev2 = self._add_candidate(repo, pid, tid)
        repo.transition_status(pid, rev2.revision_id, RevisionStatus.PREVIEW, "u1")
        repo.transition_status(pid, rev2.revision_id, RevisionStatus.REJECTED, "u1")
        repo.transition_status(pid, rev2.revision_id, RevisionStatus.DISCARDED, "u1")
        plan = repo.get_plan(pid, "u1")
        assert plan.committed_revision_id == committed.revision_id

    def test_preview_and_commit_are_separate(self):
        """preview 不 commit；只有 commit 才推进为 COMMITTED。"""
        repo, pid, tid = self._repo_with_plan()
        rev = self._add_candidate(repo, pid, tid)
        previewed = repo.transition_status(pid, rev.revision_id,
                                           RevisionStatus.PREVIEW, "u1")
        assert previewed.status is RevisionStatus.PREVIEW
        plan = repo.get_plan(pid, "u1")
        assert plan.committed_revision_id is None
