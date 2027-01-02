# -*- coding: utf-8 -*-
"""离线契约：装配后工具注册与 MCP 恢复刷新。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from Agent.bootstrap import dev_server
from Agent.core.contracts import ErrorCode, ToolDescriptor
from Agent.infrastructure.travel.amap_mcp_client import McpToolSpec
from Agent.infrastructure.travel.local_assembly import LocalTravelProviderBundle
from Agent.runtime import HarnessRuntimeError
from Agent.runtime.tooling.tool_catalog import StaticToolCatalog
from Agent.runtime.tooling.tools import ToolExecutor

from Agent.tests.contract._runtime_fakes import make_tool, tool_call


def _descriptor(name: str) -> ToolDescriptor:
    return ToolDescriptor(
        name=name,
        description="测试远端工具",
        input_schema={"type": "object", "properties": {}},
        timeout_seconds=10,
        idempotent=True,
    )


def test_catalog_register_adds_deferred_tool_and_rejects_duplicates():
    catalog = StaticToolCatalog([], deferred=("amap_maps_text_search",))
    assert list(catalog.list_tools()) == []
    descriptor = _descriptor("amap_maps_text_search")
    catalog.register([descriptor])
    assert list(catalog.list_tools()) == ["amap_maps_text_search"]
    assert catalog.get("amap_maps_text_search") is descriptor
    with pytest.raises(HarnessRuntimeError) as caught:
        catalog.register([descriptor])
    assert caught.value.code is ErrorCode.VALIDATION_ERROR


def test_executor_register_adds_executable_tool_and_rejects_duplicates():
    async def echo(value):
        return {"value": value}

    executor = ToolExecutor([], default_timeout_seconds=10)
    schema = {"type": "object", "properties": {"value": {"type": "string"}},
              "required": ["value"], "additionalProperties": False}
    tool = make_tool("late_echo", echo, input_schema=schema)
    executor.register([tool])
    result = asyncio.run(executor.execute_one(
        tool_call("call-1", "late_echo", value="ok")))
    assert result.ok is True
    assert result.content == {"value": "ok"}
    with pytest.raises(HarnessRuntimeError) as caught:
        executor.register([tool])
    assert caught.value.code is ErrorCode.VALIDATION_ERROR


def test_executor_register_invalid_schema_leaves_existing_tools_intact():
    from jsonschema.exceptions import SchemaError
    executor = ToolExecutor([make_tool("old", lambda **_: None)], default_timeout_seconds=10)
    broken = make_tool(
        "bad", lambda **_: None,
        input_schema={"type": "object", "properties": {"x": {"type": "unknown"}}},
    )
    with pytest.raises(SchemaError):
        executor.register([broken])
    assert executor.names() == ["old"]


@pytest.mark.asyncio
async def test_refresh_stops_when_remote_has_no_registerable_tools(monkeypatch):
    monkeypatch.setattr(dev_server, "_MCP_REDISCOVERY_INITIAL_SECONDS", 0.01)
    client = _EmptyDiscovery()
    bundle = LocalTravelProviderBundle(None, (), mcp_client=client)
    catalog = StaticToolCatalog([], deferred=("amap_maps_text_search",))
    executor = ToolExecutor([], default_timeout_seconds=10)
    stop = asyncio.Event()
    task = asyncio.create_task(dev_server._refresh_mcp_tools_until_ready(
        stop=stop,
        travel_generation=bundle,
        executor=executor,
        tool_catalog=catalog,
        composition_ref=[SimpleNamespace()],
    ))
    try:
        await asyncio.wait_for(task, timeout=1.0)
        assert client.calls == 1
        assert bundle.mcp_read_specs == ()
        assert executor.names() == []
    finally:
        stop.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


class _EmptyDiscovery:
    def __init__(self):
        self.calls = 0

    async def list_tools(self, *, capability="poi"):
        self.calls += 1
        return ()


@pytest.mark.asyncio
async def test_refresh_registers_recovered_mcp_tools(monkeypatch):
    monkeypatch.setattr(dev_server, "_MCP_REDISCOVERY_INITIAL_SECONDS", 0.01)
    client = _FlakyDiscovery()
    bundle = LocalTravelProviderBundle(None, (), mcp_client=client)
    catalog = StaticToolCatalog([], deferred=("amap_maps_text_search",))
    executor = ToolExecutor([], default_timeout_seconds=10)
    stop = asyncio.Event()
    task = asyncio.create_task(dev_server._refresh_mcp_tools_until_ready(
        stop=stop,
        travel_generation=bundle,
        executor=executor,
        tool_catalog=catalog,
        composition_ref=[SimpleNamespace()],
    ))
    try:
        await asyncio.sleep(0.05)
        assert executor.names() == []
        client.recovered.set()
        await asyncio.wait_for(task, timeout=2.0)
        assert "amap_maps_text_search" in executor.names()
        assert list(catalog.list_tools()) == ["amap_maps_text_search"]
        assert catalog.get("amap_maps_text_search") is not None
    finally:
        stop.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


class _FlakyDiscovery:
    def __init__(self):
        self.calls = 0
        self.recovered = asyncio.Event()

    async def list_tools(self, *, capability="poi"):
        self.calls += 1
        if not self.recovered.is_set():
            raise RuntimeError("mcp still unavailable")
        return (McpToolSpec(
            name="maps_text_search",
            description="搜索地点",
            input_schema={"type": "object", "properties": {}},
        ),)
