# -*- coding: utf-8 -*-
"""KnowledgeRetrieval 最小协议；证据值模型位于 core.contracts.evidence。"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol, runtime_checkable

from Agent.core.contracts.evidence import EvidenceStatus, KnowledgeEvidence

__all__ = [
    "RetrievalMode",
    "EvidenceStatus",
    "KnowledgeEvidence",
    "RetrievalRequest",
    "RetrievalResult",
    "KnowledgeRetrieval",
]


class RetrievalMode(str, Enum):
    """检索模式：vector / graph / hybrid。"""

    VECTOR = "vector"
    GRAPH = "graph"
    HYBRID = "hybrid"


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
    """检索结果：有序 evidence + 整体状态（列表字段构造时冻结为 tuple）。"""

    evidence: tuple[KnowledgeEvidence, ...] = field(default_factory=tuple)
    status: EvidenceStatus = EvidenceStatus.FRESH
    degraded_backends: tuple[str, ...] = field(default_factory=tuple)
    requested_mode: RetrievalMode = RetrievalMode.HYBRID
    no_match: bool = False
    match_status: str = "matched"
    matched_subjects: tuple[str, ...] = ()
    missing_subjects: tuple[str, ...] = ()
    ambiguous_subjects: tuple[str, ...] = ()
    feedback: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "evidence", tuple(self.evidence))
        object.__setattr__(self, "degraded_backends", tuple(self.degraded_backends))
        object.__setattr__(self, "matched_subjects", tuple(self.matched_subjects))
        object.__setattr__(self, "missing_subjects", tuple(self.missing_subjects))
        object.__setattr__(self, "ambiguous_subjects", tuple(self.ambiguous_subjects))

    @property
    def is_empty(self) -> bool:
        return not self.evidence


@runtime_checkable
class KnowledgeRetrieval(Protocol):
    """知识检索协议。

    实现必须：返回结构化 evidence；backend outage 时返回 ``degraded`` 状态
    并列出失败 backend；conversation 检索仅限 active ``thread_id``。
    """

    async def retrieve(self, request: RetrievalRequest) -> RetrievalResult:
        """执行一次检索；outage 必须降级而非伪造完整成功。"""
        ...  # pragma: no cover
