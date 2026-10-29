# -*- coding: utf-8 -*-
"""PlanRepository 的 MySQL 实现（B07-C2）。

完整镜像 ``InMemoryPlanRepository`` 的方法面与校验语义（错误码与顺序一致）：
- ``get_plan``：不存在 → PLAN_REVISION_NOT_FOUND；owner 不符 → THREAD_FORBIDDEN；
- ``create_plan``：重复 → PLAN_REVISION_CONFLICT；
- ``add_revision``：7 步校验（owner/author/thread 归属/base 存在且同 Plan/
  初始 CANDIDATE/revision_id 唯一/candidate 单活），成功后 candidate 指向新 revision；
- ``commit``：owner → revision 属 plan → 当前 candidate → base 三方一致
  （expected == based_on == 当前 committed）→ 非 COMMITTED → 必须 APPROVED；
- ``transition_status``：只推进当前 candidate；DISCARDED 清 candidate 引用；
  状态机非法转换 → PLAN_REVISION_CONFLICT。

并发：写事务对 plan 行 ``SELECT ... FOR UPDATE`` 串行化（乐观并发校验在锁内
完成，跨连接的 stale base 提交必然失败）。无跨库外键：归属校验在本层完成。
"""

from __future__ import annotations

import json
from datetime import datetime

from Agent.core.contracts import RevisionStatus, utc_now
from Agent.core.contracts.protocols import unfreeze_json
from Agent.domain.plan_artifacts.plan import Plan, PlanRevision, RevisionStateMachine
from Agent.runtime import HarnessRuntimeError
from Agent.core.contracts import ErrorCode
from Agent.threads.keyset_cursor import (
    decode_keyset_cursor,
    encode_keyset_cursor,
)

from .connection import PersistenceConnectionPool

__all__ = ["MySqlPlanStore"]

_PLAN_COLUMNS = (
    "plan_id, thread_id, owner_user_id, committed_revision_id, "
    "candidate_revision_id, working_revision_id, latest_report_id"
)
_REV_COLUMNS = (
    "revision_id, plan_id, thread_id, based_on_revision_id, payload, status, "
    "created_by_user_id, created_at, committed_at"
)

_TERMINAL_CANDIDATE = {RevisionStatus.COMMITTED, RevisionStatus.DISCARDED}


def _err(code: ErrorCode, message: str, **details) -> HarnessRuntimeError:
    return HarnessRuntimeError.from_error(code=code, message=message, details=details or None)


def _dump(value) -> str:
    return json.dumps(unfreeze_json(value), ensure_ascii=False)


def _row_to_plan(row) -> Plan:
    (plan_id, thread_id, owner_user_id, committed_revision_id,
     candidate_revision_id, working_revision_id, latest_report_id) = row
    return Plan(
        plan_id=plan_id,
        thread_id=thread_id,
        owner_user_id=owner_user_id,
        committed_revision_id=committed_revision_id,
        candidate_revision_id=candidate_revision_id,
        working_revision_id=working_revision_id,
        latest_report_id=latest_report_id,
    )


def _row_to_revision(row) -> PlanRevision:
    (revision_id, plan_id, thread_id, based_on_revision_id, payload, status,
     created_by_user_id, created_at, committed_at) = row
    return PlanRevision(
        revision_id=revision_id,
        plan_id=plan_id,
        thread_id=thread_id,
        based_on_revision_id=based_on_revision_id,
        payload=json.loads(payload),
        status=RevisionStatus(status),
        created_by_user_id=created_by_user_id,
        created_at=created_at,
        committed_at=committed_at,
    )


class MySqlPlanStore:
    """Plan 聚合 + Revision 历史持久化（满足 PlanRepository 协议 + list seams）。"""

    def __init__(self, pool: PersistenceConnectionPool) -> None:
        self._pool = pool

    def append_working_revision(self, revision: PlanRevision, actor_user_id: str,
                                *, expected_revision_id: str | None,
                                expected_requirements_version: int | None = None) -> PlanRevision:
        with self._pool.transaction() as cur:
            self._lock_plan_thread(cur, revision.plan_id)
            plan = self._fetch_plan(cur, revision.plan_id)
            if plan is None:
                raise _err(ErrorCode.PLAN_REVISION_NOT_FOUND, "工作计划不存在")
            self._require_owner(plan, actor_user_id)
            if expected_requirements_version is not None:
                cur.execute("SELECT version FROM planning_drafts WHERE thread_id=%s AND actor_user_id=%s FOR UPDATE",
                            (plan.thread_id, actor_user_id))
                row = cur.fetchone()
                if not row or row[0] != expected_requirements_version:
                    raise _err(ErrorCode.PLANNING_DRAFT_CONFLICT, "需求版本已变化")
            if revision.created_by_user_id != actor_user_id:
                raise _err(ErrorCode.THREAD_FORBIDDEN, "工作版本作者与执行身份不一致")
            if (revision.thread_id != plan.thread_id
                    or revision.status is not RevisionStatus.WORKING
                    or revision.based_on_revision_id != expected_revision_id
                    or plan.working_revision_id != expected_revision_id
                    or self._fetch_revision(cur, revision.revision_id) is not None):
                raise _err(ErrorCode.PLAN_REVISION_CONFLICT, "工作稿版本已变化或版本归属不合法")
            cur.execute(
                "INSERT INTO plan_revisions (" + _REV_COLUMNS + ") VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (revision.revision_id, revision.plan_id, revision.thread_id, expected_revision_id,
                 _dump(revision.payload), RevisionStatus.WORKING.value, actor_user_id,
                 revision.created_at, None),
            )
            cur.execute("UPDATE plans SET working_revision_id=%s WHERE plan_id=%s",
                        (revision.revision_id, plan.plan_id))
        return revision

    # ---- 内部读取（须在已持有的事务/连接中调用） --------------------------

    @staticmethod
    def _fetch_plan(cur, plan_id: str) -> Plan | None:
        cur.execute(
            f"SELECT {_PLAN_COLUMNS} FROM plans WHERE plan_id = %s FOR UPDATE",
            (plan_id,),
        )
        row = cur.fetchone()
        return _row_to_plan(row) if row else None

    @staticmethod
    def _fetch_plan_read(cur, plan_id: str) -> Plan | None:
        cur.execute(
            f"SELECT {_PLAN_COLUMNS} FROM plans WHERE plan_id = %s", (plan_id,)
        )
        row = cur.fetchone()
        return _row_to_plan(row) if row else None

    @staticmethod
    def _fetch_revision(cur, revision_id: str) -> PlanRevision | None:
        cur.execute(
            f"SELECT {_REV_COLUMNS} FROM plan_revisions WHERE revision_id = %s",
            (revision_id,),
        )
        row = cur.fetchone()
        return _row_to_revision(row) if row else None

    @staticmethod
    def _require_owner(plan: Plan, actor_user_id: str) -> None:
        if plan.owner_user_id != actor_user_id:
            raise _err(
                ErrorCode.THREAD_FORBIDDEN, "无权访问该 Plan", plan_id=plan.plan_id
            )

    @staticmethod
    def _list_plans_by_thread_in(
        cur, thread_id: str, actor_user_id: str,
    ) -> list[Plan]:
        """cursor 级按 Thread 列 Plan（供跨仓储协调器在同一事务内复用）。"""
        cur.execute(
            f"SELECT {_PLAN_COLUMNS} FROM plans "
            "WHERE thread_id = %s AND owner_user_id = %s ORDER BY plan_id",
            (thread_id, actor_user_id),
        )
        return [_row_to_plan(row) for row in cur.fetchall()]

    # ---- 协议方法 ---------------------------------------------------------

    def get_plan(self, plan_id: str, actor_user_id: str) -> Plan:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                plan = self._fetch_plan_read(cur, plan_id)
        if plan is None:
            raise _err(
                ErrorCode.PLAN_REVISION_NOT_FOUND, f"Plan 不存在: {plan_id}",
                plan_id=plan_id,
            )
        self._require_owner(plan, actor_user_id)
        return plan

    @staticmethod
    def _lock_active_thread(cur, thread_id: str) -> None:
        cur.execute("SELECT status FROM threads WHERE thread_id=%s LOCK IN SHARE MODE",
                    (thread_id,))
        row = cur.fetchone()
        if row is not None and row[0] != "active":
            raise _err(ErrorCode.THREAD_FORBIDDEN, "会话已删除，不能写入计划")

    @staticmethod
    def _lock_plan_thread(cur, plan_id: str) -> None:
        """Lock the Thread before the Plan row (global lock order).

        A plan_id-only write must not take Plan -> Thread: a concurrent report
        publish holds Thread -> Plan and would deadlock.
        """
        cur.execute("SELECT thread_id FROM plans WHERE plan_id=%s", (plan_id,))
        row = cur.fetchone()
        if row is not None:
            MySqlPlanStore._lock_active_thread(cur, row[0])

    def create_plan(self, plan_id: str, thread_id: str,
                    owner_user_id: str) -> Plan:
        with self._pool.transaction() as cur:
            self._lock_active_thread(cur, thread_id)
            existing = self._fetch_plan(cur, plan_id)
            if existing is not None:
                raise _err(
                    ErrorCode.PLAN_REVISION_CONFLICT, f"Plan 已存在: {plan_id}"
                )
            plan = Plan(
                plan_id=plan_id, thread_id=thread_id, owner_user_id=owner_user_id,
            )
            cur.execute(
                f"INSERT INTO plans ({_PLAN_COLUMNS}) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (plan.plan_id, plan.thread_id, plan.owner_user_id,
                 plan.committed_revision_id, plan.candidate_revision_id,
                 plan.working_revision_id, plan.latest_report_id),
            )
        return plan

    def add_revision(self, revision: PlanRevision,
                     actor_user_id: str) -> PlanRevision:
        with self._pool.transaction() as cur:
            self._lock_plan_thread(cur, revision.plan_id)
            return self._add_revision_in(cur, revision, actor_user_id)

    def replace_candidate_revision(self, expected_revision_id: str,
                                   revision: PlanRevision,
                                   actor_user_id: str) -> PlanRevision:
        """在单一事务中 CAS 废弃旧候选并登记新候选。"""
        with self._pool.transaction() as cur:
            self._lock_plan_thread(cur, revision.plan_id)
            plan = self._fetch_plan(cur, revision.plan_id)
            if plan is None:
                raise _err(ErrorCode.PLAN_REVISION_NOT_FOUND, "Plan 不存在")
            self._require_owner(plan, actor_user_id)
            if plan.candidate_revision_id != expected_revision_id:
                raise _err(ErrorCode.PLAN_REVISION_CONFLICT,
                           "工作稿版本已变化，请读取最新候选后再编辑")
            current = self._fetch_revision(cur, expected_revision_id)
            if current is None or current.plan_id != plan.plan_id or current.status not in {
                RevisionStatus.CANDIDATE, RevisionStatus.PREVIEW,
                RevisionStatus.EDIT_REQUESTED,
            }:
                raise _err(ErrorCode.PLAN_REVISION_CONFLICT, "当前候选状态不允许编辑")
            self._transition_status_in(
                cur, plan.plan_id, expected_revision_id,
                RevisionStatus.DISCARDED, actor_user_id,
            )
            return self._add_revision_in(cur, revision, actor_user_id)

    def _add_revision_in(self, cur, revision: PlanRevision, actor_user_id: str) -> PlanRevision:
        """既有登记校验与写入；调用者负责事务边界。"""
        plan = self._fetch_plan(cur, revision.plan_id)
        if plan is None:
            raise _err(
                ErrorCode.PLAN_REVISION_NOT_FOUND,
                f"Plan 不存在: {revision.plan_id}",
            )
        # 1. actor 必须是 owner
        if plan.owner_user_id != actor_user_id:
            raise _err(
                ErrorCode.THREAD_FORBIDDEN, "无权在该 Plan 登记 Revision",
                plan_id=plan.plan_id,
            )
        # 2. author 必须等于 actor
        if revision.created_by_user_id != actor_user_id:
            raise _err(
                ErrorCode.THREAD_FORBIDDEN, "Revision.author 与 actor 不一致"
            )
        # 3. Plan/Thread 归属完全一致
        if plan.thread_id != revision.thread_id:
            raise _err(
                ErrorCode.PLAN_REVISION_CONFLICT,
                "Revision.thread_id 与 Plan.thread_id 不一致",
            )
        # 4. base 必须真实存在且属于同一 Plan/Thread
        if revision.based_on_revision_id is not None:
            base = self._fetch_revision(cur, revision.based_on_revision_id)
            if base is None:
                raise _err(
                    ErrorCode.PLAN_REVISION_NOT_FOUND,
                    f"base Revision 不存在: {revision.based_on_revision_id}",
                )
            if base.plan_id != revision.plan_id \
                    or base.thread_id != revision.thread_id:
                raise _err(
                    ErrorCode.PLAN_REVISION_CONFLICT,
                    "base Revision 不属于同一 Plan/Thread（跨 Plan/Thread base 被拒绝）",
                )
        # 5. 初始状态只允许 CANDIDATE
        if revision.status is not RevisionStatus.CANDIDATE:
            raise _err(
                ErrorCode.PLAN_REVISION_CONFLICT,
                f"Revision 初始状态必须 CANDIDATE，收到 {revision.status.value}",
            )
        # 6. revision_id 不得重复
        existing = self._fetch_revision(cur, revision.revision_id)
        if existing is not None:
            raise _err(
                ErrorCode.PLAN_REVISION_CONFLICT,
                f"Revision 已存在: {revision.revision_id}",
            )
        # 7. active candidate 单活
        if plan.candidate_revision_id is not None:
            cand = self._fetch_revision(cur, plan.candidate_revision_id)
            if cand is not None and cand.status not in _TERMINAL_CANDIDATE:
                raise _err(
                    ErrorCode.PLAN_REVISION_CONFLICT,
                    "已有 active candidate，须先 discard/edit 后才能新增",
                )
        cur.execute(
            f"INSERT INTO plan_revisions ({_REV_COLUMNS}) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                revision.revision_id, revision.plan_id, revision.thread_id,
                revision.based_on_revision_id, _dump(revision.payload),
                revision.status.value, revision.created_by_user_id,
                revision.created_at, revision.committed_at,
            ),
        )
        cur.execute(
            "UPDATE plans SET candidate_revision_id = %s WHERE plan_id = %s",
            (revision.revision_id, revision.plan_id),
        )
        return revision

    def get_revision(self, revision_id: str, actor_user_id: str) -> PlanRevision:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                revision = self._fetch_revision(cur, revision_id)
                if revision is None:
                    raise _err(
                        ErrorCode.PLAN_REVISION_NOT_FOUND,
                        f"Revision 不存在: {revision_id}",
                        revision_id=revision_id,
                    )
                plan = self._fetch_plan_read(cur, revision.plan_id)
        if plan is None:  # 防御：悬挂 revision（正常流程不发生）
            raise _err(
                ErrorCode.PLAN_REVISION_NOT_FOUND,
                f"Plan 不存在: {revision.plan_id}",
            )
        self._require_owner(plan, actor_user_id)
        return revision

    def list_plans(self, actor_user_id: str) -> list[Plan]:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_PLAN_COLUMNS} FROM plans "
                    "WHERE owner_user_id = %s ORDER BY plan_id",
                    (actor_user_id,),
                )
                rows = cur.fetchall()
        return [_row_to_plan(row) for row in rows]

    def list_plans_by_thread(self, thread_id: str, actor_user_id: str) -> list[Plan]:
        """归属指定 Thread 且 owner 一致的 Plan（B07-C4 上下文引用来源）。

        owner 不一致或归属其他 Thread 的 Plan 不进入结果；无匹配返回空
        列表。零 DDL：plans 表既有 thread_id/owner_user_id 列。
        """
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_PLAN_COLUMNS} FROM plans "
                    "WHERE thread_id = %s AND owner_user_id = %s ORDER BY plan_id",
                    (thread_id, actor_user_id),
                )
                rows = cur.fetchall()
        return [_row_to_plan(row) for row in rows]

    def list_saved_plans(
        self, actor_user_id: str, *, limit: int, cursor: str | None = None,
    ) -> tuple[list[PlanRevision], str | None]:
        """已保存规划列表（B07-C14 GET /plans；镜像 InMemory 同语义）。

        plans JOIN plan_revisions（committed 指针行，INNER——悬挂指针行
        不入列，不构成伪造）；owner 过滤在 SQL；稳定排序
        ``(committed_at, plan_id)`` 倒序 + keyset 分页，每页读
        ``limit + 1`` 行判断下一页；cursor 内容只作查询参数，绝不拼进
        SQL 文本。committed_at 与 InMemory 同为 UTC aware ISO 字符串
        （字典序 = 时间序）。thread 删除过滤在端点层（本仓储不感知
        Thread 生命周期）。非法 cursor/limit → ValueError（API 层 422）。
        """
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("limit 必须是不小于 1 的整数")
        keyset = decode_keyset_cursor(cursor) if cursor is not None else None
        where = ["p.owner_user_id = %s", "p.committed_revision_id IS NOT NULL"]
        params: list = [actor_user_id]
        if keyset is not None:
            where.append(
                "(r.committed_at < %s OR (r.committed_at = %s AND p.plan_id < %s))"
            )
            params.extend([keyset[0].isoformat(), keyset[0].isoformat(), keyset[1]])
        params.append(limit + 1)
        rev_cols = ", ".join(f"r.{c.strip()}" for c in _REV_COLUMNS.split(","))
        sql = (
            f"SELECT {rev_cols} FROM plans p "
            "JOIN plan_revisions r ON r.revision_id = p.committed_revision_id "
            f"WHERE {' AND '.join(where)} "
            "ORDER BY r.committed_at DESC, p.plan_id DESC LIMIT %s"
        )
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                rows = cur.fetchall()
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        next_cursor = None
        if has_more and page_rows:
            last = _row_to_revision(page_rows[-1])
            next_cursor = encode_keyset_cursor(
                datetime.fromisoformat(last.committed_at), last.plan_id,
            )
        return [_row_to_revision(row) for row in page_rows], next_cursor

    def list_revisions(self, plan_id: str, actor_user_id: str) -> list[PlanRevision]:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                plan = self._fetch_plan_read(cur, plan_id)
                if plan is None:
                    raise _err(
                        ErrorCode.PLAN_REVISION_NOT_FOUND,
                        f"Plan 不存在: {plan_id}",
                    )
                self._require_owner(plan, actor_user_id)
                cur.execute(
                    f"SELECT {_REV_COLUMNS} FROM plan_revisions "
                    "WHERE plan_id = %s ORDER BY created_at, revision_id",
                    (plan_id,),
                )
                rows = cur.fetchall()
        return [_row_to_revision(row) for row in rows]

    def commit(self, plan_id: str, revision_id: str,
               expected_base_revision_id: str | None,
               actor_user_id: str) -> PlanRevision:
        with self._pool.transaction() as cur:
            self._lock_plan_thread(cur, plan_id)
            return self._commit_in(
                cur, plan_id, revision_id,
                expected_base_revision_id, actor_user_id,
            )

    def _commit_in(
        self, cur, plan_id: str, revision_id: str,
        expected_base_revision_id: str | None, actor_user_id: str,
    ) -> PlanRevision:
        """cursor 级 commit（供本类与跨仓储协调器在同一事务内复用）。

        语义与公开方法一致：FOR UPDATE 读取 + owner/candidate/乐观并发
        三重校验 + 状态机推进；调用方负责事务边界（B07-C13 finalize
        经候选协调器在 draft→plan 单事务内调用）。
        """
        plan = self._fetch_plan(cur, plan_id)
        if plan is None:
            raise _err(
                ErrorCode.PLAN_REVISION_NOT_FOUND, f"Plan 不存在: {plan_id}"
            )
        self._require_owner(plan, actor_user_id)
        revision = self._fetch_revision(cur, revision_id)
        if revision is None or revision.plan_id != plan_id:
            raise _err(
                ErrorCode.PLAN_REVISION_NOT_FOUND,
                f"Revision 不存在或不属于该 Plan: {revision_id}",
            )
        if plan.candidate_revision_id != revision_id:
            raise _err(
                ErrorCode.PLAN_REVISION_CONFLICT,
                f"Revision 不是当前 candidate（candidate="
                f"{plan.candidate_revision_id!r}）",
            )
        if revision.based_on_revision_id != expected_base_revision_id:
            raise _err(
                ErrorCode.PLAN_REVISION_CONFLICT,
                "expected base 与 Revision.based_on_revision_id 不一致",
            )
        if plan.committed_revision_id != expected_base_revision_id:
            raise _err(
                ErrorCode.PLAN_REVISION_CONFLICT,
                f"乐观并发冲突：expected base {expected_base_revision_id!r}，"
                f"当前 committed {plan.committed_revision_id!r}",
            )
        if revision.status is RevisionStatus.COMMITTED:
            raise _err(
                ErrorCode.PLAN_REVISION_CONFLICT,
                f"Revision 已提交，禁止重复 commit: {revision_id}",
            )
        if revision.status is not RevisionStatus.APPROVED:
            raise _err(
                ErrorCode.PLAN_REVISION_CONFLICT,
                f"Revision 必须 APPROVED 才能 commit，当前 {revision.status.value}",
            )
        committed_at = utc_now().isoformat()
        cur.execute(
            "UPDATE plan_revisions SET status = %s, committed_at = %s "
            "WHERE revision_id = %s",
            (RevisionStatus.COMMITTED.value, committed_at, revision_id),
        )
        cur.execute(
            "UPDATE plans SET committed_revision_id = %s, "
            "candidate_revision_id = NULL WHERE plan_id = %s",
            (revision_id, plan_id),
        )
        return revision.with_status(RevisionStatus.COMMITTED).model_copy(
            update={"committed_at": committed_at},
        )

    def transition_status(self, plan_id: str, revision_id: str,
                          target: RevisionStatus,
                          actor_user_id: str) -> PlanRevision:
        with self._pool.transaction() as cur:
            self._lock_plan_thread(cur, plan_id)
            return self._transition_status_in(
                cur, plan_id, revision_id, target, actor_user_id,
            )

    def _transition_status_in(
        self, cur, plan_id: str, revision_id: str, target: RevisionStatus,
        actor_user_id: str,
    ) -> PlanRevision:
        """cursor 级状态推进（供本类与跨仓储协调器在同一事务内复用）。

        语义与公开方法一致：FOR UPDATE 读取 + 状态机校验 + DISCARDED
        清 candidate 指针；调用方负责事务边界。
        """
        plan = self._fetch_plan(cur, plan_id)
        if plan is None:
            raise _err(
                ErrorCode.PLAN_REVISION_NOT_FOUND, f"Plan 不存在: {plan_id}"
            )
        self._require_owner(plan, actor_user_id)
        revision = self._fetch_revision(cur, revision_id)
        if revision is None or revision.plan_id != plan_id:
            raise _err(
                ErrorCode.PLAN_REVISION_NOT_FOUND,
                f"Revision 不存在或不属于该 Plan: {revision_id}",
            )
        if plan.candidate_revision_id != revision_id:
            raise _err(
                ErrorCode.PLAN_REVISION_CONFLICT,
                f"Revision 不是当前 candidate: {revision_id}",
            )
        new_status = RevisionStateMachine.transition(revision.status, target)
        cur.execute(
            "UPDATE plan_revisions SET status = %s WHERE revision_id = %s",
            (new_status.value, revision_id),
        )
        if new_status is RevisionStatus.DISCARDED:
            cur.execute(
                "UPDATE plans SET candidate_revision_id = NULL "
                "WHERE plan_id = %s",
                (plan_id,),
            )
        return revision.with_status(new_status)
