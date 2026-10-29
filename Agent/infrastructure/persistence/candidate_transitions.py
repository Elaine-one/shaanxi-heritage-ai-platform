# -*- coding: utf-8 -*-
"""候选接受/最终确认/废弃跨仓储事务协调器（B07-C12.1 确立，B07-C13 扩展）。

C12.1 缺陷背景：候选裁决需同时推进 Plan/Revision（plan_store）与
PlanningDraft（planning_store），两套 MySQL 仓储各自独立事务——第二步
失败会留下半成功状态，且无恢复入口。

修正语义：两仓储共享同一连接池，协调器在**单一 MySQL 事务**内完成
全部读写（草稿行 FOR UPDATE → 候选定位 → 裁决门 → revision 状态推进 →
草稿 CAS），任一步失败整体回滚，零半成功残留。锁序统一 draft → plan；
错误码与既有候选端点语义逐字一致（404/403/409 同码同文案）。
重复请求与并发冲突由 FOR UPDATE + CAS 如实拒绝（409），不卡死。

B07-C13 扩展：confirm 拆分为 accept（接受候选）+ finalize（最终确认，
APPROVED→COMMITTED 乐观并发）；discard 扩展至候选期三态并按就绪派生
目标态；裁决逻辑（状态门/acknowledge 门/目标态派生）复用
:mod:`Agent.domain.candidate_gates` 单点裁决，本类只做事务管道。
状态推进递增草稿 version（B07-C13 乐观并发凭据，见 planning_store）。

B07-C14 扩展：finalize 联动渲染——同事务内以 commit 返回的 COMMITTED
拷贝渲染（异常归一 503 capability=report）+ artifact 行落库（D-9 三
分支：新建直写 ready / 占位升级 / 已渲染复用；唯一键竞态捕获后
locking-read 重读裁决，禁止裸 IntegrityError 出 finalize）。渲染或
落库失败整体回滚——草稿留 APPROVED、revision 未 COMMITTED、artifacts
零残留。
"""

from __future__ import annotations

import json
import uuid

import pymysql

from Agent.core.contracts import ErrorCode, RevisionStatus, utc_now, validate_id
from Agent.core.contracts.protocols import unfreeze_json
from Agent.domain.plan_artifacts.artifact import ArtifactStatus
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
    require_report_snapshot, require_prepared_report, report_revision,
)

from .connection import PersistenceConnectionPool
from .plan_store import MySqlPlanStore
from .planning_store import MySqlPlanningDraftStore

__all__ = ["MySqlCandidateTransitions"]


def _err(code: ErrorCode, message: str, **details) -> HarnessRuntimeError:
    return HarnessRuntimeError.from_error(
        code=code, message=message, details=details or None,
    )


class MySqlCandidateTransitions:
    """accept/finalize/discard 的单事务协调器（plan_store 与 planning_store 同池）。"""

    def __init__(
        self, pool: PersistenceConnectionPool,
        plan_store: MySqlPlanStore, planning_store: MySqlPlanningDraftStore,
        report_renderer=None,
    ) -> None:
        self._pool = pool
        self._plan_store = plan_store
        self._planning_store = planning_store
        # finalize 联动渲染器（B07-C14）：None 时统一缺省构造（单点缺省
        # 规则，与内存协调器一致）；测试注入失败替身覆盖。
        self._report_renderer = report_renderer or HtmlReportRenderer()

    # ---- 公开接口 ---------------------------------------------------------

    @staticmethod
    def _lock_scope(cur, draft_id: str, actor_user_id: str) -> None:
        """Thread -> Plan -> Draft, matching the report store's write order.

        The Thread shared lock is held to commit, so deletion's exclusive
        revoke either waits for this write (order A) or is already committed
        and the write is refused (order B). Taking it before the Draft row
        avoids Draft -> Thread inversion against report publish.
        """
        cur.execute("SELECT thread_id,actor_user_id FROM planning_drafts "
                    "WHERE draft_id=%s", (draft_id,))
        row = cur.fetchone()
        if row is None:
            raise _err(ErrorCode.PLANNING_DRAFT_NOT_FOUND,
                       f"规划草稿不存在: {draft_id}", draft_id=draft_id)
        if row[1] != actor_user_id:
            raise _err(ErrorCode.THREAD_FORBIDDEN, "无权访问该规划草稿",
                       draft_id=draft_id)
        MySqlPlanStore._lock_active_thread(cur, row[0])
        cur.execute("SELECT plan_id FROM plans WHERE thread_id=%s "
                    "AND owner_user_id=%s ORDER BY plan_id LIMIT 1 FOR UPDATE",
                    (row[0], actor_user_id))

    def publish_report(self, *, draft_id, actor_user_id, expected_version,
                       expected_revision_id, narration):
        with self._pool.transaction_conn() as conn:
            with conn.cursor() as cur:
                self._lock_scope(cur, draft_id, actor_user_id)
                draft = self._require_draft_status(cur, draft_id, actor_user_id,
                    allowed=frozenset({PlanningDraftStatus.CANDIDATE_READY}), action="制作报告")
                plan, revision = self._locate_candidate(cur, draft, actor_user_id)
                require_report_snapshot(draft, revision, expected_version=expected_version,
                                        expected_revision_id=expected_revision_id)
                prepared = report_revision(revision, narration)
                self._plan_store._transition_status_in(cur, plan.plan_id, revision.revision_id,
                    RevisionStatus.DISCARDED, actor_user_id)
                self._plan_store._add_revision_in(cur, prepared, actor_user_id)
                cur.execute("UPDATE planning_drafts SET version = %s, updated_at = %s WHERE draft_id = %s",
                    (draft.version + 1, utc_now().isoformat(), draft.draft_id))
                return prepared

    def save_report(self, *, draft_id, actor_user_id, expected_version,
                    expected_revision_id, acknowledge_open_items=False):
        with self._pool.transaction_conn() as conn:
            with conn.cursor() as cur:
                self._lock_scope(cur, draft_id, actor_user_id)
                draft = self._require_draft_status(cur, draft_id, actor_user_id,
                    allowed=frozenset({PlanningDraftStatus.CANDIDATE_READY, PlanningDraftStatus.APPROVED}),
                    action="保存报告")
                plan, revision = self._locate_candidate(cur, draft, actor_user_id)
                itinerary = require_report_snapshot(draft, revision, expected_version=expected_version,
                                                   expected_revision_id=expected_revision_id)
                require_prepared_report(itinerary)
                if draft.status is PlanningDraftStatus.CANDIDATE_READY:
                    adjudicate_accept(draft_status=draft.status, revision=revision,
                        acknowledge_open_items=acknowledge_open_items)
                    self._advance_revision(cur, plan, revision, actor_user_id)
                else:
                    adjudicate_finalize(draft_status=draft.status, revision=revision)
                committed = self._plan_store._commit_in(cur, plan.plan_id, revision.revision_id,
                    revision.based_on_revision_id, actor_user_id)
                rendered = render_finalized_report(self._report_renderer, committed)
                self._record_finalized_artifact(cur, committed, rendered)
                self._cas_draft(cur, draft_id, actor_user_id,
                    expected=draft.status, target=PlanningDraftStatus.CONFIRMED)
                return committed

    def accept_candidate(
        self, *, draft_id: str, actor_user_id: str,
        acknowledge_open_items: bool = False,
    ) -> object:
        """接受候选：revision CANDIDATE→PREVIEW→APPROVED + 草稿
        CANDIDATE_READY→APPROVED（单事务；返回定位到的 candidate）。

        接受≠保存（committed 指针未动）；含 requires_confirmation 未决项
        须显式 ``acknowledge_open_items=True``（否则 422 枚举明细）。
        草稿状态已变化（并发改写）→ ``PLANNING_DRAFT_CONFLICT``；
        整体失败零半成功残留。
        """
        with self._pool.transaction_conn() as conn:
            with conn.cursor() as cur:
                self._lock_scope(cur, draft_id, actor_user_id)
                draft = self._require_draft_status(
                    cur, draft_id, actor_user_id,
                    allowed=frozenset({PlanningDraftStatus.CANDIDATE_READY}),
                    action="接受",
                )
                plan, revision = self._locate_candidate(
                    cur, draft, actor_user_id,
                )
                adjudicate_accept(
                    draft_status=draft.status, revision=revision,
                    acknowledge_open_items=acknowledge_open_items,
                )
                self._advance_revision(cur, plan, revision, actor_user_id)
                self._cas_draft(
                    cur, draft_id, actor_user_id,
                    expected=PlanningDraftStatus.CANDIDATE_READY,
                    target=PlanningDraftStatus.APPROVED,
                )
                return revision

    def finalize_candidate(
        self, *, draft_id: str, actor_user_id: str,
    ) -> object:
        """最终确认：revision APPROVED→COMMITTED（乐观并发 based_on）+
        同事务渲染 + artifact 落库 + 草稿 APPROVED→CONFIRMED（B07-C14）。

        仅已接受候选可最终确认；重复请求/并发冲突如实 409；渲染失败
        （503 capability=report）或落库失败整体回滚——零半成功残留；
        返回 committed revision（commit 返回值，渲染输入同源）。
        """
        with self._pool.transaction_conn() as conn:
            with conn.cursor() as cur:
                self._lock_scope(cur, draft_id, actor_user_id)
                draft = self._require_draft_status(
                    cur, draft_id, actor_user_id,
                    allowed=frozenset({PlanningDraftStatus.APPROVED}),
                    action="最终确认",
                )
                plan, revision = self._locate_candidate(
                    cur, draft, actor_user_id,
                )
                adjudicate_finalize(
                    draft_status=draft.status, revision=revision,
                )
                committed = self._plan_store._commit_in(
                    cur, plan.plan_id, revision.revision_id,
                    revision.based_on_revision_id, actor_user_id,
                )
                rendered = render_finalized_report(
                    self._report_renderer, committed,
                )
                self._record_finalized_artifact(cur, committed, rendered)
                self._cas_draft(
                    cur, draft_id, actor_user_id,
                    expected=PlanningDraftStatus.APPROVED,
                    target=PlanningDraftStatus.CONFIRMED,
                )
                return committed

    def discard_candidate(
        self, *, draft_id: str, actor_user_id: str,
    ) -> object:
        """废弃候选：revision → DISCARDED（清 candidate 指针）+ 草稿按
        就绪派生回 READY/COLLECTING（单事务；返回定位到的 candidate）。

        候选期三态（CANDIDATE_READY/EDIT_REQUESTED/APPROVED）均可废弃；
        revision 历史行保留；整体失败零半成功残留。
        """
        with self._pool.transaction_conn() as conn:
            with conn.cursor() as cur:
                self._lock_scope(cur, draft_id, actor_user_id)
                draft = self._require_draft_status(
                    cur, draft_id, actor_user_id,
                    allowed=CANDIDATE_PHASE_STATUSES, action="废弃",
                )
                plan, revision = self._locate_candidate(
                    cur, draft, actor_user_id,
                )
                target = adjudicate_discard_target(draft)
                self._plan_store._transition_status_in(
                    cur, plan.plan_id, revision.revision_id,
                    RevisionStatus.DISCARDED, actor_user_id,
                )
                self._cas_draft(
                    cur, draft_id, actor_user_id,
                    expected=draft.status, target=target,
                )
                return revision

    # ---- 事务内共享步骤 ---------------------------------------------------

    @staticmethod
    def _require_draft_status(
        cur, draft_id: str, actor_user_id: str, *,
        allowed: frozenset, action: str,
    ):
        """FOR UPDATE 读取草稿并校验状态词表（404/403/409 语义）。"""
        draft = MySqlPlanningDraftStore._fetch_draft(
            cur, draft_id, for_update=True,
        )
        if draft is None:
            raise _err(
                ErrorCode.PLANNING_DRAFT_NOT_FOUND,
                f"规划草稿不存在: {draft_id}", draft_id=draft_id,
            )
        MySqlPlanningDraftStore._require_owner(draft, actor_user_id)
        if draft.status not in allowed:
            raise _err(
                ErrorCode.PLANNING_DRAFT_CONFLICT,
                f"当前没有可{action}的候选行程", draft_id=draft_id,
            )
        return draft

    def _advance_revision(
        self, cur, plan, revision, actor_user_id: str,
    ) -> None:
        """接受路径的 revision 两跳推进（CANDIDATE→PREVIEW→APPROVED）。"""
        self._plan_store._transition_status_in(
            cur, plan.plan_id, revision.revision_id,
            RevisionStatus.PREVIEW, actor_user_id,
        )
        self._plan_store._transition_status_in(
            cur, plan.plan_id, revision.revision_id,
            RevisionStatus.APPROVED, actor_user_id,
        )

    def _cas_draft(self, cur, draft_id: str, actor_user_id: str, *,
                   expected: PlanningDraftStatus,
                   target: PlanningDraftStatus) -> None:
        """事务内草稿 CAS（失败即整体回滚，由调用方事务边界承担）。"""
        advanced = self._planning_store._transition_status_in(
            cur, draft_id, actor_user_id,
            expected_status=expected, target_status=target,
        )
        if advanced is None:
            raise _err(
                ErrorCode.PLANNING_DRAFT_CONFLICT,
                "草稿状态已变化，请刷新后重试", draft_id=draft_id,
            )

    @staticmethod
    def _record_finalized_artifact(cur, committed, rendered) -> str:
        """同事务落库 finalize 联动 artifact（B07-C14；D-9 三分支）。

        - 无行 → INSERT 直写 ready（同步渲染无 generating 阶段）；
        - 命中占位（content 为空）→ UPDATE 升级为 ready（占位无正文，
          不构成对已渲染 artifact 的覆盖）；
        - 已 ready 且有正文 → 原样复用（真·防覆盖）；
        - INSERT 撞唯一键（并发 artifact 请求窗口）→ 捕获后
          locking-read 重读并按同一规则裁决——禁止裸 IntegrityError
          出 finalize（否则兜底 500）。
        """
        now = utc_now().isoformat()
        metadata_json = json.dumps(
            unfreeze_json(FINALIZE_REPORT_METADATA), ensure_ascii=False,
        )
        cur.execute(
            "SELECT artifact_id, status, content FROM artifacts "
            "WHERE revision_id = %s AND format = 'html' FOR UPDATE",
            (committed.revision_id,),
        )
        row = cur.fetchone()
        if row is not None:
            artifact_id, _status, content = row
            if not content:
                cur.execute(
                    "UPDATE artifacts SET status = %s, content = %s, "
                    "metadata = %s, updated_at = %s WHERE artifact_id = %s",
                    (ArtifactStatus.READY.value, rendered.content,
                     metadata_json, now, artifact_id),
                )
            return artifact_id  # 有正文：原样复用
        artifact_id = validate_id("artifact_id", str(uuid.uuid4()))
        try:
            cur.execute(
                "INSERT INTO artifacts (artifact_id, revision_id, plan_id, "
                "thread_id, owner_user_id, format, status, "
                "request_parameters, metadata, error_summary, created_at, "
                "updated_at, content) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    artifact_id, committed.revision_id, committed.plan_id,
                    committed.thread_id, committed.created_by_user_id,
                    "html", ArtifactStatus.READY.value,
                    "{}", metadata_json, None, now, now, rendered.content,
                ),
            )
        except pymysql.err.IntegrityError:
            # 并发窗口：请求端点先插入占位（未提交或刚提交）。locking
            # read 重读最新已提交行并按同一规则裁决。
            cur.execute(
                "SELECT artifact_id, status, content FROM artifacts "
                "WHERE revision_id = %s AND format = 'html' FOR UPDATE",
                (committed.revision_id,),
            )
            raced = cur.fetchone()
            if raced is None:
                raise
            artifact_id, _status, content = raced
            if not content:
                cur.execute(
                    "UPDATE artifacts SET status = %s, content = %s, "
                    "metadata = %s, updated_at = %s WHERE artifact_id = %s",
                    (ArtifactStatus.READY.value, rendered.content,
                     metadata_json, now, artifact_id),
                )
            return artifact_id
        return artifact_id

    @staticmethod
    def _locate_candidate(cur, draft, actor_user_id: str):
        """按草稿 Thread 定位当前活跃 candidate（缺失统一候选 404）。"""
        plans = MySqlPlanStore._list_plans_by_thread_in(
            cur, draft.thread_id, actor_user_id,
        )
        plan = plans[0] if plans else None
        if plan is None or plan.candidate_revision_id is None:
            raise _err(
                ErrorCode.PLANNING_DRAFT_NOT_FOUND,
                "候选行程尚未生成", draft_id=draft.draft_id,
            )
        revision = MySqlPlanStore._fetch_revision(
            cur, plan.candidate_revision_id,
        )
        if revision is None:
            raise _err(
                ErrorCode.PLAN_REVISION_NOT_FOUND,
                f"Revision 不存在: {plan.candidate_revision_id}",
                revision_id=plan.candidate_revision_id,
            )
        if revision.plan_id != plan.plan_id:
            # 防御（store 归属校验已保证）：悬挂/错挂指针按候选缺失处理
            raise _err(
                ErrorCode.PLANNING_DRAFT_NOT_FOUND,
                "候选行程尚未生成", draft_id=draft.draft_id,
            )
        return plan, revision
