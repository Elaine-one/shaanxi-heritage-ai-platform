"""Thread-owner scoped persistence for verified tool research facts."""
from __future__ import annotations

import json
from uuid import uuid4

from Agent.core.contracts import ErrorCode, utc_now
from Agent.runtime import HarnessRuntimeError


class MySqlThreadResearchStore:
    def __init__(self, pool):
        self._pool = pool

    def record(self, *, thread_id: str, actor_user_id: str, run_id: str,
               tool_name: str, query, result) -> str:
        record_id = str(uuid4())
        with self._pool.transaction() as cur:
            cur.execute("SELECT user_id FROM threads WHERE thread_id = %s", (thread_id,))
            row = cur.fetchone()
            if row is None or row[0] != actor_user_id:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.THREAD_FORBIDDEN, message="无权记录该会话研究结果",
                )
            cur.execute(
                "INSERT INTO thread_research_records "
                "(record_id, thread_id, owner_user_id, run_id, tool_name, queried_at, query, result) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (record_id, thread_id, actor_user_id, run_id, tool_name,
                 utc_now().isoformat(), json.dumps(query, ensure_ascii=False, default=str),
                 json.dumps(result, ensure_ascii=False, default=str)),
            )
        return record_id

    def list_for_thread(self, *, thread_id: str, actor_user_id: str,
                        limit: int = 5, tool_name: str | None = None) -> list[dict]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 20:
            raise ValueError("limit must be between 1 and 20")
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT user_id FROM threads WHERE thread_id = %s", (thread_id,))
                owner = cur.fetchone()
                if owner is None or owner[0] != actor_user_id:
                    raise HarnessRuntimeError.from_error(
                        code=ErrorCode.THREAD_FORBIDDEN, message="无权读取该会话研究结果",
                    )
                if tool_name:
                    cur.execute(
                        "SELECT record_id, run_id, tool_name, queried_at, query, result "
                        "FROM thread_research_records WHERE thread_id=%s AND owner_user_id=%s AND tool_name=%s "
                        "ORDER BY queried_at DESC, record_id DESC LIMIT %s",
                        (thread_id, actor_user_id, tool_name, limit),
                    )
                else:
                    cur.execute(
                        "SELECT record_id, run_id, tool_name, queried_at, query, result "
                        "FROM thread_research_records WHERE thread_id=%s AND owner_user_id=%s "
                        "ORDER BY queried_at DESC, record_id DESC LIMIT %s",
                        (thread_id, actor_user_id, limit),
                    )
                rows = cur.fetchall()
        return [{"record_id": row[0], "run_id": row[1], "source": row[2],
                 "queried_at": row[3], "query": json.loads(row[4]),
                 "result": json.loads(row[5])} for row in rows]

    def validate_ids(self, *, thread_id: str, actor_user_id: str,
                     record_ids: tuple[str, ...]) -> None:
        if not record_ids:
            return
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COUNT(*) FROM thread_research_records "
                    "WHERE thread_id=%s AND owner_user_id=%s AND record_id IN (" +
                    ",".join(["%s"] * len(record_ids)) + ")",
                    (thread_id, actor_user_id, *record_ids),
                )
                row = cur.fetchone()
        if not row or int(row[0]) != len(set(record_ids)) or len(set(record_ids)) != len(record_ids):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="研究记录引用不存在或不属于当前会话",
            )

    def get_owned_record(self, *, thread_id: str, actor_user_id: str,
                         record_id: str) -> dict | None:
        """读取一条可审计查询证据；thread/owner 一起限定查询范围。"""
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT user_id FROM threads WHERE thread_id = %s",
                    (thread_id,),
                )
                owner = cur.fetchone()
                if owner is None or owner[0] != actor_user_id:
                    raise HarnessRuntimeError.from_error(
                        code=ErrorCode.THREAD_FORBIDDEN,
                        message="无权读取该会话研究结果",
                    )
                cur.execute(
                    "SELECT record_id, run_id, tool_name, queried_at, query, result "
                    "FROM thread_research_records WHERE thread_id=%s "
                    "AND owner_user_id=%s AND record_id=%s",
                    (thread_id, actor_user_id, record_id),
                )
                row = cur.fetchone()
        if row is None:
            return None
        return {"record_id": row[0], "run_id": row[1], "tool_name": row[2],
                "queried_at": row[3], "query": json.loads(row[4]),
                "result": json.loads(row[5])}
