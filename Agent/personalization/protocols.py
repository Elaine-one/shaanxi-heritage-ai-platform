# -*- coding: utf-8 -*-
"""Personalization / UserMemory 最小协议。

- 长期用户记忆 fact 必须携带 provenance（到一条或多条 transcript/message
  证据）与 confidence/version；
- 默认新 Thread 只加载 profile fact，不加载其他 Thread 原文；
- Thread 删除会使不再拥有有效 provenance 的 fact 失效（完整删除语义由
  运行时协调器承担）；本模块只定义 contract 与内存测试实现。
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from Agent.core.contracts import utc_now

__all__ = ["UserMemoryFact", "UserMemory"]


class UserMemoryFact(BaseModel):
    """带来源追溯的长期用户记忆事实。

    证据引用二选一：transcript 消息（``source_message_id``）或产生该
    事实的交互（``source_interaction_id``，规划 Ask 答案落库场景），
    且必须带 ``source_thread_id``；``confidence`` 与 ``version``
    记录提取/更新元数据。不得把交互 id 冒充为消息 id。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    fact_id: str = Field(min_length=1)
    user_id: str = Field(min_length=1)
    content: str = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0, default=0.5)
    version: int = Field(ge=1, default=1)
    source_message_id: str | None = Field(default=None)
    source_interaction_id: str | None = Field(default=None)
    source_thread_id: str | None = Field(default=None)
    created_at: datetime = Field(default_factory=utc_now)

    @property
    def has_provenance(self) -> bool:
        """是否仍持有至少一条证据引用（删除重评估依据）。"""
        return (self.source_thread_id is not None
                and (self.source_message_id is not None
                     or self.source_interaction_id is not None))


@runtime_checkable
class UserMemory(Protocol):
    """长期用户记忆协议（仅 profile/偏好事实，不保存对话原文）。"""

    async def get_facts(self, user_id: str) -> list[UserMemoryFact]:
        """返回用户 profile 事实（内存实现；真实 backend 由后续实现）。"""
        ...  # pragma: no cover

    async def put_fact(self, fact: UserMemoryFact) -> UserMemoryFact:
        """写入一个带 provenance 的 fact。"""
        ...  # pragma: no cover

    async def retract_thread_facts(self, user_id: str, thread_id: str) -> int:
        """回收该用户下 provenance 指向已删除 Thread 的事实，返回删除条数。

        Thread 删除生命周期的一部分：不实现的存储会在删除时被跳过并
        记入删除账本，因此新实现必须提供，否则事实静默残留。
        """
        ...  # pragma: no cover
