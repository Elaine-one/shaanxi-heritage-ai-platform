# -*- coding: utf-8 -*-
"""B05 核验修正测试：Plan 聚合、Revision owner、base 归属、公开写入绕过。

覆盖：foreign author 写入拒绝、cross-plan base 拒绝、非 CANDIDATE 初始注入
拒绝、candidate 维护与单活、非当前 candidate commit 冲突、公开 update_plan
移除、transition 只清对应 candidate 不碰 committed。
"""

import pytest

from Agent.core.contracts import (
    ErrorCode,
    RevisionStatus,
    new_plan_id,
    new_revision_id,
    new_thread_id,
)
from Agent.domain import InMemoryPlanRepository, PlanRevision, PlanRepository
from Agent.runtime import HarnessRuntimeError


def _pid():
    return new_plan_id()


def _tid():
    return new_thread_id()


def _rid():
    return new_revision_id()


class TestForeignAuthorRejected:
    """foreign author 写入拒绝（Plan owner=A、actor/author 组合必须一致）。"""

    def test_actor_not_owner_rejected(self):
        repo = InMemoryPlanRepository()
        pid, tid = _pid(), _tid()
        repo.create_plan(pid, tid, "A")
        rev = PlanRevision(revision_id=_rid(), plan_id=pid, thread_id=tid,
                           payload={}, created_by_user_id="B")
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.add_revision(rev, "B")   # actor=B 不是 owner A
        assert exc.value.code is ErrorCode.THREAD_FORBIDDEN
        # 拒绝后不残留、不改 candidate
        plan = repo.get_plan(pid, "A")
        assert plan.candidate_revision_id is None
        with pytest.raises(HarnessRuntimeError):
            repo.get_revision(rev.revision_id, "A")

    def test_actor_owner_but_author_foreign_rejected(self):
        repo = InMemoryPlanRepository()
        pid, tid = _pid(), _tid()
        repo.create_plan(pid, tid, "A")
        rev = PlanRevision(revision_id=_rid(), plan_id=pid, thread_id=tid,
                           payload={}, created_by_user_id="B")
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.add_revision(rev, "A")   # actor=A(owner) 但 author=B 不一致
        assert exc.value.code is ErrorCode.THREAD_FORBIDDEN
        plan = repo.get_plan(pid, "A")
        assert plan.candidate_revision_id is None

    def test_legit_owner_author_accepted(self):
        repo = InMemoryPlanRepository()
        pid, tid = _pid(), _tid()
        repo.create_plan(pid, tid, "A")
        rev = PlanRevision(revision_id=_rid(), plan_id=pid, thread_id=tid,
                           payload={}, created_by_user_id="A")
        added = repo.add_revision(rev, "A")
        assert added.revision_id == rev.revision_id
        assert repo.get_plan(pid, "A").candidate_revision_id == rev.revision_id


class TestCrossPlanBaseRejected:
    """cross-plan/thread base 拒绝。"""

    def test_base_from_other_plan_rejected(self):
        repo = InMemoryPlanRepository()
        pid_a, pid_b = _pid(), _pid()
        tid_a, tid_b = _tid(), _tid()
        repo.create_plan(pid_a, tid_a, "A")
        repo.create_plan(pid_b, tid_b, "A")
        # Plan B 中先有一个 committed base
        base = PlanRevision(revision_id=_rid(), plan_id=pid_b, thread_id=tid_b,
                            payload={}, created_by_user_id="A")
        repo.add_revision(base, "A")
        # 向 Plan A 添加基于 Plan B revision 的 candidate
        rev = PlanRevision(revision_id=_rid(), plan_id=pid_a, thread_id=tid_a,
                           based_on_revision_id=base.revision_id,
                           payload={}, created_by_user_id="A")
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.add_revision(rev, "A")
        assert exc.value.code is ErrorCode.PLAN_REVISION_CONFLICT
        # 拒绝后不得污染任一 Plan
        assert repo.get_plan(pid_a, "A").candidate_revision_id is None
        assert repo.get_plan(pid_b, "A").candidate_revision_id == base.revision_id

    def test_nonexistent_base_rejected(self):
        repo = InMemoryPlanRepository()
        pid, tid = _pid(), _tid()
        repo.create_plan(pid, tid, "A")
        rev = PlanRevision(revision_id=_rid(), plan_id=pid, thread_id=tid,
                           based_on_revision_id=_rid(),  # 不存在
                           payload={}, created_by_user_id="A")
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.add_revision(rev, "A")
        assert exc.value.code is ErrorCode.PLAN_REVISION_NOT_FOUND


class TestInitialStateAndDuplicate:
    """非 CANDIDATE 初始注入拒绝；revision_id 重复拒绝。"""

    def test_preview_initial_rejected(self):
        repo = InMemoryPlanRepository()
        pid, tid = _pid(), _tid()
        repo.create_plan(pid, tid, "A")
        rev = PlanRevision(revision_id=_rid(), plan_id=pid, thread_id=tid,
                           payload={}, status=RevisionStatus.PREVIEW,
                           created_by_user_id="A")
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.add_revision(rev, "A")
        assert exc.value.code is ErrorCode.PLAN_REVISION_CONFLICT

    def test_committed_initial_rejected(self):
        repo = InMemoryPlanRepository()
        pid, tid = _pid(), _tid()
        repo.create_plan(pid, tid, "A")
        rev = PlanRevision(revision_id=_rid(), plan_id=pid, thread_id=tid,
                           payload={}, status=RevisionStatus.COMMITTED,
                           created_by_user_id="A")
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.add_revision(rev, "A")
        assert exc.value.code is ErrorCode.PLAN_REVISION_CONFLICT

    def test_duplicate_revision_id_rejected(self):
        repo = InMemoryPlanRepository()
        pid, tid = _pid(), _tid()
        repo.create_plan(pid, tid, "A")
        rid = _rid()
        r1 = PlanRevision(revision_id=rid, plan_id=pid, thread_id=tid,
                          payload={}, created_by_user_id="A")
        repo.add_revision(r1, "A")
        r2 = PlanRevision(revision_id=rid, plan_id=pid, thread_id=tid,
                          payload={"other": 1}, created_by_user_id="A")
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.add_revision(r2, "A")
        assert exc.value.code is ErrorCode.PLAN_REVISION_CONFLICT

    def test_single_active_candidate_policy(self):
        """active candidate 单活：已有未终态 candidate 时新增被拒。"""
        repo = InMemoryPlanRepository()
        pid, tid = _pid(), _tid()
        repo.create_plan(pid, tid, "A")
        r1 = PlanRevision(revision_id=_rid(), plan_id=pid, thread_id=tid,
                          payload={}, created_by_user_id="A")
        repo.add_revision(r1, "A")
        r2 = PlanRevision(revision_id=_rid(), plan_id=pid, thread_id=tid,
                          payload={}, created_by_user_id="A")
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.add_revision(r2, "A")
        assert exc.value.code is ErrorCode.PLAN_REVISION_CONFLICT
        # 仍指向 r1
        assert repo.get_plan(pid, "A").candidate_revision_id == r1.revision_id


class TestCandidateAndCommit:
    """candidate/commit 不变量：非当前 candidate、base 不一致、重复 commit。"""

    def _candidate(self, repo, pid, tid, base=None):
        rev = PlanRevision(revision_id=_rid(), plan_id=pid, thread_id=tid,
                           based_on_revision_id=base, payload={},
                           created_by_user_id="A")
        repo.add_revision(rev, "A")
        return rev

    def test_non_current_candidate_commit_conflict(self):
        """非当前 candidate 的 APPROVED Revision commit 必须冲突。"""
        repo = InMemoryPlanRepository()
        pid, tid = _pid(), _tid()
        repo.create_plan(pid, tid, "A")
        rev1 = self._candidate(repo, pid, tid)
        repo.transition_status(pid, rev1.revision_id, RevisionStatus.PREVIEW, "A")
        repo.transition_status(pid, rev1.revision_id, RevisionStatus.APPROVED, "A")
        # rev1 仍是 candidate，commit 它（expected=None，committed=None）应成功
        repo.commit(pid, rev1.revision_id, expected_base_revision_id=None,
                    actor_user_id="A")
        # 现在添加 rev2 为新的 candidate
        rev2 = self._candidate(repo, pid, tid, base=rev1.revision_id)
        repo.transition_status(pid, rev2.revision_id, RevisionStatus.PREVIEW, "A")
        repo.transition_status(pid, rev2.revision_id, RevisionStatus.APPROVED, "A")
        # 尝试提交已 committed 的 rev1（非当前 candidate）→ 冲突
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.commit(pid, rev1.revision_id,
                        expected_base_revision_id=None, actor_user_id="A")
        assert exc.value.code is ErrorCode.PLAN_REVISION_CONFLICT

    def test_expected_base_mismatch_revision_base(self):
        """expected_base 与 Revision.based_on_revision_id 不一致 → 冲突。"""
        repo = InMemoryPlanRepository()
        pid, tid = _pid(), _tid()
        repo.create_plan(pid, tid, "A")
        rev = self._candidate(repo, pid, tid)  # based_on=None
        repo.transition_status(pid, rev.revision_id, RevisionStatus.PREVIEW, "A")
        repo.transition_status(pid, rev.revision_id, RevisionStatus.APPROVED, "A")
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.commit(pid, rev.revision_id, expected_base_revision_id=_rid(),
                        actor_user_id="A")  # expected 与 rev.based_on(None) 不一致
        assert exc.value.code is ErrorCode.PLAN_REVISION_CONFLICT

    def test_valid_commit_updates_plan_clears_candidate(self):
        repo = InMemoryPlanRepository()
        pid, tid = _pid(), _tid()
        repo.create_plan(pid, tid, "A")
        rev = self._candidate(repo, pid, tid)
        repo.transition_status(pid, rev.revision_id, RevisionStatus.PREVIEW, "A")
        repo.transition_status(pid, rev.revision_id, RevisionStatus.APPROVED, "A")
        committed = repo.commit(pid, rev.revision_id,
                                expected_base_revision_id=None, actor_user_id="A")
        assert committed.status is RevisionStatus.COMMITTED
        plan = repo.get_plan(pid, "A")
        assert plan.committed_revision_id == rev.revision_id
        assert plan.candidate_revision_id is None

    def test_duplicate_commit_conflict(self):
        repo = InMemoryPlanRepository()
        pid, tid = _pid(), _tid()
        repo.create_plan(pid, tid, "A")
        rev = self._candidate(repo, pid, tid)
        repo.transition_status(pid, rev.revision_id, RevisionStatus.PREVIEW, "A")
        repo.transition_status(pid, rev.revision_id, RevisionStatus.APPROVED, "A")
        repo.commit(pid, rev.revision_id, expected_base_revision_id=None,
                    actor_user_id="A")
        # 重复 commit 同一 revision（非 candidate 且已 committed）→ 冲突
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.commit(pid, rev.revision_id, expected_base_revision_id=None,
                        actor_user_id="A")
        assert exc.value.code is ErrorCode.PLAN_REVISION_CONFLICT


class TestTransitionOnlyTouchesCandidate:
    """transition 只推进当前 candidate；discard 只清对应 candidate 不碰 committed。"""

    def test_discard_keeps_committed(self):
        repo = InMemoryPlanRepository()
        pid, tid = _pid(), _tid()
        repo.create_plan(pid, tid, "A")
        r1 = PlanRevision(revision_id=_rid(), plan_id=pid, thread_id=tid,
                          payload={}, created_by_user_id="A")
        repo.add_revision(r1, "A")
        repo.transition_status(pid, r1.revision_id, RevisionStatus.PREVIEW, "A")
        repo.transition_status(pid, r1.revision_id, RevisionStatus.APPROVED, "A")
        repo.commit(pid, r1.revision_id, expected_base_revision_id=None,
                    actor_user_id="A")
        # 新 candidate r2 → discard
        r2 = PlanRevision(revision_id=_rid(), plan_id=pid, thread_id=tid,
                          based_on_revision_id=r1.revision_id, payload={},
                          created_by_user_id="A")
        repo.add_revision(r2, "A")
        repo.transition_status(pid, r2.revision_id, RevisionStatus.PREVIEW, "A")
        repo.transition_status(pid, r2.revision_id, RevisionStatus.DISCARDED, "A")
        plan = repo.get_plan(pid, "A")
        assert plan.committed_revision_id == r1.revision_id  # 不受影响
        assert plan.candidate_revision_id is None
        # r1 作为 committed 不能被 transition（非 candidate）→ 冲突
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.transition_status(pid, r1.revision_id, RevisionStatus.DISCARDED, "A")
        assert exc.value.code is ErrorCode.PLAN_REVISION_CONFLICT

    def test_terminal_no_rollback(self):
        repo = InMemoryPlanRepository()
        pid, tid = _pid(), _tid()
        repo.create_plan(pid, tid, "A")
        rev = PlanRevision(revision_id=_rid(), plan_id=pid, thread_id=tid,
                           payload={}, created_by_user_id="A")
        repo.add_revision(rev, "A")
        repo.transition_status(pid, rev.revision_id, RevisionStatus.PREVIEW, "A")
        repo.transition_status(pid, rev.revision_id, RevisionStatus.DISCARDED, "A")
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.transition_status(pid, rev.revision_id, RevisionStatus.PREVIEW, "A")
        assert exc.value.code is ErrorCode.PLAN_REVISION_CONFLICT


class TestNoPublicUpdatePlan:
    """公开 update_plan 已移除（无绕过接口）。"""

    def test_update_plan_not_on_protocol(self):
        import inspect
        members = dict(inspect.getmembers(PlanRepository))
        assert "update_plan" not in members, "Protocol 不应暴露 update_plan"

    def test_update_plan_not_on_impl(self):
        import inspect
        members = dict(inspect.getmembers(InMemoryPlanRepository))
        assert "update_plan" not in members, "实现不应暴露公开 update_plan"
