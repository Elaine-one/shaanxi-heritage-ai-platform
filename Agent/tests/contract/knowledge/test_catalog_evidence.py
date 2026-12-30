"""公开目录中的主体、关系与证据边界。"""

from types import SimpleNamespace

import pytest

from Agent.knowledge.indexes.chroma_index import ChromaVectorIndex
from Agent.knowledge.indexes.vector_index import ChunkHit, InMemoryVectorIndex
from Agent.knowledge.ingestion.catalog_snapshot import entities
from Agent.knowledge.ingestion.ingestion import PublishedCorpusKnowledgeRetriever
from Agent.knowledge.models import KnowledgeChunk
from Agent.knowledge.protocols import RetrievalRequest
from Agent.knowledge.retrieval.corpus_retrieval import CorpusKnowledgeRetriever
from Agent.knowledge.retrieval.entity_catalog import DocumentReference, EntityCatalog, EntityEntry
from Agent.runtime.execution.profile import heritage_qa_policy
from Agent.runtime.session.context_binding import retrieve_run_knowledge_result


def _catalog():
    return EntityCatalog([
        EntityEntry("a", "甲地木偶戏", aliases=("旧木偶",)),
        EntityEntry("b", "乙地木偶戏", aliases=("旧木偶", "木头人")),
        EntityEntry("c", "鼓乐"),
    ], [
        DocumentReference("张甲", "person", "a-p1", "a", "1"),
        DocumentReference("张甲", "person", "b-p1", "b", "2"),
        DocumentReference("吕乙", "person", "a-p2", "a", "3"),
        DocumentReference("古老木偶的今天", "article", "news-1"),
    ])


def _chunk(doc_id, pid, text, scope="public"):
    meta = dict(title=text, scope=scope, catalog_digest="verified")
    if pid:
        meta["heritage_id"] = pid
    return KnowledgeChunk(chunk_id=doc_id + "::c0000", doc_id=doc_id, chunk_index=0,
                          content=text, metadata=meta)


async def _query(text, chunks, *, limit=3):
    async def embed(query):
        return [1.0]

    index = InMemoryVectorIndex()
    await index.add(chunks, [[1.0]] * len(chunks))
    retriever = CorpusKnowledgeRetriever(index=index, catalog=_catalog(),
                                         embedding_provider=SimpleNamespace(embed_query=embed))
    return await retriever.retrieve(RetrievalRequest(query=text, top_k=limit))


def test_longest_name_before_stopword_split_and_release_title_is_not_a_project():
    project = dict(id=5, name="乙地传统音乐", canonical_name="鼓乐（乙地传统音乐）",
                   aliases=["旧鼓乐（曾名）"],
                   recognitions=[dict(name="乙地古乐", list_name="某地省级名录")])
    catalog = entities(dict(projects=[project]))
    for value in ("鼓乐（乙地传统音乐）", "旧鼓乐", "旧鼓乐（曾名）", "乙地古乐"):
        analysis = catalog.analyze(value + "的名录编号")
        assert analysis.rewritten_query == "乙地传统音乐的名录编号"
        assert [s.entity_id for s in analysis.subjects] == ["heritage-5"]
    assert not catalog.analyze("某地省级名录").subjects


def test_qualified_unknown_name_and_embedded_alias_do_not_force_a_project():
    catalog = _catalog()
    assert not catalog.analyze("陌生地方鼓乐的申报地").subjects
    assert not catalog.analyze("我家孩子喜欢玩木头人吗？").subjects
    assert [s.entity_id for s in catalog.analyze("我想听鼓乐").subjects] == ["c"]


def test_person_number_resolves_only_the_designated_project_record():
    projects = [dict(id=i, name=name, people=[dict(id=i, name="张甲", designations=[dict(number=number)])])
                for i, name, number in [(1, "甲地木偶戏", "02-0123"), (2, "乙地木偶戏", "03-0123")]]
    catalog = entities(dict(projects=projects))
    person, = catalog.analyze("编号02-0123是谁").subjects
    assert [ref.doc_id for ref in person.references] == ["heritage-1-p1"]
    assert catalog.analyze("０２－０１２３").subjects[0].references == person.references
    for wrong in ("02-01234", "020123", "102-0123", "A02-0123", "02-0000"):
        assert not catalog.analyze(wrong).subjects


@pytest.mark.asyncio
async def test_candidate_capacity_does_not_count_near_names_or_conflate_equal_text():
    chunks = [_chunk(f"a-s{i}", "a", f"甲地木偶戏和乙地木偶戏都曾演出{i}") for i in range(8)]
    chunks += [_chunk("b", "b", chunks[0].content), _chunk("c", "c", "乙地木偶戏")]
    result = await _query("甲地木偶戏和乙地木偶戏", chunks, limit=2)
    assert {e.heritage_id for e in result.evidence} == {"a", "b"}
    assert not result.missing_subjects
    short = await _query("甲地木偶戏和乙地木偶戏", chunks, limit=1)
    assert short.match_status == "partial" and "容量" in short.feedback
    absent = await _query("甲地木偶戏和乙地木偶戏", chunks[:-2], limit=1)
    assert absent.missing_subjects == ("乙地木偶戏",)
    assert "容量" not in absent.feedback


@pytest.mark.asyncio
async def test_same_name_people_use_relationship_and_distinct_people_get_slots():
    chunks = [_chunk("a-p1", "a", "甲地木偶戏 · 张甲"),
              _chunk("a-p2", "a", "甲地木偶戏 · 吕乙"),
              _chunk("b-p1", "b", "乙地木偶戏 · 张甲")]
    result = await _query("张甲是谁", chunks)
    assert result.match_status == "ambiguous"
    assert not result.alternative_project_ids
    result = await _query("甲地木偶戏的张甲和吕乙的个人编号", chunks, limit=2)
    assert {e.provenance["doc_id"] for e in result.evidence} == {"a-p1", "a-p2"}
    assert result.match_status == "matched" and "未见个人编号" in result.feedback


@pytest.mark.asyncio
async def test_shared_alias_reports_every_project_even_when_only_one_fits():
    chunks = [_chunk("a", "a", "甲地木偶戏"), _chunk("b", "b", "乙地木偶戏")]

    async def embed(query):
        return [1.0]

    index = InMemoryVectorIndex()
    await index.add(chunks, [[1.0], [1.0]])
    published = PublishedCorpusKnowledgeRetriever(
        index=index, catalog=_catalog(), embedding_provider=SimpleNamespace(embed_query=embed),
        corpus_id="public", revision_id="current", allowed_scopes=frozenset({"public"}),
        check_catalog=lambda: "verified",
    )
    for limit in (1, 2):
        result = await published.retrieve(RetrievalRequest(query="旧木偶的表演特色", top_k=limit))
        assert result.match_status == "ambiguous"
        assert set(result.alternative_project_ids) == {"a", "b"}
        assert len(result.evidence) == limit
        assert all(item.provenance["revision_id"] == "current" for item in result.evidence)


@pytest.mark.asyncio
async def test_context_refers_to_last_named_turn_and_can_compare_or_switch():
    chunks = [_chunk("a", "a", "甲地木偶戏"), _chunk("b", "b", "乙地木偶戏"),
              _chunk("c", "c", "鼓乐")]
    prior = "甲地木偶戏\n乙地木偶戏\n它是哪一批？\n"
    assert (await _query(prior + "那它的编号呢？", chunks)).matched_subjects == ("乙地木偶戏",)
    assert set((await _query(prior + "它跟鼓乐有什么区别", chunks)).matched_subjects) == {
        "乙地木偶戏", "鼓乐",
    }
    assert (await _query(prior + "鼓乐是啥", chunks)).matched_subjects == ("鼓乐",)
    switch = await _query(prior + "换成甲地木偶戏，它哪年入选？", chunks)
    assert switch.matched_subjects == ("甲地木偶戏",)
    result = await _query("甲地木偶戏和乙地木偶戏\n后者呢", chunks)
    assert result.matched_subjects == ("乙地木偶戏",)


@pytest.mark.asyncio
async def test_description_can_use_corroborated_dense_hit_without_lexical_hits():
    async def dense(*args, **kwargs):
        return [ChunkHit(_chunk("a", "a", "崖壁上凿洞，村民在里面点油灯。"), 0.84),
                ChunkHit(_chunk("b", "b", "油灯"), 0.89)]

    async def empty(*args, **kwargs):
        return []

    retriever = CorpusKnowledgeRetriever(
        catalog=_catalog(), embedding_provider=SimpleNamespace(embed_query=empty),
        index=SimpleNamespace(query=dense, lexical_query=empty),
    )
    result = await retriever.retrieve(RetrievalRequest(query="村民在崖壁里点油灯的节日叫什么？"))
    assert [e.heritage_id for e in result.evidence] == ["a"]


@pytest.mark.asyncio
async def test_weak_description_needs_two_documents_and_keeps_identity_unconfirmed():
    async def empty(*args, **kwargs):
        return []

    async def dense(*args, **kwargs):
        return hits

    retriever = CorpusKnowledgeRetriever(
        catalog=_catalog(), embedding_provider=SimpleNamespace(embed_query=empty),
        index=SimpleNamespace(query=dense, lexical_query=empty),
    )
    query = RetrievalRequest(query="有个故事说灯火能照亮山洞，叫什么？")
    hits = [ChunkHit(_chunk("a-s1", "a", "灯火映在石壁上"), 0.82)]
    assert (await retriever.retrieve(query)).no_match
    hits.append(ChunkHit(_chunk("b", "b", "石壁上的图案"), 0.76))
    assert (await retriever.retrieve(query)).no_match
    hits[1] = ChunkHit(_chunk("a", "a", "石壁上的图案"), 0.76)
    result = await retriever.retrieve(query)
    assert result.match_status == "generic" and not result.matched_subjects
    assert len(result.evidence) == 1 and "仅供参考" in result.feedback


@pytest.mark.asyncio
async def test_related_provision_does_not_confirm_a_different_document_title():
    async def empty(*args, **kwargs):
        return []

    async def dense(*args, **kwargs):
        return [ChunkHit(_chunk("policies-1", None, "陕西省花舞条例\n第十条 展演"), 0.83),
                ChunkHit(_chunk("heritage-7", "heritage-7", "花舞"), 0.85)]

    retriever = CorpusKnowledgeRetriever(
        catalog=_policy_catalog(), embedding_provider=SimpleNamespace(embed_query=empty),
        index=SimpleNamespace(query=dense, lexical_query=empty),
    )
    result = await retriever.retrieve(RetrievalRequest(query="陕西省花舞补贴办法第十条"))
    assert result.match_status == "partial" and "文种" in result.feedback
    assert result.evidence[0].provenance["doc_id"] == "policies-1"


@pytest.mark.asyncio
async def test_published_chunk_cache_is_scoped_and_invalidated_after_add(tmp_path):
    index = ChromaVectorIndex(create=True, persist_dir=tmp_path, collection="bound-scopes")
    await index.add([_chunk("a", "a", "内部", "private")], [[1.0, 0.0]])
    for scope, count in [("private", 1), ("public", 0)]:
        assert len(await index.bound_chunks({"a"}, set(), allowed_scopes={scope})) == count
    await index.add([_chunk("a-s1", "a", "公开正文")], [[1.0, 0.0]])
    result = await index.bound_chunks({"a"}, set(), allowed_scopes={"public"})
    assert [c.content for c in result] == ["公开正文"]
    assert not await index.bound_chunks({"a"}, set(), allowed_scopes=set())


def test_joined_project_name_wins_over_shared_alias_but_not_partial_names():
    catalog = EntityCatalog([
        EntityEntry("a", "甲地套色年画", aliases=("年画",)),
        EntityEntry("b", "乙地木版年画", aliases=("年画",)),
    ], [DocumentReference("彩绘工坊", "organization", "a-orgs", "a")])
    pair = catalog.analyze("甲地的套色年画与乙地木版年画")
    assert [s.entity_id for s in pair.subjects] == ["a", "b"]
    assert catalog.analyze("年画").subjects[0].kind == "concept"
    assert not catalog.analyze("彩绘的工坊").subjects
    assert not catalog.analyze("甲地的套色瓷").subjects


@pytest.mark.asyncio
async def test_followup_keeps_prior_selection_and_flags_unspecified_singular():
    chunks = [_chunk("a", "a", "甲地木偶戏"), _chunk("b", "b", "乙地木偶戏")]
    prior = "甲地木偶戏和乙地木偶戏\n"
    assert (await _query(prior + "它的编号呢", chunks)).match_status == "ambiguous"
    assert (await _query(prior + "它们的编号呢", chunks)).match_status == "matched"
    last = await _query(prior + "后者呢？\n它的编号呢", chunks)
    assert last.matched_subjects == ("乙地木偶戏",)
    both = await _query(prior + "后者呢？\n它们的编号呢", chunks)
    assert set(both.matched_subjects) == {"甲地木偶戏", "乙地木偶戏"}
    subject = CorpusKnowledgeRetriever(index=None, catalog=_catalog(), embedding_provider=None)
    switched = subject._subject_analysis("甲地木偶戏\n月球织造节的来历？\n它的编号呢")
    assert not switched.subjects
    new_topic = "先不说它了，水上漂的彩灯怎么做？"
    assert not subject._subject_analysis(prior + new_topic).subjects
    assert not subject._subject_analysis(prior + new_topic + "\n它的材料呢？").subjects


def _policy_catalog():
    return entities(dict(projects=[dict(id=7, name="花舞")], policies=[
        dict(id=1, title="甲市花舞保护条例", content="甲市花舞保护条例\n甲发〔2024〕10号\n正文"),
        dict(id=2, title="乙市非物质文化遗产条例", content="正文\n引用其他文件\n乙发〔2020〕1号"),
    ]))


def test_policy_short_title_and_dispatch_number_retain_document_identity():
    catalog = _policy_catalog()
    for text in ("甲市的花舞条例", "查一下甲发〔２０２４〕１０号"):
        item, = catalog.analyze(text).subjects
        assert item.kind == "article" and item.name == "甲市花舞保护条例"
        assert item.references[0].doc_id == "policies-1"
    assert catalog.analyze("乙市非遗条例").subjects[0].references[0].doc_id == "policies-2"
    assert not catalog.analyze("乙发〔2020〕1号").subjects
    assert catalog.analyze("花舞").subjects[0].entity_id == "heritage-7"


@pytest.mark.asyncio
async def test_policy_heading_and_continuation_precede_incidental_cross_references():
    async def embed(query):
        return [1.0]

    index = InMemoryVectorIndex()
    texts = ["本条例第十二条所称的组织", "第十二条 主管部门应当", "建立档案。\n第十三条 其他事项"]
    chunks = [_chunk("policies-1", None, text).model_copy(
        update={"chunk_id": f"policies-1::c{i:04}", "chunk_index": i}
    ) for i, text in enumerate(texts)]
    chunks.append(_chunk("policies-2", None, "第十二条 其他规定"))
    await index.add(chunks, [[1.0]] * len(chunks))
    retriever = CorpusKnowledgeRetriever(index=index, catalog=_policy_catalog(),
                                         embedding_provider=SimpleNamespace(embed_query=embed))
    result = await retriever.retrieve(RetrievalRequest(query="花舞条例第12条", top_k=2))
    assert [e.content for e in result.evidence] == texts[1:]
    run = await retrieve_run_knowledge_result(
        knowledge_retrieval=retriever, profile_policy=heritage_qa_policy(),
        user_input="花舞条例第12条", thread_id="thread", actor_user_id=None,
    )
    assert [e.content for e in run.evidence] == [texts[1], texts[2], texts[0]]
    absent = await retriever.retrieve(RetrievalRequest(query="花舞条例第九十九条"))
    assert absent.match_status == "partial" and "第九十九条" in absent.missing_subjects
    assert "未定位" in absent.feedback
    wrong = await retriever.retrieve(RetrievalRequest(query="乙市花舞条例第十二条"))
    assert wrong.no_match and not wrong.evidence and "地区" in wrong.feedback
    pair = await retriever.retrieve(RetrievalRequest(query="甲市花舞保护条例和乙市非遗条例第十三条"))
    assert pair.match_status == "partial"
    assert "《乙市非物质文化遗产条例》返回的指定条首：未定位" in pair.feedback
    assert pair.missing_subjects == ("《乙市非物质文化遗产条例》第十三条",)


def test_supplemental_ranking_uses_uncovered_terms_only_after_admission():
    left = ChunkHit(_chunk("a", "a", "甲地木偶戏 演员服饰"), 0.07)
    right = ChunkHit(_chunk("b", "b", "乙地木偶戏 演员服饰"), 0.06)
    extra = ChunkHit(_chunk("b-s1", "b", "艺人的服饰"), 0.05)
    detail = ChunkHit(_chunk("a-s1", "a", "木偶的提线和手势"), 0.04)
    selected = CorpusKnowledgeRetriever._select(
        [left, right, extra, detail], 3, {"a", "b"}, [], detail="服饰和提线手势",
    )
    assert selected == [left, right, detail]
