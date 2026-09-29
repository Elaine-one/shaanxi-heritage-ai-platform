# -*- coding: utf-8 -*-
"""Personalization / UserMemory 最小协议（正式规格 §7.3 / 决策 D-17）。

- 长期用户记忆 fact 必须携带 provenance（到一条或多条 transcript/message
  证据）与 confidence/version（D-17）；
- 默认新 Thread 只加载 profile fact，不加载其他 Thread 原文；
- Thread 删除会使不再拥有有效 provenance 的 fact 失效（完整删除语义属
  B07），B04 只定义 contract 与内存测试实现。
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from Agent.core.contracts import utc_now

__all__ = ["UserMemoryFact", "UserMemory"]


class UserMemoryFact(BaseModel):
    """带来源追溯的长期用户记忆事实（D-17）。

    ``provenance`` 至少含一条 ``source_message_id`` + ``source_thread_id``；
    ``confidence`` 与 ``version`` 记录提取/更新元数据。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    fact_id: str = Field(min_length=1)
    user_id: str = Field(min_length=1)
    content: str = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0, default=0.5)
    version: int = Field(ge=1, default=1)
    source_message_id: str | None = Field(default=None)
    source_thread_id: str | None = Field(default=None)
    created_at: datetime = Field(default_factory=utc_now)

    @property
    def has_provenance(self) -> bool:
        """是否仍持有至少一条证据引用（D-17 删除重评估依据）。"""
        return self.source_message_id is not None and self.source_thread_id is not None


@runtime_checkable
class UserMemory(Protocol):
    """长期用户记忆协议（仅 profile/偏好事实，不保存对话原文）。"""

    async def get_facts(self, user_id: str) -> list[UserMemoryFact]:
        """返回用户 profile 事实（B04 内存实现；真实 backend 属后续）。"""
        ...  # pragma: no cover

    async def put_fact(self, fact: UserMemoryFact) -> UserMemoryFact:
        """写入一个带 provenance 的 fact。"""
        ...  # pragma: no cover
