""" tool schema, native correlation, real failure duration and fixed capabilities."""
import asyncio
from types import SimpleNamespace

import pytest

from Agent.core.contracts import ToolDescriptor, ErrorCode
from Agent.runtime import AsyncTool, ToolExecutor, HarnessRuntimeError
from Agent.runtime.models.model import ToolCallRequest
from Agent.tools.amap_mcp_tools import build_amap_mcp_tools
from Agent.infrastructure.travel.amap_mcp_client import McpToolSpec
from Agent.domain.itinerary.travel_planning import provider_unavailable_error


SCHEMA = {"type": "object", "$defs": {"Place": {"type": "object", "properties": {"name": {"type": "string", "minLength": 1}},
    "required": ["name"], "additionalProperties": False}}, "properties": {
    "count": {"type": "integer", "minimum": 1, "maximum": 5}, "date": {"type": "string", "format": "date"},
    "mode": {"enum": ["walk", "drive"]}, "places": {"type": "array", "items": {"$ref": "#/$defs/Place"}, "minItems": 1}},
    "required": ["count", "places", "mode"], "additionalProperties": False}


@pytest.mark.parametrize("changes", [{"count": True}, {"count": "2"}, {"count": 6}, {"count": 0},
    {"mode": "teleport"}, {"places": []}, {"places": [{"name": ""}]}, {"places": [{"name": "西安", "secret": "x"}]},
    {"places": [None]}, {"date": "2026-02-30"}, {"unexpected": "x"}, {"actor_user_id": "forged"}])
def test_all_schema_constraints_precede_provider_and_never_coerce(changes):
    calls = []

    async def provider(**kwargs):
        calls.append(kwargs)

    tool = AsyncTool(ToolDescriptor(name="query", description="查询", input_schema=SCHEMA, timeout_seconds=1), provider)
    executor = ToolExecutor([tool], 1)
    arguments = {"count": 2, "places": [{"name": "西安"}], "mode": "walk", **changes}
    result = asyncio.run(executor.execute_one(ToolCallRequest("call", "query", arguments)))
    assert not result.ok and result.error_code is ErrorCode.VALIDATION_ERROR
    assert not calls and result.attempt_count == 0


def test_schema_cannot_fetch_external_references_during_execution():
    async def provider():
        raise AssertionError("no call")
    tool = AsyncTool(ToolDescriptor(name="query", description="查询", input_schema={"$ref": "https://example.com/schema"}, timeout_seconds=1), provider)
    with pytest.raises(ValueError, match="本地引用"):
        ToolExecutor([tool], 1)


def test_schema_rejection_locates_nested_fields_without_echoing_values():
    async def provider(**kwargs):
        raise AssertionError("invalid input reached provider")
    tool = AsyncTool(ToolDescriptor(name="query", description="查询", input_schema=SCHEMA, timeout_seconds=1), provider)
    result = asyncio.run(ToolExecutor([tool], 1).execute_one(ToolCallRequest("call", "query", {
        "count": 1, "mode": "secret-not-an-allowed-mode", "places": [{"name": ""}]})))
    assert not result.ok
    assert result.details["violations"] == [
        {"path": ["mode"], "constraint": "enum", "expected": ["walk", "drive"]},
        {"path": ["places", 0, "name"], "constraint": "minLength", "expected": 1},
    ]
    assert "secret-not-an-allowed-mode" not in str(result.details)
    assert result.attempt_count == 0


@pytest.mark.parametrize("reverse", [False, True])
def test_nullable_object_rejection_locates_the_failed_property(reverse):
    alternatives = [{"$ref": "#/$defs/Place"}, {"type": "null"}]
    schema = {"type": "object", "$defs": SCHEMA["$defs"], "properties": {
        "location": {"anyOf": alternatives[::-1] if reverse else alternatives}}}

    async def provider(**kwargs):
        raise AssertionError("validation must not dispatch")

    executor = ToolExecutor([AsyncTool(ToolDescriptor(
        name="query", description="查询", input_schema=schema, timeout_seconds=1), provider)], 1)

    def check(value):
        return executor.preflight(ToolCallRequest("call", "query", {"location": value}))

    assert check(None) is None and check({"name": "入口"}) is None
    result = check({"name": ""})
    assert not result.ok and result.details["executed"] is False
    assert result.details["violations"] == [
        {"path": ["location", "name"], "constraint": "minLength", "expected": 1}]
    assert "location/name" in result.error_message
    invalid = check({"name": ["private-value"]})
    assert "private-value" not in str(invalid.details) + invalid.error_message
    assert check({}).details["violations"][0]["constraint"] == "required"


def test_anyof_with_multiple_non_null_choices_never_guesses_a_branch():
    schema = {"type": "object", "properties": {"mode": {"anyOf": [
        {"type": "null"}, {"type": "integer"}, {"type": "string"}]}}}
    tool = AsyncTool(ToolDescriptor(name="query", description="查询",
        input_schema=schema, timeout_seconds=1), lambda **kw: None)
    result = ToolExecutor([tool], 1).preflight(ToolCallRequest("call", "query", {"mode": []}))
    assert result.details["violations"] == [{"path": ["mode"], "constraint": "anyOf"}]


def test_parallel_results_are_persisted_when_ready_and_joined_in_original_native_id_order():
    async def scenario():
        release = asyncio.Event()
        observed = []

        async def query(name):
            if name == "slow":
                await asyncio.wait_for(release.wait(), 1)
            return name

        def record(result):
            observed.append(result.tool_call_id)
            if result.tool_call_id == "fast":
                release.set()

        tool = AsyncTool(ToolDescriptor(name="query", description="查询", input_schema={"type": "object"}, timeout_seconds=2), query)
        results = await ToolExecutor([tool], 2).execute_parallel([
            ToolCallRequest("slow", "query", {"name": "slow"}), ToolCallRequest("fast", "query", {"name": "fast"})], on_result=record)
        assert observed == ["fast", "slow"]
        assert [result.tool_call_id for result in results] == ["slow", "fast"]
        assert all(result.attempt_count == 1 for result in results)
    asyncio.run(scenario())


def test_failed_attempt_has_real_duration_and_does_not_echo_exception_secrets():
    async def provider():
        # 50ms + 30ms 下界：Windows 事件循环的 sleep 精度约 15ms，10ms 睡眠
        # 允许调度抖动，避免把毫秒级波动误判为超时。
        await asyncio.sleep(0.05)
        raise RuntimeError("secret-in-upstream-message")
    tool = AsyncTool(ToolDescriptor(name="query", description="查询", input_schema={"type": "object"}, timeout_seconds=1), provider)
    result = asyncio.run(ToolExecutor([tool], 1).execute_one(ToolCallRequest("call", "query")))
    assert not result.ok and result.duration_seconds >= 0.03 and result.attempt_count == 1
    assert "secret" not in result.error_message


@pytest.mark.parametrize("typed", [False, True])
def test_map_errors_preserve_original_domain_error_and_bind_the_correct_capability(typed):
    original = provider_unavailable_error(retryable=False, details={"capability": "geocoding"})

    class Client:
        async def call_tool(self, *args, **kwargs):
            raise original if typed else RuntimeError("upstream failure")

    bundle = SimpleNamespace(mcp_client=Client(), mcp_read_specs=tuple(McpToolSpec(name=name, description="查询",
        input_schema={"type": "object"}) for name in ["maps_regeocode", "maps_direction_walking", "unknown-last-item"]))
    tool = build_amap_mcp_tools(bundle).tools[0]
    with pytest.raises(HarnessRuntimeError) as caught:
        asyncio.run(tool.func())
    assert caught.value.code is ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE
    assert caught.value.error.details["capability"] == "geocoding"
    if typed:
        assert caught.value is original and not caught.value.retryable
