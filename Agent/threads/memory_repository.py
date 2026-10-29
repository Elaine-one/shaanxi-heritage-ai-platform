# -*- coding: utf-8 -*-
"""Thread/Transcript 仓储的内存测试实现（仅测试与本地开发；禁止生产）。

生产持久化 backend 的选型以部署环境与 durability 测试为依据（B03/B06）；
本实现不持久化、不跨进程。旧 Redis session/conversation 数据一律不读写。
"""

from __future__ import annotations

import threading
from typing import Sequence

from Agent.core.contracts import ThreadStatus

from .models import ThreadMetadata, TranscriptMessage, ThreadTranscript
from .thread_cursor import decode_thread_cursor, encode_thread_cursor

__all__ = ["InMemoryThreadRepository", "InMemoryTranscriptRepository"]


class InMemoryThreadRepository:
    """进程内 Thread metadata 仓储（测试替身）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_id: dict[str, ThreadMetadata] = {}

    def create(self, metadata: ThreadMetadata) -> ThreadMetadata:
        with self._lock:
            if metadata.thread_id in self._by_id:
                raise ValueError(f"Thread 已存在: {metadata.thread_id}")
            self._by_id[metadata.thread_id] = metadata
            return metadata

    def get(self, thread_id: str) -> ThreadMetadata | None:
        with self._lock:
            return self._by_id.get(thread_id)

    def list_by_user(self, user_id: str) -> list[ThreadMetadata]:
        with self._lock:
            return [
                m for m in self._by_id.values() if m.user_id == user_id
            ]

    def list_page(
        self, user_id: str, *, limit: int, cursor: str | None = None
    ) -> tuple[list[ThreadMetadata], str | None]:
        """keyset 分页（镜像 ``MySqlThreadStore.list_page`` 同一语义）。"""
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("limit 必须是不小于 1 的整数")
        keyset = decode_thread_cursor(cursor) if cursor is not None else None
        with self._lock:
            items = [
                m for m in self._by_id.values()
                if m.user_id == user_id
                and m.status is not ThreadStatus.DELETED
            ]
        # (updated_at, thread_id) 倒序：aware datetime 的元组比较，与 MySQL
        # 端同一 UTC ISO 格式的字符串字典序同构（contract 测试锁定）。
        items.sort(key=lambda m: (m.updated_at, m.thread_id), reverse=True)
        if keyset is not None:
            items = [
                m for m in items
                if (m.updated_at, m.thread_id) < (keyset[0], keyset[1])
            ]
        page = items[: limit + 1]
        next_cursor = None
        if len(page) > limit:
            page = page[:limit]
            last = page[-1]
            next_cursor = encode_thread_cursor(last.updated_at, last.thread_id)
        return page, next_cursor

    def touch(self, thread_id: str) -> bool:
        with self._lock:
            meta = self._by_id.get(thread_id)
            if meta is None or meta.status is ThreadStatus.DELETED:
                return False
            meta.touch()
            return True

    def update(self, metadata: ThreadMetadata) -> ThreadMetadata:
        with self._lock:
            current = self._by_id.get(metadata.thread_id)
            if (current is not None and current.status is ThreadStatus.DELETED
                    and metadata.status is not ThreadStatus.DELETED):
                raise ValueError("Thread 已删除")
            self._by_id[metadata.thread_id] = metadata
            return metadata

    def clear(self) -> None:
        """清空（测试隔离用）。"""
        with self._lock:
            self._by_id.clear()


class InMemoryTranscriptRepository:
    """进程内 append-only Transcript 仓储（测试替身）。

    每个 Thread 独立递增 sequence；消息不可删除、不可改写。
    ``_by_id`` 是 message_id 精确索引（B07-C4.2，正式规格 §7.1）：只存
    消息对象的引用（可重建投影，非第二真相源）；同 Thread 重复
    message_id 不覆盖、按 append 序全保留在同一槽位，供调用方检测
    完整性破坏后 fail-closed（与 MySQL 端 ``UNIQUE(thread_id, message_id)``
    的精确取数路径对齐）。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_thread: dict[str, list[TranscriptMessage]] = {}
        self._by_id: dict[str, dict[str, list[TranscriptMessage]]] = {}

    def append(self, message: TranscriptMessage) -> TranscriptMessage:
        """追加消息：自动分配/校验 Thread 内严格递增 sequence。"""
        with self._lock:
            messages = self._by_thread.setdefault(message.thread_id, [])
            expected = len(messages) + 1
            if message.sequence != expected:
                raise ValueError(
                    f"Transcript sequence 必须严格递增：期望 {expected}，"
                    f"收到 {message.sequence}"
                )
            messages.append(message)
            self._by_id.setdefault(message.thread_id, {}).setdefault(
                message.message_id, []
            ).append(message)
            return message

    def get_thread(self, thread_id: str) -> ThreadTranscript | None:
        with self._lock:
            messages = self._by_thread.get(thread_id)
            if not messages:
                return None
            return ThreadTranscript(
                thread_id=thread_id,
                messages=list(messages),
            )

    def list_messages(self, thread_id: str) -> list[TranscriptMessage]:
        with self._lock:
            return sorted(
                self._by_thread.get(thread_id, []),
                key=lambda m: m.sequence,
            )

    def read_page(self, thread_id, *, start_sequence, limit):
        if start_sequence < 1 or not 1 <= limit <= 101:
            raise ValueError("原文分页范围不合法")
        with self._lock:
            return list(self._by_thread.get(thread_id, ()))[start_sequence-1:start_sequence-1+limit]

    def get_messages_by_ids(
        self, thread_id: str, message_ids: Sequence[str]
    ) -> list[TranscriptMessage]:
        """按显式 ID 集合精确读取（协议语义见 ``TranscriptRepository``）。

        只访问显式请求 ID 对应的索引槽位（B07-C4.2）：不遍历、不排序、
        不检查该 Thread 的完整消息列表；空集合在触碰任何存储结构前返回
        空序列；同 Thread 重复 message_id 的全部冲突记录都返回（不掩盖），
        一致性判定由调用方 fail-closed 承担。
        """
        requested = list(dict.fromkeys(message_ids))  # 去重保序（幂等）
        if not requested:
            return []
        with self._lock:
            index = self._by_id.get(thread_id)
            if index is None:
                return []
            hits: list[TranscriptMessage] = []
            for message_id in requested:
                bucket = index.get(message_id)
                if bucket is not None:
                    hits.extend(bucket)
        # 只对命中条目排序（数量 ≤ 请求数），输出按 sequence 升序。
        hits.sort(key=lambda m: m.sequence)
        return hits

    def clear_thread(self, thread_id: str) -> None:
        """删除指定 Thread 的全部消息（Thread 删除语义的一部分）。"""
        with self._lock:
            self._by_thread.pop(thread_id, None)
            self._by_id.pop(thread_id, None)

    def clear(self) -> None:
        """清空（测试隔离用）。"""
        with self._lock:
            self._by_thread.clear()
            self._by_id.clear()
