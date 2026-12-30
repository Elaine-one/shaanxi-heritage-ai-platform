# -*- coding: utf-8 -*-
"""Published Chroma collections with scoped reads and explicit import creation.

Normal construction only opens an existing index. Operator ingestion opts in to
creation. The retired legacy store is excluded from both paths.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from threading import Lock
from typing import Sequence

from Agent.knowledge.retrieval.lexical import LexicalCorpus

from Agent.knowledge.models import KnowledgeChunk
from Agent.knowledge.indexes.vector_index import ChunkHit

__all__ = ["LEGACY_CHROMA_DIR", "assert_chroma_isolated", "ChromaVectorIndex"]

#: Agent 包根锚点：本文件位于 ``Agent/knowledge/indexes/`` 下，
#: ``parents[2]`` 即 ``Agent/``。目录迁移时须同步核对该深度——
#: test_chroma_legacy_isolation 以独立锚比对兜底（不引用本常量）。
_AGENT_ROOT = Path(__file__).resolve().parents[2]

#: 旧版 Chroma 的保留路径。即使旧库已迁出，也禁止在这里新建索引。
LEGACY_CHROMA_DIR = _AGENT_ROOT / "data" / "legacy" / "chromadb"


def assert_chroma_isolated(resolved: Path) -> None:
    """fail-closed：新路径不得等于或位于旧系统 Chroma 目录内。

    所有建立 Chroma 客户端或执行任何业务状态变更的入口（含运维脚本
    的直接访问）都必须在任何客户端建立之前调用本函数。
    """
    legacy = LEGACY_CHROMA_DIR
    if resolved == legacy or legacy in resolved.parents:
        raise ValueError(
            "新版知识库持久化路径不得等于或位于旧系统 Chroma 目录内"
        )


def _to_chroma_metadata(chunk: KnowledgeChunk) -> dict[str, str | int | float | bool]:
    """chunk.metadata → Chroma metadata（仅标量；None 丢弃；doc 字段冗余入存）。"""
    from Agent.core.contracts.protocols import unfreeze_json

    payload: dict[str, str | int | float | bool] = {}
    for key, value in dict(unfreeze_json(chunk.metadata)).items():
        if value is None:
            continue
        if isinstance(value, (str, int, float, bool)):
            payload[key] = value
        else:
            raise ValueError(f"chunk metadata 仅支持标量值: {key}")
    payload["doc_id"] = chunk.doc_id
    payload["chunk_index"] = chunk.chunk_index
    return payload


def _chunk_from_storage(
    chunk_id: str, document: str, metadata: dict[str, object] | None
) -> KnowledgeChunk:
    """从 Chroma 存储行还原 KnowledgeChunk（doc 级字段冗余存于 metadata）。"""
    payload = dict(metadata or {})
    raw_index = payload.pop("chunk_index", None)
    raw_doc_id = payload.pop("doc_id", None)
    if not isinstance(raw_doc_id, str) or not raw_doc_id:
        raise ValueError("索引记录缺失 doc_id，无法还原 chunk")
    try:
        chunk_index = int(raw_index)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError("索引记录 chunk_index 非法，无法还原 chunk") from exc
    return KnowledgeChunk(
        chunk_id=chunk_id,
        doc_id=raw_doc_id,
        chunk_index=chunk_index,
        content=document,
        metadata=payload,
    )


class ChromaVectorIndex:
    """Chroma 持久化向量索引（新版独立 collection；cosine 空间）。

    约定与 ``InMemoryVectorIndex`` 一致：重复 chunk_id 显式失败（写入前预检）；
    ``query`` 结果按 score 降序、同分按 chunk_id 升序；score <= 0 不构成命中。
    """

    def __init__(self, *, persist_dir: str | Path, collection: str, create: bool = False) -> None:
        import chromadb
        from chromadb.config import Settings

        resolved = Path(persist_dir).expanduser().resolve()
        assert_chroma_isolated(resolved)
        if not isinstance(collection, str) or not collection.strip():
            raise ValueError("collection 名称不得为空")
        if not create and not (resolved / "chroma.sqlite3").is_file():
            raise ValueError("知识索引不存在；请先显式导入并发布语料")
        self._cache_lock = Lock()
        self._lexical: dict[frozenset[str], LexicalCorpus] = {}
        self._persist_dir = resolved
        self._collection_name = collection.strip()
        self._client = chromadb.PersistentClient(
            path=str(resolved),
            settings=Settings(anonymized_telemetry=False, allow_reset=False),
        )
        if create:
            self._collection = self._client.get_or_create_collection(
                name=self._collection_name, metadata={"hnsw:space": "cosine"}
            )
        else:
            self._collection = self._client.get_collection(name=self._collection_name)

    @property
    def persist_dir(self) -> Path:
        return self._persist_dir

    @property
    def collection_name(self) -> str:
        return self._collection_name

    async def add(
        self, chunks: Sequence[KnowledgeChunk], vectors: Sequence[Sequence[float]]
    ) -> None:
        if len(chunks) != len(vectors):
            raise ValueError("chunks 与 vectors 数量必须一致")
        if not chunks:
            return
        ids = [chunk.chunk_id for chunk in chunks]
        if len(set(ids)) != len(ids):
            raise ValueError("chunks 内部存在重复 chunk_id")
        existing = self._collection.get(ids=ids).get("ids", [])
        if existing:
            raise ValueError("索引中已存在同名 chunk_id，拒绝覆盖写入")
        self._collection.add(
            ids=ids,
            documents=[chunk.content for chunk in chunks],
            metadatas=[_to_chroma_metadata(chunk) for chunk in chunks],
            embeddings=[list(vector) for vector in vectors],
        )

        with self._cache_lock:
            self._lexical.clear()

    async def count(self) -> int:
        """索引当前 chunk 总数（零写入只读操作；评估/重建对账）。"""
        return int(self._collection.count())

    async def query(self, vector: Sequence[float], top_k: int, *, allowed_scopes=None) -> list[ChunkHit]:
        if top_k < 1:
            raise ValueError("top_k 必须为正整数")
        if allowed_scopes is not None and not allowed_scopes:
            return []
        total = int(self._collection.count())
        if total == 0:
            return []
        result = await asyncio.to_thread(self._collection.query,
            query_embeddings=[list(vector)],
            n_results=min(top_k, total),
            include=["documents", "metadatas", "distances"],
            **({"where": {"scope": {"$in": sorted(allowed_scopes)}}} if allowed_scopes else {}),
        )
        hits: list[ChunkHit] = []
        ids = result["ids"][0]
        documents = result["documents"][0]
        metadatas = result["metadatas"][0]
        distances = result["distances"][0]
        for chunk_id, document, metadata, distance in zip(
            ids, documents, metadatas, distances
        ):
            score = 1.0 - float(distance)  # cosine 距离 ∈ [0, 2] → 相似度
            if score <= 0.0:
                continue
            chunk = _chunk_from_storage(str(chunk_id), str(document), metadata)
            hits.append(ChunkHit(chunk=chunk, score=score))
        hits.sort(key=lambda hit: (-hit.score, hit.chunk.chunk_id))
        return hits[:top_k]

    def _corpus(self, allowed_scopes) -> LexicalCorpus:
        # 发布版本使用独立 collection。权限集合进入缓存键，写入后失效。
        scopes = frozenset(allowed_scopes)
        with self._cache_lock:
            if scopes not in self._lexical:
                data = self._collection.get(where={"scope": {"$in": sorted(scopes)}},
                                            include=["documents", "metadatas"])
                chunks = (_chunk_from_storage(key, text, metadata) for key, text, metadata
                          in zip(data["ids"], data["documents"], data["metadatas"], strict=True))
                self._lexical[scopes] = LexicalCorpus(chunks, scopes)
            return self._lexical[scopes]

    async def lexical_query(self, query: str, top_k: int, *, allowed_scopes) -> list[ChunkHit]:
        if not allowed_scopes:
            return []
        return await asyncio.to_thread(lambda: self._corpus(allowed_scopes).search(query, top_k))

    async def bound_chunks(self, project_ids, doc_ids, *, allowed_scopes) -> list[KnowledgeChunk]:
        if not allowed_scopes:
            return []
        return await asyncio.to_thread(
            lambda: self._corpus(allowed_scopes).bound_chunks(project_ids, doc_ids)
        )
