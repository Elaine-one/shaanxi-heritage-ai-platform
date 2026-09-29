# -*- coding: utf-8 -*-
"""Artifact 领域契约测试（正式规格 §3.3 / P-API-03）。

覆盖：绑定不可变 Revision、owner 隔离、状态机合法/非法转换、同 revision
幂等去重、失败安全摘要、不改变 Revision 或提交 Plan。
"""

import pytest
from pydantic import ValidationError

from Agent.core.contracts import (
    ArtifactStatus,
    ErrorCode,
    RevisionStatus,
    new_plan_id,
    new_revision_id,
    new_thread_id,
)
from Agent.domain import (
    Artifact,
    ArtifactStateMachine,
    InMemoryArtifactService,
    InMemoryPlanRepository,
    PlanRevision,
)
from Agent.runtime import HarnessRuntimeError


def _seed(repo, tid=None, owner="u1"):
    """创建 plan + committed revision，返回 (plan_id, revision)。"""
    pid = new_plan_id()
    tid = tid or new_thread_id()
    repo.create_plan(pid, tid, owner)
    rev = PlanRevision(revision_id=new_revision_id(), plan_id=pid, thread_id=tid,
                       payload={"days": 3}, status=RevisionStatus.CANDIDATE,
                       created_by_user_id=owner)
    repo.add_revision(rev, owner)
    repo.transition_status(pid, rev.revision_id, RevisionStatus.PREVIEW, owner)
    repo.transition_status(pid, rev.revision_id, RevisionStatus.APPROVED, owner)
    committed = repo.commit(pid, rev.revision_id,
                            expected_base_revision_id=None, actor_user_id=owner)
    return pid, committed


class TestArtifactSchema:
    """canonical ID 与递归不可变。"""

    def test_noncanonical_artifact_id_rejected(self):
        with pytest.raises(ValidationError):
            Artifact(artifact_id="task-1", revision_id=new_revision_id(),
                     plan_id=new_plan_id(), thread_id=new_thread_id(),
                     owner_user_id="u1", format="pdf")

    def test_metadata_recursive_immutable(self):
        meta = {"preview": {"size": 10}}
        art = Artifact(artifact_id=new_plan_id(), revision_id=new_revision_id(),
                       plan_id=new_plan_id(), thread_id=new_thread_id(),
                       owner_user_id="u1", format="pdf", metadata=meta)
        meta["preview"]["size"] = 99  # 外部修改不泄漏
        assert art.metadata["preview"]["size"] == 10
        with pytest.raises(TypeError):
            art.metadata["preview"]["size"] = 1

    def test_json_roundtrip(self):
        art = Artifact(artifact_id=new_plan_id(), revision_id=new_revision_id(),
                       plan_id=new_plan_id(), thread_id=new_thread_id(),
                       owner_user_id="u1", format="pdf")
        dumped = art.model_dump(mode="json")
        rebuilt = Artifact.model_validate(dumped)
        assert rebuilt.format == "pdf"


class TestArtifactStateMachine:
    """状态机合法/非法转换、terminal 不回退。"""

    def test_legal_flow(self):
        assert ArtifactStateMachine.transition(
            ArtifactStatus.REQUESTED, ArtifactStatus.GENERATING) is ArtifactStatus.GENERATING
        assert ArtifactStateMachine.transition(
            ArtifactStatus.GENERATING, ArtifactStatus.READY) is ArtifactStatus.READY

    def test_generating_to_failed(self):
        assert ArtifactStateMachine.transition(
            ArtifactStatus.GENERATING, ArtifactStatus.FAILED) is ArtifactStatus.FAILED

    @pytest.mark.parametrize(
        "current,target",
        [
            (ArtifactStatus.REQUESTED, ArtifactStatus.READY),   # 跳过 generating
            (ArtifactStatus.READY, ArtifactStatus.GENERATING),  # 回退
            (ArtifactStatus.FAILED, ArtifactStatus.READY),      # terminal 回退
            (ArtifactStatus.EXPIRED, ArtifactStatus.READY),
        ],
    )
    def test_illegal_transitions(self, current, target):
        with pytest.raises(HarnessRuntimeError):
            ArtifactStateMachine.transition(current, target)


class TestArtifactService:
    """绑定不可变 Revision、幂等去重、owner 隔离、失败安全摘要。"""

    def test_binds_immutable_revision_not_plan_current(self):
        repo = InMemoryPlanRepository()
        pid, rev = _seed(repo)
        svc = InMemoryArtifactService(repo)
        art = svc.request(rev, "pdf", "u1")
        assert art.revision_id == rev.revision_id
        assert art.plan_id == pid
        assert art.status is ArtifactStatus.REQUESTED

    def test_same_revision_format_idempotent(self):
        repo = InMemoryPlanRepository()
        _, rev = _seed(repo)
        svc = InMemoryArtifactService(repo)
        a1 = svc.request(rev, "pdf", "u1")
        a2 = svc.request(rev, "pdf", "u1")
        assert a1.artifact_id == a2.artifact_id, "同 revision+format 应幂等去重"

    def test_different_format_creates_new(self):
        repo = InMemoryPlanRepository()
        _, rev = _seed(repo)
        svc = InMemoryArtifactService(repo)
        a1 = svc.request(rev, "pdf", "u1")
        a2 = svc.request(rev, "html", "u1")
        assert a1.artifact_id != a2.artifact_id

    def test_artifact_does_not_commit_or_change_revision(self):
        """Artifact 请求/生成不得暗中提交 Revision 或改变 Plan。"""
        repo = InMemoryPlanRepository()
        pid, rev = _seed(repo)
        svc = InMemoryArtifactService(repo)
        art = svc.request(rev, "pdf", "u1")
        svc.mark_generating(art.artifact_id, "u1")
        svc.mark_ready(art.artifact_id, "u1")
        stored_rev = repo.get_revision(rev.revision_id, "u1")
        assert stored_rev.status is RevisionStatus.COMMITTED  # 未被 artifact 改变
        plan = repo.get_plan(pid, "u1")
        assert plan.committed_revision_id == rev.revision_id

    def test_owner_isolation(self):
        repo = InMemoryPlanRepository()
        _, rev = _seed(repo, owner="owner")
        svc = InMemoryArtifactService(repo)
        with pytest.raises(HarnessRuntimeError) as exc:
            svc.request(rev, "pdf", "intruder")
        assert exc.value.code is ErrorCode.THREAD_FORBIDDEN

    def test_failed_artifact_safe_summary(self):
        repo = InMemoryPlanRepository()
        _, rev = _seed(repo)
        svc = InMemoryArtifactService(repo)
        art = svc.request(rev, "pdf", "u1")
        svc.mark_generating(art.artifact_id, "u1")
        failed = svc.mark_failed(art.artifact_id, "u1",
                                 "PDF 渲染依赖不可用（安全摘要）")
        assert failed.status is ArtifactStatus.FAILED
        assert "PDF 渲染依赖不可用" in failed.error_summary
        # 不泄露内部路径/对象：摘要中不含绝对路径
        assert "D:\\" not in (failed.error_summary or "")
        assert "<object" not in (failed.error_summary or "")
