# -*- coding: utf-8 -*-
"""canonical 语料知识检索器（B07-C5）。

``CorpusKnowledgeRetriever`` 实现 B04 ``KnowledgeRetrieval`` 协议：查询
向量化 → 索引查询 → scope 过滤（fail-closed：未标注/未授权 scope 一律
不可见）→ ``KnowledgeEvidence`` 构造。仅面向新版独立语料（vector-only，
请求其他模式显式拒绝，不伪装 hybrid 成功）；本层不吞异常、不伪造结果，
异常由 Harness 接线层按正式规格 §7.3 失败三态统一处理。
"""

from __future__ import annotations

from Agent.knowledge.capability import (
    PRODUCTION_EMBEDDING_MARKER,
    has_production_marker,
)
from Agent.knowledge.embeddings import EmbeddingProvider
from Agent.knowledge.protocols import (
    EvidenceStatus,
    KnowledgeEvidence,
    RetrievalMode,
    RetrievalRequest,
    RetrievalResult,
)
from Agent.knowledge.vector_index import VectorKnowledgeIndex

__all__ = ["DEFAULT_ALLOWED_SCOPES", "CorpusKnowledgeRetriever"]

#: 默认可见 scope；语料未标注 scope 时同样不可见（fail-closed）。
DEFAULT_ALLOWED_SCOPES: frozenset[str] = frozenset({"public"})


class CorpusKnowledgeRetriever:
    """新版独立语料检索器（vector-only）。

    - ``allowed_scopes``：可见 scope 白名单（默认 ``{"public"}``）；空集视为
      配置错误（构造期拒绝）；
    - ``retrieve``：空查询返回诚实空结果（不调用嵌入/索引）；命中 chunk 的
      scope 未标注或不在白名单 → 直接排除；metadata 非法（非字符串
      heritage_id/title、嵌入/索引异常）向上传播，由接线层统一 fail-closed。

    生产可用性声明（B07-C5.1）：检索结构本身为生产实现（声明
    ``production_knowledge_retrieval = True``），但其语义性完全取决于注入的
    embedding provider——``production_semantic_embedding`` 透传注入 provider
    的声明；测试替身 provider 构造的检索器同样不得进入生产装配
    （``Agent.knowledge.capability`` 双重声明校验）。
    """

    #: 生产级知识检索结构声明（capability 校验依据；语义性另见
    #: ``production_semantic_embedding``）。
    production_knowledge_retrieval = True

    def __init__(
        self,
        *,
        embedding_provider: EmbeddingProvider,
        index: VectorKnowledgeIndex,
        allowed_scopes: frozenset[str] | None = None,
    ) -> None:
        self._embedding = embedding_provider
        self._index = index
        self._allowed_scopes = (
            allowed_scopes if allowed_scopes is not None else DEFAULT_ALLOWED_SCOPES
        )
        if not self._allowed_scopes:
            raise ValueError("allowed_scopes 不得为空集")

    @property
    def production_semantic_embedding(self) -> bool:
        """透传注入 provider 的生产语义嵌入声明（capability 校验依据）。"""
        return has_production_marker(self._embedding, PRODUCTION_EMBEDDING_MARKER)

    async def retrieve(self, request: RetrievalRequest) -> RetrievalResult:
        if request.mode != RetrievalMode.VECTOR:
            raise ValueError("CorpusKnowledgeRetriever 仅支持 vector 检索模式")
        query = request.query.strip()
        if not query:
            return RetrievalResult(
                evidence=(),
                status=EvidenceStatus.FRESH,
                requested_mode=request.mode,
            )
        vector = await self._embedding.embed_query(query)
        if request.top_k < 1:
            raise ValueError(f"top_k 必须为正整数: {request.top_k}")
        hits = await self._index.query(vector, top_k=request.top_k)
        evidence: list[KnowledgeEvidence] = []
        for hit in hits:
            scope = hit.chunk.metadata.get("scope")
            if not isinstance(scope, str) or scope not in self._allowed_scopes:
                continue  # fail-closed：未标注/未授权 scope 的 chunk 不可见
            heritage_id = hit.chunk.metadata.get("heritage_id")
            if heritage_id is not None and not isinstance(heritage_id, str):
                continue  # 非法 metadata：宁缺毋错，该 chunk 不构成 evidence
            if heritage_id == "":
                heritage_id = None
            title = hit.chunk.metadata.get("title")
            if title is not None and not isinstance(title, str):
                continue
            provenance: dict[str, object] = {
                "doc_id": hit.chunk.doc_id,
                "chunk_id": hit.chunk.chunk_id,
                "chunk_index": hit.chunk.chunk_index,
                "scope": scope,
            }
            if title:
                provenance["title"] = title
            if heritage_id is not None:
                provenance["heritage_id"] = heritage_id
            evidence.append(
                KnowledgeEvidence(
                    source_type="vector",
                    heritage_id=heritage_id,
                    content=hit.chunk.content,
                    provenance=provenance,
                    score=hit.score,
                    status=EvidenceStatus.FRESH,
                    explanation=(
                        f"vector similarity score={hit.score:.6f}; "
                        f"chunk={hit.chunk.chunk_id}"
                    ),
                )
            )
        return RetrievalResult(
            evidence=evidence,
            status=EvidenceStatus.FRESH,
            requested_mode=request.mode,
        )
