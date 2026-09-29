# -*- coding: utf-8 -*-
"""新版独立知识语料模型（B07-C5）。

``KnowledgeDocument``/``KnowledgeChunk`` 是 canonical 知识语料的最小稳定
模型，与旧系统 Chroma/记忆数据零关联；metadata 仅承载安全标量（scope、
heritage_id、title 等），经递归冻结（对齐 ``KnowledgeEvidence.provenance``
模式），外部修改不泄漏、任意嵌套不可写。
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_serializer, model_validator

from Agent.core.contracts.protocols import freeze_immutable_value, unfreeze_json

__all__ = ["KnowledgeDocument", "KnowledgeChunk"]


class _FrozenMetadataModel(BaseModel):
    """metadata 递归冻结的公共基类（frozen + extra=forbid）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="安全标量 metadata（scope/heritage_id/title 等）",
    )

    @model_validator(mode="after")
    def _freeze_metadata(self) -> "_FrozenMetadataModel":
        object.__setattr__(self, "metadata", freeze_immutable_value(self.metadata))
        return self

    @field_serializer("metadata", when_used="json")
    def _ser_metadata(self, value: Any) -> Any:
        return unfreeze_json(value)


class KnowledgeDocument(_FrozenMetadataModel):
    """知识文档：导入方切块前的一手语料单元（唯一真相键为 ``doc_id``）。"""

    doc_id: str = Field(min_length=1, description="稳定文档 ID")
    title: str = Field(min_length=1, description="来源标题（evidence provenance 承载）")
    content: str = Field(min_length=1, description="文档正文")


class KnowledgeChunk(_FrozenMetadataModel):
    """知识 chunk：索引与检索单元（``doc_id`` 回指 ``KnowledgeDocument``）。"""

    chunk_id: str = Field(min_length=1, description="稳定 chunk ID")
    doc_id: str = Field(min_length=1, description="所属文档 ID")
    chunk_index: int = Field(ge=0, description="文档内顺序号（可追溯定位）")
    content: str = Field(min_length=1, description="chunk 正文（evidence content 来源）")
