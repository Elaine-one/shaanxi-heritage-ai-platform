# -*- coding: utf-8 -*-
"""RuntimeEventStore 的 MySQL 实现。

与 ``InMemoryRuntimeEventStore`` 保持同一语义：
- ``append(event) -> RuntimeEvent``：event_id 由 store 分配，Run 内从 1 起
  单调递增（并发经 ``SELECT ... FOR UPDATE`` 串行化）；
- ``list_events(run_id, after_event_id=0)``：严格升序、不重复不遗漏；
  未知 Run 返回空列表；
- 事件为 append-only 审计记录；retention 不在本层自动执行。
"""

from __future__ import annotations

import json
import pymysql

from Agent.core.contracts import ErrorCode, EventType, RuntimeEvent, RuntimeEventStore
from Agent.core.contracts.errors import HarnessRuntimeError
from Agent.core.contracts.protocols import unfreeze_json

from .connection import PersistenceConnectionPool

__all__ = ["MySqlRuntimeEventStore"]

_COLUMNS = (
    "run_id, event_id, thread_id, type, timestamp, payload, correlation_id"
)


def _dump(value) -> str:
    return json.dumps(unfreeze_json(value), ensure_ascii=False)


def _row_to_event(row) -> RuntimeEvent:
    (run_id, event_id, thread_id, type_, timestamp, payload,
     correlation_id) = row
    return RuntimeEvent(
        event_id=int(event_id),
        run_id=run_id,
        thread_id=thread_id,
        type=EventType(type_),
        timestamp=timestamp,
        payload=json.loads(payload),
        correlation_id=correlation_id,
    )


class MySqlRuntimeEventStore(RuntimeEventStore):
    """Runtime Event 持久化（durable replay 的事件来源）。"""

    def __init__(self, pool: PersistenceConnectionPool) -> None:
        self._pool = pool

    def append(self, event: RuntimeEvent) -> RuntimeEvent:
        if event.type not in (EventType.DONE, EventType.ERROR):
            return self._append(event)
        # Terminal writers serialize on the Run row. DONE also has a unique completion key.
        for attempt in range(3):
            try:
                return self._append(event)
            except pymysql.err.IntegrityError as error:
                if error.args[0] != 1062:
                    raise
                rows = self.list_events(event.run_id)
                prior = next((row for row in rows if row.type is event.type), None)
                if prior is None:
                    raise
                return self._same_completion(event, prior)
            except pymysql.err.OperationalError as error:
                if error.args[0] != 1213 or attempt == 2:
                    raise
        raise RuntimeError("Completion event was not committed")

    @staticmethod
    def _same_completion(event, prior):
        if prior.thread_id != event.thread_id:
            raise ValueError("Completion event identity mismatch")
        return prior

    def purge_thread(self, thread_id: str) -> dict:
        """Delete conversation/status events, retain fee receipts.

        ``model_usage`` rows are the fee/accounting evidence and contain no
        conversation text; every other type is part of the deleted thread.
        """
        with self._pool.transaction() as cur:
            return self.purge_thread_in(cur, thread_id)

    def purge_thread_in(self, cur, thread_id: str) -> dict:
        """Same deletion on the caller's transaction (receipt stays atomic)."""
        cur.execute("SELECT COUNT(*) FROM runtime_events WHERE thread_id=%s AND type<>%s",
                    (thread_id, EventType.MODEL_USAGE.value))
        deleted = int(cur.fetchone()[0])
        cur.execute("SELECT COUNT(*) FROM runtime_events WHERE thread_id=%s AND type=%s",
                    (thread_id, EventType.MODEL_USAGE.value))
        retained = int(cur.fetchone()[0])
        cur.execute("DELETE FROM runtime_events WHERE thread_id=%s AND type<>%s",
                    (thread_id, EventType.MODEL_USAGE.value))
        return {"deleted": deleted, "usage_retained": retained}

    def _after_thread_lock(self):
        """No production effect; deterministic lock-order tests override this."""
        return None

    def _append(self, event: RuntimeEvent) -> RuntimeEvent:
        with self._pool.transaction_conn() as conn:
            with conn.cursor() as cur:
                if event.type is not EventType.MODEL_USAGE:
                    # Hold the Thread row's shared lock until this event commits:
                    # a deletion's exclusive UPDATE must wait, so a non-usage
                    # event can never commit after access was revoked.
                    cur.execute("SELECT status FROM threads WHERE thread_id=%s "
                                "LOCK IN SHARE MODE", (event.thread_id,))
                    thread = cur.fetchone()
                    self._after_thread_lock()
                    if thread is not None and thread[0] == "deleted":
                        raise HarnessRuntimeError.from_error(
                            code=ErrorCode.THREAD_NOT_FOUND, message="会话已删除")
                completion = event.type is EventType.DONE
                if completion or event.type is EventType.ERROR:
                    cur.execute("SELECT run_id FROM runs WHERE run_id=%s FOR UPDATE", (event.run_id,))
                    cur.fetchone()
                    cur.execute(f"SELECT {_COLUMNS} FROM runtime_events WHERE run_id=%s AND type=%s ORDER BY event_id LIMIT 1 FOR UPDATE",
                        (event.run_id, event.type.value))
                    prior = cur.fetchone()
                    if prior is not None:
                        return self._same_completion(event, _row_to_event(prior))
                cur.execute(
                    "SELECT event_id FROM runtime_events "
                    "WHERE run_id = %s ORDER BY event_id DESC LIMIT 1 FOR UPDATE",
                    (event.run_id,),
                )
                row = cur.fetchone()
                next_id = (int(row[0]) if row else 0) + 1
                cur.execute(
                    f"INSERT INTO runtime_events ({_COLUMNS}{', completion_key' if completion else ''}) "
                    f"VALUES (%s, %s, %s, %s, %s, %s, %s{', %s' if completion else ''})",
                    (
                        event.run_id,
                        next_id,
                        event.thread_id,
                        event.type.value,
                        event.timestamp.isoformat(),
                        _dump(event.payload),
                        event.correlation_id,
                        *((1,) if completion else ()),
                    ),
                )
        return event.with_event_id(next_id)

    def list_tool_results(self, run_id: str) -> list[RuntimeEvent]:
        """只取工具结果事件（来源核验只需 TOOL_RESULT，避免全量事件投影）。"""
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_COLUMNS} FROM runtime_events "
                    "WHERE run_id = %s AND type = %s ORDER BY event_id",
                    (run_id, EventType.TOOL_RESULT.value),
                )
                rows = cur.fetchall()
        return [_row_to_event(row) for row in rows]

    def list_events(self, run_id: str,
                    after_event_id: int = 0) -> list[RuntimeEvent]:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_COLUMNS} FROM runtime_events "
                    "WHERE run_id = %s AND event_id > %s ORDER BY event_id",
                    (run_id, int(after_event_id)),
                )
                rows = cur.fetchall()
        return [_row_to_event(row) for row in rows]
