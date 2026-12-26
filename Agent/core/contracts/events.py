# -*- coding: utf-8 -*-
"""v1.0 Runtime Event — 语义事件 schema。

约束：
- 每个 event 必须具有 ``event_id``、``run_id``、``thread_id``、``type``、
  ``timestamp`` 与 safe payload；
- ``event_id`` 在同一 Run 内单调递增，可作为 SSE 重连游标；
- Event 在 retention window 内 append-only，且在同一 Run 内按 ``event_id`` 有序；
- ``progress`` 是安全 action summary，绝不能是 raw chain-of-thought；
- Runtime Event 独立于 HTTP：本模块不得 import FastAPI/SSE 任何内容。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .enums import EventType

__all__ = ["RuntimeEvent", "utc_now"]


def utc_now() -> datetime:
    """返回带 UTC 时区的当前时间（事件与审计统一使用 UTC 时间戳）。"""
    return datetime.now(timezone.utc)


class RuntimeEvent(BaseModel):
    """Harness 语义事件的唯一 schema。

    ``event_id`` 由 RuntimeEventStore 在 append 时分配并在同一 Run 内单调递增；
    构造事件时可不提供（置 0 表示"待分配"），由存储层记录。
    """

    model_config = ConfigDict(frozen=True)

    event_id: int = Field(
        default=0,
        ge=0,
        description="Run 内单调递增；0 表示尚未由 store 分配",
    )
    run_id: str = Field(min_length=1, description="关联的一次执行尝试")
    thread_id: str = Field(min_length=1, description="关联的持久 Thread")
    type: EventType = Field(description="语义事件类型（EventType 枚举值之一）")
    timestamp: datetime = Field(
        default_factory=utc_now,
        description="UTC 时间戳（带时区）",
    )
    payload: dict[str, Any] = Field(
        default_factory=dict,
        description="safe payload；禁止隐藏思维链与内部 prompt 文本",
    )
    correlation_id: str | None = Field(
        default=None,
        description="可选关联标识（如 tool_call_id、interaction_id）",
    )

    @field_validator("timestamp")
    @classmethod
    def _timestamp_must_be_aware(cls, value: datetime) -> datetime:
        """统一要求带时区的时间戳，避免 naive/aware 混比。"""
        if value.tzinfo is None:
            raise ValueError("timestamp 必须带时区（UTC）")
        return value

    def with_event_id(self, event_id: int) -> "RuntimeEvent":
        """返回分配了 ``event_id`` 的事件副本（保持不可变语义）。"""
        return self.model_copy(update={"event_id": event_id})


def project_done_once(projector, *, run_id: str, thread_id: str, payload: dict | None = None):
    """Completion projection belongs after its owner has committed success."""
    return projector.emit(run_id=run_id, thread_id=thread_id, type=EventType.DONE, payload=payload or {})
