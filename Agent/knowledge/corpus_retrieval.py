# -*- coding: utf-8 -*-
"""Published-corpus retrieval: scoped lexical/vector recall, fusion and evidence.

VECTOR denotes the corpus backend in the public protocol; HYBRID denotes corpus
plus graph, not lexical/vector fusion. Errors propagate to the Harness boundary.
"""

from __future__ import annotations

import asyncio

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
from Agent.knowledge.vector_index import ChunkHit, VectorKnowledgeIndex

__all__ = ["DEFAULT_ALLOWED_SCOPES", "CorpusKnowledgeRetriever"]

#: 默认可见 scope；语料未标注 scope 时同样不可见（fail-closed）。
DEFAULT_ALLOWED_SCOPES: frozenset[str] = frozenset({"public"})


class CorpusKnowledgeRetriever:
    """Fuse public text evidence using deterministic ranks and bounded diversity.

    Relevance thresholds are calibrated for the local BGE corpus; callers can
    supply different thresholds when evaluating another embedding model.
    """

    production_knowledge_retrieval = True

    def __init__(
        self,
        *,
        embedding_provider: EmbeddingProvider,
        index: VectorKnowledgeIndex,
        allowed_scopes: frozenset[str] | None = None,
        min_semantic_score: float = 0.78,
        min_lexical_score: float = 0.25,
    ) -> None:
        self._embedding = embedding_provider
        self._index = index
        self._allowed_scopes = (
            allowed_scopes if allowed_scopes is not None else DEFAULT_ALLOWED_SCOPES
        )
        if not self._allowed_scopes:
            raise ValueError("allowed_scopes 不得为空集")
        if not 0 <= min_semantic_score <= 1 or not 0 <= min_lexical_score <= 1:
            raise ValueError("相关性阈值必须在 0 到 1 之间")
        self._min_semantic_score = min_semantic_score
        self._min_lexical_score = min_lexical_score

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
        if request.top_k < 1:
            raise ValueError(f"top_k 必须为正整数: {request.top_k}")
        vector = await self._embedding.embed_query(query)
        hits = await self._rank(query, vector, request.top_k)
        if not hits:
            return RetrievalResult(
                evidence=(), status=EvidenceStatus.FRESH,
                requested_mode=request.mode, no_match=True)
        evidence: list[KnowledgeEvidence] = []
        for hit in hits:
            scope = hit.chunk.metadata.get("scope")
            heritage_id = hit.chunk.metadata.get("heritage_id") or None
            title = hit.chunk.metadata.get("title")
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
                        f"lexical/vector reciprocal-rank score={hit.score:.6f}; "
                        f"chunk={hit.chunk.chunk_id}"
                    ),
                )
            )
        return RetrievalResult(
            evidence=evidence,
            status=EvidenceStatus.FRESH,
            requested_mode=request.mode,
            no_match=False,
        )

    async def _rank(self, query, vector, top_k):
        candidate_count = min(64, max(16, top_k * 8))
        dense, lexical = await asyncio.gather(
            self._index.query(vector, top_k=candidate_count, allowed_scopes=self._allowed_scopes),
            self._index.lexical_query(query, top_k=candidate_count, allowed_scopes=self._allowed_scopes),
        )
        def visible(hit):
            metadata = hit.chunk.metadata
            return (metadata.get("scope") in self._allowed_scopes
                    and (metadata.get("heritage_id") is None or isinstance(metadata["heritage_id"], str))
                    and (metadata.get("title") is None or isinstance(metadata["title"], str)))

        dense = [hit for hit in dense if visible(hit)]
        lexical = [hit for hit in lexical if visible(hit)]
        # 查询含 3 字以上中文主体名时，只接受覆盖完整主体名的文档：
        # 语料没有任何文档覆盖主体名 → 语义近邻只是同类别/同地区的别的项目
        # （例如查“陕北说书”却返回“洛南静板书/秦腔”），按 no_match 处理；
        # 有覆盖主体名的文档时，也不把 dense-only 的其他项目混进证据。
        from .lexical import primary_subject_fragments
        if primary_subject_fragments(query):
            if not lexical:
                return []
            allowed_docs = {hit.chunk.doc_id for hit in lexical}
            dense = [hit for hit in dense if hit.chunk.doc_id in allowed_docs]
        semantic_scores = {hit.chunk.chunk_id: hit.score for hit in dense}
        lexical_scores = {hit.chunk.chunk_id: hit.score for hit in lexical}
        ranks, chunks = {}, {}
        for weight, hits in ((1, dense), (2, lexical)):
            for rank, hit in enumerate(hits, 1):
                key = hit.chunk.chunk_id
                chunks[key] = hit.chunk
                ranks[key] = ranks.get(key, 0) + weight / (60 + rank)
        eligible = [ChunkHit(chunks[key], score) for key, score in ranks.items()
                    if semantic_scores.get(key, 0) >= self._min_semantic_score
                    or lexical_scores.get(key, 0) >= self._min_lexical_score]
        eligible.sort(key=lambda hit: (-hit.score, hit.chunk.chunk_id))
        selected, deferred, counts, seen = [], [], {}, set()
        for hit in eligible:
            if hit.chunk.content in seen:
                continue
            seen.add(hit.chunk.content)
            doc = hit.chunk.doc_id
            counts[doc] = counts.get(doc, 0) + 1
            (selected if counts[doc] <= 2 else deferred).append(hit)
        return sorted((selected[:top_k] + deferred[:max(0, top_k - len(selected))]),
                      key=lambda hit: (-hit.score, hit.chunk.chunk_id))
