# -*- coding: utf-8 -*-
"""RuntimeEventStore 的 MySQL 实现（B07-C2）。

镜像 ``InMemoryRuntimeEventStore`` 语义（B03/D-09）：
- ``append(event) -> RuntimeEvent``：event_id 由 store 分配，Run 内从 1 起
  单调递增（并发经 ``SELECT ... FOR UPDATE`` 串行化）；
- ``list_events(run_id, after_event_id=0)``：严格升序、不重复不遗漏；
  未知 Run 返回空列表；
- 事件为 append-only 审计记录；retention 不在本层自动执行。
"""

from __future__ import annotations

import json

from Agent.core.contracts import EventType, RuntimeEvent, RuntimeEventStore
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
    """Runtime Event 持久化（durable replay 窗口内的唯一审计真相）。"""

    def __init__(self, pool: PersistenceConnectionPool) -> None:
        self._pool = pool

    def append(self, event: RuntimeEvent) -> RuntimeEvent:
        with self._pool.transaction_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT event_id FROM runtime_events "
                    "WHERE run_id = %s ORDER BY event_id DESC LIMIT 1 FOR UPDATE",
                    (event.run_id,),
                )
                row = cur.fetchone()
                next_id = (int(row[0]) if row else 0) + 1
                cur.execute(
                    f"INSERT INTO runtime_events ({_COLUMNS}) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (
                        event.run_id,
                        next_id,
                        event.thread_id,
                        event.type.value,
                        event.timestamp.isoformat(),
                        _dump(event.payload),
                        event.correlation_id,
                    ),
                )
        return event.with_event_id(next_id)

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
