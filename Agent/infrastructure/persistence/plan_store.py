# -*- coding: utf-8 -*-
"""PlanRepository 的 MySQL 实现。

方法语义（错误码与校验顺序）：
- ``get_plan``：不存在 → PLAN_REVISION_NOT_FOUND；owner 不符 → THREAD_FORBIDDEN；
- ``create_plan``：重复 → PLAN_REVISION_CONFLICT；
- ``append_working_revision``：CAS 追加工作版本（owner/author/Thread 归属/
  base 与当前工作版本一致/revision_id 未占用），成功后更新工作版本指针。

并发：写事务先取 Thread 共享锁，再对 plan 行 ``SELECT ... FOR UPDATE``
（乐观并发校验在锁内完成，跨连接的 stale base 提交必然失败）。无跨库外键：
归属校验在本层完成。
"""

from __future__ import annotations

import json

from Agent.core.contracts import RevisionStatus
from Agent.core.contracts.protocols import unfreeze_json
from Agent.domain.plan_artifacts.plan import Plan, PlanRevision
from Agent.core.contracts import HarnessRuntimeError
from Agent.core.contracts import ErrorCode

from .connection import PersistenceConnectionPool
from .planning_store import rows_with_isolation, storage_row

__all__ = ["MySqlPlanStore"]

_PLAN_COLUMNS = (
    "plan_id, thread_id, owner_user_id, working_revision_id, latest_report_id"
)
_REV_COLUMNS = (
    "revision_id, plan_id, thread_id, based_on_revision_id, payload, status, "
    "created_by_user_id, created_at"
)


def _err(code: ErrorCode, message: str, **details) -> HarnessRuntimeError:
    return HarnessRuntimeError.from_error(code=code, message=message, details=details or None)


def _dump(value) -> str:
    return json.dumps(unfreeze_json(value), ensure_ascii=False)


def _row_to_plan(row) -> Plan:
    # 结构投影（列数/顺序）在边界外：与 SELECT 不匹配是代码错误，不隔离。
    (plan_id, thread_id, owner_user_id,
     working_revision_id, latest_report_id) = row
    with storage_row("plans", plan_id):
        return Plan(
            plan_id=plan_id,
            thread_id=thread_id,
            owner_user_id=owner_user_id,
            working_revision_id=working_revision_id,
            latest_report_id=latest_report_id,
        )


def _row_to_revision(row) -> PlanRevision:
    # 结构投影（列数/顺序）在边界外：与 SELECT 不匹配是代码错误，不隔离。
    (revision_id, plan_id, thread_id, based_on_revision_id, payload, status,
     created_by_user_id, created_at) = row
    with storage_row("plan_revisions", revision_id, status):
        return PlanRevision(
            revision_id=revision_id,
            plan_id=plan_id,
            thread_id=thread_id,
            based_on_revision_id=based_on_revision_id,
            payload=json.loads(payload),
            status=RevisionStatus(status),
            created_by_user_id=created_by_user_id,
            created_at=created_at,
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
                "INSERT INTO plan_revisions (" + _REV_COLUMNS + ") VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (revision.revision_id, revision.plan_id, revision.thread_id, expected_revision_id,
                 _dump(revision.payload), RevisionStatus.WORKING.value, actor_user_id,
                 revision.created_at),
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
        return rows_with_isolation(cur.fetchall(), _row_to_plan)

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
                f"INSERT INTO plans ({_PLAN_COLUMNS}) VALUES (%s, %s, %s, %s, %s)",
                (plan.plan_id, plan.thread_id, plan.owner_user_id,
                 plan.working_revision_id, plan.latest_report_id),
            )
        return plan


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
        return rows_with_isolation(rows, _row_to_plan)

    def list_plans_by_thread(self, thread_id: str, actor_user_id: str) -> list[Plan]:
        """归属指定 Thread 且 owner 一致的 Plan。

        owner 不一致或归属其他 Thread 的 Plan 不进入结果；无匹配返回空
        列表。查询使用 plans 表的 thread_id/owner_user_id 列。
        """
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_PLAN_COLUMNS} FROM plans "
                    "WHERE thread_id = %s AND owner_user_id = %s ORDER BY plan_id",
                    (thread_id, actor_user_id),
                )
                rows = cur.fetchall()
        return rows_with_isolation(rows, _row_to_plan)


    def list_revisions(self, plan_id: str, actor_user_id: str) -> list[PlanRevision]:
        """Revision 历史（时间升序）。

        行级异常隔离：单条无法反序列化的坏行（如旧状态词表残留/损坏
        payload）告警后跳过，不阻断整个历史读取；编程错误原样抛出。
        """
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
        return rows_with_isolation(rows, _row_to_revision)


