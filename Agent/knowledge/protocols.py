# -*- coding: utf-8 -*-
"""KnowledgeRetrieval 最小协议与 evidence 契约（正式规格 §7.3 / 决策 D-21）。

- 检索结果必须为结构化 ``KnowledgeEvidence``：含 source type、稳定
  heritage identity、provenance、freshness/degradation status 与可审计的
  ranking/fusion 说明；
- 支持 vector-only、graph-only 与 hybrid 三种模式；依赖 outage 时必须产生
  带可用剩余 evidence 的 ``KNOWLEDGE_DEGRADED`` signal，不得伪装为完整
  hybrid 成功；
- conversation retrieval 默认限定 active ``thread_id``，不得做无约束
  user-wide 检索（P-01/D-17）。

本包只定义协议与内存测试实现；真实 Chroma/Neo4j backend 属后续（B07 决定
旧 RAGRetriever 是否作为 backend 适配），不在 B04 连接真实外部服务。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    model_validator,
)

from Agent.core.contracts.protocols import freeze_immutable_value, unfreeze_json

__all__ = [
    "RetrievalMode",
    "EvidenceStatus",
    "KnowledgeEvidence",
    "RetrievalRequest",
    "RetrievalResult",
    "KnowledgeRetrieval",
]


class RetrievalMode(str, Enum):
    """检索模式：vector / graph / hybrid（D-21）。"""

    VECTOR = "vector"
    GRAPH = "graph"
    HYBRID = "hybrid"


class EvidenceStatus(str, Enum):
    """evidence 的 freshness/降级状态。"""

    FRESH = "fresh"
    DEGRADED = "degraded"
    STALE = "stale"


class KnowledgeEvidence(BaseModel):
    """一条可审计的知识检索证据（正式规格 §7.3）。

    必须包含稳定来源与 provenance；``score`` 表达排序语义（越大越相关），
    ``explanation`` 说明 ranking/fusion 依据（可审计，不得凭空声明）。
    ``provenance`` 为递归不可变（复用 core.contracts.freeze_immutable_value）。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_type: str = Field(min_length=1, description="vector / graph / hybrid 来源")
    heritage_id: str | None = Field(
        default=None, description="稳定 heritage identity（D-21 对齐键）"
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


@dataclass(frozen=True)
class RetrievalRequest:
    """一次检索请求。``thread_id`` 用于限定 conversation 检索范围。"""

    query: str = ""
    mode: RetrievalMode = RetrievalMode.HYBRID
    thread_id: str | None = None
    top_k: int = 3
    user_id: str | None = None


@dataclass(frozen=True)
class RetrievalResult:
    """检索结果：有序 evidence + 整体状态（列表字段构造时冻结为 tuple）。

    ``status`` 为 ``degraded`` 表示部分 backend 失败但仍有可用 evidence；
    调用方必须据此处理 ``KNOWLEDGE_DEGRADED`` 信号，不得伪装完整成功。
    """

    evidence: tuple[KnowledgeEvidence, ...] = field(default_factory=tuple)
    status: EvidenceStatus = EvidenceStatus.FRESH
    degraded_backends: tuple[str, ...] = field(default_factory=tuple)
    requested_mode: RetrievalMode = RetrievalMode.HYBRID

    def __post_init__(self) -> None:
        object.__setattr__(self, "evidence", tuple(self.evidence))
        object.__setattr__(self, "degraded_backends", tuple(self.degraded_backends))

    @property
    def is_empty(self) -> bool:
        return not self.evidence


@runtime_checkable
class KnowledgeRetrieval(Protocol):
    """知识检索协议（正式规格 §7.3）。

    实现必须：返回结构化 evidence；backend outage 时返回 ``degraded`` 状态
    并列出失败 backend；conversation 检索仅限 active ``thread_id``。
    """

    async def retrieve(self, request: RetrievalRequest) -> RetrievalResult:
        """执行一次检索；outage 必须降级而非伪造完整成功。"""
        ...  # pragma: no cover
