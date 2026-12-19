"""离线契约： MCP 薄注册（client ``list_tools`` 形态、bundle 发现降级、
tools 层白名单薄包装），不访问外网或真实凭据。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from Agent.core.contracts import ErrorCode
from Agent.infrastructure.travel import amap_mcp_client as client_module
from Agent.infrastructure.travel.amap_mcp_client import AmapMcpClient, McpToolSpec
from Agent.infrastructure.travel.local_assembly import LocalTravelProviderBundle
from Agent.runtime import HarnessRuntimeError
from Agent.tools.amap_mcp_tools import (
    AMAP_MCP_READ_ALLOWLIST,
    AMAP_MCP_TOOL_PREFIX,
    build_amap_mcp_tools,
)
from Agent.tools.travel_read_tools import build_travel_read_tools


# ── 素材 ────────────────────────────────────────────────────────────────

def _spec(name, description="描述文本", schema=None):
    return McpToolSpec(
        name=name, description=description,
        input_schema=schema if schema is not None
        else {"type": "object", "properties": {}, "additionalProperties": False},
    )


class _RecordingClient:
    def __init__(self, payload=None, error=None):
        self.calls = []
        self._payload = payload if payload is not None else {"ok": True}
        self._error = error

    async def call_tool(self, name, arguments, *, capability):
        self.calls.append((name, dict(arguments), capability))
        if self._error is not None:
            raise self._error
        return self._payload


def _specs_bundle(specs, client=None):
    return SimpleNamespace(
        mcp_client=client if client is not None else _RecordingClient(),
        mcp_read_specs=tuple(specs),
    )


def _tool_map(bundle):
    return {t.descriptor.name: t for t in build_amap_mcp_tools(bundle).tools}


# ── tools 层：白名单与透传 ─────────────────────────────────────────────

def test_allowlist_gates_registration():
    bundle = _specs_bundle([
        _spec("maps_regeocode"),
        _spec("maps_distance"),         # 白名单外：语义陷阱，必须走厚契约
        _spec("maps_weather"),          # 白名单外：与 Open-Meteo 重复
        _spec("totally_unknown_tool"),  # 白名单外：未知远端工具
    ])
    assert set(_tool_map(bundle)) == {AMAP_MCP_TOOL_PREFIX + "maps_regeocode"}


def test_prefix_and_schema_description_passthrough():
    schema = {"type": "object",
              "properties": {"location": {"type": "string"}},
              "required": ["location"], "additionalProperties": False}
    bundle = _specs_bundle([_spec("maps_regeocode", "经纬度转行政区划地址", schema)])
    tool = _tool_map(bundle)[AMAP_MCP_TOOL_PREFIX + "maps_regeocode"]
    assert tool.descriptor.input_schema == schema
    assert tool.descriptor.description == "经纬度转行政区划地址"


def test_blank_description_and_non_object_schema_skipped():
    bundle = _specs_bundle([
        _spec("maps_regeocode", description="   "),
        _spec("maps_text_search", schema={"type": "string"}),
    ])
    assert not build_amap_mcp_tools(bundle).tools


def test_empty_specs_and_missing_client_yield_empty_pack():
    assert not build_amap_mcp_tools(None).tools
    assert not build_amap_mcp_tools(_specs_bundle(())).tools
    # 发现结果在而客户端缺席属装配错误：全部缺席（fail-closed），不半装。
    bundle = SimpleNamespace(mcp_client=None, mcp_read_specs=(_spec("maps_regeocode"),))
    assert not build_amap_mcp_tools(bundle).tools


@pytest.mark.asyncio
async def test_handler_uses_remote_name_and_grouped_capability():
    bundle = _specs_bundle([_spec("maps_direction_walking")], client=_RecordingClient())
    client = bundle.mcp_client
    tool = _tool_map(bundle)[AMAP_MCP_TOOL_PREFIX + "maps_direction_walking"]
    payload = await tool.func(origin="a", destination="b")
    assert payload == {"ok": True}
    assert client.calls == [("maps_direction_walking", {"origin": "a", "destination": "b"},
                             "route")]


@pytest.mark.asyncio
async def test_reference_cost_is_stripped_from_model_visible_payload():
    """地图 ``cost`` 是平台参考消费，不是门票/体验费/预算事实。

    薄注册直接透传远端 JSON；若不剥离，模型会把它当可信价格写进行程。
    """
    bundle = _specs_bundle([_spec("maps_search_detail")],
                           client=_RecordingClient(payload={
                               "id": "poi-1", "name": "社火博物馆", "cost": "80",
                               "rating": "4.5", "pois": [{"name": "A", "cost": "30"}]}))
    tool = _tool_map(bundle)[AMAP_MCP_TOOL_PREFIX + "maps_search_detail"]
    payload = await tool.func(id="poi-1")
    assert "cost" not in payload
    assert payload["name"] == "社火博物馆" and payload["rating"] == "4.5"
    assert "cost" not in payload["pois"][0]

@pytest.mark.asyncio
async def test_oversized_result_is_truncated_not_passed_through():
    bundle = _specs_bundle([_spec("maps_regeocode")],
                           client=_RecordingClient(payload={"big": "x" * 25000}))
    tool = _tool_map(bundle)[AMAP_MCP_TOOL_PREFIX + "maps_regeocode"]
    payload = await tool.func(location="1,1")
    assert payload["truncated"] is True and "big" not in payload


@pytest.mark.asyncio
async def test_upstream_failure_keeps_fixed_contract_and_hides_secret():
    bundle = _specs_bundle([_spec("maps_regeocode")],
                           client=_RecordingClient(error=RuntimeError("secret-key-url")))
    tool = _tool_map(bundle)[AMAP_MCP_TOOL_PREFIX + "maps_regeocode"]
    with pytest.raises(HarnessRuntimeError) as caught:
        await tool.func(location="1,1")
    assert "secret-key" not in str(caught.value)


# ── bundle 层：发现降级与幂等 ──────────────────────────────────────────

def _bundle(client=None):
    return LocalTravelProviderBundle(
        None, (), mcp_client=client,
    )


@pytest.mark.asyncio
async def test_discover_without_client_yields_empty_and_is_idempotent():
    bundle = _bundle()
    assert await bundle.discover_mcp_read_tools() == ()
    assert await bundle.discover_mcp_read_tools() == ()


@pytest.mark.asyncio
async def test_discover_degrades_on_client_failure_without_raising():
    class _Boom:
        async def list_tools(self, *, capability="poi"):
            raise RuntimeError("remote down")

    bundle = _bundle(_Boom())
    assert await bundle.discover_mcp_read_tools() == ()
    assert await bundle.discover_mcp_read_tools() == ()
    assert bundle.mcp_read_specs is None  # 失败不记终态，允许重试


@pytest.mark.asyncio
async def test_discover_degrades_when_handshake_teardown_cancels():
    """真机实测形态：端点不可达时 AnyIO 收尾抛出的取消会穿透
 client 的 ``except Exception``——装配期发现必须把它降级为缺席，
 而不是让整个装配失败。"""
    class _TeardownCancel:
        async def list_tools(self, *, capability="poi"):
            raise asyncio.CancelledError()

    bundle = _bundle(_TeardownCancel())
    assert await bundle.discover_mcp_read_tools() == ()
    assert await bundle.discover_mcp_read_tools() == ()  # 幂等


@pytest.mark.asyncio
async def test_discover_success_is_cached():
    specs = (_spec("maps_regeocode"),)

    class _Ok:
        def __init__(self):
            self.count = 0

        async def list_tools(self, *, capability="poi"):
            self.count += 1
            return specs

    client = _Ok()
    bundle = _bundle(client)
    assert await bundle.discover_mcp_read_tools() == specs
    assert await bundle.discover_mcp_read_tools() == specs
    assert client.count == 1


@pytest.mark.asyncio
async def test_discover_failure_not_cached_and_recovers_on_retry():
    specs = (_spec("maps_text_search"),)

    class _Flaky:
        def __init__(self):
            self.count = 0

        async def list_tools(self, *, capability="poi"):
            self.count += 1
            if self.count == 1:
                raise RuntimeError("transient startup failure")
            return specs

    client = _Flaky()
    bundle = _bundle(client)
    assert await bundle.discover_mcp_read_tools() == ()
    assert bundle.mcp_read_specs is None
    assert await bundle.discover_mcp_read_tools() == specs
    assert bundle.mcp_read_specs == specs
    assert await bundle.discover_mcp_read_tools() == specs
    assert client.count == 2  # 第二次成功后缓存，不再查询


# ── client 层：list_tools 翻页 / 坏条目 / 失败归一 ─────────────────────

class _DiscoverSession:
    def __init__(self, pages):
        self._pages = list(pages)

    async def initialize(self):
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def list_tools(self, cursor=None):
        return self._pages.pop(0)


def _page(tools=(), cursor=None):
    return SimpleNamespace(tools=tools, nextCursor=cursor)


@pytest.fixture
def discover_sdk(monkeypatch):
    pages_holder: dict = {"pages": []}

    @asynccontextmanager
    async def transport(_url, **_kwargs):
        yield object(), object(), None

    @asynccontextmanager
    async def sse(_url, **_kwargs):
        yield object(), object()

    def session_factory(read, write):
        return _DiscoverSession(pages_holder["pages"])

    monkeypatch.setattr(
        client_module, "_mcp_sdk", lambda: (session_factory, sse, transport),
    )
    return pages_holder


@pytest.mark.asyncio
async def test_list_tools_paginates_and_skips_malformed_entries(discover_sdk):
    discover_sdk["pages"] = [
        _page(tools=[
            SimpleNamespace(name="maps_regeocode", description="逆编码",
                            inputSchema={"type": "object"}),
            SimpleNamespace(name="", description="坏名", inputSchema={"type": "object"}),
            SimpleNamespace(name="no_schema", description="d", inputSchema=None),
        ], cursor="next"),
        _page(tools=[SimpleNamespace(name="maps_text_search", description="检索",
                                     inputSchema={"type": "object"})]),
    ]
    client = AmapMcpClient(api_key="k")
    specs = await client.list_tools()
    assert [s.name for s in specs] == ["maps_regeocode", "maps_text_search"]
    await client.aclose()


@pytest.mark.asyncio
async def test_list_tools_failure_normalizes_to_capability_error(monkeypatch):
    class _Broken:
        async def list_tools(self, cursor=None):
            raise RuntimeError("transport broken")

    @asynccontextmanager
    async def transport(_url, **_kwargs):
        yield object(), object(), None

    @asynccontextmanager
    async def sse(_url, **_kwargs):
        yield object(), object()

    monkeypatch.setattr(
        client_module, "_mcp_sdk",
        lambda: ((lambda read, write: _Broken()), sse, transport),
    )
    client = AmapMcpClient(api_key="k")
    with pytest.raises(HarnessRuntimeError) as caught:
        await client.list_tools()
    assert caught.value.code == ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE
    await client.aclose()


def test_allowlist_documents_semantic_grouping():
    # 白名单的 capability 归属必须全部落在既有集合内（错误详情词表零扩展）。
    assert set(AMAP_MCP_READ_ALLOWLIST.values()) <= {
        "geocoding", "route", "distance", "poi", "weather", "transit",
        "itinerary", "report",
    }


def test_registered_name_constants_match_allowlist_derivation():
    """静态注册名常量与 `前缀 + 白名单键` 恒等：技能 ``allowed-tools``
 守卫依赖这些常量做 AST 收集，两处漂移即技能声明悬空。"""
    import Agent.tools.amap_mcp_tools as mcp_tools_module

    derived = {AMAP_MCP_TOOL_PREFIX + name for name in AMAP_MCP_READ_ALLOWLIST}
    declared = {
        value for key, value in vars(mcp_tools_module).items()
        if key.startswith("AMAP_MCP_REGISTERED_")
    }
    assert declared == derived


def test_thin_read_tools_opt_into_executor_retry():
    bundle = _specs_bundle([_spec("maps_text_search")], client=_RecordingClient())
    tool = _tool_map(bundle)["amap_maps_text_search"]
    assert tool.descriptor.idempotent is True
    assert tool.descriptor.retryable is True
