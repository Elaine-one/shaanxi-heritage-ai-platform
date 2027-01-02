# -*- coding: utf-8 -*-
"""用户长期记忆值模型（核心契约层）。"""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from .events import utc_now

__all__ = ["UserMemoryFact"]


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
        return bool((self.source_thread_id or "").strip() and (
            (self.source_message_id or "").strip() or (self.source_interaction_id or "").strip()
        ))

    def can_recall_for(self, actor_user_id: str | None) -> bool:
        """来源可访问性由存储层核实，消费方仍须核对主体及来源引用。"""
        return bool(actor_user_id and actor_user_id.strip()
                    and self.user_id == actor_user_id and self.has_provenance)

    def supersedes(self, previous: "UserMemoryFact") -> bool:
        """同一用户与事实键只接受更新的来源。重放同一回答或时间相同均保留原值。"""
        return (
            self.user_id == previous.user_id and self.fact_id == previous.fact_id
            and self.created_at > previous.created_at
            and (not self.source_interaction_id
                 or self.source_interaction_id != previous.source_interaction_id)
        )
