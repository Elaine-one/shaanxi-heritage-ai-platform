# -*- coding: utf-8 -*-
"""向量索引协议与内存实现。

``VectorKnowledgeIndex`` 是知识 chunk 向量索引的显式协议（add/query）；
``InMemoryVectorIndex`` 为内存实现（余弦相似度、确定性排序），面向事件
循环内使用（非线程安全）。Chroma 持久化实现见 chroma_index.py。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, Sequence, runtime_checkable

from Agent.knowledge.models import KnowledgeChunk

__all__ = ["ChunkHit", "VectorKnowledgeIndex", "InMemoryVectorIndex"]


@dataclass(frozen=True)
class ChunkHit:
    """一次索引命中：chunk 与相似度分数（越大越相关；score <= 0 不构成命中）。"""

    chunk: KnowledgeChunk
    score: float


@runtime_checkable
class VectorKnowledgeIndex(Protocol):
    """知识 chunk 向量索引协议。

    实现约定：``query`` 结果按 score 降序、同分按 chunk_id 升序（确定性）；
    重复 chunk_id 写入必须显式失败，不得静默覆盖伪装成功；
    ``count`` 返回索引当前 chunk 总数（评估对账与重建提交复核）。
    """

    async def add(
        self, chunks: Sequence[KnowledgeChunk], vectors: Sequence[Sequence[float]]
    ) -> None:
        """写入 chunk 与其一一对应的向量。"""
        ...  # pragma: no cover

    async def query(self, vector: Sequence[float], top_k: int, *, allowed_scopes=None) -> list[ChunkHit]:
        """按相似度返回至多 top_k 个命中（score <= 0 的项不算命中）。"""
        ...  # pragma: no cover

    async def lexical_query(self, query: str, top_k: int, *, allowed_scopes) -> list[ChunkHit]:
        """Return lexical candidates after applying the same scope boundary."""
        ...  # pragma: no cover

    async def count(self) -> int:
        """返回索引当前 chunk 总数（零写入只读操作）。"""
        ...  # pragma: no cover


class InMemoryVectorIndex:
    """canonical 内存向量索引（余弦相似度）。

    - 内部为 chunk_id → (chunk, vector) 精确字典；add 与 query 同事件循环内
      串行执行，无并发写；
    - add：空序列直接返回；chunks/vectors 数量不一致、维度与存量不一致或
      重复 chunk_id → ``ValueError``；
    - query：top_k < 1 或查询向量维度与索引不一致 → ``ValueError``；
      零查询向量不产生命中；
    - 结果确定：score 降序、同分按 chunk_id 升序。
    """

    def __init__(self) -> None:
        self._entries: dict[str, tuple[KnowledgeChunk, list[float]]] = {}

    async def add(
        self, chunks: Sequence[KnowledgeChunk], vectors: Sequence[Sequence[float]]
    ) -> None:
        if len(chunks) != len(vectors):
            raise ValueError("chunks 与 vectors 数量必须一致")
        if not chunks:
            return
        seen: set[str] = set()
        for chunk in chunks:
            if chunk.chunk_id in self._entries or chunk.chunk_id in seen:
                raise ValueError(f"重复 chunk_id，拒绝覆盖写入: {chunk.chunk_id}")
            seen.add(chunk.chunk_id)
        vector_lists = [list(vector) for vector in vectors]
        dims = {len(vector) for vector in vector_lists}
        if len(dims) != 1:
            raise ValueError("各向量维度必须一致")
        stored_dim = self._entry_dim()
        (dim,) = dims
        if stored_dim is not None and stored_dim != dim:
            raise ValueError("向量维度与索引存量维度不一致")
        for chunk, vector in zip(chunks, vector_lists):
            self._entries[chunk.chunk_id] = (chunk, vector)

    async def query(self, vector: Sequence[float], top_k: int, *, allowed_scopes=None) -> list[ChunkHit]:
        if top_k < 1:
            raise ValueError("top_k 必须为正整数")
        if not self._entries:
            return []
        query_vector = list(vector)
        dim = self._entry_dim()
        if dim is not None and len(query_vector) != dim:
            raise ValueError("查询向量维度与索引不一致")
        scored = [
            (chunk, _cosine(query_vector, stored))
            for chunk, stored in self._entries.values()
            if allowed_scopes is None or chunk.metadata.get("scope") in allowed_scopes
        ]
        hits = [ChunkHit(chunk=chunk, score=score) for chunk, score in scored if score > 0.0]
        hits.sort(key=lambda hit: (-hit.score, hit.chunk.chunk_id))
        return hits[:top_k]

    async def lexical_query(self, query: str, top_k: int, *, allowed_scopes) -> list[ChunkHit]:
        from Agent.knowledge.retrieval.lexical import lexical_hits
        return lexical_hits((chunk for chunk, _ in self._entries.values()), query, top_k, allowed_scopes)

    async def bound_chunks(self, project_ids, doc_ids, *, allowed_scopes) -> list[KnowledgeChunk]:
        return [chunk for chunk, _ in self._entries.values()
                if chunk.metadata.get("scope") in allowed_scopes
                and (chunk.doc_id in doc_ids or chunk.metadata.get("heritage_id") in project_ids)]

    async def count(self) -> int:
        """索引当前 chunk 总数（零写入只读操作；评估/重建对账）。"""
        return len(self._entries)

    def _entry_dim(self) -> int | None:
        """存量向量维度（空索引返回 None）。"""
        for _, stored in self._entries.values():
            return len(stored)
        return None


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """余弦相似度；任一为零向量时返回 0.0（浮点误差 clamp 到 [-1, 1]）。"""
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = sum(x * x for x in a) ** 0.5
    norm_b = sum(y * y for y in b) ** 0.5
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return max(-1.0, min(1.0, dot / (norm_a * norm_b)))
