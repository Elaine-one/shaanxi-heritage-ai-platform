# -*- coding: utf-8 -*-
"""CheckpointProvider 的 MySQL 实现（B07-C2）。

镜像 ``InMemoryCheckpointProvider`` 语义：
- ``save(thread_id, state) -> CheckpointRecord``：version 形如 ``mysql-<n>``，
  同 Thread 单调递增（历史保留，不覆盖）；
- ``load_latest(thread_id) -> CheckpointRecord | None``：最新版本为准；
- ``delete(thread_id)``：按 Thread 定向删除（删除协调器使用）；**不提供
  全表清空方法**（生产 store 不得暴露无差别数据删除面）；
- 所有权约束由 ``MemoryRecoveryStore``（threads/recovery.py）继续承担——
  本类即其通用 CheckpointProvider 后端，可直接注入 ``MemoryRecoveryStore(provider=...)``。
"""

from __future__ import annotations

import json

from Agent.core.contracts import CheckpointRecord, CheckpointProvider, utc_now
from Agent.core.contracts.protocols import unfreeze_json

from .connection import PersistenceConnectionPool

__all__ = ["MySqlCheckpointProvider"]


def _dump(value) -> str:
    return json.dumps(unfreeze_json(value), ensure_ascii=False)


class MySqlCheckpointProvider(CheckpointProvider):
    """Recovery State checkpoint 持久化（version 单调、append-only 历史）。"""

    def __init__(self, pool: PersistenceConnectionPool) -> None:
        self._pool = pool

    def save(self, thread_id: str, state: dict) -> CheckpointRecord:
        created_at = utc_now().isoformat()
        with self._pool.transaction_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT version_no FROM recovery_checkpoints "
                    "WHERE thread_id = %s ORDER BY version_no DESC LIMIT 1 "
                    "FOR UPDATE",
                    (thread_id,),
                )
                row = cur.fetchone()
                next_no = (int(row[0]) if row else 0) + 1
                version = f"mysql-{next_no}"
                cur.execute(
                    "INSERT INTO recovery_checkpoints "
                    "(thread_id, version_no, version, state, created_at) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (thread_id, next_no, version,
                     _dump(state), created_at),
                )
        return CheckpointRecord(
            thread_id=thread_id, version=version, state=state,
            created_at=created_at,
        )

    def load_latest(self, thread_id: str) -> CheckpointRecord | None:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT version, state, created_at FROM recovery_checkpoints "
                    "WHERE thread_id = %s ORDER BY version_no DESC LIMIT 1",
                    (thread_id,),
                )
                row = cur.fetchone()
        if row is None:
            return None
        version, state_json, created_at = row
        return CheckpointRecord(
            thread_id=thread_id,
            version=version,
            state=json.loads(state_json),
            created_at=str(created_at),
        )

    def delete(self, thread_id: str) -> None:
        with self._pool.transaction() as cur:
            cur.execute(
                "DELETE FROM recovery_checkpoints WHERE thread_id = %s",
                (thread_id,),
            )
