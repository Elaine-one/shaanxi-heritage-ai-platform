"""Thread-owner scoped persistence for verified tool research facts."""
from __future__ import annotations

import json
from datetime import date
from uuid import uuid4

from Agent.core.contracts import ErrorCode, utc_now
from Agent.core.contracts import HarnessRuntimeError


class MySqlThreadResearchStore:
    def __init__(self, pool):
        self._pool = pool

    def record(self, *, thread_id: str, actor_user_id: str, run_id: str,
               tool_name: str, query, result, record_id: str | None = None) -> str:
        """记录一次真实工具研究结果。

        ``record_id`` 可由调用方传入确定性 ID（如崩溃重试同一 tool_call_id）：
        ``ON DUPLICATE KEY`` 保持已有记录不重复插入，返回同一 ID，避免未知
        回执重跑时复制研究记录。未传时保持随机 UUID。
        """
        record_id = str(record_id or uuid4())
        with self._pool.transaction() as cur:
            cur.execute("SELECT user_id,status FROM threads WHERE thread_id = %s FOR UPDATE",
                        (thread_id,))
            row = cur.fetchone()
            if row is None or row[0] != actor_user_id or row[1] != "active":
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.THREAD_FORBIDDEN, message="无权记录该会话研究结果",
                )
            cur.execute(
                "INSERT INTO thread_research_records "
                "(record_id, thread_id, owner_user_id, run_id, tool_name, queried_at, query, result) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                "ON DUPLICATE KEY UPDATE record_id=VALUES(record_id)",
                (record_id, thread_id, actor_user_id, run_id, tool_name,
                 utc_now().isoformat(), json.dumps(query, ensure_ascii=False, default=str),
                 json.dumps(result, ensure_ascii=False, default=str)),
            )
        return record_id

    def clear_thread(self, thread_id: str) -> int:
        with self._pool.transaction() as cur:
            return self.clear_thread_in(cur, thread_id)

    def clear_thread_in(self, cur, thread_id: str) -> int:
        """Same deletion on the caller's transaction (receipt stays atomic)."""
        cur.execute("DELETE FROM thread_research_records WHERE thread_id=%s", (thread_id,))
        return int(cur.rowcount or 0)

    def list_for_thread(self, *, thread_id: str, actor_user_id: str,
                        limit: int = 5, tool_name: str | None = None, record_ids=None,
                        query_text=None, target_date=None, targets=(), offset=0) -> list[dict]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 20:
            raise ValueError("limit must be between 1 and 20")
        if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 10000:
            raise ValueError("offset must be bounded")
        if record_ids is not None and (not 1 <= len(record_ids) <= 20 or len(set(record_ids)) != len(record_ids)):
            raise ValueError("record IDs must be unique and bounded")
        if query_text is not None and (not isinstance(query_text, str) or len(query_text) > 200):
            raise ValueError("research query must be bounded")
        if target_date is not None:
            date.fromisoformat(target_date)
        if len(targets) > 8 or any(not isinstance(value, str) or not 1 <= len(value) <= 300 for value in targets):
            raise ValueError("research targets must be bounded")
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT user_id FROM threads WHERE thread_id = %s", (thread_id,))
                owner = cur.fetchone()
                if owner is None or owner[0] != actor_user_id:
                    raise HarnessRuntimeError.from_error(
                        code=ErrorCode.THREAD_FORBIDDEN, message="无权读取该会话研究结果",
                    )
                predicates, parameters = ["thread_id=%s", "owner_user_id=%s"], [thread_id, actor_user_id]
                if tool_name:
                    predicates.append("tool_name=%s")
                    parameters.append(tool_name)
                if record_ids:
                    predicates.append("record_id IN (" + ",".join(["%s"] * len(record_ids)) + ")")
                    parameters.extend(record_ids)
                terms = (query_text,) if query_text else tuple(targets)
                if terms:
                    predicates.append("(" + " OR ".join(["(LOCATE(%s,CAST(query AS CHAR))>0 OR LOCATE(%s,CAST(result AS CHAR))>0)"] * len(terms)) + ")")
                    parameters.extend(value for term in terms for value in (term, term))
                if target_date:
                    # Evergreen knowledge/pages are retained. A dated weather
                    # observation must actually cover the requested trip date;
                    # unknown/default historical dates are not treated as fresh.
                    predicates.append("(tool_name<>'lookup_travel_weather' OR (%s BETWEEN "
                        "JSON_UNQUOTE(JSON_EXTRACT(query,'$.date_start')) AND "
                        "COALESCE(JSON_UNQUOTE(JSON_EXTRACT(query,'$.date_end')),JSON_UNQUOTE(JSON_EXTRACT(query,'$.date_start')))))")
                    parameters.append(target_date)
                query = "SELECT record_id, run_id, tool_name, queried_at, query, result FROM thread_research_records WHERE "
                query += " AND ".join(predicates) + " ORDER BY queried_at DESC, record_id DESC LIMIT %s"
                parameters.append(limit)
                if offset:
                    query += " OFFSET %s"
                    parameters.append(offset)
                cur.execute(query, tuple(parameters))
                rows = cur.fetchall()
        return [{"record_id": row[0], "run_id": row[1], "source": row[2],
                 "queried_at": row[3], "query": json.loads(row[4]),
                 "result": json.loads(row[5])} for row in rows]

    def validate_ids(self, *, thread_id: str, actor_user_id: str,
                     record_ids: tuple[str, ...]) -> None:
        if not record_ids:
            return
        ids = list(record_ids)
        unique_ids = list(dict.fromkeys(ids))
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT record_id FROM thread_research_records "
                    "WHERE thread_id=%s AND owner_user_id=%s AND record_id IN (" +
                    ",".join(["%s"] * len(unique_ids)) + ")",
                    (thread_id, actor_user_id, *unique_ids),
                )
                found = {str(row[0]) for row in cur.fetchall()}
        duplicates = [rid for rid in unique_ids if ids.count(rid) > 1]
        invalid = [rid for rid in unique_ids if rid not in found]
        if invalid or duplicates:
            next_step = (
                "先在本会话调用 query_heritage_graph / lookup_travel_location / "
                "lookup_travel_route 等工具取得真实 record_id，再把返回的 "
                "record_id 填入 observation_ids；不要编造 ID 或复用其他会话的记录。")
            if invalid:
                next_step += "本次无效的 record_id 见 invalid_record_ids，移除或替换这些 ID 后重试。"
            if duplicates:
                next_step += "同一条记录不要重复写入；见 duplicate_record_ids。"
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="研究记录引用不存在或不属于当前会话",
                details={
                    "kind": "research_record_reference",
                    "record_ids": ids[:5],
                    "record_count": len(ids),
                    "invalid_record_ids": invalid[:5],
                    "duplicate_record_ids": duplicates[:5],
                    "valid_record_ids": [rid for rid in unique_ids if rid in found][:5],
                    "next_step": next_step,
                },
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
