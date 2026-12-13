# -*- coding: utf-8 -*-
"""ThreadRepository 的 MySQL 实现。

语义：
- ``create``：重复 thread_id 拒绝；
- ``get``：按协议形状读取，不做 owner 过滤——所有权校验由调用方读后比对；
- ``list_by_user`` / ``list_page``：按 owner 过滤；``list_page`` 以
  ``(updated_at, thread_id)`` 做 keyset 分页并排除已删除 Thread；
- ``update``：写回完整 metadata；已删除 Thread 不允许被改回非删除状态；
- ``mark_deleted`` 经 ``update`` 写回。

时间戳列存 aware datetime 的 ISO 字符串（写侧 ``isoformat()``，读侧由
Pydantic 解析回 aware datetime）；JSON 列
``json.dumps(unfreeze_json(...), ensure_ascii=False)``（冻结值先逆转换）。
"""

from __future__ import annotations

import json

from Agent.core.contracts import ErrorCode, ThreadStatus, utc_now
from Agent.core.contracts.errors import HarnessRuntimeError
from Agent.core.contracts.protocols import unfreeze_json
from Agent.threads.models import ThreadMetadata
from Agent.threads.repository import ThreadRepository
from Agent.threads.thread_cursor import decode_thread_cursor, encode_thread_cursor

from .connection import PersistenceConnectionPool

__all__ = ["MySqlThreadStore"]

_COLUMNS = (
    "thread_id, user_id, created_at, updated_at, status, deleted_at, "
    "display_metadata, current_run_summary"
)


def _dump(value) -> str:
    return json.dumps(unfreeze_json(value), ensure_ascii=False)


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None


def _row_to_metadata(row) -> ThreadMetadata:
    (thread_id, user_id, created_at, updated_at, status, deleted_at,
     display_metadata, current_run_summary) = row
    kwargs: dict = {
        "thread_id": thread_id,
        "user_id": user_id,
        # ISO 字符串（aware UTC）由 Pydantic 解析回 datetime（aware 校验保留）
        "created_at": created_at,
        "updated_at": updated_at,
        "status": status,
        "display_metadata": json.loads(display_metadata) if display_metadata else {},
    }
    if deleted_at is not None:
        kwargs["deleted_at"] = deleted_at
    if current_run_summary is not None:
        # JSON 列存储：写入侧 json.dumps(str)，读回为 str（current_run_summary
        # 在模型中是 str|None，不是结构化 JSON）
        kwargs["current_run_summary"] = json.loads(current_run_summary)
    return ThreadMetadata(**kwargs)


class MySqlThreadStore(ThreadRepository):
    """Thread metadata 持久化（user_id 只存稳定值，授权仍由 canonical API +
    Django Session 完成；无跨库外键）。"""

    def __init__(self, pool: PersistenceConnectionPool) -> None:
        self._pool = pool

    def create(self, metadata: ThreadMetadata) -> ThreadMetadata:
        with self._pool.transaction() as cur:
            cur.execute(
                f"SELECT thread_id FROM threads WHERE thread_id = %s",
                (metadata.thread_id,),
            )
            if cur.fetchone():
                raise ValueError(f"Thread 已存在: {metadata.thread_id}")
            cur.execute(
                f"INSERT INTO threads ({_COLUMNS}) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    metadata.thread_id,
                    metadata.user_id,
                    _iso(metadata.created_at),
                    _iso(metadata.updated_at),
                    metadata.status.value,
                    _iso(metadata.deleted_at),
                    _dump(metadata.display_metadata),
                    _dump(metadata.current_run_summary)
                    if metadata.current_run_summary is not None
                    else None,
                ),
            )
        return metadata

    def get(self, thread_id: str) -> ThreadMetadata | None:
        """按 thread_id 读取（``ThreadRepository`` 协议形状：不做 owner 过滤）。

        所有权校验由调用方完成（canonical API ``_require_thread_owner`` 与
        Harness ``_get_thread`` 均读后比对 ``user_id``）。
        """
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_COLUMNS} FROM threads WHERE thread_id = %s",
                    (thread_id,),
                )
                row = cur.fetchone()
        return _row_to_metadata(row) if row else None

    def list_by_user(self, user_id: str) -> list[ThreadMetadata]:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_COLUMNS} FROM threads WHERE user_id = %s "
                    "ORDER BY created_at, thread_id",
                    (user_id,),
                )
                rows = cur.fetchall()
        return [_row_to_metadata(row) for row in rows]

    def list_page(
        self, user_id: str, *, limit: int, cursor: str | None = None
    ) -> tuple[list[ThreadMetadata], str | None]:
        """keyset 分页。

        过滤（owner + 未删除）、稳定排序与 cursor 条件全部下推为参数化
        SQL，每页读 ``limit + 1`` 行判断下一页，不在 API 层全量切片。
        ``cursor`` 内容只作为查询参数，绝不拼进 SQL 文本。
        """
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("limit 必须是不小于 1 的整数")
        keyset = decode_thread_cursor(cursor) if cursor is not None else None
        where = ["user_id = %s", "status <> %s"]
        params: list = [user_id, ThreadStatus.DELETED.value]
        if keyset is not None:
            # updated_at 列存同一 UTC aware ISO 格式字符串：其字典序与
            # 时间序同构，keyset 条件 (updated_at, thread_id) < 游标位置。
            where.append(
                "(updated_at < %s OR (updated_at = %s AND thread_id < %s))"
            )
            params.extend(
                [keyset[0].isoformat(), keyset[0].isoformat(), keyset[1]]
            )
        params.append(limit + 1)
        sql = (
            f"SELECT {_COLUMNS} FROM threads "
            f"WHERE {' AND '.join(where)} "
            "ORDER BY updated_at DESC, thread_id DESC LIMIT %s"
        )
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                rows = cur.fetchall()
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        next_cursor = None
        if has_more and page_rows:
            last = _row_to_metadata(page_rows[-1])
            next_cursor = encode_thread_cursor(last.updated_at, last.thread_id)
        return [_row_to_metadata(row) for row in page_rows], next_cursor

    def touch(self, thread_id: str) -> bool:
        """仅推进 updated_at；Thread 不存在或已删除返回 ``False``。"""
        with self._pool.transaction() as cur:
            cur.execute(
                "UPDATE threads SET updated_at = %s "
                "WHERE thread_id = %s AND status <> %s",
                (_iso(utc_now()), thread_id, ThreadStatus.DELETED.value),
            )
            return cur.rowcount > 0

    def update(self, metadata: ThreadMetadata) -> ThreadMetadata:
        with self._pool.transaction() as cur:
            cur.execute("SELECT status FROM threads WHERE thread_id=%s FOR UPDATE",
                        (metadata.thread_id,))
            row = cur.fetchone()
            if (row is not None and row[0] == ThreadStatus.DELETED.value
                    and metadata.status is not ThreadStatus.DELETED):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.THREAD_NOT_FOUND, message="Thread 已删除")
            cur.execute(
                """
                UPDATE threads SET user_id = %s, created_at = %s, updated_at = %s,
                    status = %s, deleted_at = %s, display_metadata = %s,
                    current_run_summary = %s
                WHERE thread_id = %s
                """,
                (
                    metadata.user_id,
                    _iso(metadata.created_at),
                    _iso(metadata.updated_at),
                    metadata.status.value,
                    _iso(metadata.deleted_at),
                    _dump(metadata.display_metadata),
                    _dump(metadata.current_run_summary)
                    if metadata.current_run_summary is not None
                    else None,
                    metadata.thread_id,
                ),
            )
            if cur.rowcount == 0:
                raise ValueError(f"Thread 不存在: {metadata.thread_id}")
        return metadata
