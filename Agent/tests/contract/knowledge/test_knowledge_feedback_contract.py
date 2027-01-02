# -*- coding: utf-8 -*-
"""RAG 工具主体匹配反馈：部分命中/歧义/缺失必须显式返回。"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from Agent.knowledge.protocols import (
    EvidenceStatus,
    KnowledgeEvidence,
    RetrievalMode,
    RetrievalResult,
)
from Agent.orchestration.knowledge_answer import KnowledgeAnswerService
from Agent.runtime import ModelResponse
from Agent.tools.knowledge_tools import build_rag_tool


def _evidence(heritage_id="heritage-1", content="某项目资料"):
    return KnowledgeEvidence(
        source_type="vector", heritage_id=heritage_id, content=content,
        provenance={"doc_id": f"doc-{heritage_id}", "chunk_id": "c0", "scope": "public"},
        score=0.9, status=EvidenceStatus.FRESH,
    )


def _run(result):
    class _Retrieval:
        async def retrieve(self, request):
            return result

    composition = SimpleNamespace(deps=SimpleNamespace(knowledge_retrieval=_Retrieval()))
    tool = build_rag_tool(lambda: composition)
    return asyncio.run(tool.func(
        query="安塞腰鼓和陕北说书", top_k=3,
        actor_user_id="user-1", thread_id="thread-1",
    ))


def test_partial_match_reports_missing_subject_without_hiding_evidence():
    result = RetrievalResult(
        evidence=(_evidence(),), status=EvidenceStatus.FRESH,
        requested_mode=RetrievalMode.VECTOR,
        match_status="partial", matched_subjects=("安塞腰鼓",),
        missing_subjects=("陕北说书",), feedback="仅命中部分主体",
    )
    payload = _run(result)
    assert payload["match_status"] == "partial"
    assert payload["matched_subjects"] == ["安塞腰鼓"]
    assert payload["missing_subjects"] == ["陕北说书"]
    assert payload["feedback"] == "仅命中部分主体"
    assert payload["count"] == 1
    assert "陕北说书" in payload["note"]


def test_partial_document_match_does_not_imply_a_missing_subject():
    payload = _run(RetrievalResult(evidence=(_evidence(),), match_status="partial",
                                   feedback="请核对文件全称。"))
    assert payload["missing_subjects"] == []
    assert "未提供" not in payload["note"]
    assert payload["feedback"] == "请核对文件全称。"


def test_ambiguous_subjects_are_explicitly_surfaced():
    result = RetrievalResult(
        evidence=(_evidence("heritage-22"),), status=EvidenceStatus.FRESH,
        requested_mode=RetrievalMode.VECTOR,
        match_status="ambiguous", ambiguous_subjects=("皮影",),
        feedback="主体存在歧义",
    )
    payload = _run(result)
    assert payload["match_status"] == "ambiguous"
    assert payload["ambiguous_subjects"] == ["皮影"]
    assert "歧义" in payload["note"]


def test_no_match_with_missing_subjects_keeps_no_match_semantics():
    result = RetrievalResult(
        evidence=(), status=EvidenceStatus.FRESH,
        requested_mode=RetrievalMode.VECTOR, no_match=True,
        match_status="no_match", missing_subjects=("陕北说书",),
        feedback="未覆盖",
    )
    payload = _run(result)
    assert payload["match_status"] == "no_match"
    assert payload["missing_subjects"] == ["陕北说书"]
    assert payload["count"] == 0
    assert "no_match" in payload["note"]


class _Model:
    def __init__(self):
        self.payload = None

    async def step(self, request):
        self.payload = __import__("json").loads(request.user_input)
        return ModelResponse(content="answered\n部分资料已覆盖。[1]", done=True, token_usage=1)


def test_knowledge_answer_passes_ambiguous_subjects_without_confirming_a_project():
    class Retrieval:
        async def retrieve(self, request):
            return RetrievalResult(evidence=(_evidence(),), match_status="ambiguous",
                                   ambiguous_subjects=("花鼓",))

    class ClarifyingModel(_Model):
        async def step(self, request):
            await super().step(request)
            return ModelResponse(content="not_found\n你指哪个地区的花鼓？", done=True)

    model = ClarifyingModel()
    answer = asyncio.run(KnowledgeAnswerService(Retrieval(), model).answer(question="花鼓怎么演？"))
    assert answer.status == "not_found"
    feedback = model.payload["retrieval_feedback"]
    assert feedback["match_status"] == "ambiguous"
    assert feedback["ambiguous_subjects"] == ["花鼓"]
    assert not feedback["matched_subjects"]


def test_knowledge_answer_passes_partial_match_feedback_to_model():
    result = RetrievalResult(
        evidence=(_evidence(),), status=EvidenceStatus.FRESH,
        requested_mode=RetrievalMode.VECTOR,
        match_status="partial", matched_subjects=("安塞腰鼓",),
        missing_subjects=("陕北说书",), feedback="本地资料未覆盖陕北说书",
    )

    class _Retrieval:
        async def retrieve(self, request):
            return result

    model = _Model()
    service = KnowledgeAnswerService(_Retrieval(), model)
    answer = asyncio.run(service.answer(question="安塞腰鼓和陕北说书分别是什么？"))
    assert answer.status == "answered"
    feedback = model.payload["retrieval_feedback"]
    assert feedback["match_status"] == "partial"
    assert feedback["missing_subjects"] == ["陕北说书"]
    assert "陕北说书" in feedback["feedback"]


def test_retrieval_query_does_not_treat_modal_words_as_pronouns():
    from Agent.orchestration.knowledge_answer import _retrieval_query

    prior = (("陕西皮影戏有什么特色？", "资料"),)
    assert _retrieval_query("陕西皮影戏应该怎么参观？", prior) == "陕西皮影戏应该怎么参观？"
    assert _retrieval_query("安塞腰鼓尤其有名吗？", prior) == "安塞腰鼓尤其有名吗？"
    assert _retrieval_query("它用的是什么唱腔？", prior) == "陕西皮影戏有什么特色？\n它用的是什么唱腔？"


def test_dismissed_topic_is_not_a_reference_to_the_previous_project():
    from Agent.orchestration.knowledge_answer import _retrieval_query

    previous = (("甲地木偶戏", "木偶表演。"),)
    for question in ("我先不谈这个，灯笼是怎么糊的？", "这个先放一放。山里的锣声是做什么的？",
                     "换个话题，那个扎纸的手艺怎么学？", "河边唱歌的老人是谁？他以前学过戏吗？"):
        assert _retrieval_query(question, previous) == question
    for question in ("这个怎么做？", "先不谈这个的历史，它的唱腔呢？",
                     "它的材料是什么?一般在哪儿制作？", "传承人是谁？他是怎么学会的？"):
        assert _retrieval_query(question, previous) == "甲地木偶戏\n" + question


def test_followup_preserves_current_question_for_catalog_retrieval():
    from Agent.knowledge import CorpusKnowledgeRetriever, InMemoryVectorIndex, KnowledgeChunk, RetrievalRequest
    from Agent.knowledge.retrieval.entity_catalog import EntityCatalog, EntityEntry
    from Agent.orchestration.knowledge_answer import _retrieval_query

    async def run():
        async def embed_query(_):
            return [1.0]

        index = InMemoryVectorIndex()
        project_id = "heritage-7"
        catalog = EntityCatalog([
            EntityEntry(entity_id=project_id, name="华州皮影"),
            EntityEntry(entity_id="heritage-8", name="安塞腰鼓"),
        ])
        chunks = [
            KnowledgeChunk(doc_id=key, chunk_id=key + "::c0000", chunk_index=0, content=title,
                           metadata={"scope": "public", "title": title, "heritage_id": project_id,
                                     "catalog_digest": "test"})
            for key, title in ((project_id, "华州皮影"), (project_id + "-lists", "华州皮影 · 名录"))
        ]
        await index.add(chunks, [[1.0], [1.0]])
        retriever = CorpusKnowledgeRetriever(
            embedding_provider=SimpleNamespace(embed_query=embed_query), index=index, catalog=catalog,
        )
        query = _retrieval_query("它的名录编号？", (("华州皮影", "资料"),))
        result = await retriever.retrieve(RetrievalRequest(query=query, top_k=1))
        assert result.evidence[0].provenance["doc_id"] == project_id + "-lists"
        turns = (("安塞腰鼓\n特色", "旧回答"), ("华州皮影", "另一项目"), ("它的特色？", "安塞腰鼓"))
        query = _retrieval_query("它的名录编号？", turns)
        assert query.splitlines() == ["安塞腰鼓 特色", "华州皮影", "它的特色？", "它的名录编号？"]
        result = await retriever.retrieve(RetrievalRequest(query=query, top_k=1))
        assert result.matched_subjects == ("华州皮影",)
        assert result.evidence[0].provenance["doc_id"] == project_id + "-lists"
        long_prior = (("华州皮影" + "甲" * 496, "资料"),)
        query = _retrieval_query("它的\n名录编号？", long_prior)
        assert len(query) <= 500 and catalog.split_context(query)[1] == "它的 名录编号？"

    asyncio.run(run())
