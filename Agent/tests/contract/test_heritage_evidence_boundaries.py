"""同一份非遗证据在工具、研究回读、问答和报告中的展示边界。"""
import asyncio
import json

import pytest

from Agent.domain.research.projection import project_record
from Agent.knowledge.protocols import KnowledgeEvidence
from Agent.orchestration.knowledge_answer import _safe_evidence_text, _to_source
from Agent.orchestration.report.simplified_report import _collect_heritage_info
from Agent.tools.knowledge_tools import build_graph_tool
from shared.fact_policy import sanitize_heritage_payload


def _configure(tmp_path, monkeypatch, project):
    path = tmp_path / "registry.json"
    path.write_text(json.dumps({"projects": {"heritage-1": project}}), encoding="utf-8")
    monkeypatch.setenv("HERITAGE_VERIFICATION_REGISTRY", str(path))


def _graph(mode, rows):
    class Reader:
        def query(self, **kwargs):
            assert kwargs["heritage_id"] == 1
            return rows

    return asyncio.run(build_graph_tool(Reader()).func(mode=mode, heritage_id="heritage-1"))


@pytest.mark.parametrize("mode,person", [
    ("inheritors", {"name": "张甲", "level": "市级", "birth_year": 1950, "biography": "师从王乙"}),
    ("lineage", {"inheritor": "张甲", "teacher": "王乙", "path": ["张甲", "赵丙", "王乙"]}),
])
def test_people_rows_and_legacy_full_text_are_protected(tmp_path, monkeypatch, mode, person):
    _configure(tmp_path, monkeypatch, {"identity": {"level": "国家级"}})
    result = _graph(mode, [person])
    assert result["items"] == [] and result["count"] == 0
    assert "inheritors" in result["fact_credibility"]["redacted_fields"]
    legacy = {"items": [person], "count": 1}
    for query in ({"mode": mode, "heritage_id": "heritage-1"}, {}):
        record = {"source": "query_heritage_graph", "query": query,
                  "result": {"result": legacy, "full_result": {"result": legacy}}}
        for view in ("index", "summary", "text", "fields"):
            projected = project_record(record, view=view, fields="name,biography,inheritor,teacher,path")
            text = json.dumps(projected, ensure_ascii=False)
            assert all(value not in text for value in ("张甲", "王乙", "赵丙", "1950", "市级"))
    assert legacy["items"] == [person]


def test_verified_name_does_not_verify_person_details_or_lineage(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch, {
        "fields": {"inheritors": {"status": "verified", "value": "张甲"}},
        "identity": {"level": "国家级"},
    })
    rows = [{"name": "张甲", "level": "市级", "biography": "师从王乙"}, {"name": "王乙"}]
    result = _graph("inheritors", rows)
    assert result["items"] == [{"name": "张甲"}]
    assert _graph("lineage", [{"teacher": "王乙", "inheritor": "张甲"}])["items"] == []
    monkeypatch.delenv("HERITAGE_VERIFICATION_REGISTRY")
    assert _graph("inheritors", rows)["items"] == []


def _evidence(text):
    return KnowledgeEvidence(source_type="vector", heritage_id="heritage-1", content=text,
                             provenance={"title": "地方曲艺", "chunk_id": "heritage-1::c0003"},
                             score=1.0)


def _rag(item):
    return {"source": "search_heritage_knowledge",
            "result": {"evidence": [item.model_dump(mode="json")]}}


@pytest.mark.parametrize("broken", [True, False])
def test_unavailable_registry_withholds_unlabelled_chunk_but_keeps_origin(tmp_path, monkeypatch, broken):
    monkeypatch.delenv("HERITAGE_VERIFICATION_REGISTRY", raising=False)
    if broken:
        path = tmp_path / "broken.json"
        path.write_text("{", encoding="utf-8")
        monkeypatch.setenv("HERITAGE_VERIFICATION_REGISTRY", str(path))
    item = _evidence("与王乙共同演出。\n【相关制品】张甲作品。")
    record = _rag(item)
    projected = sanitize_heritage_payload(record["result"])["evidence"][0]
    assert projected["provenance"]["chunk_id"] == "heritage-1::c0003"
    assert _to_source(1, item).title == "地方曲艺"
    outputs = [projected, _safe_evidence_text(item), _to_source(1, item).excerpt,
               project_record(record, view="text"), _collect_heritage_info({1: record}, "heritage-1")]
    for output in outputs:
        assert "王乙" not in str(output) and "张甲" not in str(output)
    assert "王乙" in item.content


def test_registered_project_without_verified_fields_keeps_ordinary_material(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch, {"fields": {}, "identity": {}})
    item = _evidence("【基本内容与特征】表演以唱为主。\n【传承人】张甲")
    assert "表演以唱为主" in _safe_evidence_text(item)
    assert "张甲" not in _safe_evidence_text(item)


def test_identity_is_consistent_with_or_without_graph_and_any_order(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch, {
        "identity": {"level": {"status": "conflict", "value": "国家级", "note": "旧省级"},
                     "batch": {"status": "conflict", "value": "第二批（2008年）；省第一批"}},
        "inheritor_names": ["张甲"],
    })
    item = _evidence("《地方曲艺》\n级别：旧省级｜类别：曲艺｜地区：某市｜批次：旧一批\n【历史渊源】唱腔独特。")
    rag = _rag(item)
    graph = {"result": {"items": [{"heritage_id": "heritage-1", "name": "地方曲艺",
                                   "level": "旧省级", "batch": "旧一批", "category": "曲艺"}]}}
    projected = sanitize_heritage_payload(rag["result"])
    assert projected == sanitize_heritage_payload(projected)
    for output in (projected, _safe_evidence_text(item), _to_source(1, item).excerpt,
                   project_record(rag, view="text")):
        text = json.dumps(output, ensure_ascii=False)
        assert "旧省级" not in text and "旧一批" not in text
        assert "国家级" in text and "第二批（2008年）；省第一批" in text and "唱腔独特" in text
    for records in ([rag], [graph], [rag, graph], [graph, rag]):
        info = _collect_heritage_info(dict(enumerate(records)), "heritage-1")
        assert info["level"] == "国家级" and info["batch"] == "第二批（2008年）；省第一批"
        assert "旧一批" not in str(info)
        if len(records) == 2:
            assert info["_sources"] == ["knowledge_graph", "rag_evidence"]


def test_repeated_verification_sources_leave_room_for_paged_text(tmp_path, monkeypatch):
    from Agent.domain.research.projection import encoded

    source = {"url": "https://example.org/" + "x" * 470, "verified_at": "2026-12-20"}
    _configure(tmp_path, monkeypatch, {"identity": {
        key: {"status": "verified", "value": value, "source": source}
        for key, value in (("level", "国家级"), ("batch", "第二批"), ("region", "某市"), ("category", "曲艺"))
    }})
    record = _rag(_evidence("级别：旧值｜批次：旧批次\n" + "唱腔独特。" * 250))
    page = project_record(record, view="text")
    assert len(encoded(page)) <= 2000
    assert page["projection"]["next_text_offset"] > 0
    assert source in page["fact_credibility"]["sources"].values()
    assert len(page["fact_credibility"]["source_refs"]) == 3
    assert "国家级" in page["result"]["excerpt"] and "旧值" not in encoded(page)


def test_graph_fields_take_priority_over_unverified_rag_in_both_orders(monkeypatch):
    monkeypatch.delenv("HERITAGE_VERIFICATION_REGISTRY", raising=False)
    rag = _rag(_evidence("《地方曲艺》\n级别：省级｜类别：曲艺｜地区：某市｜批次：第一批"))
    graph = {"result": {"items": [{"heritage_id": "heritage-1", "name": "地方曲艺", "level": "市级"}]}}
    for records in ([rag, graph], [graph, rag]):
        info = _collect_heritage_info(dict(enumerate(records)), "heritage-1")
        assert info["level"] == "市级" and info["category"] == "曲艺"
