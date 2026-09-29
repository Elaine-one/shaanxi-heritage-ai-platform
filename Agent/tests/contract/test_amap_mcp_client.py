"""离线测试 MCP 客户端会话生命周期与响应归一，不访问外网或真实凭据。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from Agent.core.contracts import ErrorCode
from Agent.infrastructure.travel import amap_mcp_client as client_module
from Agent.infrastructure.travel.amap_mcp_client import AmapMcpClient
from Agent.runtime import HarnessRuntimeError


class _Session:
    def __init__(self, _read, _write):
        self.calls = []

    async def initialize(self):
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return SimpleNamespace(
            isError=False,
            content=[SimpleNamespace(type="text", text='{"ok": true}')],
        )


@pytest.fixture
def fake_sdk(monkeypatch):
    sessions = []

    @asynccontextmanager
    async def transport(_url, **_kwargs):
        yield object(), object(), None

    @asynccontextmanager
    async def sse(_url, **_kwargs):
        yield object(), object()

    def session_factory(read, write):
        session = _Session(read, write)
        sessions.append(session)
        return session

    monkeypatch.setattr(
        client_module, "_mcp_sdk", lambda: (session_factory, sse, transport),
    )
    return sessions


def test_constructor_fails_closed_for_missing_key_or_http_endpoint():
    with pytest.raises(HarnessRuntimeError) as missing:
        AmapMcpClient(api_key=" ")
    assert missing.value.code == ErrorCode.VALIDATION_ERROR

    with pytest.raises(HarnessRuntimeError) as insecure:
        AmapMcpClient(api_key="test", endpoint="http://example.test/mcp")
    assert insecure.value.code == ErrorCode.VALIDATION_ERROR


@pytest.mark.asyncio
async def test_call_tool_lazily_opens_and_normalizes_json(fake_sdk):
    client = AmapMcpClient(api_key="offline-test")
    try:
        result = await client.call_tool(
            "maps_test", {"city": "西安"}, capability="distance",
        )
        assert result == {"ok": True}
        assert len(fake_sdk) == 1
        assert fake_sdk[0].calls == [("maps_test", {"city": "西安"})]
        assert client.is_open
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_open_and_close_are_idempotent(fake_sdk):
    client = AmapMcpClient(api_key="offline-test")
    await client.open(capability="distance")
    await client.open(capability="distance")
    assert len(fake_sdk) == 1
    await client.aclose()
    await client.aclose()
    assert not client.is_open


def test_response_shape_rejects_non_object_json():
    response = SimpleNamespace(
        isError=False,
        content=[SimpleNamespace(type="text", text='["unexpected"]')],
    )
    with pytest.raises(HarnessRuntimeError):
        AmapMcpClient._extract_object("maps_test", response, "distance")
