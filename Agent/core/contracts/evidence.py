# -*- coding: utf-8 -*-
"""知识检索证据值模型（核心契约层）。"""
from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_serializer, model_validator

from .immutable import freeze_immutable_value, unfreeze_json

__all__ = ["EvidenceStatus", "KnowledgeEvidence"]


class EvidenceStatus(str, Enum):
    """evidence 的 freshness/降级状态。"""

    FRESH = "fresh"
    DEGRADED = "degraded"
    STALE = "stale"


class KnowledgeEvidence(BaseModel):
    """一条可审计的知识检索证据。

    必须包含稳定来源与 provenance；``score`` 表达排序语义（越大越相关），
    ``explanation`` 说明 ranking/fusion 依据（可审计，不得凭空声明）。
    ``provenance`` 为递归不可变（复用 core.contracts.freeze_immutable_value）。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_type: str = Field(min_length=1, description="vector / graph / hybrid 来源")
    heritage_id: str | None = Field(
        default=None, description="稳定 heritage identity（对齐键）"
    )
    content: str = Field(min_length=1, description="证据内容（可展示/引用）")
    provenance: dict[str, Any] = Field(
        default_factory=dict, description="来源引用（如 collection/segment/key）"
    )
    score: float = Field(ge=0.0, description="排序分数（越大越相关）")
    status: EvidenceStatus = Field(default=EvidenceStatus.FRESH)
    explanation: str = Field(
        default="", description="ranking/fusion 依据（可审计）"
    )

    @model_validator(mode="after")
    def _freeze_provenance(self) -> "KnowledgeEvidence":
        object.__setattr__(
            self, "provenance",
            freeze_immutable_value(self.provenance),
        )
        return self

    @field_serializer("provenance", when_used="json")
    def _ser_provenance(self, value: Any) -> Any:
        return unfreeze_json(value)
