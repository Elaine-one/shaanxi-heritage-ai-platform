# -*- coding: utf-8 -*-
"""TranscriptRepository 的 MySQL 实现（B07-C2）。

镜像 ``InMemoryTranscriptRepository`` 语义：
- ``append``：sequence 必须等于 len(existing)+1（严格递增，乱序/重复拒绝）；
  并发写入经 ``SELECT ... FOR UPDATE`` 串行化；
- ``get_thread``：空 Thread 返回 None；
- ``clear_thread``：按 Thread 定向删除（Thread 删除协调器使用）；**不提供
  全表清空方法**（生产 store 不得暴露无差别数据删除面）；
- append-only：不提供消息改写方法；
- ``created_at`` 随消息持久化（ISO 字符串往返）——Transcript 是审计真相源，
  读回必须无损还原全部字段，不得以回读时刻替代真实创建时间。
"""

from __future__ import annotations

import json
from typing import Sequence

from Agent.core.contracts import ErrorCode
from Agent.core.contracts.errors import HarnessRuntimeError
from Agent.core.contracts.protocols import unfreeze_json
from Agent.threads.models import ThreadTranscript, TranscriptMessage
from Agent.threads.repository import TranscriptRepository

from .connection import PersistenceConnectionPool

__all__ = ["MySqlTranscriptStore"]

_COLUMNS = (
    "thread_id, sequence, message_id, role, content, structured_content, "
    "run_id, provenance, created_at"
)


def _dump(value) -> str:
    return json.dumps(unfreeze_json(value), ensure_ascii=False)


def _row_to_message(row) -> TranscriptMessage:
    (thread_id, sequence, message_id, role, content, structured_content,
     run_id, provenance, created_at) = row
    kwargs: dict = {
        "message_id": message_id,
        "thread_id": thread_id,
        "sequence": int(sequence),
        "role": role,
        "content": content,
        "structured_content": (
            json.loads(structured_content) if structured_content else None
        ),
        "run_id": run_id,
        "provenance": json.loads(provenance) if provenance else None,
    }
    if created_at is not None:
        # ISO 字符串（aware UTC）由 Pydantic 解析回 datetime
        kwargs["created_at"] = created_at
    return TranscriptMessage(**kwargs)


class MySqlTranscriptStore(TranscriptRepository):
    """Full Transcript 持久化（append-only 审计真相；D-16 与 Recovery 分离）。"""

    def __init__(self, pool: PersistenceConnectionPool) -> None:
        self._pool = pool

    def append(self, message: TranscriptMessage,
               expected_sequence: int | None = None) -> TranscriptMessage:
        with self._pool.transaction_conn() as conn:
            with conn.cursor() as cur:
                # 删除栅栏与 sequence 分配共用同一 Thread 行锁：删除提交后
                # 的迟到写入不得把对话写回。
                cur.execute(
                    "SELECT status FROM threads WHERE thread_id=%s FOR UPDATE",
                    (message.thread_id,))
                thread = cur.fetchone()
                if thread is not None and thread[0] == "deleted":
                    raise HarnessRuntimeError.from_error(
                        code=ErrorCode.THREAD_NOT_FOUND, message="Thread 已删除")
                # 串行化同 Thread 的 sequence 分配窗口
                cur.execute(
                    "SELECT sequence FROM transcript_messages "
                    "WHERE thread_id = %s ORDER BY sequence DESC LIMIT 1 FOR UPDATE",
                    (message.thread_id,),
                )
                row = cur.fetchone()
                last = int(row[0]) if row else 0
                expected = last + 1
                if message.sequence != expected:
                    raise ValueError(
                        f"sequence 必须严格递增: 期望 {expected}，收到 "
                        f"{message.sequence}（thread {message.thread_id}）"
                    )
                cur.execute(
                    f"INSERT INTO transcript_messages ({_COLUMNS}) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        message.thread_id,
                        message.sequence,
                        message.message_id,
                        message.role.value,
                        message.content,
                        _dump(message.structured_content)
                        if message.structured_content is not None else None,
                        message.run_id,
                        _dump(message.provenance)
                        if message.provenance is not None else None,
                        message.created_at.isoformat(),
                    ),
                )
        return message

    def get_thread(self, thread_id: str) -> ThreadTranscript | None:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_COLUMNS} FROM transcript_messages "
                    "WHERE thread_id = %s ORDER BY sequence",
                    (thread_id,),
                )
                rows = cur.fetchall()
        if not rows:
            return None
        messages = [_row_to_message(row) for row in rows]
        return ThreadTranscript(thread_id=thread_id, messages=messages)

    def list_messages(self, thread_id: str) -> list[TranscriptMessage]:
        transcript = self.get_thread(thread_id)
        return list(transcript.get_all()) if transcript else []

    def read_page(self, thread_id, *, start_sequence, limit):
        if start_sequence < 1 or not 1 <= limit <= 101:
            raise ValueError("原文分页范围不合法")
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT {_COLUMNS} FROM transcript_messages "
                    "WHERE thread_id=%s AND sequence >= %s ORDER BY sequence LIMIT %s",
                    (thread_id, start_sequence, limit))
                rows = cur.fetchall()
        return [_row_to_message(row) for row in rows]

    def get_messages_by_ids(
        self, thread_id: str, message_ids: Sequence[str]
    ) -> list[TranscriptMessage]:
        """按显式 ID 集合精确读取（协议语义见 ``TranscriptRepository``）。

        SQL 只约束已验证 ``thread_id`` 与显式 message_id 集合；``IN`` 占位符
        数量动态生成但**值一律经参数元组传递**，ID 不拼入 SQL 文本（B07-C4.1）；
        空 ID 集合直接返回空列表（不生成非法 ``IN ()``、不触库）。
        """
        ids = list(dict.fromkeys(message_ids))  # 去重保序（集合语义幂等）
        if not ids:
            return []
        placeholders = ", ".join(["%s"] * len(ids))
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_COLUMNS} FROM transcript_messages "
                    f"WHERE thread_id = %s AND message_id IN ({placeholders}) "
                    "ORDER BY sequence",
                    (thread_id, *ids),
                )
                rows = cur.fetchall()
        return [_row_to_message(row) for row in rows]

    def clear_thread(self, thread_id: str) -> int:
        with self._pool.transaction() as cur:
            return self.clear_thread_in(cur, thread_id)

    def clear_thread_in(self, cur, thread_id: str) -> int:
        """Same deletion on the caller's transaction (receipt stays atomic)."""
        cur.execute("DELETE FROM conversation_summary_heads WHERE thread_id=%s", (thread_id,))
        cur.execute("DELETE FROM conversation_summaries WHERE thread_id=%s", (thread_id,))
        cur.execute(
            "DELETE FROM transcript_messages WHERE thread_id = %s",
            (thread_id,),
        )
        return int(cur.rowcount or 0)
