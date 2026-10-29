# -*- coding: utf-8 -*-
"""Thread 与 Transcript 仓储协议（正式规格 §3.1/§4）。

本模块只定义最小协议（structural typing）；生产持久化 backend 的最终选型
不在 B02 决定（以部署环境与 durability 测试为依据）。内存测试实现见
``memory_repository.py``；旧 Redis session/conversation 数据不读写（迁移属
B06/B07，见 B02 实施记录兼容策略节）。
"""

from __future__ import annotations

from typing import Protocol, Sequence, runtime_checkable

from .models import ThreadMetadata, TranscriptMessage, ThreadTranscript

__all__ = ["ThreadRepository", "TranscriptRepository"]


@runtime_checkable
class ThreadRepository(Protocol):
    """Thread metadata 仓储协议。

    Thread 的持久 metadata 唯一 owner；不保存可变 Transcript 副本（§3.1）。
    """

    def create(self, metadata: ThreadMetadata) -> ThreadMetadata:
        """创建/登记一个 Thread；重复 thread_id 的实现特定（应幂等或报错）。"""
        ...  # pragma: no cover

    def get(self, thread_id: str) -> ThreadMetadata | None:
        """按 thread_id 读取 metadata；不存在返回 ``None``。"""
        ...  # pragma: no cover

    def list_by_user(self, user_id: str) -> Sequence[ThreadMetadata]:
        """按 owner（user_id）列出 Thread metadata（不跨用户泄漏）。"""
        ...  # pragma: no cover

    def list_page(
        self, user_id: str, *, limit: int, cursor: str | None = None
    ) -> tuple[list[ThreadMetadata], str | None]:
        """分页列出用户未删除的 Thread（B07-C3.1 历史列表语义）。

        - 仅返回该 ``user_id`` 且 ``status != DELETED`` 的 Thread；
        - 稳定排序：``(updated_at, thread_id)`` 倒序（最近活动在前，
          并列以 thread_id 倒序固定次序）；
        - keyset 分页：``cursor`` 为上一页 ``next_cursor``，自该排序位置
          之后继续；不一次性加载全部 Thread 后切片；
        - 最多返回 ``limit`` 条；``next_cursor`` 为下一页起点（无下一页
          为 ``None``）；
        - ``cursor`` 非法抛 ``ValueError``（编解码见 ``thread_cursor``）。
        """
        ...  # pragma: no cover

    def touch(self, thread_id: str) -> bool:
        """仅推进 Thread 的 ``updated_at``（内部活动接线，非公开 API）。

        Thread 存在且未删除则刷新并返回 ``True``；不存在或已删除返回
        ``False``。只改 updated_at，不改其他字段；所有权校验由调用方
        承担（与 ``get`` 相同的 repo 层原则）。
        """
        ...  # pragma: no cover

    def update(self, metadata: ThreadMetadata) -> ThreadMetadata:
        """全量更新 metadata（例如 touch/展示摘要/删除状态变化）。"""
        ...  # pragma: no cover


@runtime_checkable
class TranscriptRepository(Protocol):
    """Transcript 仓储协议。

    Transcript 是用户可见历史与审计真相源（§3.1）：append-only、无损、
    按 Thread 隔离；cache/index 仅为可重建投影。
    """

    def read_page(self, thread_id: str, *, start_sequence: int, limit: int) -> Sequence[TranscriptMessage]:
        """Read at most limit original messages, sequence >= start_sequence, ascending."""
        ...  # pragma: no cover

    def append(self, message: TranscriptMessage) -> TranscriptMessage:
        """追加一条消息；实现负责在 Thread 内分配/校验严格递增 sequence。"""
        ...  # pragma: no cover

    def get_thread(self, thread_id: str) -> ThreadTranscript | None:
        """返回该 Thread 的完整 Transcript 聚合；不存在返回 ``None``。"""
        ...  # pragma: no cover

    def list_messages(self, thread_id: str) -> Sequence[TranscriptMessage]:
        """返回按 sequence 升序的全部消息；无消息返回空序列。"""
        ...  # pragma: no cover

    def get_messages_by_ids(
        self, thread_id: str, message_ids: Sequence[str]
    ) -> Sequence[TranscriptMessage]:
        """按显式 message_id 集合精确读取（B07-C4.1，正式规格 §7.1）。

        语义（实现必须遵守）：

        - 只返回指定 ``thread_id`` 内、``message_ids`` 中出现的消息；不
          包含、不保证调用者未请求的任何消息——不得成为"按 Thread 全量
          读"的别名；
        - ``message_ids`` 为空时直接返回空序列（不触发任何存储读取；
          SQL 实现不得生成非法 ``IN ()``）；
        - 重复 ID 按集合语义幂等处理（同一消息至多返回一次）；
        - 返回顺序按 sequence 升序（确定性；不保证与请求 ID 顺序一致，
          重排由调用方负责）；
        - 不存在的 ID 静默缺席（返回结果不含它）；"请求的 ID 是否全部
          命中、结果行是否与请求一致"的 fail-closed 判定由调用方
          （transcript resolver）承担；
        - 本方法只读，不承担 canonical message_id 形态校验（形态校验由
          ``MessageReference`` 契约与调用方负责；SQL 实现一律参数化，
          ID 不拼入 SQL 文本）。
        """
        ...  # pragma: no cover
