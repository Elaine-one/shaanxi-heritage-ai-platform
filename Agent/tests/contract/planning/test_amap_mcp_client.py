"""离线测试 MCP 客户端会话生命周期与响应归一，不访问外网或真实凭据。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from mcp.types import CallToolResult, TextContent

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


@pytest.mark.asyncio
@pytest.mark.parametrize("texts", [[], ['{"name":"北院","open":true}']])
async def test_structured_result_with_optional_json_copy(monkeypatch, texts):
    payload = {"open": True, "name": "北院"}
    result = CallToolResult(
        structuredContent=payload,
        content=[TextContent(type="text", text=t) for t in texts],
    )

    class StructuredSession(_Session):
        async def call_tool(self, name, arguments):
            return result

    _install_session(monkeypatch, StructuredSession(None, None))
    client = AmapMcpClient(api_key="test")
    try:
        assert await client.call_tool("maps_test", {}, capability="poi") == payload
    finally:
        await client.aclose()


@pytest.mark.parametrize("texts", [
    ['{"items":[{"open":true}]}'],
    ['{"items":[{"open":1}]}', '{"items":[]}'],
    ['{"items":[]}'],
    ['[]'],
    ['正文不明'],
])
def test_conflicting_or_malformed_json_copy_is_not_retryable(texts):
    response = CallToolResult(
        structuredContent={"items": [{"open": 1}]},
        content=[TextContent(type="text", text=t) for t in texts],
    )
    with pytest.raises(HarnessRuntimeError) as caught:
        AmapMcpClient._extract_object("maps_test", response, "poi")
    assert caught.value.error.details == {"capability": "poi", "reason": "invalid_response"}
    assert caught.value.retryable is False


def test_upstream_error_precedes_structured_result():
    result = CallToolResult(
        isError=True, structuredContent={"items": []},
        content=[TextContent(type="text", text="DAILY_QUERY_OVER_LIMIT")],
    )
    with pytest.raises(HarnessRuntimeError) as caught:
        AmapMcpClient._extract_object("maps_test", result, "poi")
    assert caught.value.error.details["reason"] == "quota_exhausted"
    assert caught.value.retryable is False


def test_response_shape_rejects_non_object_json():
    response = SimpleNamespace(
        isError=False,
        content=[SimpleNamespace(type="text", text='["unexpected"]')],
    )
    with pytest.raises(HarnessRuntimeError):
        AmapMcpClient._extract_object("maps_test", response, "distance")


class _ErrorSession:
    def __init__(self, text):
        self._text = text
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
            isError=True,
            content=[SimpleNamespace(type="text", text=self._text)],
        )


def _install_session(monkeypatch, session):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def transport(_url, **_kwargs):
        yield object(), object(), None

    @asynccontextmanager
    async def sse(_url, **_kwargs):
        yield object(), object()

    monkeypatch.setattr(
        client_module, "_mcp_sdk",
        lambda: ((lambda read, write: session), sse, transport),
    )


@pytest.mark.asyncio
async def test_upstream_qps_error_is_classified_rate_limited_without_leaking_text(monkeypatch):
    session = _ErrorSession("API 调用失败：CUQPS_HAS_EXCEEDED_THE_LIMIT")
    _install_session(monkeypatch, session)
    client = AmapMcpClient(api_key="offline-test")
    try:
        with pytest.raises(HarnessRuntimeError) as caught:
            await client.call_tool("maps_text_search", {"city": "西安"},
                                   capability="poi")
        err = caught.value
        assert err.code is ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE
        assert err.retryable is True
        assert err.error.details == {"capability": "poi", "reason": "rate_limited"}
        assert "频率受限" in err.error.message
        assert "CUQPS" not in err.error.message
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_upstream_daily_quota_is_not_retryable(monkeypatch):
    session = _ErrorSession("API 调用失败：DAILY_QUERY_OVER_LIMIT")
    _install_session(monkeypatch, session)
    client = AmapMcpClient(api_key="offline-test")
    try:
        with pytest.raises(HarnessRuntimeError) as caught:
            await client.call_tool("maps_text_search", {"city": "西安"},
                                   capability="poi")
        assert caught.value.error.details == {
            "capability": "poi", "reason": "quota_exhausted"}
        assert caught.value.retryable is False
        assert "额度" in caught.value.error.message
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_concurrent_mcp_calls_are_serialized_by_shared_throttle(monkeypatch):
    active = 0
    peak = 0

    class _SlowSession:
        async def initialize(self):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def call_tool(self, name, arguments):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            return SimpleNamespace(
                isError=False,
                content=[SimpleNamespace(type="text", text='{"ok": true}')],
            )

    _install_session(monkeypatch, _SlowSession())
    client = AmapMcpClient(api_key="offline-test")
    try:
        results = await asyncio.gather(
            client.call_tool("maps_text_search", {"city": "西安"}, capability="poi"),
            client.call_tool("maps_text_search", {"city": "渭南"}, capability="poi"),
        )
        assert results == [{"ok": True}, {"ok": True}]
        assert peak == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_call_tool_transport_failure_recreates_dead_session(monkeypatch):
    sessions = []

    class _Session:
        def __init__(self, index):
            self.index = index

        async def initialize(self):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def call_tool(self, name, arguments):
            if self.index == 1:
                raise ConnectionError("stream closed")
            return SimpleNamespace(
                isError=False,
                content=[SimpleNamespace(type="text", text='{"ok": true}')],
            )

    @asynccontextmanager
    async def transport(_url, **_kwargs):
        yield object(), object(), None

    @asynccontextmanager
    async def sse(_url, **_kwargs):
        yield object(), object()

    def factory(_read, _write):
        session = _Session(len(sessions) + 1)
        sessions.append(session)
        return session

    monkeypatch.setattr(
        client_module, "_mcp_sdk", lambda: (factory, sse, transport),
    )
    client = AmapMcpClient(api_key="offline-test")
    try:
        with pytest.raises(HarnessRuntimeError) as caught:
            await client.call_tool("maps_text_search", {"city": "西安"},
                                   capability="poi")
        assert caught.value.error.details == {
            "capability": "poi", "reason": "transport_error"}
        # 失效会话已作废，下一次调用重新握手而不是复用死连接。
        assert await client.call_tool("maps_text_search", {"city": "西安"},
                                      capability="poi") == {"ok": True}
        assert len(sessions) == 2
        assert client.is_open
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_handshake_failure_can_retry_on_next_call(monkeypatch):
    sessions = []

    class _Handshake:
        def __init__(self, index):
            self.index = index

        async def initialize(self):
            if self.index == 1:
                raise RuntimeError("handshake failed")
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def call_tool(self, name, arguments):
            return SimpleNamespace(
                isError=False,
                content=[SimpleNamespace(type="text", text='{"ok": true}')],
            )

    @asynccontextmanager
    async def transport(_url, **_kwargs):
        yield object(), object(), None

    @asynccontextmanager
    async def sse(_url, **_kwargs):
        yield object(), object()

    def factory(_read, _write):
        session = _Handshake(len(sessions) + 1)
        sessions.append(session)
        return session

    monkeypatch.setattr(
        client_module, "_mcp_sdk", lambda: (factory, sse, transport),
    )
    client = AmapMcpClient(api_key="offline-test")
    try:
        with pytest.raises(HarnessRuntimeError):
            await client.call_tool("maps_text_search", {"city": "西安"},
                                   capability="poi")
        assert await client.call_tool("maps_text_search", {"city": "西安"},
                                      capability="poi") == {"ok": True}
        assert len(sessions) == 2
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_handshake_wait_is_bounded_when_owner_hangs(monkeypatch):
    class _HangSession:
        async def initialize(self):
            await asyncio.sleep(5)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    @asynccontextmanager
    async def transport(_url, **_kwargs):
        yield object(), object(), None

    @asynccontextmanager
    async def sse(_url, **_kwargs):
        yield object(), object()

    monkeypatch.setattr(
        client_module, "_mcp_sdk",
        lambda: ((lambda read, write: _HangSession()), sse, transport),
    )
    monkeypatch.setattr(client_module, "_MCP_HANDSHAKE_WAIT_GRACE_SECONDS", 0.01)
    client = AmapMcpClient(api_key="offline-test", handshake_timeout=0.01)
    try:
        with pytest.raises(HarnessRuntimeError) as caught:
            await asyncio.wait_for(
                client.call_tool("maps_text_search", {"city": "西安"},
                                 capability="poi"),
                timeout=1.0,
            )
        assert caught.value.error.details == {
            "capability": "poi", "reason": "timeout"}
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_waiting_on_cancelled_handshake_is_capability_error_not_cancel():
    client = AmapMcpClient(api_key="offline-test")
    ready = asyncio.get_running_loop().create_future()
    ready.cancel()
    with pytest.raises(HarnessRuntimeError) as caught:
        await client._await_handshake(ready, None, "poi")
    assert caught.value.error.details == {
        "capability": "poi", "reason": "transport_error"}


def test_invalid_response_is_not_retryable():
    response = SimpleNamespace(
        isError=False,
        content=[SimpleNamespace(type="text", text='["unexpected"]')],
    )
    with pytest.raises(HarnessRuntimeError) as caught:
        AmapMcpClient._extract_object("maps_test", response, "poi")
    assert caught.value.error.details == {
        "capability": "poi", "reason": "invalid_response"}
    assert caught.value.retryable is False


@pytest.mark.asyncio
async def test_concurrent_open_after_failed_owner_creates_single_session(monkeypatch):
    sessions = []
    transport_calls = [0]
    release = asyncio.Event()

    class _Session:
        def __init__(self, index):
            self.index = index

        async def initialize(self):
            if self.index == 1:
                raise RuntimeError("handshake failed")
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def call_tool(self, name, arguments):
            return SimpleNamespace(
                isError=False,
                content=[SimpleNamespace(type="text", text='{"ok": true}')],
            )

    @asynccontextmanager
    async def transport(_url, **_kwargs):
        index = transport_calls[0]
        transport_calls[0] += 1
        try:
            yield object(), object(), None
        finally:
            if index == 0:
                await release.wait()

    @asynccontextmanager
    async def sse(_url, **_kwargs):
        yield object(), object()

    def factory(_read, _write):
        session = _Session(len(sessions) + 1)
        sessions.append(session)
        return session

    monkeypatch.setattr(client_module, "_mcp_sdk", lambda: (factory, sse, transport))
    monkeypatch.setattr(client_module, "_MCP_HANDSHAKE_WAIT_GRACE_SECONDS", 0.02)
    client = AmapMcpClient(api_key="offline-test")
    try:
        with pytest.raises(HarnessRuntimeError):
            await asyncio.wait_for(client.open(capability="poi"), timeout=1.0)
        # 第一个 owner 仍在清理（被 release 阻塞）时并发发起两次 open：
        # 修复前会各自创建 owner 互相覆盖；修复后只建立一个新会话。
        t1 = asyncio.create_task(client.open(capability="poi"))
        t2 = asyncio.create_task(client.open(capability="poi"))
        await asyncio.sleep(0.02)
        release.set()
        await asyncio.wait_for(asyncio.gather(t1, t2), timeout=1.0)
        assert len(sessions) == 2
        assert client.is_open
    finally:
        release.set()
        await client.aclose()


@pytest.mark.asyncio
async def test_aclose_during_handshake_prevents_open_success(monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()

    class _SlowSession:
        async def initialize(self):
            started.set()
            await release.wait()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    @asynccontextmanager
    async def transport(_url, **_kwargs):
        yield object(), object(), None

    @asynccontextmanager
    async def sse(_url, **_kwargs):
        yield object(), object()

    monkeypatch.setattr(
        client_module, "_mcp_sdk",
        lambda: ((lambda read, write: _SlowSession()), sse, transport),
    )
    client = AmapMcpClient(api_key="offline-test")
    open_task = asyncio.create_task(client.open(capability="poi"))
    try:
        await asyncio.wait_for(started.wait(), timeout=1.0)
        close_task = asyncio.create_task(client.aclose())
        await asyncio.sleep(0.01)
        release.set()
        await asyncio.wait_for(close_task, timeout=2.0)
        with pytest.raises(HarnessRuntimeError) as caught:
            await asyncio.wait_for(open_task, timeout=2.0)
        assert caught.value.code is ErrorCode.VALIDATION_ERROR
        assert client.is_open is False
        # 关闭后不得再创建新会话。
        with pytest.raises(HarnessRuntimeError):
            await client.open(capability="poi")
        assert client.is_open is False
    finally:
        release.set()
        if not open_task.done():
            open_task.cancel()
            await asyncio.gather(open_task, return_exceptions=True)
        await client.aclose()
