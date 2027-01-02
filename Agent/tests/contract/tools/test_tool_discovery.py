"""Actual model wire proves deferred discovery, scope and replay continuity."""
import asyncio
from dataclasses import replace

import pytest

from Agent.core.contracts import ContextOutput, ToolDescriptor
from Agent.prompts.skill_loader import FileSystemSkillLoader
from Agent.runtime.models.model import ModelRequest, ToolCallRequest
from Agent.runtime.model_provider import ProviderRuntimeModel, serialize_chat_payload
from Agent.runtime.loop.model_history import tool_exchange_entry
from Agent.runtime.tooling.tool_catalog import StaticToolCatalog
from Agent.runtime.tooling.tools import ToolResult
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


def test_search_schema_sent_once_and_untouched_in_replay():
    import json
    from Agent.runtime.loop.model_history import decode_history_messages
    tools = catalog()
    model = ProviderRuntimeModel(object(), tool_catalog=tools)
    result = asyncio.run(build_search_tools_tool(tools).func(query="query_heritage",
        execution_context={"_allowed_tool_names": request().allowed_tools}))
    history = [exchange("search_tools", result)]
    req = assemble_step(request(history), "状态")
    wire = serialize_chat_payload(model._build_call_request(req))
    names = {t["function"]["name"] for t in wire["tools"]}
    assert "query_heritage" in names
    tool = next(m for m in wire["messages"] if m["role"] == "tool")
    assert json.loads(tool["content"])["matches"] == [{"name": "query_heritage"}]
    assert json.loads(decode_history_messages(history)[-1]["content"]) == result
    assert "input_schema" in result["matches"][0]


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
        query="qqqq zzzz",
        execution_context={"_allowed_tool_names": request().allowed_tools}))
    assert result["matches"] == []
    assert "lookup_travel_weather" in result["available_tools"]
    assert "secret" not in result["available_tools"]  # 未授权工具不泄露
    assert result["available_total"] >= len(result["available_tools"])
    assert result["available_truncated"] is (result["available_total"] > len(result["available_tools"]))
    assert "短关键词" in result["note"]


#: 贴近高德上游真实 schema/description 的薄工具样本（离线；不含网络调用）。
#: 描述保留上游"通勤/技术"口径，用来检验领域发现元数据是否能让自然语言
#: 需求在不必猜工具名的前提下进入 matches（而不是只靠 available 兜底）。
_AMAP_SPECS = {
    "amap_maps_around_search": (
        "周边搜，根据用户传入关键词以及坐标location，搜索出radius半径范围的POI",
        {"type": "object", "properties": {
            "keywords": {"type": "string", "description": "搜索关键词"},
            "location": {"type": "string", "description": "中心点经度纬度"},
            "radius": {"type": "string", "description": "搜索半径"},
            "strategy": {"type": "integer", "description": "召回策略"}},
         "required": ["keywords", "location"]},
    ),
    "amap_maps_text_search": (
        "关键字搜索 API 根据用户输入的关键字进行 POI 搜索，并返回相关的信息",
        {"type": "object", "properties": {
            "keywords": {"type": "string", "description": "查询关键字"},
            "city": {"type": "string", "description": "查询城市"},
            "citylimit": {"type": "boolean", "default": False,
                          "description": "是否限制城市范围内搜索，默认不限制"}},
         "required": ["keywords"]},
    ),
    "amap_maps_search_detail": (
        "查询关键词搜或者周边搜获取到的POI ID的详细信息",
        {"type": "object", "properties": {
            "id": {"type": "string", "description": "关键词搜或者周边搜获取到的POI ID"}},
         "required": ["id"]},
    ),
    "amap_maps_regeocode": (
        "将一个高德经纬度坐标转换为行政区划地址信息",
        {"type": "object", "properties": {
            "location": {"type": "string", "description": "经纬度"}},
         "required": ["location"]},
    ),
    "amap_maps_direction_walking": (
        "根据输入起点终点经纬度坐标规划100km 以内的步行通勤方案，并且返回通勤方案的数据",
        {"type": "object", "properties": {
            "origin": {"type": "string", "description": "出发点经度，纬度，坐标格式为：经度，纬度"},
            "destination": {"type": "string", "description": "目的地经度，纬度，坐标格式为：经度，纬度"}},
         "required": ["origin", "destination"]},
    ),
    "amap_maps_direction_bicycling": (
        "骑行路径规划用于规划骑行通勤方案，规划时会考虑天桥、单行线、封路等情况。最大支持 500km 的骑行路线规划",
        {"type": "object", "properties": {
            "origin": {"type": "string", "description": "出发点经纬度，坐标格式为：经度，纬度"},
            "destination": {"type": "string", "description": "目的地经纬度，坐标格式为：经度，纬度"}},
         "required": ["origin", "destination"]},
    ),
}


def _amap_descriptors():
    return [ToolDescriptor(name=name, description=text, input_schema=schema,
                           timeout_seconds=10)
            for name, (text, schema) in _AMAP_SPECS.items()]


def real_travel_catalog():
    """真实旅行工具描述符 + 代表性延迟工具名（不联网）。"""
    from types import SimpleNamespace
    from Agent.domain.itinerary.travel_planning import LocationRef
    from Agent.tools.knowledge_tools import graph_descriptor, rag_descriptor
    from Agent.tools.research_records import research_descriptor
    from Agent.tools.travel_read_tools import build_travel_read_tools

    async def resolve(text, admin_hint=None):
        return SimpleNamespace(location=LocationRef(raw_text=text, name=text), candidates=())
    bundle = SimpleNamespace(geocoding=SimpleNamespace(resolve_location=resolve),
        route=SimpleNamespace(get_route=None), transit=SimpleNamespace(get_transit_options=None),
        weather=SimpleNamespace(get_weather_window=None), poi=None)
    travel = build_travel_read_tools(bundle)
    extras = [*_amap_descriptors(), graph_descriptor(), rag_descriptor(),
              research_descriptor(), descriptor("internet_search"),
              descriptor("fetch_webpage")]
    deferred = tuple(item.name for item in extras) + (
        "lookup_travel_location", "lookup_travel_weather",
        "lookup_travel_route", "lookup_travel_transit")
    return StaticToolCatalog([*travel.descriptors, *extras], deferred=deferred)


@pytest.mark.parametrize("query,expected", [
    # 真实旅游自然语言需求（不含工具名；必须进入 matches，而不是 available 兜底）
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
    ("别人推荐附近好吃的", "amap_maps_around_search"),
    ("这两个地方开车多远", "lookup_travel_route"),
    ("骑共享单车去博物馆", "amap_maps_direction_bicycling"),
    ("这个景点几点开门", "amap_maps_search_detail"),
    ("秦腔的历史和流派", "search_heritage_knowledge"),
    ("陕西皮影戏有什么传承人", "query_heritage_graph"),
    ("最近有什么非遗新闻", "internet_search"),
    ("帮我打开这个网页原文", "fetch_webpage"),
    ("之前查过的路线记录再看看", "lookup_travel_route"),
    # 长中文句：句尾的领域短语不能被词元前缀截断丢掉
    ("我们一家老小从西安出发去宝鸡玩两天想找个附近的酒店停车方便吗",
     "amap_maps_around_search"),
])
def test_travel_discovery_matches_relevant_tool_for_natural_language(query, expected):
    """自然语言需求必须命中相关工具（可发现性+相关性），兜底清单不算通过。"""
    tools = real_travel_catalog()
    result = asyncio.run(build_search_tools_tool(tools).func(query=query))
    matched = {row["name"] for row in result["matches"]}
    assert expected in matched, (query, sorted(matched))
    # 相关性必须靠前：目标工具进入前 2（避免只靠兜底/凑数进 8 条）。
    assert expected in [row["name"] for row in result["matches"][:2]], (
        query, [row["name"] for row in result["matches"]])
    assert len(result["matches"]) <= 8


@pytest.mark.parametrize("query,expected", [
    # 参数面也可搜索：模型不确定参数名/取值时能查到工具
    ("citylimit 限定城市", "amap_maps_text_search"),
    ("transport_mode 自驾还是公交", "lookup_travel_route"),
    ("date_start 日期窗口 天气", "lookup_travel_weather"),
    ("opening_hours 开放时间", "amap_maps_search_detail"),
])
def test_discovery_finds_tools_by_schema_parameters(query, expected):
    tools = real_travel_catalog()
    result = asyncio.run(build_search_tools_tool(tools).func(query=query))
    matched = {row["name"] for row in result["matches"]}
    assert expected in matched, (query, sorted(matched))


def test_travel_discovery_zero_match_returns_bounded_catalog_floor():
    """确实没有词面/元数据命中时，退回有界目录下限并告知如何重试。"""
    tools = real_travel_catalog()
    result = asyncio.run(build_search_tools_tool(tools).func(query="qqqq zzzz"))
    assert result["matches"] == []
    assert "lookup_travel_weather" in result["available_tools"]
    assert result["available_truncated"] is False


def test_explicit_catalog_names_do_not_promote_incidental_description_matches():
    names = ("driving_route", "walking_route", "touring")
    tools = StaticToolCatalog([descriptor(n) for n in names], deferred=names)
    result = asyncio.run(build_search_tools_tool(tools).func(
        query="driving_route walking_route 测试能力"))
    assert {m["name"] for m in result["matches"]} == set(names[:2])


def test_spilled_tool_preview_elided_only_for_fully_supplied_matches():
    import json
    from Agent.runtime.loop.model_history import decode_history_messages

    payload = {"spilled": True, "preview": "schema text", "matches": [
        {"name": "a"}, {"name": "b"}]}
    history = [exchange("search_tools", payload)]
    def view(*names):
        return json.loads(decode_history_messages(
            history, supplied_tools=frozenset(names))[-1]["content"])
    assert "preview" not in view("a", "b")
    assert view("a") == view() == payload
    history = [exchange("search_tools", {**payload, "matches": [{"name": []}]})]
    assert view("a")["preview"] == "schema text"
