# -*- coding: utf-8 -*-
"""实体目录与领域评测器：别名/歧义/上下文与确定性指标（合成数据）。"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from Agent.knowledge.retrieval.corpus_retrieval import CorpusKnowledgeRetriever
from Agent.knowledge.retrieval.entity_catalog import EntityCatalog, EntityEntry
from Agent.knowledge.indexes.index_provenance import build_index_provenance, file_sha256
from Agent.knowledge.indexes.vector_index import InMemoryVectorIndex
from Agent.knowledge.models import KnowledgeChunk
from Agent.knowledge.evaluation.evaluation_metrics import (
    domain_report_to_dict,
    load_domain_eval_cases,
    run_domain_evaluation,
)
from Agent.knowledge.protocols import (
    EvidenceStatus,
    KnowledgeEvidence,
    RetrievalMode,
    RetrievalRequest,
    RetrievalResult,
)


def _catalog() -> EntityCatalog:
    return EntityCatalog([
        EntityEntry(entity_id="p-1", name="甲项目", aliases=("甲别名",), region="西安市"),
        EntityEntry(entity_id="p-2", name="乙项目", region="西安市"),
        EntityEntry(
            entity_id="concept-1", name="丙类", kind="concept",
            members=("p-1", "p-2"),
        ),
    ])


def test_alias_and_concept_resolution_are_explicit():
    catalog = _catalog()
    alias = catalog.analyze("甲别名有什么特点")
    assert [(s.kind, s.entity_id, s.name, s.from_alias) for s in alias.subjects] == [
        ("project", "p-1", "甲项目", True),
    ]
    assert "甲项目" in alias.rewritten_query
    concept = catalog.analyze("丙类")
    assert concept.subjects[0].kind == "concept"
    assert concept.subjects[0].candidates == ("甲项目", "乙项目")


def test_embedded_shared_alias_is_not_bound_by_id_sort_order():
    catalog = EntityCatalog([
        EntityEntry(entity_id="p-1", name="甲地鼓舞", aliases=("花鼓",)),
        EntityEntry(entity_id="p-2", name="乙地鼓舞", aliases=("花鼓",)),
    ])
    analysis = catalog.analyze("花鼓名录编号")
    assert analysis.subjects[0].kind == "concept"
    assert analysis.subjects[0].candidates == ("甲地鼓舞", "乙地鼓舞")
    assert analysis.rewritten_query == "花鼓名录编号"


def test_alias_rewrite_treats_canonical_name_as_literal_text():
    name = r"甲地鼓舞\1"
    catalog = EntityCatalog([EntityEntry(entity_id="p-1", name=name, aliases=("花鼓",))])
    assert catalog.analyze("花鼓起源").rewritten_query == name + "起源"


def test_subject_coverage_reflects_returned_evidence_after_top_k():
    async def run():
        async def embed_query(_):
            return [1.0]

        index = InMemoryVectorIndex()
        chunks = [
            KnowledgeChunk(doc_id=key, chunk_id=key + "::c0000", chunk_index=0,
                           content=title + "公开资料",
                           metadata={"scope": "public", "heritage_id": key, "title": title})
            for key, title in (("p-1", "甲地鼓舞"), ("p-2", "乙地鼓舞"))
        ]
        await index.add(chunks, [[1.0], [1.0]])
        retriever = CorpusKnowledgeRetriever(
            embedding_provider=SimpleNamespace(embed_query=embed_query),
            index=index, catalog=EntityCatalog([
                EntityEntry(entity_id=chunk.doc_id, name=chunk.metadata["title"]) for chunk in chunks
            ]),
        )
        return await retriever.retrieve(RetrievalRequest(query="甲地鼓舞和乙地鼓舞", top_k=1))

    result = asyncio.run(run())
    assert len(result.evidence) == 1
    assert result.match_status == "partial"
    assert result.matched_subjects == (result.evidence[0].provenance["title"],)
    assert set(result.missing_subjects) == {"甲地鼓舞", "乙地鼓舞"} - set(result.matched_subjects)


def test_context_split_keeps_only_last_question_current():
    context, current = _catalog().split_context("甲项目\n它有什么特点")
    assert context == "甲项目"
    assert current == "它有什么特点"


def test_region_only_query_is_generic_not_subject():
    analysis = _catalog().analyze("西安市有哪些项目")
    assert analysis.subjects == ()
    assert analysis.region_terms == ("西安市",)


def test_structured_filter_uses_explicit_category_without_magic_region_words():
    catalog = EntityCatalog([
        EntityEntry(entity_id="p-1", name="甲项目", region="西安市",
                    category="传统技艺", level="国家级"),
        EntityEntry(entity_id="p-2", name="乙项目", region="西安市",
                    category="传统音乐", level="国家级"),
    ])
    retriever = CorpusKnowledgeRetriever(
        embedding_provider=SimpleNamespace(), index=SimpleNamespace(),
        catalog=catalog,
    )
    analysis = catalog.analyze("陕西国家级传统技艺")
    assert retriever._structured_entity_ids(analysis, "陕西国家级传统技艺") == ("p-1",)
    # 不再对“民俗”做单点词豁免：仍按查询显式给出的类别/级别/区域筛选。
    assert retriever._structured_entity_ids(analysis, "陕西民俗国家级传统技艺") == ("p-1",)


def test_structured_queries_use_project_bindings_and_respect_empty_filters():
    async def run():
        async def embed_query(_):
            return [1.0]

        index = InMemoryVectorIndex()
        catalog = EntityCatalog([
            EntityEntry(entity_id=key, name=name, region="西安市", category="传统技艺",
                        level="国家级", levels=("国家级", "省级"))
            for key, name in (("p-1", "甲项目"), ("p-2", "乙项目"))
        ])
        chunks = [
            KnowledgeChunk(doc_id=doc_id, chunk_id=doc_id + "::c0000", chunk_index=0,
                           content=doc_id + "公开资料", metadata={"scope": "public", "heritage_id": key})
            for doc_id, key in (("p-1-lists", "p-1"), ("p-1-s1", "p-1"), ("p-2-lists", "p-2"))
        ]
        await index.add(chunks, [[1.0]] * len(chunks))
        retriever = CorpusKnowledgeRetriever(
            embedding_provider=SimpleNamespace(embed_query=embed_query), index=index, catalog=catalog,
        )
        result = await retriever.retrieve(RetrievalRequest(query="西安市有哪些省级传统技艺", top_k=2))
        assert {item.heritage_id for item in result.evidence} == {"p-1", "p-2"}
        for query in ("延安有哪些国家级传统技艺", "陕西市级传统技艺"):
            result = await retriever.retrieve(RetrievalRequest(query=query))
            assert result.no_match and not result.evidence

    asyncio.run(run())


def test_runtime_does_not_load_private_catalog_from_environment(tmp_path, monkeypatch):
    path = tmp_path / "entity_catalog.json"
    path.write_text(json.dumps({"entities": [
        {"entity_id": "p-1", "name": "甲项目", "aliases": ["甲别名"]}]}),
        encoding="utf-8")
    monkeypatch.setenv("AGENT_KNOWLEDGE_ENTITY_CATALOG", str(path))
    assert not hasattr(EntityCatalog, "from_env")
    assert not hasattr(EntityCatalog, "from_json")
    retriever = CorpusKnowledgeRetriever(
        embedding_provider=SimpleNamespace(),
        index=SimpleNamespace(),
    )
    assert retriever._catalog_is_governed is False
    injected = CorpusKnowledgeRetriever(
        embedding_provider=SimpleNamespace(), index=SimpleNamespace(),
        catalog=_catalog(),
    )
    assert injected._catalog_is_governed is True


def _evidence(heritage_id: str, content: str) -> KnowledgeEvidence:
    return KnowledgeEvidence(
        source_type="vector", heritage_id=heritage_id, content=content,
        provenance={"doc_id": heritage_id, "chunk_id": "c0", "scope": "public"},
        score=0.9, status=EvidenceStatus.FRESH,
    )


def test_domain_evaluator_metrics_are_deterministic_and_labeled():
    cases = load_domain_eval_cases({"top_k": 2, "cases": [
        {"id": "c1", "query": "甲项目", "expected_ids": ["p-1"], "expect": "all",
         "expected_status": "matched"},
        {"id": "c2", "query": "不存在", "expect": "none", "expected_status": "no_match"},
    ]})

    async def retrieve(query):
        if query == "甲项目":
            return RetrievalResult(
                evidence=(_evidence("p-1", "甲项目资料"),),
                status=EvidenceStatus.FRESH, requested_mode=RetrievalMode.VECTOR,
                match_status="matched", matched_subjects=("甲项目",),
            )
        return RetrievalResult(
            evidence=(), status=EvidenceStatus.FRESH,
            requested_mode=RetrievalMode.VECTOR, no_match=True,
            match_status="no_match", feedback="未检索到可靠资料。",
        )

    report = asyncio.run(run_domain_evaluation(cases, retrieve, top_k=2))
    payload = domain_report_to_dict(report)
    assert payload["metrics"]["recall_at_k"] == 1.0
    assert payload["metrics"]["no_match_accuracy"] == 1.0
    assert payload["metrics"]["status_accuracy"] == 1.0
    assert payload["cases"][0]["returned_ids"] == ["p-1"]
    # 同输入逐位一致（无时间戳/随机值）
    assert domain_report_to_dict(asyncio.run(run_domain_evaluation(cases, retrieve, top_k=2))) == payload


def test_index_provenance_hashes_model_and_content(tmp_path):
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / "config.json").write_text('{"hidden_size": 512}', encoding="utf-8")
    (model_dir / "model.safetensors").write_bytes(b"synthetic-model")
    first_hash = file_sha256(model_dir / "model.safetensors")

    class _Collection:
        metadata = {"hnsw:space": "cosine"}
        def count(self):
            return 1
        def get(self, include):
            return {"ids": ["c1"], "documents": ["合成文本"], "metadatas": [{"scope": "public"}]}

    class _Index:
        collection_name = "synthetic-collection"
        _collection = _Collection()

    provenance = build_index_provenance(
        _Index(), model_path=model_dir, dimension=512).as_dict()
    assert provenance["chunk_count"] == 1
    assert provenance["chunk_size_chars"] == 500
    assert provenance["embedding_model"]["dimension"] == 512
    assert provenance["embedding_model"]["files"]["model.safetensors"] == first_hash
    assert len(provenance["content_checksum"]) == 64
