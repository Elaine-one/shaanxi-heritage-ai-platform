# -*- coding: utf-8 -*-
"""Plan 聚合写入守卫测试（工作版本 append 面）。

覆盖：foreign author 写入拒绝、base 链不一致拒绝、公开 update_plan
写入绕过不存在。候选生命周期（add/commit/transition）已随旧审批流程移除，
其不变量由工作版本追加语义承接（owner/author/base 链）。
"""

import pytest

from Agent.core.contracts import (
    ErrorCode,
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


def _rev(pid, tid, author, based_on=None):
    return PlanRevision(revision_id=_rid(), plan_id=pid, thread_id=tid,
                        based_on_revision_id=based_on, payload={},
                        created_by_user_id=author)


class TestForeignAuthorRejected:
    """foreign author 写入拒绝（Plan owner=A、actor/author 组合必须一致）。"""

    def test_actor_not_owner_rejected(self):
        repo = InMemoryPlanRepository()
        pid, tid = _pid(), _tid()
        repo.create_plan(pid, tid, "A")
        rev = _rev(pid, tid, "B")
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.append_working_revision(rev, "B", expected_revision_id=None)
        assert exc.value.code is ErrorCode.THREAD_FORBIDDEN
        # 拒绝后不残留、不改工作指针
        plan = repo.get_plan(pid, "A")
        assert plan.working_revision_id is None
        with pytest.raises(HarnessRuntimeError):
            repo.get_revision(rev.revision_id, "A")

    def test_actor_owner_but_author_foreign_rejected(self):
        repo = InMemoryPlanRepository()
        pid, tid = _pid(), _tid()
        repo.create_plan(pid, tid, "A")
        rev = _rev(pid, tid, "B")
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.append_working_revision(rev, "A", expected_revision_id=None)
        assert exc.value.code is ErrorCode.THREAD_FORBIDDEN
        plan = repo.get_plan(pid, "A")
        assert plan.working_revision_id is None

    def test_legit_owner_author_accepted(self):
        repo = InMemoryPlanRepository()
        pid, tid = _pid(), _tid()
        repo.create_plan(pid, tid, "A")
        rev = _rev(pid, tid, "A")
        added = repo.append_working_revision(rev, "A", expected_revision_id=None)
        assert added.revision_id == rev.revision_id
        assert repo.get_plan(pid, "A").working_revision_id == rev.revision_id


class TestBaseChainRejected:
    """base 必须等于当前工作版本：跨 Plan/不存在的 base 一律冲突。"""

    def test_base_from_other_plan_rejected(self):
        repo = InMemoryPlanRepository()
        pid_a, pid_b = _pid(), _pid()
        tid_a, tid_b = _tid(), _tid()
        repo.create_plan(pid_a, tid_a, "A")
        repo.create_plan(pid_b, tid_b, "A")
        base = _rev(pid_b, tid_b, "A")
        repo.append_working_revision(base, "A", expected_revision_id=None)
        rev = _rev(pid_a, tid_a, "A", based_on=base.revision_id)
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.append_working_revision(
                rev, "A", expected_revision_id=base.revision_id)
        assert exc.value.code is ErrorCode.PLAN_REVISION_CONFLICT
        # 拒绝后不得污染任一 Plan
        assert repo.get_plan(pid_a, "A").working_revision_id is None
        assert repo.get_plan(pid_b, "A").working_revision_id == base.revision_id

    def test_nonexistent_base_rejected(self):
        repo = InMemoryPlanRepository()
        pid, tid = _pid(), _tid()
        repo.create_plan(pid, tid, "A")
        rev = _rev(pid, tid, "A", based_on=_rid())  # 不存在
        with pytest.raises(HarnessRuntimeError) as exc:
            repo.append_working_revision(rev, "A", expected_revision_id=None)
        assert exc.value.code is ErrorCode.PLAN_REVISION_CONFLICT


class TestNoPublicUpdatePlan:
    """公开 update_plan 不存在（无绕过 CAS 的写入接口）。"""

    def test_update_plan_not_on_protocol(self):
        import inspect
        members = dict(inspect.getmembers(PlanRepository))
        assert "update_plan" not in members, "Protocol 不应暴露 update_plan"

    def test_update_plan_not_on_impl(self):
        import inspect
        members = dict(inspect.getmembers(InMemoryPlanRepository))
        assert "update_plan" not in members, "实现不应暴露公开 update_plan"
