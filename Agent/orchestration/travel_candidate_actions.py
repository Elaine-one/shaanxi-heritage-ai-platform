# -*- coding: utf-8 -*-
"""候选接受/最终确认/废弃的内存原子协调器（B07-C12.1 确立，B07-C13 扩展）。

与 :class:`MySqlCandidateTransitions` 等价的内存语义：plan/revision 与
planning draft 分属两个内存仓储，协调器以**联合锁原子域**（同时持有两
仓储锁）+ 校验先行 + 后续步骤失败同步补偿（``restore_candidate_state``
恢复变更前原引用）实现与 MySQL 单事务等价的原子性——成功两侧一致，
任一步失败零半成功残留。

锁序固定 plan → draft（两操作一致；联合锁一次性获得，无中途窗口）。
错误码与既有候选端点语义逐字一致（404/403/409 同码同文案）。

B07-C13 扩展：confirm 拆分为 accept + finalize；discard 扩展至候选期
三态并按就绪派生目标态；裁决逻辑复用 :mod:`Agent.domain.candidate_gates`
单点裁决；补偿域覆盖全部 revision 推进步骤（C12.1 版本仅覆盖草稿 CAS，
本版收紧）。

B07-C14 扩展：finalize 联动渲染——联合锁域内渲染 + artifact 落库
（`record_finalized_report`，D-9 三分支），补偿清单 = plan/revision 引用
回放 + artifact 联动写入回滚（`discard_for_revision` 仅回滚本次待定键，
不触碰既有已渲染 artifact）。
"""

from __future__ import annotations

from Agent.core.contracts import ErrorCode, RevisionStatus
from Agent.domain.plan_artifacts.artifact import InMemoryArtifactService
from Agent.domain.candidates.candidate_gates import (
    FINALIZE_REPORT_METADATA,
    adjudicate_accept,
    adjudicate_discard_target,
    adjudicate_finalize,
    render_finalized_report,
)
from Agent.domain.planning_draft.planning import (
    CANDIDATE_PHASE_STATUSES,
    PlanningDraftStatus,
)
from Agent.infrastructure.rendering.html_report_renderer import (
    HtmlReportRenderer,
)
from Agent.runtime import HarnessRuntimeError
from Agent.domain.plan_artifacts.report_workflow import (
    require_report_snapshot, require_prepared_report, report_revision, bump_report_version,
)

__all__ = ["InMemoryCandidateTransitions"]


def _err(code: ErrorCode, message: str, **details) -> HarnessRuntimeError:
    return HarnessRuntimeError.from_error(
        code=code, message=message, details=details or None,
    )


class InMemoryCandidateTransitions:
    """内存候选协调器（plan/revision 仓储 + 草稿仓储的联合原子域）。"""

    def __init__(self, plan_repo, planning_repo, artifact_service=None,
                 report_renderer=None) -> None:
        # 联合锁要求两侧仓储都暴露锁对象；缺失即装配错误 fail-fast。
        for store in (plan_repo, planning_repo):
            if not hasattr(store, "lock"):
                raise ValueError(
                    "候选协调器要求仓储暴露 lock（联合锁原子域前置条件）"
                )
        self._plan_repo = plan_repo
        self._planning_repo = planning_repo
        # finalize 联动依赖（B07-C14）：artifact 仓储必须可用（缺省态即
        # 破坏"committed 无 artifact 半状态禁令"）；渲染器 None 时统一
        # 缺省构造（单点缺省规则，两协调器一致）。
        self._artifact_service = artifact_service or InMemoryArtifactService(
            plan_repo,
        )
        self._report_renderer = report_renderer or HtmlReportRenderer()

    # ---- 公开接口 ---------------------------------------------------------

    def publish_report(self, *, draft_id, actor_user_id, expected_version,
                       expected_revision_id, narration):
        with self._plan_repo.lock, self._planning_repo.lock:
            draft = self._planning_repo.get(draft_id, actor_user_id)
            plan, revision = self._locate_candidate(draft, actor_user_id)
            require_report_snapshot(draft, revision, expected_version=expected_version,
                                    expected_revision_id=expected_revision_id)
            if draft.status is not PlanningDraftStatus.CANDIDATE_READY:
                raise _err(ErrorCode.PLANNING_DRAFT_CONFLICT, "已接受行程请先明确修改，再制作新攻略")
            prepared = report_revision(revision, narration)
            try:
                self._plan_repo.transition_status(plan.plan_id, revision.revision_id,
                    RevisionStatus.DISCARDED, actor_user_id)
                self._plan_repo.add_revision(prepared, actor_user_id)
                advanced = self._planning_repo.update(bump_report_version(draft), expected_version=draft.version)
                if advanced is None:
                    raise _err(ErrorCode.PLANNING_DRAFT_CONFLICT, "工作稿版本已变化，请刷新后重试")
            except Exception:
                self._plan_repo.rollback_report_registration(prepared.revision_id, plan=plan, revision=revision)
                raise
            return prepared

    def save_report(self, *, draft_id, actor_user_id, expected_version,
                    expected_revision_id, acknowledge_open_items=False):
        with self._plan_repo.lock, self._planning_repo.lock:
            draft = self._planning_repo.get(draft_id, actor_user_id)
            if draft.status not in (PlanningDraftStatus.CANDIDATE_READY, PlanningDraftStatus.APPROVED):
                raise _err(ErrorCode.PLANNING_DRAFT_CONFLICT, "当前没有可保存的攻略工作稿")
            plan, revision = self._locate_candidate(draft, actor_user_id)
            itinerary = require_report_snapshot(draft, revision, expected_version=expected_version,
                                               expected_revision_id=expected_revision_id)
            require_prepared_report(itinerary)
            try:
                if draft.status is PlanningDraftStatus.CANDIDATE_READY:
                    adjudicate_accept(draft_status=draft.status, revision=revision,
                        acknowledge_open_items=acknowledge_open_items)
                    self._plan_repo.transition_status(plan.plan_id, revision.revision_id,
                        RevisionStatus.PREVIEW, actor_user_id)
                    self._plan_repo.transition_status(plan.plan_id, revision.revision_id,
                        RevisionStatus.APPROVED, actor_user_id)
                else:
                    adjudicate_finalize(draft_status=draft.status, revision=revision)
                committed = self._plan_repo.commit(plan.plan_id, revision.revision_id,
                    revision.based_on_revision_id, actor_user_id)
                rendered = render_finalized_report(self._report_renderer, committed)
                self._artifact_service.record_finalized_report(committed, format="html",
                    content=rendered.content, metadata=dict(FINALIZE_REPORT_METADATA))
                advanced = self._planning_repo.transition_status(draft.draft_id, actor_user_id,
                    expected_status=draft.status, target_status=PlanningDraftStatus.CONFIRMED)
                if advanced is None:
                    raise _err(ErrorCode.PLANNING_DRAFT_CONFLICT, "草稿状态已变化，请刷新后重试")
            except Exception:
                self._compensate(plan, revision)
                self._artifact_service.discard_for_revision(revision.revision_id, "html")
                raise
            self._artifact_service.confirm_for_revision(committed.revision_id, "html")
            return committed

    def accept_candidate(self, *, draft_id: str, actor_user_id: str,
                         acknowledge_open_items: bool = False):
        """接受候选：revision CANDIDATE→PREVIEW→APPROVED + 草稿
        CANDIDATE_READY→APPROVED（返回定位到的 candidate revision）。

        接受≠保存（committed 指针未动）；含 requires_confirmation 未决项
        须显式 ``acknowledge_open_items=True``（否则 422 枚举明细）。
        """
        with self._plan_repo.lock, self._planning_repo.lock:
            draft = self._planning_repo.get(draft_id, actor_user_id)
            if draft.status is not PlanningDraftStatus.CANDIDATE_READY:
                raise _err(
                    ErrorCode.PLANNING_DRAFT_CONFLICT,
                    "当前没有可接受的候选行程", draft_id=draft_id,
                )
            plan, revision = self._locate_candidate(draft, actor_user_id)
            adjudicate_accept(
                draft_status=draft.status, revision=revision,
                acknowledge_open_items=acknowledge_open_items,
            )
            self._advance_revision_with_compensation(
                draft_id, plan, revision, actor_user_id,
                expected=PlanningDraftStatus.CANDIDATE_READY,
                target=PlanningDraftStatus.APPROVED,
            )
            return revision

    def finalize_candidate(self, *, draft_id: str, actor_user_id: str):
        """最终确认：revision APPROVED→COMMITTED（乐观并发 based_on）+
        渲染 + artifact 落库 + 草稿 APPROVED→CONFIRMED（B07-C14 联动）。

        联合锁域内：commit（接收 COMMITTED 拷贝为渲染输入源）→ 渲染
        （异常统一归一 503 capability=report）→ artifact 落库（D-9 三
        分支）→ 草稿 CAS。任一步失败补偿（plan/revision 引用回放 +
        artifact 联动写入回滚）——零半成功残留；返回 committed revision
        （artifact 引用由端点层按 (revision_id, "html") 重读）。
        """
        with self._plan_repo.lock, self._planning_repo.lock:
            draft = self._planning_repo.get(draft_id, actor_user_id)
            if draft.status is not PlanningDraftStatus.APPROVED:
                raise _err(
                    ErrorCode.PLANNING_DRAFT_CONFLICT,
                    "当前没有可最终确认的候选行程", draft_id=draft_id,
                )
            plan, revision = self._locate_candidate(draft, actor_user_id)
            adjudicate_finalize(
                draft_status=draft.status, revision=revision,
            )
            committed = self._plan_repo.commit(
                plan.plan_id, revision.revision_id,
                revision.based_on_revision_id, actor_user_id,
            )
            try:
                rendered = render_finalized_report(
                    self._report_renderer, committed,
                )
                self._artifact_service.record_finalized_report(
                    committed, format="html", content=rendered.content,
                    metadata=dict(FINALIZE_REPORT_METADATA),
                )
            except Exception:
                self._compensate(plan, revision)
                self._artifact_service.discard_for_revision(
                    committed.revision_id, "html",
                )
                raise
            try:
                advanced = self._planning_repo.transition_status(
                    draft.draft_id, actor_user_id,
                    expected_status=PlanningDraftStatus.APPROVED,
                    target_status=PlanningDraftStatus.CONFIRMED,
                )
            except Exception:
                self._rollback_finalize(plan, revision, committed)
                raise
            if advanced is None:
                self._rollback_finalize(plan, revision, committed)
                raise _err(
                    ErrorCode.PLANNING_DRAFT_CONFLICT,
                    "草稿状态已变化，请刷新后重试", draft_id=draft_id,
                )
            self._artifact_service.confirm_for_revision(
                committed.revision_id, "html",
            )
            return committed

    def _rollback_finalize(self, plan, revision, committed) -> None:
        """finalize 补偿：plan/revision 引用回放 + artifact 联动回滚。"""
        self._compensate(plan, revision)
        self._artifact_service.discard_for_revision(
            committed.revision_id, "html",
        )

    def discard_candidate(self, *, draft_id: str, actor_user_id: str):
        """废弃候选：revision → DISCARDED（清指针）+ 草稿按就绪派生回
        READY/COLLECTING（返回定位到的 candidate revision；历史行保留）。"""
        with self._plan_repo.lock, self._planning_repo.lock:
            draft = self._planning_repo.get(draft_id, actor_user_id)
            if draft.status not in CANDIDATE_PHASE_STATUSES:
                raise _err(
                    ErrorCode.PLANNING_DRAFT_CONFLICT,
                    "当前没有可废弃的候选行程", draft_id=draft_id,
                )
            plan, revision = self._locate_candidate(draft, actor_user_id)
            target = adjudicate_discard_target(draft)
            self._plan_repo.transition_status(
                plan.plan_id, revision.revision_id,
                RevisionStatus.DISCARDED, actor_user_id,
            )
            try:
                advanced = self._planning_repo.transition_status(
                    draft.draft_id, actor_user_id,
                    expected_status=draft.status,
                    target_status=target,
                )
            except Exception:
                self._compensate(plan, revision)
                raise
            if advanced is None:
                self._compensate(plan, revision)
                raise _err(
                    ErrorCode.PLANNING_DRAFT_CONFLICT,
                    "草稿状态已变化，请刷新后重试", draft_id=draft_id,
                )
            return revision

    # ---- 内部 -------------------------------------------------------------

    def _advance_revision_with_compensation(
        self, draft_id: str, plan, revision, actor_user_id: str, *,
        expected: PlanningDraftStatus, target: PlanningDraftStatus,
    ) -> None:
        """接受路径：revision 两跳 + 草稿 CAS（补偿域覆盖全部步骤）。"""
        original_plan, original_revision = plan, revision
        draft_advanced = None
        try:
            self._plan_repo.transition_status(
                plan.plan_id, revision.revision_id,
                RevisionStatus.PREVIEW, actor_user_id,
            )
            self._plan_repo.transition_status(
                plan.plan_id, revision.revision_id,
                RevisionStatus.APPROVED, actor_user_id,
            )
            draft_advanced = self._planning_repo.transition_status(
                draft_id, actor_user_id,
                expected_status=expected, target_status=target,
            )
        except Exception:
            self._compensate(original_plan, original_revision)
            raise
        if draft_advanced is None:
            self._compensate(original_plan, original_revision)
            raise _err(
                ErrorCode.PLANNING_DRAFT_CONFLICT,
                "草稿状态已变化，请刷新后重试", draft_id=draft_id,
            )

    def _compensate(self, plan, revision) -> None:
        """后续步骤失败的同步补偿：恢复变更前捕获的原引用（持锁域内）。"""
        self._plan_repo.restore_candidate_state(
            plan.plan_id, revision.revision_id, revision=revision, plan=plan,
        )

    def _locate_candidate(self, draft, actor_user_id: str):
        """按草稿 Thread 定位当前活跃 candidate（缺失统一候选 404）。"""
        plans = self._plan_repo.list_plans_by_thread(
            draft.thread_id, actor_user_id,
        )
        plan = plans[0] if plans else None
        if plan is None or plan.candidate_revision_id is None:
            raise _err(
                ErrorCode.PLANNING_DRAFT_NOT_FOUND,
                "候选行程尚未生成", draft_id=draft.draft_id,
            )
        revision = self._plan_repo.get_revision(
            plan.candidate_revision_id, actor_user_id,
        )
        if revision.plan_id != plan.plan_id:
            # 防御（store 归属校验已保证）：悬挂/错挂指针按候选缺失处理
            raise _err(
                ErrorCode.PLANNING_DRAFT_NOT_FOUND,
                "候选行程尚未生成", draft_id=draft.draft_id,
            )
        return plan, revision
