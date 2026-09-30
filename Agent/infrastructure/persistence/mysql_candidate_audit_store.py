# -*- coding: utf-8 -*-
"""候选裁决审计的 MySQL 实现（B07-C16 D-5；v9 ``candidate_audit`` 表）。

append-only：只提供 INSERT 与按写入序读取，不提供更新/删除（审计真相
不可改写）；无跨库外键（draft/revision/plan 的存在性由动作端点在成功
路径上保证——只有成功动作才写入）。
"""

from __future__ import annotations

from Agent.domain.candidates.candidate_audit import CandidateAuditRecord

from .connection import PersistenceConnectionPool

__all__ = ["MySqlCandidateAuditStore"]

_COLUMNS = (
    "action, actor_user_id, draft_id, revision_id, plan_id, "
    "draft_version, result, created_at"
)


class MySqlCandidateAuditStore:
    """候选裁决审计持久化（v9 ``candidate_audit`` 表；append-only）。"""

    def __init__(self, pool: PersistenceConnectionPool) -> None:
        self._pool = pool

    def append(self, record: CandidateAuditRecord) -> None:
        with self._pool.transaction() as cur:
            cur.execute(
                f"INSERT INTO candidate_audit ({_COLUMNS}) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    record.action,
                    record.actor_user_id,
                    record.draft_id,
                    record.revision_id,
                    record.plan_id,
                    record.draft_version,
                    record.result,
                    record.created_at,
                ),
            )

    def records(self) -> list[dict]:
        # ORDER BY audit_id：插入序是 append-only 语义的权威排序
        # （created_at 为字符串时间戳，同微秒并发写入时不作排序依据）。
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_COLUMNS} FROM candidate_audit "
                    "ORDER BY audit_id"
                )
                rows = cur.fetchall()
        return [
            {
                "action": row[0],
                "actor_user_id": row[1],
                "draft_id": row[2],
                "revision_id": row[3],
                "plan_id": row[4],
                "draft_version": int(row[5]),
                "result": row[6],
                "created_at": row[7],
            }
            for row in rows
        ]
