# -*- coding: utf-8 -*-
"""KnowledgeRetrieval 最小协议；证据值模型位于 core.contracts.evidence。"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol, runtime_checkable

from Agent.core.contracts.evidence import EvidenceStatus, KnowledgeEvidence

# 契约注记：EvidenceStatus.DEGRADED/STALE 与
# RetrievalResult.degraded_backends 在当前生产恒不产生——生产检索器恒
# FRESH，单后端故障 fail-closed（KNOWLEDGE_DEGRADED，见
# runtime.session.context_binding 三态语义）。字段仅为测试替身与后续
# 演进保留，不承诺"部分降级"语义。

__all__ = [
    "RetrievalMode",
    "EvidenceStatus",
    "KnowledgeEvidence",
    "RetrievalRequest",
    "RetrievalResult",
    "KnowledgeRetrieval",
]


class RetrievalMode(str, Enum):
    """检索模式。生产唯一实现是 VECTOR（已发布语料后端）。

    GRAPH/HYBRID 是未实现的占位枚举：生产检索器（CorpusKnowledgeRetriever）
    拒绝非 VECTOR 模式；不存在"语料+图谱融合检索"，图谱事实由独立工具
    ``query_heritage_graph`` 提供。
    """

    VECTOR = "vector"
    GRAPH = "graph"
    HYBRID = "hybrid"


@dataclass(frozen=True)
class RetrievalRequest:
    """一次检索请求。``thread_id`` 用于限定 conversation 检索范围。"""

    query: str = ""
    mode: RetrievalMode = RetrievalMode.VECTOR
    thread_id: str | None = None
    top_k: int = 3
    user_id: str | None = None


@dataclass(frozen=True)
class RetrievalResult:
    """检索结果：有序 evidence + 整体状态（列表字段构造时冻结为 tuple）。"""

    evidence: tuple[KnowledgeEvidence, ...] = field(default_factory=tuple)
    status: EvidenceStatus = EvidenceStatus.FRESH
    #: 降级 backend 名单：生产恒空（生产检索器恒 FRESH，故障 fail-closed）；
    #: 仅供测试替身构造 degraded 场景，见模块头契约注记。
    degraded_backends: tuple[str, ...] = field(default_factory=tuple)
    requested_mode: RetrievalMode = RetrievalMode.VECTOR
    no_match: bool = False
    #: matched/no_match 为生产基线；generic 仅治理目录启用时产生；
    #: partial/ambiguous（含 missing/ambiguous_subjects 反馈）仅治理目录
    #: 启用时产生。由已发布快照装配的检索器包含项目名与别名目录。
    match_status: str = "matched"
    matched_subjects: tuple[str, ...] = ()
    missing_subjects: tuple[str, ...] = ()
    ambiguous_subjects: tuple[str, ...] = ()
    feedback: str = ""
    #: 仅用于共享别名的并列说明。按目录列出全部候选，不能因本次只查到一方而缩小。
    alternative_project_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "evidence", tuple(self.evidence))
        object.__setattr__(self, "degraded_backends", tuple(self.degraded_backends))
        object.__setattr__(self, "matched_subjects", tuple(self.matched_subjects))
        object.__setattr__(self, "missing_subjects", tuple(self.missing_subjects))
        object.__setattr__(self, "ambiguous_subjects", tuple(self.ambiguous_subjects))
        object.__setattr__(self, "alternative_project_ids", tuple(self.alternative_project_ids))

    @property
    def is_empty(self) -> bool:
        return not self.evidence


@runtime_checkable
class KnowledgeRetrieval(Protocol):
    """知识检索协议。

    实现必须：返回结构化 evidence；conversation 检索仅限 active
    ``thread_id``。``degraded`` 状态与 ``degraded_backends`` 是协议保留位：
    当前生产实现恒 FRESH、单后端故障 fail-closed（异常归一化为
    ``KNOWLEDGE_DEGRADED``），只有测试替身构造降级场景。
    """

    async def retrieve(self, request: RetrievalRequest) -> RetrievalResult:
        """执行一次检索；outage 必须降级而非伪造完整成功。"""
        ...  # pragma: no cover
