# -*- coding: utf-8 -*-
"""问答来源引用投影（``sources`` 事件）契约测试。

固化事实（批次验收条件）：

- ``build_sources_payload`` 为**具名字段构造**（禁止按键过滤 provenance）：
 输出键集恰为白名单封闭子集——``source_type``/``heritage_id``（None 时
 省略）/``title``（无则省略）/``doc_id``/``chunk_id``/``score``/
 ``corpus_id``（无则省略）/``revision_id``（无则省略）；
- 泄露面：evidence 正文（content）、scope、source/license/language、
 chunk_index、explanation、以及 provenance 中业务库内部字段
 （source_database/source_table/source_pk/mapping_version/visibility_basis/
 sanitized_fields）与任何未知未来键一律零出现；
- 条数上限 ``MAX_SOURCES_PER_EVENT``：超出截断（防御纵深，常规由检索
 top_k 有界）；
- payload 往返：``RuntimeEvent → store.append → list_events → SSE 帧 →
 json.loads`` 后键集与 score 不变（MySQL JSON 列同构形态）；
- 空输入不投影（返回 None——调用方以 None 判定"无 sources 帧"）。
"""

from __future__ import annotations

import json

from Agent.core.contracts.events import RuntimeEvent
from Agent.core.contracts.enums import EventType
from Agent.core.contracts.memory_impl import InMemoryRuntimeEventStore
from Agent.api_v1.sse import _sse_frame
from Agent.knowledge.protocols import EvidenceStatus, KnowledgeEvidence
from Agent.runtime.execution.events import RuntimeEventProjector
from Agent.runtime.presentation.source_projection import (
    MAX_SOURCES_PER_EVENT,
    RAG_SEARCH_TOOL_NAME,
    build_sources_payload,
    emit_sources_event_from_tool_content,
)

import pytest


def _evidence(**overrides) -> KnowledgeEvidence:
    provenance = {
        "doc_id": "piying-001",
        "chunk_id": "piying-001::c0000",
        "chunk_index": 0,
        "scope": "public",
        "title": "皮影戏概述",
        "heritage_id": "IV-1",
        "corpus_id": "piying",
        "revision_id": "r1",
        # 防御性塞入业务库内部字段与未来未知键——具名构造必须全部挡住
        "source_database": "heritage_db",
        "source_table": "heritage_api_heritage",
        "source_pk": 42,
        "mapping_version": "v3",
        "visibility_basis": "row-exists",
        "sanitized_fields": ["rich_text"],
        "future_key": "leak-probe",
    }
    params = dict(
        source_type="vector",
        heritage_id="IV-1",
        content="影人" * 300,
        provenance=provenance,
        score=0.42,
        status=EvidenceStatus.FRESH,
        explanation="vector similarity score=0.420000",
    )
    params.update(overrides)
    return KnowledgeEvidence(**params)


class TestBuildSourcesPayload:
    def test_whitelist_exact_keys(self):
        payload = build_sources_payload([_evidence()])
        assert payload is not None
        (item,) = payload["sources"]
        assert set(item.keys()) == {
            "source_type",
            "heritage_id",
            "title",
            "doc_id",
            "chunk_id",
            "score",
            "corpus_id",
            "revision_id",
        }
        assert item["source_type"] == "vector"
        assert item["heritage_id"] == "IV-1"
        assert item["title"] == "皮影戏概述"
        assert item["doc_id"] == "piying-001"
        assert item["chunk_id"] == "piying-001::c0000"
        assert item["score"] == 0.42
        assert item["corpus_id"] == "piying"
        assert item["revision_id"] == "r1"

    def test_leak_surface_blocked(self):
        payload = build_sources_payload([_evidence()])
        text = json.dumps(payload, ensure_ascii=False)
        for forbidden in (
            "影人",  # content 正文
            "vector similarity",  # explanation
            "scope",
            "chunk_index",
            "source_database",
            "source_table",
            "source_pk",
            "mapping_version",
            "visibility_basis",
            "sanitized_fields",
            "future_key",
            "heritage_api_heritage",
            "heritage_db",
        ):
            assert forbidden not in text

    def test_absent_optional_fields_are_omitted_not_null(self):
        evidence = _evidence(heritage_id=None)
        evidence = evidence.model_copy(
            update={
                "provenance": {
                    "doc_id": "d1",
                    "chunk_id": "d1::c0000",
                    "chunk_index": 0,
                    "scope": "public",
                    # 无 title / heritage_id / corpus_id / revision_id
                }
            }
        )
        payload = build_sources_payload([evidence])
        (item,) = payload["sources"]
        assert "heritage_id" not in item
        assert "title" not in item
        assert "corpus_id" not in item
        assert "revision_id" not in item
        assert set(item.keys()) == {"source_type", "doc_id", "chunk_id", "score"}

    def test_empty_input_returns_none(self):
        assert build_sources_payload([]) is None

    def test_max_sources_cap(self):
        evidence = [_evidence(heritage_id=f"IV-{i}") for i in range(20)]
        payload = build_sources_payload(evidence)
        assert len(payload["sources"]) == MAX_SOURCES_PER_EVENT
        # 截断保序：取前 N 条
        assert payload["sources"][0]["heritage_id"] == "IV-0"


class TestSourcesEventRoundtrip:
    def test_payload_survives_store_and_sse_roundtrip(self):
        payload = build_sources_payload([_evidence()])
        store = InMemoryRuntimeEventStore()
        stored = store.append(
            RuntimeEvent(
                run_id="run-1",
                thread_id="t-1",
                type=EventType.SOURCES,
                payload=payload,
            )
        )
        (loaded,) = store.list_events("run-1")
        frame = _sse_frame(loaded)
        # SSE 帧形态：event 名 = type.value
        assert f"event: {EventType.SOURCES.value}" in frame
        data = json.loads(frame.split("data: ", 1)[1])
        assert data["run_id"] == "run-1"
        (item,) = data["sources"]
        assert set(item.keys()) == {
            "source_type",
            "heritage_id",
            "title",
            "doc_id",
            "chunk_id",
            "score",
            "corpus_id",
            "revision_id",
        }
        assert item["score"] == 0.42  # float 往返无损

    def test_event_type_registered_in_vocabulary(self):
        assert EventType.SOURCES.value == "sources"


@pytest.mark.parametrize("count", [1, MAX_SOURCES_PER_EVENT])
def test_cap_constant_is_positive_bounded(count):
    assert 1 <= MAX_SOURCES_PER_EVENT <= 16


class TestEmitFromToolContent:
    """ 补账：检索工具返回内容 → sources 投影（形态非法静默跳过）。"""

    def _projector(self):
        store = InMemoryRuntimeEventStore()
        return RuntimeEventProjector(store), store

    def test_valid_content_projects_sources(self):
        projector, store = self._projector()
        item = _evidence().model_dump(mode="json")
        emit_sources_event_from_tool_content(
            projector, run_id="r1", thread_id="t1",
            content={"status": "ok", "evidence": [item]},
        )
        events = [e for e in store.list_events("r1") if e.type is EventType.SOURCES]
        assert len(events) == 1
        assert events[0].payload["sources"][0]["title"] == "皮影戏概述"

    def test_malformed_shapes_skip_silently(self):
        projector, store = self._projector()
        for bad in (None, "text", {"no_evidence": 1}, {"evidence": "not-a-list"},
                    {"evidence": [{"missing": "required"}]}):
            emit_sources_event_from_tool_content(
                projector, run_id="r1", thread_id="t1", content=bad)
        assert store.list_events("r1") == []

    def test_empty_evidence_projects_nothing(self):
        projector, store = self._projector()
        emit_sources_event_from_tool_content(
            projector, run_id="r1", thread_id="t1", content={"evidence": []})
        assert store.list_events("r1") == []


def test_rag_tool_name_alignment():
    """runtime 侧常量与 tools 层工具名一致（runtime 不反向依赖 tools，
 由本测试锁定两处同步——改名即红）。"""
    from Agent.tools.knowledge_tools import RAG_TOOL_NAME

    assert RAG_SEARCH_TOOL_NAME == RAG_TOOL_NAME
