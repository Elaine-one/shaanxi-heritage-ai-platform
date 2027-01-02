""" real owner/query/date filters happen before bounded model projection."""
import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from Agent.tools.research_records import build_research_reader
from Agent.tools.research_records import capture_research_tool
from Agent.context.step_context import project_history
from Agent.core.contracts import ToolDescriptor
from Agent.core.contracts.immutable import unfreeze_json
from Agent.runtime.loop.model_history import tool_exchange_entry
from Agent.runtime.tooling.tools import AsyncTool, ToolCallRequest, ToolResult
from Agent.domain.research.projection import encoded
from Agent.runtime import HarnessRuntimeError
from test_mysql_report_operations import state
from conftest import requires_mysql

pytestmark = [pytest.mark.integration, requires_mysql]


def add(state, tool, query, result):
    return state.persistence.research_store.record(thread_id=state.thread_id, actor_user_id=state.actor,
        run_id=state.run_id, tool_name=tool, query=query, result=result)


def reader(state):
    return build_research_reader(lambda: SimpleNamespace(persistence=state.persistence)).func


def test_live_json_cursor_continues_the_owned_record_even_after_history_reordering(state):
    payload = {"evidence": [
        {"provenance": {"source": f"材料{i}，仅限预约者", "title": "技艺"},
         "content": "示例资料" * 53, "score": 0.09464262124787819}
        for i in range(12)], "count": 12}

    async def query():
        return payload

    name = "search_heritage_knowledge"
    tool = AsyncTool(ToolDescriptor(name=name, description="read",
        input_schema={"type": "object", "properties": {}}, timeout_seconds=3), query)
    capture = capture_research_tool(tool, lambda: state)
    scope = dict(actor_user_id=state.actor, thread_id=state.thread_id, run_id=state.run_id)
    content = asyncio.run(capture.func(**scope))
    record_id = content["research_record_status"]["record_id"]
    row = state.persistence.research_store.get_owned_record(
        thread_id=state.thread_id, actor_user_id=state.actor, record_id=record_id)
    assert row["result"]["evidence"][5]["provenance"] == payload["evidence"][5]["provenance"]
    entry = tool_exchange_entry(content="", calls=[ToolCallRequest("call", name, {})],
        results=[ToolResult("call", name, True, content)])
    for history in ([entry], json.loads(json.dumps(unfreeze_json([entry]), sort_keys=True))):
        page = project_history(history)[0]["results"][0]["content"]
        assert page["projection"]["next_text_offset"] > 0
        body = ""
        while True:
            assert len(encoded(page)) <= 2000
            assert page["projection"]["text_offset"] == len(body)
            body += page["result"]["excerpt"]
            offset = page["projection"]["next_text_offset"]
            if offset is None:
                break
            assert offset == len(body) and offset > page["projection"]["text_offset"]
            page = asyncio.run(reader(state)(**scope, record_ids=[record_id],
                                             view="text", text_offset=offset))["records"][0]
        assert body == encoded(row["result"])


def test_default_is_unfiltered_and_explicit_filters_paginate_without_hiding(state):
    draft = state.persistence.planning_store.get_by_thread(state.thread_id, state.actor)
    requirements = draft.requirements.with_update("departure_location", "西安", "user_input").with_update("plan_date", "2026-10-25", "user_input")
    fields = {name: getattr(draft, name) for name in draft.__slots__}
    state.persistence.planning_store.update(type(draft)(**{**fields, "version": 2, "requirements": requirements}), expected_version=1)
    current = add(state, "lookup_travel_weather", {"place": "西安", "date_start": "2026-10-25"}, {"temperature": 15})
    old = add(state, "lookup_travel_weather", {"place": "西安", "date_start": "2026-10-24"}, {"temperature": 20})
    elsewhere = add(state, "lookup_travel_weather", {"place": "成都", "date_start": "2026-10-25"}, {"temperature": 25})
    original_text = "西安场馆公开资料，需核实具体演出日期。" * 1000
    page = add(state, "fetch_webpage", {"url": "https://example.org/primary"}, {"url": "https://example.org/primary", "text": original_text})
    call = reader(state)
    result = asyncio.run(call(actor_user_id=state.actor, thread_id=state.thread_id))
    returned = {record["record_id"] for record in result["records"]}
    assert {current, old, elsewhere, page} <= returned
    assert "targets" not in result["applied_filters"]
    explicit = asyncio.run(call(query_text="西安 成都", actor_user_id=state.actor,
                                thread_id=state.thread_id))
    assert explicit["applied_filters"]["targets"] == ("西安", "成都")
    assert current in {record["record_id"] for record in explicit["records"]}
    assert elsewhere in {record["record_id"] for record in explicit["records"]}
    assert len(encoded(result)) <= 12000 and all(len(encoded(record)) <= 2000 for record in result["records"])
    first = asyncio.run(call(record_ids=[page], actor_user_id=state.actor, thread_id=state.thread_id))
    offset = first["records"][0]["projection"]["next_text_offset"]
    second = asyncio.run(call(record_ids=[page], text_offset=offset, actor_user_id=state.actor, thread_id=state.thread_id))
    assert second["records"][0]["result"]["text"] == original_text[offset:offset + len(second["records"][0]["result"]["text"])]
    assert state.persistence.research_store.get_owned_record(thread_id=state.thread_id,
        actor_user_id=state.actor, record_id=page)["result"]["text"] == original_text
    all_weather = asyncio.run(call(tool_name="lookup_travel_weather", query_text="", limit=1,
        actor_user_id=state.actor, thread_id=state.thread_id))
    next_page = asyncio.run(call(tool_name="lookup_travel_weather", query_text="", limit=1,
        offset=all_weather["next_offset"], actor_user_id=state.actor, thread_id=state.thread_id))
    assert next_page["records"][0]["record_id"] != all_weather["records"][0]["record_id"]
    with pytest.raises(HarnessRuntimeError):
        asyncio.run(call(record_ids=[page], actor_user_id=str(uuid4()), thread_id=state.thread_id))


def test_large_result_set_stops_before_total_projection_cap_and_can_continue(state):
    for index in range(12):
        add(state, "amap_maps_text_search", {"keywords": "西安"}, {"places": [{"name": f"场馆{index}",
            "detail": "公开介绍" * 900, "photos": ["https://example.org/" + "image" * 900]}]})
    call = reader(state)
    result = asyncio.run(call(limit=20, actor_user_id=state.actor, thread_id=state.thread_id))
    assert len(encoded(result)) <= 12000 and 1 <= len(result["records"]) < 12
    assert "photos" not in encoded([row["result"] for row in result["records"]])
    follow = asyncio.run(call(limit=20, offset=result["next_offset"], actor_user_id=state.actor, thread_id=state.thread_id))
    assert set(row["record_id"] for row in result["records"]).isdisjoint(row["record_id"] for row in follow["records"])


def test_exact_record_page_has_no_phantom_next_offset(state):
    record_id = add(state, "query_heritage", {"region": "宝鸡"},
                    {"ok": True, "count": 1, "items": [{"heritage_id": "heritage-19", "name": "测试项目"}]})
    result = asyncio.run(reader(state)(limit=1, record_ids=[record_id],
        actor_user_id=state.actor, thread_id=state.thread_id))
    assert [item["record_id"] for item in result["records"]] == [record_id]
    assert result["next_offset"] is None, "已读完指定记录，不应引导模型继续翻页"


def test_explicit_tool_filter_does_not_silently_filter_out_destination_research(state):
    draft = state.persistence.planning_store.get_by_thread(state.thread_id, state.actor)
    requirements = draft.requirements.with_update("departure_location", "西安", "user_input")
    fields = {name: getattr(draft, name) for name in draft.__slots__}
    state.persistence.planning_store.update(type(draft)(**{**fields, "version": 2,
        "requirements": requirements}), expected_version=1)
    record_id = add(state, "query_heritage", {"region": "宝鸡"},
                    {"ok": True, "count": 1, "items": [{"heritage_id": "heritage-19", "name": "宝鸡项目"}]})
    result = asyncio.run(reader(state)(tool_name="query_heritage",
        actor_user_id=state.actor, thread_id=state.thread_id))
    assert record_id in {item["record_id"] for item in result["records"]}
    assert "targets" not in result["applied_filters"]


@pytest.mark.parametrize("count,expected_next", [(20, None), (21, 20)])
def test_maximum_size_record_page_only_points_to_real_remaining_rows(state, count, expected_next):
    for index in range(count):
        add(state, "query_heritage", {"region": "宝鸡"},
            {"items": [{"heritage_id": f"heritage-{index}", "name": f"项目{index}"}]})
    result = asyncio.run(reader(state)(limit=20, tool_name="query_heritage",
        actor_user_id=state.actor, thread_id=state.thread_id))
    assert len(result["records"]) == 20
    assert result["next_offset"] == expected_next
