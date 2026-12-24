# -*- coding: utf-8 -*-
"""Plan / PlanRevision 领域契约测试（正式规格 §3.3）。

覆盖：canonical ID、owner/thread 归属、payload 递归不可变、工作版本 CAS
追加（base 必须等于当前工作版本、重复 id 冲突）。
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
        """append 的 revision.thread_id 必须与 plan.thread_id 一致。"""
        repo = InMemoryPlanRepository()
        pid, tid_a, tid_b = _pid(), _tid(), _tid()
        repo.create_plan(pid, tid_a, "u1")
        rev = PlanRevision(revision_id=_rid(), plan_id=pid, thread_id=tid_b,
                           payload={}, created_by_user_id="u1")
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.append_working_revision(rev, "u1", expected_revision_id=None)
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


class TestWorkingAppend:
    """append_working_revision CAS：base 链、重复 id、指针推进。"""

    def _repo_with_plan(self, owner="u1"):
        repo = InMemoryPlanRepository()
        pid, tid = _pid(), _tid()
        repo.create_plan(pid, tid, owner)
        return repo, pid, tid

    def _working_rev(self, pid, tid, based_on=None):
        return PlanRevision(revision_id=_rid(), plan_id=pid, thread_id=tid,
                            based_on_revision_id=based_on, payload={"days": 3},
                            created_by_user_id="u1")

    def test_append_advances_pointer_and_chains_base(self):
        repo, pid, tid = self._repo_with_plan()
        rev1 = self._working_rev(pid, tid)
        assert rev1.status is RevisionStatus.WORKING
        repo.append_working_revision(rev1, "u1", expected_revision_id=None)
        assert repo.get_plan(pid, "u1").working_revision_id == rev1.revision_id
        rev2 = self._working_rev(pid, tid, based_on=rev1.revision_id)
        repo.append_working_revision(
            rev2, "u1", expected_revision_id=rev1.revision_id)
        assert repo.get_plan(pid, "u1").working_revision_id == rev2.revision_id

    def test_stale_expected_conflicts(self):
        repo, pid, tid = self._repo_with_plan()
        rev1 = self._working_rev(pid, tid)
        repo.append_working_revision(rev1, "u1", expected_revision_id=None)
        rev2 = self._working_rev(pid, tid, based_on=None)
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.append_working_revision(rev2, "u1", expected_revision_id=None)
        assert exc.value.code is ErrorCode.PLAN_REVISION_CONFLICT
        assert repo.get_plan(pid, "u1").working_revision_id == rev1.revision_id

    def test_duplicate_revision_id_conflicts(self):
        repo, pid, tid = self._repo_with_plan()
        rev1 = self._working_rev(pid, tid)
        repo.append_working_revision(rev1, "u1", expected_revision_id=None)
        dup = PlanRevision(revision_id=rev1.revision_id, plan_id=pid, thread_id=tid,
                           based_on_revision_id=rev1.revision_id, payload={},
                           created_by_user_id="u1")
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.append_working_revision(
                dup, "u1", expected_revision_id=rev1.revision_id)
        assert exc.value.code is ErrorCode.PLAN_REVISION_CONFLICT
