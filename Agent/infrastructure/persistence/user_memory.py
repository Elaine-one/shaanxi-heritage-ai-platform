# -*- coding: utf-8 -*-
"""用户级长期记忆。复用 Agent 连接池，阻塞事务在工作线程完整执行。"""
from __future__ import annotations

import asyncio
import logging
from datetime import timezone

from Agent.core.contracts import ThreadStatus
from Agent.core.contracts.memory import UserMemoryFact

from .connection import PersistenceConnectionPool

_LOG = logging.getLogger(__name__)
_COLUMNS = (
    "m.owner_user_id,m.fact_id,m.source_thread_id,m.source_message_id,"
    "m.source_interaction_id,m.content,m.confidence,m.version,m.created_at"
)


def _fact(row) -> UserMemoryFact:
    return UserMemoryFact(
        user_id=row[0], fact_id=row[1], source_thread_id=row[2],
        source_message_id=row[3], source_interaction_id=row[4],
        content=row[5], confidence=row[6], version=row[7],
        created_at=row[8].replace(tzinfo=timezone.utc),
    )


class MySqlUserMemory:
    """同一用户的每个事实只保存当前值，覆盖时同时更新来源。"""

    def __init__(self, pool: PersistenceConnectionPool) -> None:
        self._pool = pool

    async def get_facts(self, user_id: str) -> list[UserMemoryFact]:
        if not user_id:
            return []
        try:
            return await asyncio.to_thread(self._read, user_id)
        except Exception as exc:
            # 记忆是辅助提示，不能阻断行程或在日志中泄漏数据库异常原文。
            _LOG.warning("读取长期记忆失败，按无偏好继续 (%s)", type(exc).__name__)
            return []

    def _read(self, user_id: str) -> list[UserMemoryFact]:
        with self._pool.transaction() as cur:
            # 撤销访问与清理分步提交。已撤销线程即使清理中途失败也不可再读。
            cur.execute(
                f"SELECT {_COLUMNS} FROM user_memory_facts m "
                "JOIN threads t ON m.source_thread_id=t.thread_id COLLATE utf8mb4_0900_bin "
                "AND m.owner_user_id=t.user_id COLLATE utf8mb4_0900_bin "
                "WHERE m.owner_user_id=%s AND t.status<>%s AND t.deleted_at IS NULL "
                "ORDER BY m.created_at,m.fact_id",
                (user_id, ThreadStatus.DELETED.value),
            )
            rows = cur.fetchall()
        facts = []
        for row in rows:
            try:
                facts.append(_fact(row))
            except (ValueError, TypeError, AttributeError):
                _LOG.warning("忽略损坏的用户偏好记录")
        return facts

    async def put_fact(self, fact: UserMemoryFact) -> UserMemoryFact:
        if not fact.source_thread_id or not (fact.source_message_id or fact.source_interaction_id):
            raise ValueError("长期记忆缺少来源会话或证据")
        if fact.created_at.utcoffset() is None:
            raise ValueError("长期记忆缺少时区")
        return await asyncio.to_thread(self._write, fact)

    def _write(self, fact: UserMemoryFact) -> UserMemoryFact:
        key = (fact.user_id, fact.fact_id)
        values = (
            fact.source_thread_id, fact.source_message_id, fact.source_interaction_id,
            fact.content, fact.confidence,
            fact.created_at.astimezone(timezone.utc).replace(tzinfo=None),
        )
        with self._pool.transaction() as cur:
            # 与 Thread 删除使用同一把行锁。删除先提交则拒绝晚到的写入。
            cur.execute(
                "SELECT thread_id,user_id,status,deleted_at FROM threads "
                "WHERE thread_id=%s FOR UPDATE", (fact.source_thread_id,),
            )
            thread = cur.fetchone()
            if (not thread or thread[:2] != (fact.source_thread_id, fact.user_id)
                    or thread[2] == ThreadStatus.DELETED.value or thread[3] is not None):
                raise ValueError("长期记忆来源会话不可用")

            # 先占用唯一键，避免空键并发 SELECT FOR UPDATE 产生间隙锁竞争。
            cur.execute(
                "INSERT INTO user_memory_facts "
                "(owner_user_id,fact_id,source_thread_id,source_message_id,"
                "source_interaction_id,content,confidence,created_at,version) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE version=version",
                (*key, *values, fact.version),
            )
            cur.execute(
                f"SELECT {_COLUMNS} FROM user_memory_facts m "
                "WHERE owner_user_id=%s AND fact_id=%s FOR UPDATE", key,
            )
            row = cur.fetchone()
            current = _fact(row)
            # 迟到的旧事实和同一证据的重复投递均不提升版本。
            if not fact.supersedes(current) or row[2:7] == values[:5]:
                return current
            cur.execute(
                "UPDATE user_memory_facts SET source_thread_id=%s,source_message_id=%s,"
                "source_interaction_id=%s,content=%s,confidence=%s,created_at=%s,"
                "version=version+1 WHERE owner_user_id=%s AND fact_id=%s",
                (*values, *key),
            )
            return fact.model_copy(update={"version": current.version + 1})

    async def retract_thread_facts(self, user_id: str, thread_id: str) -> int:
        if not user_id or not thread_id:
            return 0
        return await asyncio.to_thread(self._retract, user_id, thread_id)

    def _retract(self, user_id: str, thread_id: str) -> int:
        # 单语句只撤销当前仍归此来源的事实，不会误删新会话覆盖的值。
        with self._pool.transaction() as cur:
            cur.execute(
                "DELETE FROM user_memory_facts WHERE owner_user_id=%s AND source_thread_id=%s",
                (user_id, thread_id),
            )
            return cur.rowcount
