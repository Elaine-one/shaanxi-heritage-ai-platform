# -*- coding: utf-8 -*-
"""knowledge 层契约测试（语料模型/嵌入/索引/检索器/配置）。

锁定事实：
- 语料模型 frozen、extra=forbid、metadata 递归冻结（外部修改不泄漏、
 非法值构造期拒绝）；
- ``HashingEmbeddingProvider`` 确定性可复现、空文本零向量；它是测试替身，
 不具备语义检索能力（本测试集不接入真实语义嵌入模型）；
- ``InMemoryVectorIndex`` 确定性排序（score 降序、同分 chunk_id 升序）、
 重复 chunk_id 显式失败、维度/top_k fail-closed、零向量无命中、
 score <= 0 不构成命中；
- ``ChromaVectorIndex``（仅测试临时目录实例化）：路径等于或位于旧系统
 Chroma 目录内 → 构造期 fail-closed；roundtrip 与重建可读；
- ``CorpusKnowledgeRetriever``：scope fail-closed（未标注/未授权一律
 不可见）、非法 metadata 排除、非 VECTOR 模式显式拒绝、空查询诚实空、
 evidence 携带稳定 ID/来源/可追溯定位/分数/解释；
- ``AGENT_KB_*`` 配置 fail-closed：三键全缺 → None；任一出现必须
 齐备合法；backend 仅 ``chroma``；工厂缺 embedding provider 拒绝装配；
- 生产装配边界：工厂只接受显式声明生产级语义嵌入能力的
 provider——hashing 测试替身或未标记实现均拒绝，且拒绝时零持久化
 副作用（不创建 Chroma client/collection/目录）。

全部使用内存实现与测试临时目录，不触碰旧系统 Chroma、不访问网络。
"""

from __future__ import annotations

import pytest

from Agent.knowledge import (
    DEFAULT_ALLOWED_SCOPES,
    PRODUCTION_EMBEDDING_MARKER,
    ChunkHit,
    ChromaVectorIndex,
    CorpusKnowledgeRetriever,
    EmbeddingProvider,
    HashingEmbeddingProvider,
    InMemoryKnowledgeRetrieval,
    InMemoryVectorIndex,
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeRetrieval,
    KnowledgeBaseConfig,
    LEGACY_CHROMA_DIR,
    RetrievalMode,
    RetrievalRequest,
    build_knowledge_retrieval_from_env,
    has_production_marker,
    load_knowledge_base_config,
    require_production_embedding_provider,
    require_production_knowledge_retrieval,
)
from Agent.knowledge.indexes.vector_index import _cosine
from Agent.knowledge.retrieval.entity_catalog import EntityCatalog, EntityEntry

pytestmark = pytest.mark.asyncio


def _chunk(chunk_id: str, content: str, *, scope="public", doc_id="d1",
           chunk_index=0, **extra_metadata):
    metadata = {"scope": scope, "title": "皮影戏", **extra_metadata}
    return KnowledgeChunk(
        chunk_id=chunk_id, doc_id=doc_id, chunk_index=chunk_index,
        content=content, metadata=metadata,
    )


async def _seed_index(index, embedding, chunks):
    vectors = [await embedding.embed_query(c.content) for c in chunks]
    await index.add(chunks, vectors)
    return vectors


# ── 语料模型 ────────────────────────────────────────────────────────────


class TestKnowledgeModels:
    def test_document_frozen_and_metadata_immutable(self):
        doc = KnowledgeDocument(
            doc_id="d1", title="皮影戏", content="皮影戏是国家级非遗。",
            metadata={"scope": "public", "heritage_id": "h-1"},
        )
        with pytest.raises(Exception):
            doc.doc_id = "x"  # type: ignore[misc]
        with pytest.raises(TypeError):
            doc.metadata["scope"] = "internal"  # type: ignore[index]
        source = {"scope": "public"}
        chunk = KnowledgeChunk(
            chunk_id="c1", doc_id="d1", chunk_index=0, content="x",
            metadata=source,
        )
        source["scope"] = "internal"  # 外部修改不泄漏
        assert chunk.metadata["scope"] == "public"

    def test_non_scalar_metadata_rejected(self):
        with pytest.raises(Exception):
            KnowledgeChunk(
                chunk_id="c2", doc_id="d1", chunk_index=0, content="x",
                metadata={"bad": object()},
            )

    def test_extra_fields_forbidden(self):
        with pytest.raises(Exception):
            KnowledgeDocument(
                doc_id="d1", title="t", content="c", secret="x",
            )

    def test_min_shape_constraints(self):
        with pytest.raises(Exception):
            KnowledgeDocument(doc_id="", title="t", content="c")
        with pytest.raises(Exception):
            KnowledgeChunk(chunk_id="c", doc_id="d", chunk_index=-1, content="x")


# ── 嵌入 ────────────────────────────────────────────────────────────────


class TestHashingEmbedding:
    async def test_deterministic_and_same_dim(self):
        emb = HashingEmbeddingProvider()
        a1 = await emb.embed_query("皮影戏的起源与流派")
        a2 = await emb.embed_query("皮影戏的起源与流派")
        assert a1 == a2
        assert len(a1) == emb.dim == 256
        docs = await emb.embed_documents(["x", "y"])
        assert len(docs) == 2 and all(len(v) == 256 for v in docs)

    async def test_empty_text_zero_vector(self):
        emb = HashingEmbeddingProvider()
        v = await emb.embed_query("   ")
        assert all(x == 0.0 for x in v)

    async def test_normalized(self):
        emb = HashingEmbeddingProvider()
        v = await emb.embed_query("华阴老腔")
        norm = sum(x * x for x in v) ** 0.5
        assert norm == pytest.approx(1.0)

    async def test_dim_must_be_positive(self):
        with pytest.raises(ValueError):
            HashingEmbeddingProvider(dim=0)

    async def test_satisfies_protocol(self):
        assert isinstance(HashingEmbeddingProvider(), EmbeddingProvider)


# ── 内存向量索引 ────────────────────────────────────────────────────────


class TestInMemoryVectorIndex:
    async def test_query_ordering_and_topk(self):
        emb = HashingEmbeddingProvider()
        index = InMemoryVectorIndex()
        chunks = [
            _chunk("c-a", "皮影戏表演艺术", chunk_index=0),
            _chunk("c-b", "社火脸谱艺术", chunk_index=1),
            _chunk("c-c", "皮影戏表演的唱腔", chunk_index=2),
        ]
        await _seed_index(index, emb, chunks)
        q = await emb.embed_query("皮影戏表演艺术")
        hits = await index.query(q, top_k=3)
        assert [h.chunk.chunk_id for h in hits] == ["c-a", "c-c", "c-b"]
        scores = [h.score for h in hits]
        assert scores == sorted(scores, reverse=True)
        assert all(0.0 < s <= 1.0 for s in scores)
        assert len(await index.query(q, top_k=1)) == 1

    async def test_tie_break_by_chunk_id(self):
        emb = HashingEmbeddingProvider()
        index = InMemoryVectorIndex()
        vec = await emb.embed_query("相同文本")
        same = await emb.embed_query("相同文本")
        chunks = [
            _chunk("c-z", "相同文本"),
            _chunk("c-a", "相同文本"),
        ]
        await index.add(chunks, [vec, same])
        hits = await index.query(vec, top_k=2)
        assert [h.chunk.chunk_id for h in hits] == ["c-a", "c-z"]  # 同分按 id 升序

    async def test_duplicate_chunk_id_rejected(self):
        emb = HashingEmbeddingProvider()
        index = InMemoryVectorIndex()
        vec = await emb.embed_query("x")
        await index.add([_chunk("c-1", "x")], [vec])
        dup = _chunk("c-1", "y")
        with pytest.raises(ValueError, match="重复 chunk_id"):
            await index.add([dup], [vec])

    async def test_mismatched_counts_and_dims_rejected(self):
        emb = HashingEmbeddingProvider()
        index = InMemoryVectorIndex()
        vec = await emb.embed_query("x")
        with pytest.raises(ValueError):
            await index.add([_chunk("c-1", "x")], [vec, vec])
        await index.add([_chunk("c-1", "x")], [vec])
        with pytest.raises(ValueError):
            await index.add(
                [_chunk("c-2", "y", chunk_index=1)], [[0.1, 0.2]]
            )
        with pytest.raises(ValueError):
            await index.query([1.0, 2.0], top_k=3)

    async def test_topk_and_empty_rules(self):
        emb = HashingEmbeddingProvider()
        index = InMemoryVectorIndex()
        with pytest.raises(ValueError):
            await index.query([1.0], top_k=0)
        assert await index.query([1.0], top_k=3) == []
        await index.add([_chunk("c-1", "x")], [await emb.embed_query("x")])
        zero = await emb.embed_query("")
        assert await index.query(zero, top_k=3) == []  # 零向量不产生命中

    async def test_empty_add_is_noop(self):
        index = InMemoryVectorIndex()
        await index.add([], [])
        assert await index.query([1.0], top_k=1) == []

    def test_cosine_zero_vector_safe(self):
        assert _cosine([0.0, 0.0], [1.0, 0.0]) == 0.0
        assert _cosine([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)


# ── Chroma 索引（测试临时目录） ─────────────────────────────────────────


class TestChromaVectorIndex:
    def test_legacy_path_equal_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="旧系统 Chroma"):
            ChromaVectorIndex(create=True, persist_dir=LEGACY_CHROMA_DIR, collection="kb")

    def test_legacy_path_inside_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="旧系统 Chroma"):
            ChromaVectorIndex(create=True,
                persist_dir=LEGACY_CHROMA_DIR / "sub" / "kb", collection="kb"
            )

    def test_empty_collection_name_rejected(self, tmp_path):
        with pytest.raises(ValueError):
            ChromaVectorIndex(create=True, persist_dir=tmp_path, collection="  ")

    async def test_roundtrip_and_reopen(self, tmp_path):
        emb = HashingEmbeddingProvider()
        chunks = [_chunk("c-a", "皮影戏表演艺术"), _chunk("c-b", "社火脸谱艺术")]
        vectors = [await emb.embed_query(c.content) for c in chunks]
        index = ChromaVectorIndex(create=True, persist_dir=tmp_path, collection="kb_contract")
        await index.add(chunks, vectors)
        with pytest.raises(ValueError, match="拒绝覆盖写入"):
            await index.add([chunks[0]], [vectors[0]])
        q = await emb.embed_query("皮影戏表演艺术")
        hits = await index.query(q, top_k=2)
        assert [h.chunk.chunk_id for h in hits] == ["c-a", "c-b"]
        assert hits[0].chunk.doc_id == "d1" and hits[0].chunk.chunk_index == 0
        assert hits[0].chunk.metadata["title"] == "皮影戏"
        # 重建实例（同目录同 collection）可读回——持久化语义。
        reopened = ChromaVectorIndex(create=True, persist_dir=tmp_path, collection="kb_contract")
        assert [
            h.chunk.chunk_id for h in await reopened.query(q, top_k=2)
        ] == ["c-a", "c-b"]

    async def test_zero_vector_query_no_hit(self, tmp_path):
        emb = HashingEmbeddingProvider()
        index = ChromaVectorIndex(create=True, persist_dir=tmp_path, collection="kb_zero")
        await index.add([_chunk("c-a", "皮影戏")], [await emb.embed_query("皮影戏")])
        assert await index.query(await emb.embed_query(""), top_k=3) == []

    async def test_empty_index_query(self, tmp_path):
        index = ChromaVectorIndex(create=True, persist_dir=tmp_path, collection="kb_empty")
        assert await index.query([1.0, 2.0], top_k=3) == []

    async def test_non_positive_top_k_rejected(self, tmp_path):
        """与 InMemoryVectorIndex 一致：top_k < 1 显式拒绝。"""
        index = ChromaVectorIndex(create=True, persist_dir=tmp_path, collection="kb_topk")
        with pytest.raises(ValueError, match="top_k"):
            await index.query([1.0, 2.0], top_k=0)


# ── 语料检索器 ──────────────────────────────────────────────────────────


class TestCorpusKnowledgeRetriever:
    async def test_evidence_shape_and_protocol(self):
        emb = HashingEmbeddingProvider()
        index = InMemoryVectorIndex()
        await _seed_index(
            index, emb,
            [_chunk("c-a", "皮影戏表演艺术", heritage_id="h-1")],
        )
        retriever = CorpusKnowledgeRetriever(embedding_provider=emb, index=index)
        assert isinstance(retriever, KnowledgeRetrieval)
        result = await retriever.retrieve(
            RetrievalRequest(query="皮影戏表演艺术", mode=RetrievalMode.VECTOR)
        )
        assert len(result.evidence) == 1
        ev = result.evidence[0]
        assert ev.source_type == "vector"
        assert ev.heritage_id == "h-1"
        assert ev.content == "皮影戏表演艺术"
        assert ev.provenance["chunk_id"] == "c-a"
        assert ev.provenance["doc_id"] == "d1"
        assert ev.provenance["chunk_index"] == 0
        assert ev.provenance["scope"] == "public"
        assert ev.provenance["title"] == "皮影戏"
        assert ev.score > 0.0
        assert "lexical/vector reciprocal-rank" in ev.explanation
        assert ev.status.value == "fresh"

    async def test_scope_filtering_fail_closed(self):
        emb = HashingEmbeddingProvider()
        index = InMemoryVectorIndex()
        await _seed_index(index, emb, [
            _chunk("c-public", "皮影戏历史", scope="public"),
            _chunk("c-internal", "内部资料内容", scope="internal"),
            _chunk("c-unscoped", "未标注 scope 的内容", scope=None),
        ])
        retriever = CorpusKnowledgeRetriever(embedding_provider=emb, index=index)
        result = await retriever.retrieve(
            RetrievalRequest(query="皮影戏历史内容资料", mode=RetrievalMode.VECTOR, top_k=10)
        )
        chunk_ids = [ev.provenance["chunk_id"] for ev in result.evidence]
        assert chunk_ids == ["c-public"]  # 未授权/未标注 scope 一律不可见

    async def test_illegal_metadata_chunk_excluded(self):
        emb = HashingEmbeddingProvider()
        index = InMemoryVectorIndex()
        await _seed_index(index, emb, [
            _chunk("c-bad-heritage", "非法 heritage 内容", heritage_id=123),
            _chunk("c-bad-title", "非法 title 内容", title=456),
        ])
        retriever = CorpusKnowledgeRetriever(embedding_provider=emb, index=index)
        result = await retriever.retrieve(
            RetrievalRequest(query="非法 heritage title 内容", mode=RetrievalMode.VECTOR, top_k=10)
        )
        assert result.evidence == ()  # 非法 metadata 宁缺毋错

    async def test_non_vector_mode_rejected(self):
        retriever = CorpusKnowledgeRetriever(
            embedding_provider=HashingEmbeddingProvider(),
            index=InMemoryVectorIndex(),
        )
        with pytest.raises(ValueError, match="仅支持 vector"):
            await retriever.retrieve(
                RetrievalRequest(query="x", mode=RetrievalMode.HYBRID)
            )

    async def test_blank_query_honest_empty(self):
        retriever = CorpusKnowledgeRetriever(
            embedding_provider=HashingEmbeddingProvider(),
            index=InMemoryVectorIndex(),
        )
        result = await retriever.retrieve(
            RetrievalRequest(query="   ", mode=RetrievalMode.VECTOR)
        )
        assert result.evidence == () and result.status.value == "fresh"

    async def test_empty_allowed_scopes_rejected(self):
        with pytest.raises(ValueError, match="allowed_scopes"):
            CorpusKnowledgeRetriever(
                embedding_provider=HashingEmbeddingProvider(),
                index=InMemoryVectorIndex(),
                allowed_scopes=frozenset(),
            )

    async def test_embedding_failure_propagates(self):
        class BoomEmbedding:
            async def embed_documents(self, texts):
                raise RuntimeError("embedding down")

            async def embed_query(self, text):
                raise RuntimeError("embedding down")

        retriever = CorpusKnowledgeRetriever(
            embedding_provider=BoomEmbedding(), index=InMemoryVectorIndex(),
        )
        with pytest.raises(RuntimeError):
            await retriever.retrieve(
                RetrievalRequest(query="x", mode=RetrievalMode.VECTOR)
            )

    async def test_non_positive_top_k_rejected_not_clamped(self):
        """非法 top_k 显式拒绝（fail-closed），不得被静默钳为 1。"""
        retriever = CorpusKnowledgeRetriever(
            embedding_provider=HashingEmbeddingProvider(),
            index=InMemoryVectorIndex(),
        )
        for bad_top_k in (0, -5):
            with pytest.raises(ValueError, match="top_k"):
                await retriever.retrieve(
                    RetrievalRequest(
                        query="皮影戏", mode=RetrievalMode.VECTOR,
                        top_k=bad_top_k,
                    )
                )


# ── 配置 ────────────────────────────────────────────────────────────────


class TestKnowledgeConfig:
    def test_all_absent_returns_none(self):
        assert load_knowledge_base_config({}) is None
        assert load_knowledge_base_config(
            {"AGENT_KB_BACKEND": "", "AGENT_KB_PERSIST_DIR": ""}
        ) is None

    def test_partial_config_rejected(self):
        for partial in (
            {"AGENT_KB_BACKEND": "chroma"},
            {"AGENT_KB_BACKEND": "chroma", "AGENT_KB_PERSIST_DIR": "/x"},
            {"AGENT_KB_PERSIST_DIR": "/x"},
        ):
            with pytest.raises(ValueError, match="配置不完整"):
                load_knowledge_base_config(partial)

    def test_backend_must_be_chroma(self):
        with pytest.raises(ValueError, match="仅支持 chroma"):
            load_knowledge_base_config({
                "AGENT_KB_BACKEND": "sqlite",
                "AGENT_KB_PERSIST_DIR": "/x",
                "AGENT_KB_COLLECTION": "c",
            })

    def test_valid_config(self):
        config = load_knowledge_base_config({
            "AGENT_KB_BACKEND": "chroma",
            "AGENT_KB_PERSIST_DIR": "/x",
            "AGENT_KB_COLLECTION": "kb",
        })
        assert isinstance(config, KnowledgeBaseConfig)
        assert (config.backend, config.persist_dir, config.collection) == (
            "chroma", "/x", "kb",
        )

    def test_factory_without_config_returns_none(self):
        assert build_knowledge_retrieval_from_env({}, embedding_provider=None) is None

    def test_factory_with_config_without_provider_fails_closed(self, tmp_path):
        env = {
            "AGENT_KB_BACKEND": "chroma",
            "AGENT_KB_PERSIST_DIR": str(tmp_path),
            "AGENT_KB_COLLECTION": "c",
        }
        with pytest.raises(ValueError, match="embedding provider"):
            build_knowledge_retrieval_from_env(env, embedding_provider=None)
        assert not tmp_path.exists() or not list(tmp_path.iterdir())

    def test_factory_rejects_test_embedding_stub(self, tmp_path):
        """hashing 测试替身声明非生产 → 工厂拒绝且零持久化副作用（生产级校验）。"""
        env = {
            "AGENT_KB_BACKEND": "chroma",
            "AGENT_KB_PERSIST_DIR": str(tmp_path),
            "AGENT_KB_COLLECTION": "kb_reject_stub",
        }
        with pytest.raises(ValueError, match="生产级语义嵌入"):
            build_knowledge_retrieval_from_env(
                env, embedding_provider=HashingEmbeddingProvider()
            )
        # 零持久化副作用：不创建 Chroma client/collection/任何文件
        assert not tmp_path.exists() or not list(tmp_path.iterdir())

    def test_factory_rejects_unmarked_provider(self, tmp_path):
        """未声明生产标记的 provider → 拒绝（fail-closed，不猜测类名）。"""
        env = {
            "AGENT_KB_BACKEND": "chroma",
            "AGENT_KB_PERSIST_DIR": str(tmp_path),
            "AGENT_KB_COLLECTION": "kb_reject_unmarked",
        }

        class UnmarkedEmbeddingProvider:
            async def embed_documents(self, texts):
                return [[] for _ in texts]  # pragma: no cover

            async def embed_query(self, text):
                return []  # pragma: no cover

        with pytest.raises(ValueError, match="生产级语义嵌入"):
            build_knowledge_retrieval_from_env(
                env, embedding_provider=UnmarkedEmbeddingProvider()
            )
        assert not tmp_path.exists() or not list(tmp_path.iterdir())

    def test_factory_accepts_declared_production_provider(self, tmp_path):
        """显式声明生产级语义嵌入的 provider → 装配成功（marker 机制正向）。"""
        env = {
            "AGENT_KB_BACKEND": "chroma",
            "AGENT_KB_PERSIST_DIR": str(tmp_path),
            "AGENT_KB_COLLECTION": "kb_factory",
        }

        class DeclaredProductionProvider:
            production_semantic_embedding = True

            async def embed_documents(self, texts):
                return [[] for _ in texts]  # pragma: no cover

            async def embed_query(self, text):
                return []  # pragma: no cover

        ChromaVectorIndex(create=True, persist_dir=tmp_path, collection="kb_factory")
        retriever = build_knowledge_retrieval_from_env(
            env, embedding_provider=DeclaredProductionProvider()
        )
        assert isinstance(retriever, CorpusKnowledgeRetriever)
        assert isinstance(retriever._index, ChromaVectorIndex)
        assert retriever._allowed_scopes == DEFAULT_ALLOWED_SCOPES
        assert retriever.production_semantic_embedding is True


class TestProductionCapabilityMarkers:
    """生产可用性标记固化：显式声明，拒绝时零持久化副作用。"""

    def test_test_stubs_declared_non_production(self):
        """测试替身显式标记为非生产实现（capability 校验依据）。"""
        assert HashingEmbeddingProvider.production_semantic_embedding is False
        assert (
            InMemoryKnowledgeRetrieval.production_knowledge_retrieval is False
        )

    def test_corpus_retriever_declared_production_structure(self):
        assert CorpusKnowledgeRetriever.production_knowledge_retrieval is True

    async def test_corpus_retriever_embedding_marker_passthrough(self):
        """检索器透传注入 provider 的生产语义嵌入声明。"""

        class DeclaredProductionProvider:
            production_semantic_embedding = True

            async def embed_documents(self, texts):
                return [[] for _ in texts]  # pragma: no cover

            async def embed_query(self, text):
                return []  # pragma: no cover

        stub_retriever = CorpusKnowledgeRetriever(
            embedding_provider=HashingEmbeddingProvider(),
            index=InMemoryVectorIndex(),
        )
        declared_retriever = CorpusKnowledgeRetriever(
            embedding_provider=DeclaredProductionProvider(),
            index=InMemoryVectorIndex(),
        )
        assert stub_retriever.production_semantic_embedding is False
        assert declared_retriever.production_semantic_embedding is True

    def test_has_production_marker_strict_true(self):
        """严格判断：恰为 True 才算声明；缺失/False/1/"true" 均不算。"""

        class Obj:
            production_semantic_embedding = True

        class Falsy:
            production_semantic_embedding = False

        class One:
            production_semantic_embedding = 1

        class Str:
            production_semantic_embedding = "true"

        assert has_production_marker(Obj(), PRODUCTION_EMBEDDING_MARKER) is True
        assert has_production_marker(Falsy(), PRODUCTION_EMBEDDING_MARKER) is False
        assert has_production_marker(One(), PRODUCTION_EMBEDDING_MARKER) is False
        assert has_production_marker(Str(), PRODUCTION_EMBEDDING_MARKER) is False
        assert has_production_marker(object(), PRODUCTION_EMBEDDING_MARKER) is False

    def test_require_embedding_provider_message(self):
        with pytest.raises(ValueError, match="生产级语义嵌入"):
            require_production_embedding_provider(HashingEmbeddingProvider())

    def test_require_retrieval_rejects_stub_and_unmarked(self):
        """组合根两关校验：替身/未标记 retrieval 均拒绝。"""

        class UnmarkedRetrieval:
            pass

        class DeclaredEmbeddingOnly:
            production_semantic_embedding = True

        with pytest.raises(ValueError, match="生产级语义嵌入"):
            require_production_knowledge_retrieval(UnmarkedRetrieval())
        with pytest.raises(ValueError, match="未声明生产能力"):
            require_production_knowledge_retrieval(DeclaredEmbeddingOnly())

    def test_require_retrieval_accepts_declared_production(self):
        """双重声明齐备 → 通过（结构标记 + 语义嵌入标记）。"""

        class DeclaredProductionRetrieval:
            production_semantic_embedding = True
            production_knowledge_retrieval = True

        require_production_knowledge_retrieval(DeclaredProductionRetrieval())


class TestRetrievalQualityBoundaries:
    async def test_exact_terminology_survives_weak_semantics(self):
        class Embedding:
            async def embed_query(self, query): return [1.0, 0.0]
        index = InMemoryVectorIndex()
        await index.add([
            _chunk("music", "碗碗腔与弦板腔是皮影戏唱腔", doc_id="shadow", heritage_id="heritage-22"),
            _chunk("generic", "秦腔表演艺术", doc_id="opera"),
        ], [[0.6, 0.8], [1.0, 0.0]])
        retrieval = CorpusKnowledgeRetriever(embedding_provider=Embedding(), index=index)
        result = await retrieval.retrieve(RetrievalRequest(query="碗碗腔与弦板腔有什么区别", mode=RetrievalMode.VECTOR, top_k=1))
        assert result.evidence[0].heritage_id == "heritage-22"

    async def test_unrelated_weak_semantics_returns_empty(self):
        class Embedding:
            async def embed_query(self, query): return [1.0, 0.0]
        index = InMemoryVectorIndex()
        await index.add([_chunk("opera", "秦腔表演艺术")], [[0.7, 0.7142]])
        result = await CorpusKnowledgeRetriever(embedding_provider=Embedding(), index=index).retrieve(
            RetrievalRequest(query="超导量子比特纠错", mode=RetrievalMode.VECTOR))
        assert not result.evidence

    async def test_scope_filter_precedes_candidate_limit(self):
        index = InMemoryVectorIndex()
        await index.add([_chunk(f"private-{i}", "皮影戏", scope="internal") for i in range(70)]
                        + [_chunk("public", "皮影戏", heritage_id="heritage-22")], [[1.0, 0.0]] * 71)
        dense = await index.query([1.0, 0.0], top_k=1, allowed_scopes=frozenset({"public"}))
        lexical = await index.lexical_query("皮影戏", top_k=1, allowed_scopes=frozenset({"public"}))
        assert [hit.chunk.chunk_id for hit in dense] == ["public"]
        assert [hit.chunk.chunk_id for hit in lexical] == ["public"]

    async def test_duplicate_text_and_bad_metadata_do_not_consume_result_slots(self):
        embedding = HashingEmbeddingProvider()
        index = InMemoryVectorIndex()
        await _seed_index(index, embedding, [
            _chunk("bad", "皮影戏的工艺特色", heritage_id=123),
            _chunk("a", "皮影戏的工艺特色", doc_id="a"),
            _chunk("b", "皮影戏的工艺特色", doc_id="b"),
            _chunk("c", "皮影戏唱腔", doc_id="c"),
        ])
        result = await CorpusKnowledgeRetriever(embedding_provider=embedding,index=index).retrieve(
            RetrievalRequest(query="皮影戏的工艺特色",mode=RetrievalMode.VECTOR,top_k=2))
        assert len(result.evidence) == len({e.content for e in result.evidence}) == 2
        assert all(e.provenance["chunk_id"] != "bad" for e in result.evidence)


class TestReadOnlyIndexOpening:
    async def test_missing_store_is_not_created(self, tmp_path):
        target = tmp_path / "missing"
        with pytest.raises(ValueError, match="不存在"):
            ChromaVectorIndex(persist_dir=target, collection="missing")
        assert not target.exists()

    async def test_missing_collection_is_not_created(self, tmp_path):
        original = ChromaVectorIndex(create=True, persist_dir=tmp_path, collection="existing")
        with pytest.raises(Exception):
            ChromaVectorIndex(persist_dir=tmp_path, collection="missing")
        assert [c.name for c in original._client.list_collections()] == ["existing"]


async def test_chroma_empty_scope_allowlist_returns_no_evidence(tmp_path):
    index = ChromaVectorIndex(create=True, persist_dir=tmp_path, collection="scope-boundary")
    await index.add([_chunk("private", "皮影戏", scope="internal")], [[1.0, 0.0]])
    assert await index.query([1.0, 0.0], top_k=5, allowed_scopes=frozenset()) == []
    assert await index.lexical_query("皮影戏", top_k=5, allowed_scopes=frozenset()) == []


class _WeakQueryEmbedding:
    async def embed_query(self, query):
        return [1.0, 0.0]


async def test_generic_descriptor_word_overlap_is_no_match():
    """查询主体词“凤翔泥塑”未被任一文档同时覆盖时，不能把泛化词面撞中的文档当证据。"""
    emb = _WeakQueryEmbedding()
    index = InMemoryVectorIndex()
    # dense 相似度 0.5 < 0.78，只有 lexical 可能命中；两个文档分别只覆盖“凤翔”或“泥塑”。
    await index.add([
        _chunk("fenghuang", "凤翔木版年画 历史 技艺 特色", doc_id="d1", heritage_id="heritage-19"),
        _chunk("noodle", "当地面食与泥塑 历史 技艺 特色", doc_id="d2", heritage_id="heritage-3"),
    ], [[0.5, 0.866], [0.5, 0.866]])
    result = await CorpusKnowledgeRetriever(embedding_provider=emb, index=index).retrieve(
        RetrievalRequest(query="凤翔泥塑 历史 技艺 特色", mode=RetrievalMode.VECTOR, top_k=4))
    assert result.evidence == ()
    assert result.no_match is True


async def test_subject_terms_survive_question_filler_for_relevant_lexical_match():
    emb = _WeakQueryEmbedding()
    index = InMemoryVectorIndex()
    await index.add([
        _chunk("shadow", "陕西皮影戏 碗碗腔与弦板腔是华县皮影唱腔",
               doc_id="d1", heritage_id="heritage-22"),
    ], [[0.5, 0.866]])
    result = await CorpusKnowledgeRetriever(embedding_provider=emb, index=index).retrieve(
        RetrievalRequest(query="碗碗腔与弦板腔有什么区别", mode=RetrievalMode.VECTOR, top_k=3))
    assert result.no_match is False
    assert [e.heritage_id for e in result.evidence] == ["heritage-22"]


async def test_single_generic_term_overlap_does_not_match_unknown_entity():
    """多词主体名只撞到语料里一个泛化词面时，不能把无关项目当证据。"""
    emb = _WeakQueryEmbedding()
    index = InMemoryVectorIndex()
    await index.add([
        _chunk("painting", "户县农民画 民间绘画 刺绣纹样 历史", doc_id="d1", heritage_id="heritage-11"),
        _chunk("xianyang", "咸阳 地方小吃 美食", doc_id="d2", heritage_id="heritage-3"),
    ], [[0.5, 0.866], [0.5, 0.866]])
    retriever = CorpusKnowledgeRetriever(embedding_provider=emb, index=index)
    embroidery = await retriever.retrieve(RetrievalRequest(
        query="西秦刺绣 历史 技艺", mode=RetrievalMode.VECTOR, top_k=4))
    assert embroidery.evidence == () and embroidery.no_match is True
    tea = await retriever.retrieve(RetrievalRequest(
        query="咸阳茯茶 历史 特色", mode=RetrievalMode.VECTOR, top_k=4))
    assert tea.evidence == () and tea.no_match is True


async def test_single_term_query_still_matches_when_short_name_exists():
    emb = _WeakQueryEmbedding()
    index = InMemoryVectorIndex()
    await index.add([
        _chunk("qinqiang", "秦腔 传统戏剧 国家级 陕西", doc_id="d1", heritage_id="heritage-21"),
    ], [[0.5, 0.866]])
    result = await CorpusKnowledgeRetriever(embedding_provider=emb, index=index).retrieve(
        RetrievalRequest(query="秦腔", mode=RetrievalMode.VECTOR, top_k=3))
    assert result.no_match is False
    assert [e.heritage_id for e in result.evidence] == ["heritage-21"]


async def test_unknown_entity_with_shared_category_words_is_no_match():
    """未知项目名不能因同类词面（说书/曲艺/三弦/陕北）误召回另一个项目。"""
    emb = _WeakQueryEmbedding()
    index = InMemoryVectorIndex()
    await index.add([
        _chunk("luonan", "洛南静板书 说书 曲艺 三弦 陕北 历史 特点",
               doc_id="d1", heritage_id="heritage-luonan"),
    ], [[0.5, 0.866]])
    retriever = CorpusKnowledgeRetriever(embedding_provider=emb, index=index)
    missing = await retriever.retrieve(RetrievalRequest(
        query="陕北说书 曲艺 历史 特点 三弦 延安",
        mode=RetrievalMode.VECTOR, top_k=4))
    assert missing.evidence == () and missing.no_match is True
    # 语料确实收录该项目时，完整主体名覆盖即可正常命中。
    await index.add([
        _chunk("shaanbei", "陕北说书是流行于延安、榆林一带的说唱艺术，以三弦伴奏。",
               doc_id="d2", heritage_id="heritage-shaanbei"),
    ], [[0.5, 0.866]])
    matched = await retriever.retrieve(RetrievalRequest(
        query="陕北说书 曲艺 历史 特点 三弦 延安",
        mode=RetrievalMode.VECTOR, top_k=4))
    assert matched.no_match is False
    assert [row.heritage_id for row in matched.evidence] == ["heritage-shaanbei"]


async def test_unknown_entity_suppresses_high_dense_neighbor():
    """未知项目即使语义近邻相似度很高，也不能凭 dense 结果冒充该项目证据。"""
    class DenseNeighbor:
        async def embed_query(self, query):
            return [1.0, 0.0]
    index = InMemoryVectorIndex()
    await index.add([
        _chunk("luonan", "洛南静板书 说书 曲艺 三弦 陕北 历史 特点",
               doc_id="d1", heritage_id="heritage-luonan"),
    ], [[1.0, 0.0]])
    retriever = CorpusKnowledgeRetriever(embedding_provider=DenseNeighbor(), index=index)
    result = await retriever.retrieve(RetrievalRequest(
        query="陕北说书 曲艺 历史 特点 三弦 延安",
        mode=RetrievalMode.VECTOR, top_k=4))
    assert result.evidence == () and result.no_match is True


async def test_known_entity_excludes_dense_only_other_project():
    """主体名被语料覆盖时，dense-only 的同类其他项目也不混入证据。"""
    class DenseNeighbor:
        async def embed_query(self, query):
            return [1.0, 0.0]
    index = InMemoryVectorIndex()
    await index.add([
        _chunk("ansai", "安塞腰鼓 历史 表演形式 特点 陕北",
               doc_id="d1", heritage_id="heritage-ansai"),
        _chunk("hancheng", "韩城行鼓 历史 表演形式 特点 陕北",
               doc_id="d2", heritage_id="heritage-hancheng"),
    ], [[1.0, 0.0], [1.0, 0.0]])
    retriever = CorpusKnowledgeRetriever(embedding_provider=DenseNeighbor(), index=index)
    result = await retriever.retrieve(RetrievalRequest(
        query="安塞腰鼓 历史 表演形式 特点 陕北",
        mode=RetrievalMode.VECTOR, top_k=4))
    assert result.no_match is False
    assert [row.heritage_id for row in result.evidence] == ["heritage-ansai"]


async def test_subject_fragment_allows_natural_verb_prefix():
    """自然语言里“看安塞腰鼓”不应因动词前缀被主体门误杀。"""
    emb = _WeakQueryEmbedding()
    index = InMemoryVectorIndex()
    await index.add([
        _chunk("ansai", "安塞腰鼓是流行于陕北的民间鼓舞艺术。",
               doc_id="d1", heritage_id="heritage-ansai"),
    ], [[0.5, 0.866]])
    result = await CorpusKnowledgeRetriever(embedding_provider=emb, index=index).retrieve(
        RetrievalRequest(query="延安哪里可以看安塞腰鼓",
                         mode=RetrievalMode.VECTOR, top_k=4))
    assert result.no_match is False
    assert [row.heritage_id for row in result.evidence] == ["heritage-ansai"]


async def test_multi_entity_query_returns_covered_entity_without_unknown_neighbor():
    """多主体查询中一个项目本地缺失时，仍返回另一个已覆盖项目而非整条 no_match。"""
    emb = _WeakQueryEmbedding()
    index = InMemoryVectorIndex()
    await index.add([
        _chunk("ansai", "安塞腰鼓是流行于陕北的民间鼓舞艺术。",
               doc_id="d1", heritage_id="heritage-ansai"),
        _chunk("luonan", "洛南静板书是说书曲艺。",
               doc_id="d2", heritage_id="heritage-luonan"),
    ], [[0.5, 0.866], [0.5, 0.866]])
    result = await CorpusKnowledgeRetriever(embedding_provider=emb, index=index).retrieve(
        RetrievalRequest(query="安塞腰鼓和陕北说书",
                         mode=RetrievalMode.VECTOR, top_k=4))
    assert result.no_match is False
    assert {row.heritage_id for row in result.evidence} == {"heritage-ansai"}


async def test_subject_terms_keep_proper_noun_inner_characters():
    """清理泛化词时不得删名称内部单字（如“太和山”不能变成“太山”）。"""
    from Agent.knowledge.retrieval.lexical import subject_terms
    assert "和山" in subject_terms("太和山 历史文化")
    emb = _WeakQueryEmbedding()
    index = InMemoryVectorIndex()
    await index.add([_chunk("taihe", "太和山位于陕西，历史文化悠久",
                            doc_id="d1", heritage_id="heritage-custom")],
                    [[0.5, 0.866]])
    result = await CorpusKnowledgeRetriever(embedding_provider=emb, index=index).retrieve(
        RetrievalRequest(query="太和山 历史文化", mode=RetrievalMode.VECTOR, top_k=3))
    assert result.no_match is False
    assert [row.heritage_id for row in result.evidence] == ["heritage-custom"]


async def test_subject_gate_normalizes_separators_and_rejects_partial_mentions():
    """分隔写法不绕过主体门；局部提及/近名项目不冒充完整主体。"""
    emb = _WeakQueryEmbedding()
    index = InMemoryVectorIndex()
    await index.add([
        _chunk("luonan", "洛南静板书是陕西商洛的曲艺，又称洛南说书。",
               doc_id="d1", heritage_id="heritage-luonan"),
        _chunk("ansai", "安塞腰鼓队形包括九连环、马步跳跃等。",
               doc_id="d2", heritage_id="heritage-ansai"),
        _chunk("shuochang", "陕北说唱是陕北地区的曲艺形式。",
               doc_id="d3", heritage_id="heritage-shuochang"),
    ], [[0.5, 0.866], [0.5, 0.866], [0.5, 0.866]])
    retriever = CorpusKnowledgeRetriever(embedding_provider=emb, index=index)
    for query in ("陕北 说书 曲艺 历史", "陕北的说书 特点", "说书（陕北） 曲艺"):
        result = await retriever.retrieve(RetrievalRequest(
            query=query, mode=RetrievalMode.VECTOR, top_k=4))
        assert result.evidence == () and result.no_match is True, query
    # “九连环制作技艺”不能因文档提到“九连环”就召回安塞腰鼓。
    partial = await retriever.retrieve(RetrievalRequest(
        query="九连环制作技艺 历史", mode=RetrievalMode.VECTOR, top_k=4))
    assert partial.evidence == () and partial.no_match is True
    # 近名“陕北说唱”不能顶替“陕北说书”。
    near_name = await retriever.retrieve(RetrievalRequest(
        query="陕北说书 历史 表演", mode=RetrievalMode.VECTOR, top_k=4))
    assert near_name.evidence == () and near_name.no_match is True


async def test_project_binding_without_eligible_evidence_reports_no_match():
    """项目已绑定但所有候选都低于融合阈值时，不能返回 matched + 空证据。"""
    class LowScoreEmbedding:
        async def embed_query(self, query):
            return [0.5, 0.8660254]

    class LowScoreIndex:
        async def query(self, vector, top_k, *, allowed_scopes=None):
            return [ChunkHit(_chunk(
                "b", "与查询无关的正文", doc_id="d1",
                heritage_id="heritage-b", title="丙鼓乐",
            ), 0.5)]

        async def lexical_query(self, query, top_k, *, allowed_scopes):
            return []

    catalog = EntityCatalog([
        EntityEntry(entity_id="heritage-b", name="丙鼓乐", kind="project"),
    ])
    retriever = CorpusKnowledgeRetriever(
        embedding_provider=LowScoreEmbedding(), index=LowScoreIndex(),
        catalog=catalog,
    )
    result = await retriever.retrieve(RetrievalRequest(
        query="丙鼓乐 历史", mode=RetrievalMode.VECTOR, top_k=3))
    assert result.evidence == ()
    assert result.no_match is True
    assert result.match_status == "no_match"
    assert result.matched_subjects == ()
    assert "丙鼓乐" in result.missing_subjects
    assert result.feedback


async def test_production_retriever_without_catalog_reports_honest_statuses():
    """生产装配不注入治理目录：match_status ∈ {matched, no_match}，
    missing/ambiguous_subjects 恒空——partial/ambiguous 及主体反馈是治理
    目录启用后才产生的协议保留位，生产基线不得虚构覆盖判定。
    """
    embedding = HashingEmbeddingProvider()
    index = InMemoryVectorIndex()
    await _seed_index(index, embedding, [
        _chunk("a", "皮影戏的工艺特色", doc_id="a"),
    ])
    retriever = CorpusKnowledgeRetriever(
        embedding_provider=embedding, index=index,
    )
    assert retriever._catalog_is_governed is False  # 生产装配形态：空目录

    hit = await retriever.retrieve(RetrievalRequest(
        query="皮影戏的工艺特色", mode=RetrievalMode.VECTOR, top_k=3))
    assert hit.evidence
    assert hit.match_status == "matched"
    assert hit.matched_subjects == ()
    assert hit.missing_subjects == () and hit.ambiguous_subjects == ()

    miss = await retriever.retrieve(RetrievalRequest(
        query="超导量子比特纠错", mode=RetrievalMode.VECTOR))
    assert miss.evidence == () and miss.no_match is True
    assert miss.match_status == "no_match"
    assert miss.missing_subjects == () and miss.ambiguous_subjects == ()
    assert miss.feedback
