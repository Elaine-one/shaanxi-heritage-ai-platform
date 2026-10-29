"""Actual model wire proves deferred discovery, scope and replay continuity."""
import asyncio
from dataclasses import replace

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
