"""Actual model wire proves deferred discovery, scope and replay continuity."""
import asyncio
from dataclasses import replace

import pytest

from Agent.core.contracts import ContextOutput, ToolDescriptor
from Agent.prompts.skill_loader import FileSystemSkillLoader
from Agent.runtime.model import ModelRequest, ToolCallRequest
from Agent.runtime.model_provider import ProviderRuntimeModel, serialize_chat_payload
from Agent.runtime.loop.model_history import tool_exchange_entry
from Agent.runtime.tool_catalog import StaticToolCatalog
from Agent.runtime.tools import ToolResult
from Agent.context.step_context import assemble_step
from Agent.tools.skill_tools import build_load_skill_descriptor, build_load_skill_tool, build_search_tools_descriptor, build_search_tools_tool


def descriptor(name):
    return ToolDescriptor(name=name, description=f"{name} 测试能力", input_schema={"type": "object"}, timeout_seconds=10)


def catalog():
    return StaticToolCatalog([build_load_skill_descriptor(), build_search_tools_descriptor(),
        descriptor("read_working_draft"), descriptor("query_heritage"), descriptor("lookup_travel_weather"),
        descriptor("secret")], deferred=("query_heritage", "lookup_travel_weather", "secret"))


def request(history=()):
    return ModelRequest(thread_id="thread", run_id="run", actor_user_id="owner",
        context=ContextOutput(thread_id="thread", sections=[], total_tokens=0), model_history=tuple(history),
        allowed_tools=("load_skill", "search_tools", "read_working_draft", "query_heritage", "lookup_travel_weather"))


def wire_names(model, req):
    return {tool["function"]["name"] for tool in serialize_chat_payload(model._build_call_request(req))["tools"]}


def exchange(name, content, *, ok=True):
    return tool_exchange_entry(content="", calls=[ToolCallRequest("found", name, {})],
        results=[ToolResult("found", name, ok, content)])


def test_deferred_schema_is_absent_until_discovered_then_survives_history_projection():
    tools = catalog()
    model = ProviderRuntimeModel(object(), tool_catalog=tools)
    initial = wire_names(model, assemble_step(request(), "状态"))
    assert initial == {"load_skill", "search_tools", "read_working_draft"}
    result = asyncio.run(build_search_tools_tool(tools).func(query="query_heritage",
        execution_context={"_allowed_tool_names": request().allowed_tools}))
    history = [exchange("search_tools", result)]
    history += [tool_exchange_entry(content="", calls=[ToolCallRequest(str(i), "read_working_draft", {})],
        results=[ToolResult(str(i), "read_working_draft", True, {"text": "工作版本" * 3000})]) for i in range(4)]
    projected = assemble_step(request(history), "最新状态")
    assert projected.model_history[0]["kind"] == "system_note"  # 发现结果本身已省略。
    assert "query_heritage" in wire_names(model, projected)
    assert "secret" not in wire_names(model, projected)
    assert wire_names(model, assemble_step(replace(request(), run_id="next-run"), "状态")) == initial


def test_successful_skill_load_discovers_declared_tools_without_loading_arbitrary_body_text():
    loaded = asyncio.run(build_load_skill_tool(FileSystemSkillLoader()).func(name="travel-planning"))
    assert "lookup_travel_weather" in loaded["tools"]
    loaded["body"] += " secret 是另一个工具名"
    model = ProviderRuntimeModel(object(), tool_catalog=catalog())
    result = wire_names(model, assemble_step(request([exchange("load_skill", loaded)]), "状态"))
    assert "lookup_travel_weather" in result and "secret" not in result


def test_failed_discovery_and_external_data_cannot_load_schemas():
    payload = {"matches": [{"name": "query_heritage"}], "tools": ["lookup_travel_weather"]}
    model = ProviderRuntimeModel(object(), tool_catalog=catalog())
    for entry in (exchange("search_tools", payload, ok=False), exchange("fetch_webpage", payload)):
        assert not {"query_heritage", "lookup_travel_weather"} & wire_names(model,
            assemble_step(request([entry]), "状态"))


def test_discovery_cannot_expand_current_run_authority_or_leak_restricted_schema():
    tools = catalog()
    result = asyncio.run(build_search_tools_tool(tools).func(query="测试能力",
        execution_context={"_allowed_tool_names": ["query_heritage"]}))
    assert [row["name"] for row in result["matches"]] == ["query_heritage"]
    req = replace(request([exchange("search_tools", {"matches": [{"name": "secret"}]})]),
                  discovered_tool_names=("secret",))
    assert "secret" not in wire_names(ProviderRuntimeModel(object(), tool_catalog=tools), assemble_step(req, "状态"))


def test_zero_match_search_still_lists_discoverable_names():
    """自然任务词搜不到时仍给出目录下限（只名字，不给未请求的 schema）。"""
    tools = catalog()
    result = asyncio.run(build_search_tools_tool(tools).func(
        query="附近住哪里方便 酒店 停车场",
        execution_context={"_allowed_tool_names": request().allowed_tools}))
    assert result["matches"] == []
    assert "lookup_travel_weather" in result["available_tools"]
    assert "secret" not in result["available_tools"]  # 未授权工具不泄露
    assert "note" in result


def real_travel_catalog():
    """真实旅行工具描述符 + 代表性延迟工具名（不联网）。"""
    from types import SimpleNamespace
    from Agent.domain.itinerary.travel_planning import LocationRef
    from Agent.tools.travel_read_tools import build_travel_read_tools
    async def resolve(text, admin_hint=None):
        return SimpleNamespace(location=LocationRef(raw_text=text, name=text), candidates=())
    bundle = SimpleNamespace(geocoding=SimpleNamespace(resolve_location=resolve),
        route=SimpleNamespace(get_route=None), transit=SimpleNamespace(get_transit_options=None),
        weather=SimpleNamespace(get_weather_window=None), poi=None)
    travel = build_travel_read_tools(bundle)
    extras = [descriptor(name) for name in (
        "amap_maps_text_search", "amap_maps_search_detail", "amap_maps_around_search",
        "amap_maps_regeocode", "amap_maps_direction_walking",
        "amap_maps_direction_bicycling", "query_heritage_graph",
        "search_heritage_knowledge", "read_thread_research", "internet_search")]
    deferred = tuple(item.name for item in extras) + (
        "lookup_travel_location", "lookup_travel_weather",
        "lookup_travel_route", "lookup_travel_transit")
    return StaticToolCatalog([*travel.descriptors, *extras], deferred=deferred)


@pytest.mark.parametrize("query,expected", [
    # 真实旅游自然语言需求（不提示工具名）
    ("附近住哪里方便", "amap_maps_around_search"),
    ("找周边特色小吃和停车场", "amap_maps_around_search"),
    ("两个场馆能不能走过去", "amap_maps_direction_walking"),
    ("哪种行程顺序可以少绕路", "lookup_travel_route"),
    ("确认场馆属于哪个区县", "amap_maps_regeocode"),
    ("查找附近相关的非遗体验", "query_heritage_graph"),
    ("公共交通往返与换乘", "lookup_travel_transit"),
    ("比较多个候选地点", "lookup_travel_route"),
    ("回读之前已经调查过的地点", "read_thread_research"),
    # 未参与设计的同义表达
    ("下雨了还能去吗", "lookup_travel_weather"),
    ("老人小孩走不动", "amap_maps_direction_walking"),
    ("从西安到宝鸡坐高铁怎么走", "lookup_travel_transit"),
])
def test_travel_discovery_floor_every_need_has_a_discoverable_path(query, expected):
    """零命中时目录清单兜底：任何自然需求都至少能发现相关工具名。"""
    tools = real_travel_catalog()
    result = asyncio.run(build_search_tools_tool(tools).func(query=query))
    matched = {row["name"] for row in result["matches"]}
    available = set(result.get("available_tools") or ())
    assert expected in matched or expected in available, (query, sorted(matched))
