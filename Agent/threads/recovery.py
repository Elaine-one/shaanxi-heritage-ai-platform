# -*- coding: utf-8 -*-
"""Recovery State 与 Checkpoint 边界。

所有权边界：
- ``RecoveryState`` 是 checkpointed graph continuation state，**不是**
  Transcript 存储；
- 只允许 continuation 字段；明确禁止：完整 Transcript 副本、auth object、
  HTTP request、service client、raw SSE object、retrieval cache、mutable
  global state——通过 ``extra="forbid"`` 拒绝任何未声明字段；
- 压缩/摘要只更新 Recovery State，绝不删除或改写 Full Transcript。

实现说明：``MemoryRecoveryStore`` 复用 ``InMemoryCheckpointProvider``，
把 ``RecoveryState.model_dump(mode="json")`` 作为 checkpoint state 存取，
从而获得"版本递增、Thread 隔离"；生产 durable checkpointer 由 runtime
组合根绑定。
"""

from __future__ import annotations

import threading
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    model_validator,
)

from Agent.core.contracts import InMemoryCheckpointProvider, utc_now
from Agent.core.contracts.protocols import CheckpointProvider, freeze_immutable_value

from ._immutable import unfreeze_json

__all__ = [
    "RecoveryState",
    "RecoveryStore",
    "RecoveryStoreOwnershipError",
    "MemoryRecoveryStore",
]


class RecoveryState(BaseModel):
    """最小、可 JSON 序列化的 Recovery State。

    ``recent_message_window`` 只保存 message_id **引用**（而非消息全文），
    避免与 Full Transcript 形成第二真相源；``summary_reference`` 指向
    Transcript 中可追溯的摘要/范围，而不是复制摘要正文。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    thread_id: str = Field(min_length=1)
    checkpoint_version: str | None = Field(
        default=None, description="checkpoint reference/version"
    )
    recent_message_window: list[str] = Field(
        default_factory=list,
        description="近期 model-message 窗口的 message_id 引用（非全文）",
    )
    summary_reference: str | None = Field(
        default=None, description="summary reference（指向 Transcript 的可追溯引用）"
    )
    current_plan_id: str | None = Field(
        default=None, description="current plan reference"
    )
    working_revision_id: str | None = Field(
        default=None, description="working revision reference"
    )
    pending_interaction_id: str | None = Field(
        default=None, description="pending interaction reference"
    )
    active_skill_refs: list[str] = Field(
        default_factory=list, description="active skill reference"
    )
    run_coordination: dict[str, Any] = Field(
        default_factory=dict, description="安全恢复所需的 run coordination metadata"
    )
    updated_at: datetime = Field(
        default_factory=utc_now, description="本状态更新时间（UTC 带时区）"
    )

    @model_validator(mode="before")
    @classmethod
    def _map_legacy_candidate_ref(cls, data: Any) -> Any:
        """旧 checkpoint 兼容：``candidate_revision_id`` 键映射到工作版本字段。

        旧审批链退役时该字段更名为 ``working_revision_id``；已持久化 JSON
        （含 null 值）仍带旧键，extra="forbid" 会直接拒绝加载、令整个
        Thread 的新 Run 失败。映射规则：旧值非空且新字段缺省时接管，
        其余情况仅丢弃旧键。
        """
        if isinstance(data, dict) and "candidate_revision_id" in data:
            data = dict(data)
            legacy = data.pop("candidate_revision_id")
            if legacy is not None and data.get("working_revision_id") is None:
                data["working_revision_id"] = legacy
        return data

    @model_validator(mode="after")
    def _freeze_nested_fields(self) -> "RecoveryState":
        """递归冻结嵌套字段（复用 core 冻结规则）。

        覆盖 ``recent_message_window``/``active_skill_refs``/``run_coordination``：
        构造后外部修改不泄漏、调用方无法通过嵌套字段修改状态；
        不支持的可变自定义对象在构造时显式抛 TypeError。
        """
        object.__setattr__(
            self, "recent_message_window",
            freeze_immutable_value(self.recent_message_window),
        )
        object.__setattr__(
            self, "active_skill_refs",
            freeze_immutable_value(self.active_skill_refs),
        )
        object.__setattr__(
            self, "run_coordination",
            freeze_immutable_value(self.run_coordination),
        )
        return self

    @field_serializer(
        "recent_message_window", "active_skill_refs", "run_coordination",
        when_used="json",
    )
    def _serialize_nested(self, value: Any) -> Any:
        """JSON 序列化时把不可变表示转回 JSON 兼容 dict/list。"""
        return unfreeze_json(value)

    @property
    def is_empty(self) -> bool:
        """没有任何 continuation 引用时为 True（仍允许存在，但应可回收）。"""
        return not (
            self.checkpoint_version
            or self.recent_message_window
            or self.summary_reference
            or self.current_plan_id
            or self.working_revision_id
            or self.pending_interaction_id
            or self.active_skill_refs
            or self.run_coordination
        )


@runtime_checkable
class RecoveryStore(Protocol):
    """Recovery State 存取协议（内部形态基于 CheckpointProvider）。

    - ``save`` 返回 version；``load`` 无记录返回 ``None``；
    - 生产实现不得直接保存 ``RecoveryState`` 对象引用——必须经过 JSON
      序列化，保证可跨进程；
    - **所有权约束**：``save`` 必须拒绝 ``recovery.thread_id != thread_id``；
      ``load`` 读取到与键不一致的底层状态必须明确失败，不得返回错误归属的
      状态，也不得静默重写 thread_id。
    """

    def save(self, thread_id: str, recovery: RecoveryState) -> str:
        """保存并返回 checkpoint version；thread_id 不一致必须被拒绝。"""
        ...  # pragma: no cover

    def load(self, thread_id: str) -> RecoveryState | None:
        """读取最新 Recovery State；无记录返回 ``None``；不一致数据必须失败。"""
        ...  # pragma: no cover


class RecoveryStoreOwnershipError(ValueError):
    """RecoveryState 与存储键的 thread_id 所有权不一致。"""


class MemoryRecoveryStore:
    """基于内存 CheckpointProvider 的 Recovery State 存储（测试替身）。

    通过 JSON 序列化（``model_dump(mode="json")``）存储，避免直接持有
    Pydantic 对象引用；由此验证"Recovery State 必须 JSON-serializable"
    与"版本递增 / Thread 隔离"两个不变量。所有权校验见
    :class:`RecoveryStore` 协议约束。
    """

    def __init__(self, provider: CheckpointProvider | None = None) -> None:
        self._provider = provider or InMemoryCheckpointProvider()
        self._lock = threading.Lock()

    def save(self, thread_id: str, recovery: RecoveryState) -> str:
        """JSON 序列化后写入 checkpoint，返回 version。

        Raises:
            RecoveryStoreOwnershipError: ``recovery.thread_id != thread_id``。
        """
        if recovery.thread_id != thread_id:
            raise RecoveryStoreOwnershipError(
                f"RecoveryState 属于 {recovery.thread_id!r}，不能用键 "
                f"{thread_id!r} 保存"
            )
        with self._lock:
            record = self._provider.save(
                thread_id,
                {"recovery": recovery.model_dump(mode="json")},
            )
            return record.version

    def load(self, thread_id: str) -> RecoveryState | None:
        """读取最新记录并重建 RecoveryState；无记录返回 ``None``。

        Raises:
            RecoveryStoreOwnershipError: 底层存储中的 state 与读取键
                thread_id 不一致（数据损坏），不得返回错误归属的状态。
        """
        with self._lock:
            record = self._provider.load_latest(thread_id)
            if record is None:
                return None
            raw = record.state["recovery"]
            state = RecoveryState.model_validate(raw)
            if state.thread_id != thread_id:
                raise RecoveryStoreOwnershipError(
                    f"底层 RecoveryState 属于 {state.thread_id!r}，与读取键 "
                    f"{thread_id!r} 不一致（数据损坏）"
                )
            return state

    def clear(self, thread_id: str) -> None:
        """删除指定 Thread 的 Recovery State（Thread 删除语义的一部分）。"""
        with self._lock:
            self._provider.delete(thread_id)
