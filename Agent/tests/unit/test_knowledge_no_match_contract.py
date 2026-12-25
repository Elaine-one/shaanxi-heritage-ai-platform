# -*- coding: utf-8 -*-
"""未注入实体目录的 generic 路径：无证据时 match_status 必须为 no_match。"""
import asyncio

from Agent.knowledge.protocols import RetrievalMode, RetrievalRequest
from Agent.knowledge.retrieval.corpus_retrieval import CorpusKnowledgeRetriever


class _Embedding:
    async def embed_query(self, query):
        return [0.0, 0.0]


class _Index:
    async def query(self, vector, top_k, *, allowed_scopes=None):
        return []

    async def lexical_query(self, query, top_k, *, allowed_scopes):
        return []


def test_generic_no_hits_has_consistent_no_match_status():
    retriever = CorpusKnowledgeRetriever(
        embedding_provider=_Embedding(), index=_Index(), catalog=None)
    result = asyncio.run(retriever.retrieve(RetrievalRequest(
        query="完全无关的外太空问题", mode=RetrievalMode.VECTOR, top_k=3)))
    assert result.evidence == ()
    assert result.no_match is True
    assert result.match_status == "no_match"
