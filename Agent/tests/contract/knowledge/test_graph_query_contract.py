"""Contract tests for graph filters, evidence references and bounded result pages."""
import asyncio
from unittest.mock import Mock

import pytest

from Agent.core.contracts import ErrorCode, HarnessRuntimeError
from Agent.infrastructure.knowledge_graph.graph_references import attach_references
from Agent.infrastructure.knowledge_graph.neo4j_reader import Neo4jHeritageGraphReader
from Agent.runtime.middlewares.loop_detection import extract_fingerprint
from Agent.tools.knowledge_tools import build_graph_tool, graph_descriptor
from Agent.tools.research_records import capture_research_tool


class RecordingReader(Neo4jHeritageGraphReader):
    def __init__(self, rows=()):
        self.rows = rows
        self.calls = []

    def _read(self, query, params, *, source_mode=None):
        self.calls.append((query, params, source_mode))
        start = params.get("offset", 0)
        return self.rows[start:start + params.get("limit", len(self.rows))]


def call(reader, **args):
    return asyncio.run(build_graph_tool(reader).func(**args))


@pytest.mark.parametrize("args", [
    {}, {"mode": "not_supported"}, {"mode": "region"}, {"mode": "region", "subject": " \t "},
    {"mode": "dynasty", "subject": 123},
    {"mode": "region", "subject": "甲", "heritage_id": "heritage-1"},
    {"mode": "region", "subject": "甲", "relation": "category"},
    {"mode": "timeline", "subject": "甲"},
    {"mode": "people", "heritage_id": "heritage-0"},
    {"mode": "people", "heritage_id": "heritage-7", "level": "省级"},
    {"mode": "projects", "name": "甲", "unexpected": True},
    {"mode": "projects", "name": " ", "year": 2007},
    {"mode": "projects", "region": "甲、、乙"},
    {"mode": "projects", "region_scope": "display", "name": "甲"},
    {"mode": "projects", "region": "甲", "region_match": "unknown"},
    {"mode": "projects", "region": "甲", "region_scope": "none"},
    {"mode": "projects", "region": "甲", "protection_unit": "乙"},
    {"mode": "projects", "batch": True},
    {"mode": "projects", "has_protection_unit": "true"},
    {"mode": "projects", "has_protection_unit": False, "protection_unit": "甲馆"},
    {"mode": "nearby", "heritage_id": "heritage-1", "region": "甲"},
    {"mode": "related", "heritage_id": "heritage-1"},
    {"mode": "related", "relation": "level", "heritage_id": "heritage-1", "subject": "甲"},
    {"mode": "organizations", "role": "某角色"},
    {"mode": "recognitions", "heritage_id": "heritage-1", "offset": True},
    {"mode": "recognitions", "heritage_id": "heritage-1", "offset": -1},
    {"mode": "recognitions", "heritage_id": "heritage-1", "year": None},
    {"mode": "places", "heritage_id": "heritage-1", "organization": "甲"},
])
def test_incompatible_conditions_fail_before_connecting(args):
    reader = RecordingReader()
    with pytest.raises(HarnessRuntimeError) as exc:
        call(reader, **args)
    assert exc.value.code is ErrorCode.VALIDATION_ERROR
    assert not reader.calls


def test_recognition_filters_share_a_record_and_require_explicit_pairing():
    reader = RecordingReader()
    call(reader, mode="recognitions", heritage_id="heritage-7", level="乙", batch=3,
         year=2012, applicant="甲区", protection_unit="甲馆")
    query, params, _ = reader.calls[0]
    assert all(f"r.{key} = ${key}" in query for key in ("level", "year", "batch"))
    assert "r.protection_pairs" in query and "甲馆" not in query and params["protection_unit"] == "甲馆"


def test_protection_filter_is_bound_to_each_recognition_not_organization_text():
    reader = RecordingReader()
    call(reader, mode="recognitions", heritage_id="heritage-7", has_protection_unit=True)
    query, params, _ = reader.calls[0]
    assert "r.protection_units_at_source" in query and "HAS_ORGANIZATION" not in query
    assert params["has_protection_unit"] is True


def test_project_search_recognition_names_and_region_roles_are_parameterized():
    reader = RecordingReader([{"project": {"id": 1, "name": "甲", "region": "地方"}}])
    call(reader, mode="projects", name="旧称", region="甲县、乙县", region_scope="applicant",
         level="国家级", person="甲人", organization="乙社")
    query, params, mode = reader.calls[0]
    assert "r.name = $name" in query and "r.applicants" in query
    assert "all(term IN" in query and "LOCATED_AT" not in query
    assert "INVOLVES" in query and "HAS_ORGANIZATION" in query
    assert params["name"] == "旧称" and "旧称" not in query and mode == "projects"


def test_paging_has_no_duplicates_and_does_not_report_exact_page_as_truncated():
    reader = RecordingReader([{"id": i, "name": f"项目{i}"} for i in range(1, 5)])
    args = dict(mode="related", heritage_id="heritage-5", relation="level", limit=2)
    first = call(reader, **args)
    last = call(reader, **args, offset=first["next_offset"])
    assert first["count"] == 2 and first["has_more"] and first["status"] == "truncated"
    assert last["count"] == 2 and last["next_offset"] is None and not last["has_more"]
    assert [item["id"] for item in first["items"] + last["items"]] == [1, 2, 3, 4]
    query, params, _ = reader.calls[-1]
    assert "SKIP $offset LIMIT $limit" in query and params["limit"] == 3
    assert call(reader, **args, offset=4)["status"] == "page_empty"


def test_different_modes_disclose_incomplete_data():
    reader = RecordingReader()
    assert call(reader, mode="timeline")["status"] == "unrecorded_relation"
    assert call(reader, mode="people", heritage_id="heritage-2")["status"] == "no_match"
    reader.rows = [{"recognition_id": "list-a", "name": "甲", "batch": 1, "number": "A"}]
    result = call(reader, mode="recognitions", heritage_id="heritage-1")
    assert result["missing_fields"] == [{"row": 1, "fields": ["year"]}]


@pytest.mark.parametrize("mode,offset,status", [
    ("people", 0, "no_match"),
    ("lineage", 0, "unrecorded_relation"),
    ("organizations", 3, "page_empty"),
])
def test_empty_graph_page_keeps_query_id_out_of_research_evidence(mode, offset, status):
    reader = RecordingReader()
    store = Mock()
    store.record.return_value = "record"
    resolver = Mock()
    resolver.return_value.persistence.research_store = store
    tool = capture_research_tool(build_graph_tool(reader), resolver)
    args = dict(heritage_id="heritage-7", thread_id="thread", actor_user_id="actor", run_id="run")
    result = asyncio.run(tool.func(mode=mode, offset=offset, **args))
    assert result["status"] == status and "observation_binding" not in result
    record = store.record.call_args.kwargs
    assert record["query"]["heritage_id"] == "heritage-7"
    assert "heritage_id" not in record["result"]

    reader.rows = [{"name": "甲", "role": "传习人员"}]
    matched = asyncio.run(tool.func(mode="people", **args))
    assert matched["observation_binding"]["heritage_ids"] == ["heritage-7"]


def test_area_role_does_not_imply_literal_applicant():
    ref = {"digest": "rev", "region_matches": [
        {"scope": "related", "role": "名录申报地区", "name": "甲区"}]}
    reader = RecordingReader([{"id": 7, "name": "项目", "_reference": ref}])
    broad = call(reader, mode="region", subject="甲区")
    assert broad["references"][0]["region_matches"] == ref["region_matches"]
    assert "applicant" in broad["scope"]
    reader.rows = []
    literal = call(reader, mode="region", subject="甲区", region_scope="applicant")
    assert literal["status"] == "no_match" and "新旧地名" in literal["scope"]
    query = reader.calls[-1][0]
    assert "r.applicants" in query and "RELATED_AREA" not in query and "LOCATED_AT" not in query


def test_personal_recognition_source_uses_stable_identifiers():
    catalog = {"digest": "revision", "projects": [{
        "id": 7, "public_id": "entry", "sources": [{"id": "s2", "title": "公告原文"}],
        "people": [
            {"id": "a", "name": "同名", "relation_id": "link-a", "designations": []},
            {"id": "b", "name": "同名", "relation_id": "link-b", "designations": [
                {"project_recognition_id": "wrong", "sources": ["s1"], "level": "市级"},
                {"project_recognition_id": "right", "sources": ["s2"], "level": "市级"}]},
            {"id": "b", "name": "同名", "relation_id": "link-other", "designations": [],
             "person_sources": ["unrelated"]},
        ],
    }]}
    rows = [{"entity_key": "Person:b", "name": "同名", "level": "市级", "recognition_id": "right"}]
    attach_references(rows, catalog, "inheritors", {"heritage_id": 7})
    result = call(RecordingReader(rows), mode="inheritors", heritage_id="heritage-7")
    assert result["catalog_digest"] == "revision"
    assert result["references"] == [{"project_id": "entry", "relation_id": "link-b",
                                     "entity_key": "Person:b", "source_ids": ["s2"], "source_title": "公告原文"}]


def test_reverse_lookup_cites_matched_role_not_the_project_introduction():
    catalog = {"digest": "rev", "projects": [{
        "id": 3, "public_id": "entry", "introduction_sources": ["intro"],
        "sources": [{"id": "role", "title": "原始记录"}],
        "people": [
            {"id": "a", "relation_type": "角色甲", "relation_id": "other", "sources": ["other"]},
            {"id": "a", "relation_type": "角色乙", "relation_id": "correct", "sources": ["role"]},
        ],
    }]}
    rows = [{"project": {"id": 3}, "entity_hits": [{"key": "Person:a", "role": "角色乙"}]}]
    attach_references(rows, catalog, "projects", {"person": "同名"})
    ref = rows[0]["_reference"]
    assert ref["source_ids"] == ["role"] and ref["source_title"] == "原始记录"
    assert ref["entity_matches"][0]["relation_id"] == "correct"


def test_applicant_hits_are_restricted_to_the_explicit_pair():
    reader = RecordingReader([{"project": {"id": 1, "name": "甲"}}])
    call(reader, mode="projects", region="甲县、乙县", region_scope="applicant",
         region_match="any", protection_unit="乙馆")
    query, params, _ = reader.calls[0]
    assert "name:split(pair, '：')[0]" in query and "pair:pair" in query
    assert params["protection_unit"] == "乙馆" and "乙馆" not in query


def test_tool_fingerprint_covers_all_declared_fields():
    tool = graph_descriptor()
    for field in tool.input_schema["properties"]:
        assert extract_fingerprint(tool.name, {field: "甲"}) != extract_fingerprint(tool.name, {field: "乙"})


@pytest.mark.parametrize("field,left,right", [
    ("region", "陕西省西安市", "西安市"),
    ("place", "陕西场馆", "场馆"),
    ("name", "甲 乙", "甲乙"),
    ("name", "典礼（甲）", "典礼(甲)"),
])
def test_graph_fingerprint_preserves_literal_match_fields(field, left, right):
    def key(value):
        return extract_fingerprint("query_heritage_graph", {"mode": "projects", field: value})
    assert key(left) != key(right)
    assert key(None) != extract_fingerprint("query_heritage_graph", {"mode": "projects"})


@pytest.mark.parametrize("relation", ["category", "region", "level"])
def test_related_requires_both_endpoints_published(relation):
    reader = RecordingReader()
    call(reader, mode="related", relation=relation, heritage_id="heritage-1")
    query = reader.calls[0][0]
    assert "coalesce(h1.delisted, false) = false" in query
    assert "coalesce(h2.delisted, false) = false" in query


@pytest.mark.parametrize("mode,row", [
    ("projects", {"project": {"id": 99}}),
    ("projects", {"project": {"id": 1, "public_id": "different"}}),
    ("people", {"entity_key": "Person:b", "role": "讲述人"}),
    ("people", {"entity_key": "Person:a", "role": "编剧"}),
    ("inheritors", {"entity_key": "Person:a", "recognition_id": "other"}),
])
def test_release_digest_does_not_authorize_unlinked_records(mode, row):
    catalog = {"digest": "current", "projects": [
        {"id": 1, "public_id": "project", "people": [
            {"id": "a", "relation_type": "讲述人", "designations": [], "sources": []}]}]}
    with pytest.raises(ValueError):
        attach_references([row], catalog, mode, {"heritage_id": 1})


def test_driver_close_error_is_unavailable_and_does_not_expose_details():
    class Driver:
        def session(self, **kwargs):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute_read(self, work):
            return []

        def close(self):
            raise ValueError("private details")

    reader = Neo4jHeritageGraphReader(uri="bolt://test", username="test", password="fixture",
                                     driver_factory=lambda *a, **kw: Driver())
    with pytest.raises(HarnessRuntimeError) as exc:
        call(reader, mode="timeline")
    assert exc.value.code is ErrorCode.KNOWLEDGE_DEGRADED
    assert "private details" not in str(exc.value)
