"""Public catalog integration contracts. Fixtures here are synthetic."""
import hashlib
import json

import pytest

from Agent.infrastructure.knowledge_graph.catalog_graph import project_catalog
from Agent.infrastructure.knowledge_graph.project_reader import location_from_row
from Agent.knowledge.ingestion.catalog_snapshot import corpus_preview, read_catalog
from Agent.knowledge.ingestion.ingest import chunk_content, preview_manifest
from Agent.orchestration.report.professional_report import _amap_marker_url, _amap_navigation_url


def _project():
    return dict(
        id=7, public_id="test-project", name="样例", category="甲", level="国家级",
        aliases=["别名"], description="公开简介", region="甲地",
        sections=[dict(title="历史", text="公开章节", sources=["ref"])],
        sources=[dict(id="ref", title="参考资料")],
        people=[dict(id="person-1", name="人物甲", relation_type="艺人", description="甲师从乙",
                     designations=[dict(level="县级")]),
                dict(id="person-2", name="人物乙", relation_type="历史人物")],
        regions=[dict(id="r1", name="同名镇", is_distribution=True, role="流布"),
                 dict(id="r2", name="同名镇", is_distribution=False, role="另一申报地")],
        organizations=[dict(id="org", name="文化馆", role="承办单位")],
        recognitions=[dict(id="a", name="甲项目", number="相同编号", level="国家级",
                           applicants=["甲地", "乙地"], protection_units_at_source=["二馆", "一馆"],
                           protection_pairs={"甲地": "一馆", "乙地": "二馆"}),
                      dict(id="b", name="乙项目", number="相同编号", level="省级")],
        places=[dict(id="site", name="剧院", kind="历史展演地", navigation=True)],
        review_notes="不公开",
    )


def _catalog(projects):
    data = dict(version=1, projects=projects, news=[], policies=[])
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {**data, "digest": hashlib.sha256(raw.encode()).hexdigest()}


def test_requires_matching_digest_and_unique_identity(tmp_path):
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(_catalog([_project()])), encoding="utf8")
    assert read_catalog(path)["projects"][0]["id"] == 7
    payload = _catalog([_project()])
    payload["projects"].clear()
    path.write_text(json.dumps(payload), encoding="utf8")
    with pytest.raises(ValueError, match="摘要"):
        read_catalog(path)
    path.write_text(json.dumps(_catalog([_project(), _project()])), encoding="utf8")
    with pytest.raises(ValueError, match="身份"):
        read_catalog(path)
    with pytest.raises(ValueError):
        read_catalog(tmp_path / "missing")


def test_long_section_title_keeps_full_text_in_corpus():
    project = _project()
    project["name"] = "甲" * 200
    section = project["sections"][0]
    section["title"] = "乙" * 80
    result = corpus_preview(_catalog([project]), "test-catalog")
    preview = preview_manifest(result.manifest_bytes, corpus_id="test-catalog")
    doc = next(d for d in preview.documents if d.doc_id == "heritage-7-s1")
    assert doc.title.endswith("…")
    assert doc.content == f"{project['name']} · {section['title']}\n{section['text']}"


def test_graph_distinguishes_entities_and_omits_unproven_relationships():
    data = _catalog([_project()])
    projection = project_catalog(data)
    assert len(projection.nodes["Region"]) == len(projection.nodes["Recognition"]) == 2
    assert len(projection.edges["LOCATED_AT"]) == len(projection.edges["RELATED_AREA"]) == 1
    assert projection.nodes["Recognition"]["Recognition:a"]["protection_pairs"] == ["甲地：一馆", "乙地：二馆"]
    assert len(projection.edges["INVOLVES"]) == 2
    assert len(projection.edges["HAS_LEVEL"]) == 2
    assert len(projection.edges["HAS_INHERITOR"]) == 1
    assert projection.edges["HAS_INHERITOR"][0]["fields"]["level"] == "县级"
    assert not {"STUDIED_UNDER", "NEAR", "ORIGINATED_IN"}.intersection(projection.edges)
    assert projection.edges["HAS_PLACE"][0]["fields"]["navigation"] is False


def test_corpus_preserves_public_sources_and_keeps_document_types_separate():
    data = _catalog([_project()])
    project = data["projects"][0]
    project["recognitions"][0].update(batch=2, year=2008, list_name="第一批扩展项目名录")
    project["people"][0].update(person_sources=["bio"])
    project["people"][0]["designations"][0].update(sources=["award"])
    project["sources"].extend([dict(id="bio", title="人物介绍"), dict(id="award", title="个人认定公告")])
    assert project_catalog(data).nodes["Recognition"]["Recognition:a"]["list_name"] == "第一批扩展项目名录"
    data["policies"].append(dict(id=1, title="示例条例", content="文" * 950))
    data["news"].append(dict(id=1, title="示例资讯", content="资讯文字"))
    result = corpus_preview(data, "test-catalog")
    preview = preview_manifest(result.manifest_bytes, corpus_id="test-catalog")
    assert result.manifest_hash == preview.manifest_hash
    assert len(chunk_content("字" * 950)) == 2
    docs = {doc.doc_id: doc for doc in preview.documents}
    assert "甲地对应保护单位：一馆" in docs["heritage-7-lists"].content
    assert "第2批公布" in docs["heritage-7-lists"].content
    assert "第一批扩展项目名录" in docs["heritage-7-lists"].content
    assert "人物介绍、个人认定公告" in docs["heritage-7-p1"].source
    assert docs["heritage-7-s1"].source == "参考资料"
    assert docs["heritage-7-s1"].metadata["heritage_id"] == "heritage-7"
    for key in ("news-1", "policies-1"):
        assert "heritage_id" not in docs[key].metadata
    assert not any("不公开" in doc.content for doc in docs.values())


@pytest.mark.asyncio
async def test_published_retrieval_checks_index_snapshot_and_pointer(tmp_path, monkeypatch):
    from Agent.knowledge.indexes.embeddings import HashingEmbeddingProvider
    from Agent.knowledge.indexes.vector_index import InMemoryVectorIndex
    from Agent.knowledge.ingestion.ingestion import (
        CorpusIngestionError, CorpusIngestionService, InMemoryCorpusRevisionStore,
    )
    from Agent.knowledge.protocols import RetrievalRequest

    class TestProvider(HashingEmbeddingProvider):
        production_semantic_embedding = True

    def snapshot(description):
        data = _catalog([{**_project(), "description": description}])
        path.write_text(json.dumps(data), encoding="utf8")
        return data

    path = tmp_path / "snapshot.json"
    provider = TestProvider()
    indexes = {}
    service = CorpusIngestionService(
        store=InMemoryCorpusRevisionStore(),
        index_factory=lambda key: indexes.setdefault(key, InMemoryVectorIndex()),
    )

    async def publish(data):
        raw = corpus_preview(data, "test-catalog").manifest_bytes
        revision = service.create_revision(
            corpus_id="test-catalog", raw_manifest=raw, corpus_title="示例目录",
        )
        key = revision.revision_id
        service.validate_revision(key, raw_manifest=raw)
        await service.index_revision(key, raw_manifest=raw, embedding_provider=provider)
        service.publish_revision("test-catalog", key)
        return key

    def assemble():
        return service.assemble_published_retrieval(
            "test-catalog", embedding_provider=provider, catalog_path=str(path),
        )

    old = await publish(snapshot("原资料"))
    previous = assemble()
    # 模拟低分辨率时钟，同一版本撤回重发时连时间戳也相同。
    monkeypatch.setattr("Agent.knowledge.ingestion.ingestion._utc_now_iso",
                        lambda: "2026-11-01T00:00:00.000000+00:00")
    current = await publish(snapshot("新资料"))
    request = RetrievalRequest(query="样例")
    with pytest.raises(CorpusIngestionError, match="目录已更新"):
        await previous.retrieve(request)
    reader = assemble()
    assert (await reader.retrieve(request)).evidence
    indexes[current] = indexes[old]
    with pytest.raises(CorpusIngestionError, match="索引"):
        await assemble().retrieve(request)
    service.unpublish_corpus("test-catalog", expected_revision_id=current)
    with pytest.raises(CorpusIngestionError, match="撤回"):
        await reader.retrieve(request)
    # 重建后可能复用同一个 revision_id，原连接也必须失效。
    assert service.publish_revision("test-catalog", current).published_at == "2026-11-01T00:00:00.000000+00:00"
    with pytest.raises(CorpusIngestionError, match="切换"):
        await reader.retrieve(request)


@pytest.mark.asyncio
async def test_corpus_publish_rechecks_snapshot_after_indexing(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from Agent.scripts import sync_heritage_corpus as command

    path = tmp_path / "snapshot.json"
    data = _catalog([_project()])
    path.write_text(json.dumps(data), encoding="utf8")
    preview = corpus_preview(data, "test-catalog")
    record = SimpleNamespace(revision_id="old")

    async def index(*args, **kwargs):
        changed = _catalog([{**_project(), "description": "构建期间更新"}])
        path.write_text(json.dumps(changed), encoding="utf8")
        return record

    context = SimpleNamespace(
        corpus_id="test-catalog", env={"AGENT_CATALOG_SNAPSHOT": str(path)},
        model_path="test", store=SimpleNamespace(get_corpus=lambda _: None),
        health=lambda _: {"healthy": True},
        service=SimpleNamespace(
            create_revision=lambda **kwargs: record, validate_revision=lambda *args, **kwargs: None,
            index_revision=index, publish_revision=lambda *args: pytest.fail("不可发布旧索引"),
        ),
    )
    monkeypatch.setattr(command, "LocalBgeEmbeddingProvider", lambda _: SimpleNamespace(close=lambda: None))
    with pytest.raises(ValueError, match="目录已变更"):
        await command._execute(context, "import", preview, None)


@pytest.mark.parametrize("unsafe", [
    {"precision": "approximate"}, {"navigation": False}, {"coordinate_system": "WGS84"},
    {"longitude": True}, {"latitude": False}, {"longitude": 10 ** 400},
])
def test_reference_points_do_not_create_navigation_or_project_distance(unsafe):
    exact = dict(id=4, name="示例", region="甲地", longitude=108.3, latitude=34.6,
                 navigation=True, precision="exact", coordinate_system="GCJ-02")
    reference = {**exact, **unsafe}
    assert location_from_row(exact).longitude == "108.3"
    assert location_from_row(reference).longitude is None
    assert not _amap_navigation_url(reference, exact, "walking")
    assert not _amap_marker_url(reference)
    assert _amap_navigation_url(exact, exact, "walking")


def test_report_navigation_requires_known_coordinate_origin():
    from types import SimpleNamespace

    from Agent.orchestration.report.simplified_report import _place_coordinates

    site = SimpleNamespace(name="样例展馆")
    day = SimpleNamespace(items=[SimpleNamespace(kind="poi", place=site)])
    plan = SimpleNamespace(days=[day])

    def points(provider, **fields):
        location = dict(name=site.name, longitude=108.3, latitude=34.6, precision="exact")
        record = {"source": "lookup_travel_location",
                  "result": {"location": {**location, **fields}, "capability": {"provider": provider}}}
        return _place_coordinates(plan, {"r": record}, {})

    assert not points("other")
    assert not points("amap_geocoding", coordinate_system="WGS84")
    assert not points("amap_geocoding", navigation=False)
    assert not points("amap_geocoding", precision="region")
    assert not points("amap_geocoding", longitude=True)
    assert not points("amap_geocoding", latitude=10 ** 400)
    assert points("amap_geocoding")[site.name]["coordinate_system"] == "GCJ-02"
    assert points("other", coordinate_system="GCJ-02", navigation=True)[site.name]["navigation"]
