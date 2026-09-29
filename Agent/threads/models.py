# -*- coding: utf-8 -*-
"""Thread 与 Transcript 领域模型（正式规格 §3.1）。

所有权边界：
- ``ThreadMetadata`` 是 Thread 的持久 metadata 真相源（§3.1：不得保存可变
  Transcript 副本）；
- ``ThreadTranscript`` 是 append-only、无损的用户可见历史与审计真相源
  （§3.1）；cache/index 只能是对它的可重建投影，不能反向成为写入真相；
- Full Transcript 与 Recovery State（``threads/recovery.py``）是两个不同
  owner（决策 D-16）：Transcript 负责展示/审计，Recovery State 只负责延续。
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Iterable

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)

from Agent.core.contracts import ThreadStatus, utc_now
from Agent.core.contracts.protocols import freeze_immutable_value

from ._immutable import unfreeze_json

__all__ = ["MessageRole", "ThreadMetadata", "TranscriptMessage", "ThreadTranscript"]


class MessageRole(str, Enum):
    """Transcript 消息角色（最小词表，与旧系统 user/assistant/system 对齐）。"""

    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"
    TOOL = "tool"


class ThreadMetadata(BaseModel):
    """Thread 的持久 metadata（正式规格 §3.1）。

    ``display_metadata`` 承载展示层元数据；``current_run_summary`` 是"当前
    run 摘要"（展示用），不是 Recovery State 的 continuation 字段。
    ``status`` 初始为 ACTIVE，Thread 删除语义见 ``threads/deletion.py``。
    """

    model_config = ConfigDict(extra="forbid")

    thread_id: str = Field(min_length=1, description="canonical thread_id（§2）")
    user_id: str = Field(min_length=1, description="授权主体（§2 user_id）")
    created_at: datetime = Field(
        default_factory=utc_now, description="创建时间（UTC 带时区）"
    )
    updated_at: datetime = Field(
        default_factory=utc_now, description="最近更新时间（UTC 带时区）"
    )
    display_metadata: dict[str, Any] = Field(
        default_factory=dict, description="展示层元数据（title 等）"
    )
    current_run_summary: str | None = Field(
        default=None, description="当前 run 摘要（展示用途，非 continuation 字段）"
    )
    status: ThreadStatus = Field(default=ThreadStatus.ACTIVE)
    deleted_at: datetime | None = Field(
        default=None, description="删除时间；仅当 status=DELETED 时非空"
    )

    @field_validator("updated_at", "created_at", "deleted_at")
    @classmethod
    def _timestamps_must_be_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("时间戳必须带时区（UTC）")
        return value

    def touch(self) -> None:
        """刷新 updated_at（对当前请求内的展示/摘要更新）。"""
        self.updated_at = utc_now()

    def mark_deleted(self, deleted_at: datetime | None = None) -> None:
        """将 Thread 置为已删除（删除语义的完整步骤见 deletion.py）。"""
        self.status = ThreadStatus.DELETED
        self.deleted_at = deleted_at or utc_now()
        self.touch()


class TranscriptMessage(BaseModel):
    """一条不可变 Transcript 消息（正式规格 §3.1）。

    同一 Thread 内 ``sequence`` 严格递增；``content`` 与 ``structured_content``
    至少提供其一（可两者都提供，结构化内容优先于文本用于展示/审计）。
    ``provenance`` 记录来源（如归档/导入来源或人工标记），供摘要与长期记忆
    追溯（D-17 要求 Memory Fact 保留 transcript 证据引用）。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: str = Field(min_length=1, description="稳定、有序的 message_id（§2）")
    thread_id: str = Field(min_length=1)
    sequence: int = Field(ge=1, description="同一 Thread 内从 1 起严格递增")
    role: MessageRole
    content: str | None = Field(default=None, description="纯文本内容")
    structured_content: dict[str, Any] | None = Field(
        default=None, description="结构化内容（工具结果等）"
    )
    created_at: datetime = Field(
        default_factory=utc_now, description="创建时间（UTC 带时区）"
    )
    run_id: str | None = Field(
        default=None, description="关联的一次执行尝试（§2 run_id）"
    )
    provenance: dict[str, Any] | None = Field(
        default=None, description="来源/证据元数据（D-17）"
    )

    @field_validator("created_at")
    @classmethod
    def _created_at_must_be_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("created_at 必须带时区（UTC）")
        return value

    @model_validator(mode="after")
    def _require_content(self) -> "TranscriptMessage":
        if self.content is None and self.structured_content is None:
            raise ValueError("content 与 structured_content 至少提供其一")
        return self

    @model_validator(mode="after")
    def _freeze_nested_content(self) -> "TranscriptMessage":
        """递归冻结结构化内容与来源元数据（复用 B01 freeze_immutable_value）。

        保证：构造后任何嵌套 dict/list/set 均不可由外部或消息对象修改；
        不支持的可变自定义对象在构造时显式抛 TypeError。
        """
        if self.structured_content is not None:
            object.__setattr__(
                self, "structured_content",
                freeze_immutable_value(self.structured_content),
            )
        if self.provenance is not None:
            object.__setattr__(
                self, "provenance",
                freeze_immutable_value(self.provenance),
            )
        return self

    @field_serializer("structured_content", "provenance", when_used="json")
    def _serialize_nested(self, value: Any) -> Any:
        """JSON 序列化时把不可变表示转回 JSON 兼容 dict/list。"""
        return unfreeze_json(value)


class ThreadTranscript:
    """一个 Thread 的 append-only 无损 Transcript 聚合（§3.1）。

    - 只能通过 :meth:`append` 追加消息；append 校验严格递增 ``sequence``
      （追加序列 = 现有消息数 + 1）；
    - ``get_all`` 始终按 ``sequence`` 升序返回；消息不可删除、不可改写
      （如需删除 Thread 使用 deletion.py 的完整删除语义，而非本聚合的局部删除）；
    - Transcript 是展示与审计真相源，任何 summary/compaction 不得删除本聚合内容
      （§7.1：完整 Transcript 在 model budget 之外无损保留）。

    以普通类实现（非 Pydantic）：它是"只在构造/append 时变更"的聚合对象；
    提供 :meth:`to_dict` 供审计/传输序列化。
    """

    def __init__(
        self,
        thread_id: str,
        messages: Iterable[TranscriptMessage] | None = None,
    ) -> None:
        self.thread_id = thread_id
        self._messages: list[TranscriptMessage] = []
        if messages:
            incoming = list(messages)
            for message in incoming:
                if message.thread_id != self.thread_id:
                    raise ValueError(
                        f"消息 thread_id {message.thread_id!r} 与聚合 {self.thread_id!r} 不一致"
                    )
            incoming.sort(key=lambda m: m.sequence)
            for i in range(len(incoming) - 1):
                if incoming[i].sequence >= incoming[i + 1].sequence:
                    raise ValueError("Transcript 消息 sequence 必须严格递增")
            self._messages = incoming

    @property
    def message_count(self) -> int:
        return len(self._messages)

    def append(self, message: TranscriptMessage) -> TranscriptMessage:
        """追加一条消息；``message.sequence`` 必须等于当前消息数 + 1。

        Args:
            message: 待追加消息（其 thread_id 必须与本聚合一致）。

        Returns:
            已追加的消息（保持不可变引用）。

        Raises:
            ValueError: thread_id 不一致或 sequence 不连续。
        """
        if message.thread_id != self.thread_id:
            raise ValueError(
                f"消息 thread_id {message.thread_id!r} 与聚合 {self.thread_id!r} 不一致"
            )
        expected = len(self._messages) + 1
        if message.sequence != expected:
            raise ValueError(
                f"Transcript sequence 必须严格递增：期望 {expected}，收到 {message.sequence}"
            )
        self._messages.append(message)
        return message

    def get_all(self) -> list[TranscriptMessage]:
        """按 sequence 升序返回全部消息的只读副本。"""
        return sorted(self._messages, key=lambda m: m.sequence)

    def to_dict(self) -> dict[str, Any]:
        """审计/传输用可序列化表示（消息为 JSON-safe dict）。"""
        return {
            "thread_id": self.thread_id,
            "messages": [
                message.model_dump(mode="json") for message in self.get_all()
            ],
        }
