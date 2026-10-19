# -*- coding: utf-8 -*-
"""真实旅行 Provider adapter 契约测试（B07-C11-E；httpx MockTransport）。

覆盖：成功路径 / 超时 / 429 / 5xx / 非 JSON / 缺字段 / 无效坐标 / 取消
穿透 / aclose 幂等（不关外部 client）/ 配置 fail-closed（全缺=未装配、
半配置与非法 URL 报错）/ import 零副作用（AST 顶层零调用）。

全部测试离线运行：无真实网络、无真实密钥；测试内不出现真实 key 值。
"""

import asyncio
import ast
import json
from pathlib import Path

import httpx
import pytest

from Agent.domain.itinerary.travel_planning import (
    CapabilityState,
    InformationStatus,
    LocationPrecision,
    LocationRef,
    LocationSource,
)
from Agent.infrastructure.travel import (
    AmapGeocodingAdapter,
    AmapRouteAdapter,
    AmapTransitAdapter,
    OpenMeteoWeatherAdapter,
    load_travel_provider_config,
)
from Agent.infrastructure.travel.heritage_location_source import (
    HeritageLocationReaderError,
    MySqlHeritageLocationReader,
)
from Agent.runtime import HarnessRuntimeError

_XIAN = LocationRef(
    raw_text="西安", name="西安市", longitude="108.94", latitude="34.34",
    admin_region="陕西省西安市", precision=LocationPrecision.EXACT,
    source=LocationSource.PROVIDER,
)
_BAOJI = LocationRef(
    raw_text="宝鸡", name="宝鸡市", longitude="107.14", latitude="34.36",
    admin_region="陕西省宝鸡市", precision=LocationPrecision.EXACT,
    source=LocationSource.PROVIDER,
)


def _mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ── 配置 fail-closed ─────────────────────────────────────────────────────

class TestProviderConfig:

    def test_all_missing_means_not_configured(self):
        config = load_travel_provider_config(environ={})
        assert config.amap is None and config.weather is None
        assert config.mcp is None
        assert not config.any_configured

    def test_amap_key_configures_with_default_url(self):
        config = load_travel_provider_config(environ={
            "AMAP_API_KEY": "test-key",  # 测试占位值，非真实密钥
        })
        assert config.amap is not None
        assert config.amap.base_url == "https://restapi.amap.com/v3"
        assert config.weather is None

    def test_empty_url_value_falls_back_to_default(self):
        # 空 URL 值语义等同未设置（回退默认地址），非"非法 URL"。
        config = load_travel_provider_config(environ={
            "AMAP_API_KEY": "test-key", "AMAP_API_URL": "",
        })
        assert config.amap is not None
        assert config.amap.base_url == "https://restapi.amap.com/v3"

    def test_weather_url_configures_weather_only(self):
        config = load_travel_provider_config(environ={
            "WEATHER_API_URL": "https://api.open-meteo.com/v1",
        })
        assert config.weather is not None
        assert config.amap is None

    def test_half_configured_amap_rejected(self):
        with pytest.raises(Exception, match="配置不完整"):
            load_travel_provider_config(environ={
                "AMAP_API_URL": "https://restapi.amap.com/v3",
            })

    def test_half_configured_weather_rejected(self):
        with pytest.raises(Exception, match="配置不完整"):
            load_travel_provider_config(environ={"WEATHER_API_KEY": "x"})

    @pytest.mark.parametrize("url", ["ftp://x", "restapi.amap.com"])
    def test_invalid_url_rejected(self, url):
        with pytest.raises(Exception, match="配置不合法"):
            load_travel_provider_config(environ={
                "AMAP_API_KEY": "test-key", "AMAP_API_URL": url,
            })


# ── 高德 MCP 配置（B07-C36；纯增量能力，无"二选一"） ─────────────────────

_MCP_ENDPOINT = "https://mcp.amap.com/mcp"


class TestMcpConfig:

    def test_endpoint_absent_means_capability_not_assembled(self):
        """只有 REST 凭据时 MCP 必须缺席——不因别处有凭据而自动开启。

        否则既有部署会在没人察觉的情况下开始往一个新端点发请求并消耗配额。
        """
        config = load_travel_provider_config(environ={
            "AMAP_API_KEY": "test-key",
        })
        assert config.mcp is None
        assert config.amap is not None

    def test_endpoint_alone_assembles_mcp_alongside_rest(self):
        """按能力混合：MCP 与 REST 并存，不是二选一。"""
        config = load_travel_provider_config(environ={
            "AMAP_API_KEY": "test-key",
            "AMAP_MCP_ENDPOINT": _MCP_ENDPOINT,
        })
        assert config.mcp is not None
        assert config.mcp.endpoint == _MCP_ENDPOINT
        assert config.mcp.transport == "streamable_http"
        assert config.amap is not None  # REST 那几项没被顶掉

    def test_mcp_implies_amap_present(self):
        config = load_travel_provider_config(environ={
            "AMAP_API_KEY": "test-key",
            "AMAP_MCP_ENDPOINT": _MCP_ENDPOINT,
        })
        assert config.mcp is not None and config.amap is not None
        assert config.any_configured

    @pytest.mark.parametrize("transport", ["sse", "streamable_http"])
    def test_known_transports_accepted(self, transport):
        config = load_travel_provider_config(environ={
            "AMAP_API_KEY": "test-key",
            "AMAP_MCP_ENDPOINT": _MCP_ENDPOINT,
            "AMAP_MCP_TRANSPORT": transport,
        })
        assert config.mcp.transport == transport

    def test_blank_transport_falls_back_to_default(self):
        config = load_travel_provider_config(environ={
            "AMAP_API_KEY": "test-key",
            "AMAP_MCP_ENDPOINT": _MCP_ENDPOINT,
            "AMAP_MCP_TRANSPORT": "  ",
        })
        assert config.mcp.transport == "streamable_http"

    @pytest.mark.parametrize("transport", ["websocket", "HTTP", "stdio"])
    def test_unknown_transport_rejected(self, transport):
        with pytest.raises(Exception, match="传输方式不合法"):
            load_travel_provider_config(environ={
                "AMAP_API_KEY": "test-key",
                "AMAP_MCP_ENDPOINT": _MCP_ENDPOINT,
                "AMAP_MCP_TRANSPORT": transport,
            })

    @pytest.mark.parametrize("endpoint", [
        "http://mcp.amap.com/mcp",   # 明文会把凭据暴露在链路上
        "mcp.amap.com/mcp",
        "ftp://mcp.amap.com/mcp",
    ])
    def test_endpoint_must_be_https(self, endpoint):
        with pytest.raises(Exception, match="必须为 https"):
            load_travel_provider_config(environ={
                "AMAP_API_KEY": "test-key",
                "AMAP_MCP_ENDPOINT": endpoint,
            })

    def test_endpoint_without_map_credential_rejected(self):
        """半配置：有 MCP 地址却没有高德凭据——不猜测，配置错误。"""
        with pytest.raises(Exception, match="配置不完整"):
            load_travel_provider_config(environ={
                "AMAP_MCP_ENDPOINT": _MCP_ENDPOINT,
            })

    def test_transport_without_endpoint_rejected(self):
        """半配置：给了传输方式却没有地址——不猜测，配置错误。"""
        with pytest.raises(Exception, match="配置不完整"):
            load_travel_provider_config(environ={
                "AMAP_API_KEY": "test-key",
                "AMAP_MCP_TRANSPORT": "sse",
            })

    def test_mcp_config_carries_no_credential(self):
        """MCP 与 REST 共用同一把凭据，多存一份就多一处可能被 repr 带出来。"""
        from Agent.infrastructure.travel import McpConfig

        assert "api_key" not in McpConfig.__dataclass_fields__

    def test_env_example_loads_without_error_as_shipped(self):
        """模板照原样复制必须可用：``.env.example`` 不得自相矛盾到启动失败。

        曾出现：模板给出非空的 ``AMAP_MCP_TRANSPORT`` 却把地址留空——那正是
        本层定义的半配置（"给了传输方式却没有地址"），照模板复制即启动失败。
        模板是工程级默认，必须自身通过 fail-closed 校验；本守卫把模板逐行
        喂给真实加载器（比对行为，不是比对文本）。
        """
        template = Path(__file__).resolve().parents[2] / ".env.example"
        environ: dict[str, str] = {}
        for line in template.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            environ[key.strip()] = value.strip()
        assert environ, "模板解析为空——守卫本身失效，不是模板正确"
        load_travel_provider_config(environ=environ)

    def test_legacy_mcp_key_is_not_read(self):
        """旧栈的 ``AMAP_MCP_URL`` 不得开启规范链路。

        它默认指向 ``/sse``（实测参数面比 ``/mcp`` 小的旧版端点），复用等于
        把规范路径钉死在较差的传输上；而且会让旧部署的遗留键隐式开启新链路。
        """
        config = load_travel_provider_config(environ={
            "AMAP_API_KEY": "test-key",
            "AMAP_MCP_URL": "https://mcp.amap.com/sse",
        })
        assert config.mcp is None


# ── import 零副作用（AST：adapter 模块顶层零调用） ───────────────────────

class TestImportPurity:

    # import 零副作用黑名单：模块顶层不得构造 HTTP client、发起网络
    # 调用或读取环境变量（纯常量内置构造如 frozenset 不受限制）。
    _FORBIDDEN_CALL_ATTRS = {
        "AsyncClient", "Client", "get", "post", "put", "delete",
        "request", "stream", "getenv", "connect", "open",
    }
    _FORBIDDEN_ATTRS = {"environ"}

    @pytest.mark.parametrize("module_name", [
        "Agent.infrastructure.travel.amap_adapter",
        "Agent.infrastructure.travel.amap_transit_adapter",
        "Agent.infrastructure.travel.weather_adapter",
        "Agent.infrastructure.travel.config",
        "Agent.infrastructure.travel.amap_mcp_client",
        "Agent.infrastructure.travel.amap_mcp_adapter",
        "Agent.infrastructure.travel.heritage_location_source",
    ])
    def test_module_top_level_has_no_calls(self, module_name):
        """import 零副作用：模块顶层不创建 client、不发请求、不读 env。"""
        module = __import__(module_name, fromlist=[""])
        source = Path(module.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        violations = []
        for node in tree.body:
            if not isinstance(node, (ast.Expr, ast.Assign, ast.AnnAssign)):
                continue
            for child in ast.walk(node):
                if isinstance(child, ast.Call):
                    func = child.func
                    attr = (
                        func.attr if isinstance(func, ast.Attribute)
                        else getattr(func, "id", "")
                    )
                    if attr in self._FORBIDDEN_CALL_ATTRS:
                        violations.append(f"call:{attr}")
                if isinstance(child, ast.Attribute) and (
                    child.attr in self._FORBIDDEN_ATTRS
                ):
                    violations.append(f"attr:{child.attr}")
        assert not violations, f"{module_name}: {violations}"


# ── 地点解析 adapter ─────────────────────────────────────────────────────

_GEOCODE_SINGLE = {
    "status": "1", "info": "OK", "count": "1",
    "geocodes": [{
        "formatted_address": "陕西省西安市雁塔区某项目",
        "province": "陕西省", "city": "西安市",
        "level": "兴趣点", "location": "108.939845,34.341646",
    }],
}


class TestAmapGeocodingAdapter:
    def test_district_result_is_provider_region_not_exact_address(self):
        async def run():
            adapter = self._adapter(lambda request: httpx.Response(200, json={
                "status": "1", "geocodes": [{
                    "formatted_address": "湖北省武汉市东西湖区",
                    "province": "湖北省", "city": "武汉市", "district": "东西湖区",
                    "level": "区县", "location": "114.14,30.62",
                }],
            }))
            try:
                return await adapter.resolve_location("武汉东西湖")
            finally:
                await adapter.aclose()
        result = asyncio.run(run())
        assert result.location.precision is LocationPrecision.REGION
        assert result.location.source is LocationSource.PROVIDER
        assert result.location.raw_text == "武汉东西湖"
        assert result.location.admin_region == "湖北省武汉市东西湖区"


    def _adapter(self, handler) -> AmapGeocodingAdapter:
        return AmapGeocodingAdapter(
            api_key="test-key", base_url="https://upstream.test/v3",
            client=_mock_client(handler),
        )

    def test_single_result_is_usable_provider_location(self):
        async def run():
            adapter = self._adapter(
                lambda request: httpx.Response(200, json=_GEOCODE_SINGLE)
            )
            resolution = await adapter.resolve_location("西安某项目")
            await adapter.aclose()
            return resolution

        resolution = asyncio.run(run())
        assert resolution.capability.state is CapabilityState.AVAILABLE
        assert resolution.location.source is LocationSource.PROVIDER
        assert resolution.location.precision is LocationPrecision.EXACT
        assert resolution.location.admin_region == "陕西省西安市"

    def test_multiple_results_pending_with_candidates(self):
        payload = {
            "status": "1", "count": "2",
            "geocodes": [
                {"formatted_address": "候选一", "province": "陕西省",
                 "city": "西安市", "location": "108.9,34.3"},
                {"formatted_address": "候选二", "province": "陕西省",
                 "city": "咸阳市", "location": "108.7,34.3"},
            ],
        }
        async def run():
            adapter = self._adapter(
                lambda request: httpx.Response(200, json=payload)
            )
            resolution = await adapter.resolve_location("某地")
            await adapter.aclose()
            return resolution

        resolution = asyncio.run(run())
        assert resolution.capability.state is CapabilityState.PENDING_CONFIRMATION
        assert resolution.location is None
        assert len(resolution.candidates) == 2

    def test_zero_results_is_failed_resolution_not_fake(self):
        payload = {"status": "1", "count": "0", "geocodes": []}
        async def run():
            adapter = self._adapter(
                lambda request: httpx.Response(200, json=payload)
            )
            resolution = await adapter.resolve_location("不存在地点")
            await adapter.aclose()
            return resolution

        resolution = asyncio.run(run())
        assert resolution.capability.state is CapabilityState.FAILED
        assert resolution.location is None and not resolution.candidates

    @pytest.mark.parametrize("status_code", [429, 500, 503])
    def test_retryable_then_exhausted_raises_unavailable(self, status_code):
        calls = {"n": 0}

        def handler(request):
            calls["n"] += 1
            return httpx.Response(status_code, json={})

        async def run():
            adapter = self._adapter(handler)
            try:
                await adapter.resolve_location("西安")
            finally:
                await adapter.aclose()

        with pytest.raises(HarnessRuntimeError, match="旅行规划能力暂不可用"):
            asyncio.run(run())
        assert calls["n"] == 3  # 有界：网络级 1 次 + QPS 退避 1 次

    def test_status_not_ok_raises_unavailable(self):
        async def run():
            adapter = self._adapter(
                lambda request: httpx.Response(
                    200, json={"status": "0", "info": "INVALID_USER_KEY"},
                )
            )
            try:
                await adapter.resolve_location("西安")
            finally:
                await adapter.aclose()

        with pytest.raises(HarnessRuntimeError):
            asyncio.run(run())

    def test_non_json_body_raises_unavailable(self):
        async def run():
            adapter = self._adapter(
                lambda request: httpx.Response(200, content=b"<html>boom</html>")
            )
            try:
                await adapter.resolve_location("西安")
            finally:
                await adapter.aclose()

        with pytest.raises(HarnessRuntimeError):
            asyncio.run(run())

    def test_invalid_coord_candidates_dropped(self):
        payload = {
            "status": "1", "count": "2",
            "geocodes": [
                {"formatted_address": "坏坐标", "province": "陕西省",
                 "city": "西安市", "location": "999,999"},
                {"formatted_address": "好坐标", "province": "陕西省",
                 "city": "西安市", "location": "108.9,34.3"},
            ],
        }
        async def run():
            adapter = self._adapter(
                lambda request: httpx.Response(200, json=payload)
            )
            resolution = await adapter.resolve_location("某地")
            await adapter.aclose()
            return resolution

        resolution = asyncio.run(run())
        # 坏坐标候选丢弃；好坐标可用（不编造、不炸整体）。
        assert resolution.capability.state is CapabilityState.AVAILABLE
        assert resolution.location.name == "好坐标"

    def test_cancelled_error_propagates(self):
        def handler(request):
            raise asyncio.CancelledError()

        async def run():
            adapter = self._adapter(handler)
            try:
                await adapter.resolve_location("西安")
            finally:
                await adapter.aclose()

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(run())

    def test_aclose_idempotent_and_keeps_external_client(self):
        calls = {"closed": False}

        def handler(request):
            return httpx.Response(200, json=_GEOCODE_SINGLE)

        async def run():
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler),
            ) as external:
                adapter = AmapGeocodingAdapter(
                    api_key="test-key", base_url="https://upstream.test/v3",
                    client=external,  # 显式注入外部 client
                )
                await adapter.resolve_location("西安")
                await adapter.aclose()
                await adapter.aclose()  # 幂等
                calls["closed"] = not external.is_closed

        asyncio.run(run())
        assert calls["closed"]  # 外部 client 未被关闭


# ── 路线 adapter ─────────────────────────────────────────────────────────

class TestAmapRouteAdapter:

    def _adapter(self, handler) -> AmapRouteAdapter:
        return AmapRouteAdapter(
            api_key="test-key", base_url="https://upstream.test/v3",
            client=_mock_client(handler),
        )

    def _driving_payload(self, meters: int, seconds: int) -> dict:
        return {
            "status": "1",
            "route": {"paths": [{
                "distance": str(meters), "duration": str(seconds),
            }]},
        }

    def test_driving_leg_sums_single_segment(self):
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request):
            requests.append(request)
            return httpx.Response(200, json=self._driving_payload(15000, 1800))

        async def run():
            adapter = self._adapter(handler)
            try:
                summary = await adapter.get_route(
                    _XIAN, [_BAOJI], transport_mode="self_driving",
                )
            finally:
                await adapter.aclose()
            return summary, requests

        summary, requests = asyncio.run(run())
        assert summary.capability.state is CapabilityState.AVAILABLE
        assert summary.information_status is InformationStatus.ESTIMATED
        assert summary.distance_km == pytest.approx(15.0)
        assert summary.duration_minutes == 30
        assert len(requests) == 1

    def test_multi_stop_sums_all_legs(self):
        def handler(request):
            return httpx.Response(200, json=self._driving_payload(10000, 900))

        async def run():
            adapter = self._adapter(handler)
            try:
                summary = await adapter.get_route(
                    _XIAN, [_BAOJI, _XIAN], transport_mode="self_driving",
                )
            finally:
                await adapter.aclose()
            return summary

        summary = asyncio.run(run())
        assert summary.distance_km == pytest.approx(20.0)
        assert summary.duration_minutes == 30

    def test_charter_estimated_from_driving(self):
        def handler(request):
            return httpx.Response(200, json=self._driving_payload(15000, 1800))

        async def run():
            adapter = self._adapter(handler)
            try:
                return await adapter.get_route(
                    _XIAN, [_BAOJI], transport_mode="charter",
                )
            finally:
                await adapter.aclose()

        summary = asyncio.run(run())
        assert summary.information_status is InformationStatus.ESTIMATED
        assert summary.duration_minutes == 30

    def test_public_transport_without_transits_is_unreachable(self):
        payload = {"status": "1", "route": {"transits": []}}

        async def run():
            adapter = self._adapter(
                lambda request: httpx.Response(200, json=payload)
            )
            try:
                return await adapter.get_route(
                    _XIAN, [_BAOJI], transport_mode="public_transport",
                )
            finally:
                await adapter.aclose()

        summary = asyncio.run(run())
        assert summary.information_status is InformationStatus.UNAVAILABLE
        assert summary.distance_km is None and summary.duration_minutes is None

    def test_public_transport_with_transit_duration(self):
        payload = {"status": "1", "route": {"transits": [{"duration": "5400"}]}}

        async def run():
            adapter = self._adapter(
                lambda request: httpx.Response(200, json=payload)
            )
            try:
                return await adapter.get_route(
                    _XIAN, [_BAOJI], transport_mode="public_transport",
                )
            finally:
                await adapter.aclose()

        summary = asyncio.run(run())
        assert summary.duration_minutes == 90
        assert summary.distance_km is None  # 公交整合接口不提供距离

    def test_unsupported_mode_fails_closed(self):
        async def run():
            adapter = self._adapter(
                lambda request: httpx.Response(200, json={})
            )
            try:
                await adapter.get_route(
                    _XIAN, [_BAOJI], transport_mode="walking_transfer",
                )
            finally:
                await adapter.aclose()

        with pytest.raises(HarnessRuntimeError):
            asyncio.run(run())

    def test_empty_stops_fails_closed(self):
        async def run():
            adapter = self._adapter(
                lambda request: httpx.Response(200, json={})
            )
            try:
                await adapter.get_route(_XIAN, [], transport_mode="self_driving")
            finally:
                await adapter.aclose()

        with pytest.raises(HarnessRuntimeError):
            asyncio.run(run())

    def test_missing_coords_fails_closed_without_secret_leak(self):
        text_only = LocationRef(raw_text="某地", name="某地")

        async def run():
            adapter = self._adapter(
                lambda request: httpx.Response(200, json={})
            )
            try:
                await adapter.get_route(
                    text_only, [_BAOJI], transport_mode="self_driving",
                )
            finally:
                await adapter.aclose()

        try:
            asyncio.run(run())
        except HarnessRuntimeError as exc:
            assert "旅行规划能力暂不可用" in str(exc)
            assert "test-key" not in str(exc)
            assert "upstream.test" not in str(exc)
        else:  # pragma: no cover
            pytest.fail("应当抛出统一能力错误")

    def test_timeout_error_raises_unavailable(self):
        def handler(request):
            raise httpx.ConnectTimeout("timed out", request=request)

        async def run():
            adapter = self._adapter(handler)
            try:
                await adapter.get_route(
                    _XIAN, [_BAOJI], transport_mode="self_driving",
                )
            finally:
                await adapter.aclose()

        with pytest.raises(HarnessRuntimeError):
            asyncio.run(run())

    def test_qps_limit_backs_off_then_succeeds(self, monkeypatch):
        """高德 QPS 限流以 HTTP 200 + status=0 返回：退避一次后应恢复。"""
        from Agent.infrastructure.travel import amap_adapter as module
        monkeypatch.setattr(module, "_MIN_REQUEST_INTERVAL_SECONDS", 0.0)
        monkeypatch.setattr(module, "_RATE_LIMIT_BACKOFF_SECONDS", 0.01)
        calls = {"n": 0}

        def handler(request):
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(200, json={
                    "status": "0",
                    "info": "CUQPS_HAS_EXCEEDED_THE_LIMIT",
                    "infocode": "10021",
                })
            return httpx.Response(200, json=self._driving_payload(15000, 1800))

        async def run():
            adapter = self._adapter(handler)
            try:
                return await adapter.get_route(
                    _XIAN, [_BAOJI], transport_mode="self_driving")
            finally:
                await adapter.aclose()

        summary = asyncio.run(run())
        assert summary.distance_km == pytest.approx(15.0)
        assert calls["n"] == 2

    def test_daily_quota_is_not_retryable(self, monkeypatch):
        """日配额用尽（10003）：不重试，且 retryable=False 阻止模型螺旋。"""
        from Agent.infrastructure.travel import amap_adapter as module
        monkeypatch.setattr(module, "_MIN_REQUEST_INTERVAL_SECONDS", 0.0)
        calls = {"n": 0}

        def handler(request):
            calls["n"] += 1
            return httpx.Response(200, json={
                "status": "0", "info": "DAILY_QUERY_OVER_LIMIT", "infocode": "10003",
            })

        async def run():
            adapter = self._adapter(handler)
            try:
                await adapter.get_route(
                    _XIAN, [_BAOJI], transport_mode="self_driving")
            finally:
                await adapter.aclose()

        with pytest.raises(HarnessRuntimeError) as excinfo:
            asyncio.run(run())
        assert excinfo.value.error.retryable is False
        assert calls["n"] == 1


# ── 交通可达性 adapter（B07-C15；TransitProvider 生产实现） ──────────────

def _transit_payload(transits: list) -> dict:
    return {"status": "1", "route": {"transits": transits}}


class TestAmapTransitAdapter:

    def _adapter(self, handler) -> AmapTransitAdapter:
        return AmapTransitAdapter(
            api_key="test-key", base_url="https://upstream.test/v3",
            client=_mock_client(handler),
        )

    def _run_options(self, handler):
        async def run():
            adapter = self._adapter(handler)
            try:
                return await adapter.get_transit_options(_XIAN, _BAOJI)
            finally:
                await adapter.aclose()

        return asyncio.run(run())

    def test_bus_plan_maps_to_public_transport(self):
        payload = _transit_payload([
            {"duration": "5400", "segments": [{"bus": {}}]},
        ])

        snapshot = self._run_options(
            lambda request: httpx.Response(200, json=payload)
        )
        assert snapshot.capability.state is CapabilityState.AVAILABLE
        assert len(snapshot.options) == 1
        option = snapshot.options[0]
        assert option.transport_mode == "public_transport"
        assert option.reachable is True
        assert option.estimated_minutes == 90
        assert option.information_status is InformationStatus.ESTIMATED

    def test_railway_segment_maps_to_high_speed_rail(self):
        """含铁路段的方案映射为高铁方式（开放词表新词；领域层零厂商字段）。"""
        payload = _transit_payload([
            {"duration": "4200", "segments": [
                {"walking": {}}, {"railway": {}},
            ]},
        ])

        snapshot = self._run_options(
            lambda request: httpx.Response(200, json=payload)
        )
        assert snapshot.options[0].transport_mode == "high_speed_rail"
        assert snapshot.options[0].estimated_minutes == 70
        assert snapshot.options[0].reachable is True

    def test_shortest_plan_wins_per_mode_deterministically(self):
        """同方式多方案取时长最短；输出按方式首次出现序（确定性）。"""
        payload = _transit_payload([
            {"duration": "7200", "segments": [{"bus": {}}]},
            {"duration": "5400", "segments": [{"bus": {}}]},
            {"duration": "4200", "segments": [{"railway": {}}]},
            {"duration": "3600", "segments": [
                {"railway": {}}, {"bus": {}},
            ]},
        ])

        snapshot = self._run_options(
            lambda request: httpx.Response(200, json=payload)
        )
        by_mode = {o.transport_mode: o for o in snapshot.options}
        assert set(by_mode) == {"public_transport", "high_speed_rail"}
        assert by_mode["public_transport"].estimated_minutes == 90
        assert by_mode["high_speed_rail"].estimated_minutes == 60
        assert [o.transport_mode for o in snapshot.options] == [
            "public_transport", "high_speed_rail",
        ]

    def test_no_transits_yields_explicit_unreachable_option(self):
        """无班次 ≠ 编造：显式不可达选项（无时长 + 固定说明）。"""
        snapshot = self._run_options(
            lambda request: httpx.Response(200, json=_transit_payload([]))
        )
        assert snapshot.capability.state is CapabilityState.AVAILABLE
        assert len(snapshot.options) == 1
        option = snapshot.options[0]
        assert option.reachable is False
        assert option.estimated_minutes is None
        assert option.information_status is InformationStatus.UNAVAILABLE
        assert option.note == "暂无可达公共交通方案"

    def test_upstream_failure_raises_unavailable_without_leak(self):
        def handler(request):
            return httpx.Response(200, json={
                "status": "0", "info": "INVALID_USER_KEY",
            })

        with pytest.raises(HarnessRuntimeError) as exc_info:
            self._run_options(handler)
        assert "旅行规划能力暂不可用" in str(exc_info.value)
        assert "INVALID_USER_KEY" not in str(exc_info.value)
        assert "upstream.test" not in str(exc_info.value)
        assert "test-key" not in str(exc_info.value)

    @pytest.mark.parametrize("payload", [
        {"status": "1"},                                        # route 缺失
        {"status": "1", "route": {}},                           # transits 缺失
        {"status": "1", "route": {"transits": "x"}},            # 非 list
        {"status": "1", "route": {"transits": [{}]}},           # duration 缺失
        {"status": "1", "route": {"transits": [{"duration": "abc"}]}},
        {"status": "1", "route": {"transits": [{"duration": "-5"}]}},
    ])
    def test_malformed_payloads_fail_closed(self, payload):
        with pytest.raises(HarnessRuntimeError):
            self._run_options(
                lambda request: httpx.Response(200, json=payload)
            )

    def test_retryable_status_retries_once_then_succeeds(self):
        calls = {"n": 0}

        def handler(request):
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(429, json={})
            return httpx.Response(200, json=_transit_payload([
                {"duration": "3600", "segments": [{"bus": {}}]},
            ]))

        snapshot = self._run_options(handler)
        assert calls["n"] == 2
        assert snapshot.options[0].estimated_minutes == 60

    def test_retry_exhausted_raises_unavailable(self):
        calls = {"n": 0}

        def handler(request):
            calls["n"] += 1
            return httpx.Response(503, json={})

        with pytest.raises(HarnessRuntimeError):
            self._run_options(handler)
        assert calls["n"] == 3  # 有界：网络级 1 次 + QPS 退避 1 次，不轰炸上游

    def test_timeout_error_raises_unavailable(self):
        def handler(request):
            raise httpx.ConnectTimeout("timed out", request=request)

        with pytest.raises(HarnessRuntimeError):
            self._run_options(handler)

    def test_cancelled_error_propagates(self):
        def handler(request):
            raise asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            self._run_options(handler)

    def test_aclose_idempotent_and_keeps_external_client(self):
        def handler(request):
            return httpx.Response(200, json=_transit_payload([]))

        async def run():
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler),
            ) as external:
                adapter = AmapTransitAdapter(
                    api_key="test-key", base_url="https://upstream.test/v3",
                    client=external,
                )
                await adapter.get_transit_options(_XIAN, _BAOJI)
                await adapter.aclose()
                await adapter.aclose()  # 幂等
                return not external.is_closed

        assert asyncio.run(run())  # 外部 client 未被关闭

    def test_request_params_carry_coords_regions_and_path(self):
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request):
            requests.append(request)
            return httpx.Response(200, json=_transit_payload([]))

        self._run_options(handler)
        assert len(requests) == 1
        url = requests[0].url
        assert url.path == "/v3/direction/transit/integrated"
        assert url.params["origin"] == "108.94,34.34"
        assert url.params["destination"] == "107.14,34.36"
        assert url.params["city"] == "陕西省西安市"
        assert url.params["cityd"] == "陕西省宝鸡市"


# ── 天气 adapter ─────────────────────────────────────────────────────────

def _daily_payload(days: list[str]) -> dict:
    count = len(days)
    return {
        "daily": {
            "time": days,
            "temperature_2m_max": [20.4] * count,
            "temperature_2m_min": [9.6] * count,
            "precipitation_sum": [0.5] * count,
            "weathercode": [61] * count,
        },
    }


class TestOpenMeteoWeatherAdapter:

    def _adapter(self, handler) -> OpenMeteoWeatherAdapter:
        return OpenMeteoWeatherAdapter(
            base_url="https://weather.test/v1",
            client=_mock_client(handler),
        )

    def test_daily_windows_with_fixed_summary(self):
        async def run():
            adapter = self._adapter(
                lambda request: httpx.Response(
                    200, json=_daily_payload(["2026-09-20", "2026-09-21"]),
                )
            )
            try:
                snapshot = await adapter.get_weather_window(
                    _XIAN, "2026-09-20", "2026-09-21",
                )
            finally:
                await adapter.aclose()
            return snapshot

        snapshot = asyncio.run(run())
        assert snapshot.capability.state is CapabilityState.AVAILABLE
        assert len(snapshot.windows) == 2
        window = snapshot.windows[0]
        assert window.date_start == "2026-09-20"
        assert window.information_status is InformationStatus.ESTIMATED
        assert "小雨" in window.summary
        assert "20.4" in window.summary

    def test_full_endpoint_config_not_double_appended(self):
        """既有 env 形态兼容：配置值已以 /forecast 结尾时不重复拼接。"""
        seen_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_urls.append(str(request.url))
            return httpx.Response(200, json=_daily_payload(["2026-09-20"]))

        async def run():
            adapter = OpenMeteoWeatherAdapter(
                base_url="https://weather.test/v1/forecast",
                client=_mock_client(handler),
            )
            try:
                return await adapter.get_weather_window(
                    _XIAN, "2026-09-20", "2026-09-20",
                )
            finally:
                await adapter.aclose()

        snapshot = asyncio.run(run())
        assert snapshot.capability.state is CapabilityState.AVAILABLE
        assert len(snapshot.windows) == 1
        assert len(seen_urls) == 1
        assert seen_urls[0].count("/forecast") == 1

    def test_beyond_forecast_range_needs_confirmation(self):
        payload = {"daily": {"time": []}}

        async def run():
            adapter = self._adapter(
                lambda request: httpx.Response(200, json=payload)
            )
            try:
                return await adapter.get_weather_window(
                    _XIAN, "2026-10-20", "2026-10-21",
                )
            finally:
                await adapter.aclose()

        snapshot = asyncio.run(run())
        assert snapshot.capability.state is CapabilityState.AVAILABLE
        assert snapshot.windows[0].information_status is (
            InformationStatus.NEEDS_CONFIRMATION
        )
        assert "超出可预报范围" in snapshot.windows[0].summary

    def test_mismatched_daily_arrays_fail_closed(self):
        payload = {
            "daily": {
                "time": ["2026-09-20", "2026-09-21"],
                "temperature_2m_max": [20.4],
                "temperature_2m_min": [9.6, 8.0],
                "weathercode": [1, 2],
            },
        }

        async def run():
            adapter = self._adapter(
                lambda request: httpx.Response(200, json=payload)
            )
            try:
                await adapter.get_weather_window(_XIAN, "2026-09-20", "2026-09-21")
            finally:
                await adapter.aclose()

        with pytest.raises(HarnessRuntimeError):
            asyncio.run(run())

    def test_location_without_coords_fails_validation(self):
        text_only = LocationRef(raw_text="某地", name="某地")

        async def run():
            adapter = self._adapter(
                lambda request: httpx.Response(200, json=_daily_payload(["2026-09-20"]))
            )
            try:
                await adapter.get_weather_window(text_only, "2026-09-20", "2026-09-20")
            finally:
                await adapter.aclose()

        with pytest.raises(HarnessRuntimeError):
            asyncio.run(run())

    def test_upstream_500_raises_unavailable(self):
        async def run():
            adapter = self._adapter(
                lambda request: httpx.Response(500, json={})
            )
            try:
                await adapter.get_weather_window(_XIAN, "2026-09-20", "2026-09-20")
            finally:
                await adapter.aclose()

        with pytest.raises(HarnessRuntimeError, match="旅行规划能力暂不可用"):
            asyncio.run(run())

    def test_cancelled_error_propagates(self):
        def handler(request):
            raise asyncio.CancelledError()

        async def run():
            adapter = self._adapter(handler)
            try:
                await adapter.get_weather_window(_XIAN, "2026-09-20", "2026-09-20")
            finally:
                await adapter.aclose()

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(run())


# ── heritage_db 地点事实读取器 ───────────────────────────────────────────

class _FakeCursor:

    def __init__(self, rows, columns):
        self._rows = rows
        self._columns = columns
        self.description = [(c,) for c in columns]
        self.closed = False

    def execute(self, query, params=None):
        self.executed = (query, params)

    def fetchall(self):
        return tuple(self._rows)

    def close(self):
        self.closed = True


class _FakeConnection:

    def __init__(self, rows, columns=None):
        self._cursor = _FakeCursor(rows, columns or [
            "id", "name", "category", "region", "latitude", "longitude",
        ])

    def cursor(self):
        return self._cursor

    def close(self):
        self.closed = True


class TestMySqlHeritageLocationReader:

    def _rows(self):
        # 列序与 LOCATION_SELECT_COLUMNS 一致：id/name/category/region/
        # latitude/longitude（latitude 在前）。
        return (
            (11, "安塞腰鼓", "传统舞蹈", "陕西省延安市", 36.86, 109.32),
            (21, "秦腔", "传统戏剧", "陕西省", None, None),
        )

    def test_reads_facts_with_region_precision_for_missing_coords(self):
        connection = _FakeConnection(self._rows())

        async def run():
            reader = MySqlHeritageLocationReader(
                host="db", port=3306, user="ro", password="pw",
                connection_factory=lambda **kwargs: connection,
            )
            return await reader.read_locations(["heritage-11", "heritage-21"])

        facts = asyncio.run(run())
        assert facts["heritage-11"].precision is LocationPrecision.EXACT
        assert facts["heritage-11"].longitude == "109.32"
        assert facts["heritage-21"].precision is LocationPrecision.REGION
        assert facts["heritage-21"].longitude is None
        assert connection.closed  # 用后即关

    def test_empty_ids_short_circuits(self):
        async def run():
            reader = MySqlHeritageLocationReader(
                host="db", port=3306, user="ro", password="pw",
                connection_factory=lambda **kwargs: pytest.fail("不应建连"),
            )
            return await reader.read_locations([])

        assert asyncio.run(run()) == {}

    def test_invalid_heritage_id_fails_closed(self):
        async def run():
            reader = MySqlHeritageLocationReader(
                host="db", port=3306, user="ro", password="pw",
                connection_factory=lambda **kwargs: pytest.fail("不应建连"),
            )
            return await reader.read_locations(["not-a-heritage-id"])

        with pytest.raises(HarnessRuntimeError):
            asyncio.run(run())

    def test_column_drift_fails_closed(self):
        connection = _FakeConnection(
            self._rows(), columns=["id", "name", "category", "region",
                                   "lat", "lng"],
        )

        async def run():
            reader = MySqlHeritageLocationReader(
                host="db", port=3306, user="ro", password="pw",
                connection_factory=lambda **kwargs: connection,
            )
            return await reader.read_locations(["heritage-11"])

        with pytest.raises(HeritageLocationReaderError):
            asyncio.run(run())

    def test_connect_failure_raises_reader_error(self):
        def factory(**kwargs):
            raise RuntimeError("connection refused")

        async def run():
            reader = MySqlHeritageLocationReader(
                host="db", port=3306, user="ro", password="pw",
                connection_factory=factory,
            )
            return await reader.read_locations(["heritage-11"])

        with pytest.raises(HeritageLocationReaderError):
            asyncio.run(run())

    def test_select_uses_explicit_columns_not_star(self):
        connection = _FakeConnection(self._rows())

        async def run():
            reader = MySqlHeritageLocationReader(
                host="db", port=3306, user="ro", password="pw",
                connection_factory=lambda **kwargs: connection,
            )
            return await reader.read_locations(["heritage-11", "heritage-21"])

        asyncio.run(run())
        query = connection._cursor.executed[0]
        assert "SELECT id, name, category, region, latitude, longitude" in query
        assert "*" not in query.split("SELECT")[1].split("FROM")[0]
        assert connection._cursor.executed[1] == (11, 21)
