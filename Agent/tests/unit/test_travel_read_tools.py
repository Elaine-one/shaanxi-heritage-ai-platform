import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from Agent.tools.travel_read_tools import build_travel_read_tools, infer_admin_hint
from Agent.core.contracts import HarnessRuntimeError
from Agent.domain.itinerary.travel_planning import LocationRef


def bundle():
    return SimpleNamespace(
        geocoding=SimpleNamespace(resolve_location=AsyncMock(return_value=SimpleNamespace(
            location=LocationRef(raw_text="西安", name="西安"), candidates=()))),
        route=SimpleNamespace(get_route=AsyncMock(return_value={"distance_km": 20})),
        weather=SimpleNamespace(get_weather_window=AsyncMock(return_value={"summary": "晴"})),
        transit=SimpleNamespace(get_transit_options=AsyncMock(return_value={"options": []})),
        # bundle.poi（厚 PoiSearchProvider）仍属引擎依赖端口，但模型面不提供
        # POI 检索工具——旅行只读工具不消费它。
        poi=SimpleNamespace(search_keyword=AsyncMock(return_value={"hits": []})),
    )


def handler(b, name):
    return next(t.func for t in build_travel_read_tools(b).tools if t.descriptor.name == name)


def test_absent_capabilities_not_advertised():
    assert not build_travel_read_tools(None).tools
    assert not build_travel_read_tools(SimpleNamespace()).descriptors


def test_catalog_and_executor_same_source():
    tools = build_travel_read_tools(bundle())
    assert len(tools.tools) == 4
    assert [d.name for d in tools.descriptors] == [t.descriptor.name for t in tools.tools]


def test_poi_placeholder_retired_in_favor_of_thin_mcp_tools():
    """模型面 POI 检索由薄注册 amap_* 承接，旧厚包装不并存。"""
    names = [t.descriptor.name for t in build_travel_read_tools(bundle()).tools]
    assert "lookup_travel_places" not in names
    assert names == ["lookup_travel_location", "lookup_travel_weather",
                     "lookup_travel_route", "lookup_travel_transit"]


@pytest.mark.asyncio
async def test_weather_without_draft_uses_provider_dates():
    b = bundle()
    result = await handler(b, "lookup_travel_weather")(
        place="西安", date_start="2026-09-28", date_end="2026-09-29")
    assert result["result"]["summary"] == "晴"
    assert b.weather.get_weather_window.await_args.args[1:] == ("2026-09-28", "2026-09-29")


@pytest.mark.asyncio
async def test_invalid_window_does_not_query_weather():
    b = bundle()
    with pytest.raises(HarnessRuntimeError) as caught:
        await handler(b, "lookup_travel_weather")(
            place="西安", date_start="2026-10-10", date_end="2026-09-28")
    # 具体原因必须原样到达模型（工具错误只透传 HarnessRuntimeError.message）。
    assert "天气日期窗口无效" in caught.value.error.message
    b.weather.get_weather_window.assert_not_awaited()


@pytest.mark.asyncio
async def test_ambiguous_weather_and_location_return_status_and_next_step():
    """歧义结果统一带 status 与可行动 next_step（不只给 candidates）。"""
    b = bundle()
    b.geocoding.resolve_location.return_value = SimpleNamespace(
        location=None, candidates=[{"name": "西安市钟楼"}, {"name": "洛阳市钟楼"}])
    weather = await handler(b, "lookup_travel_weather")(place="钟楼")
    assert weather["result"]["status"] == "needs_clarification"
    assert "区县" in weather["result"]["next_step"]
    location = await handler(b, "lookup_travel_location")(place="钟楼")
    assert location["result"]["status"] == "needs_clarification"
    assert "区县" in location["result"]["next_step"]
    b.weather.get_weather_window.assert_not_awaited()


@pytest.mark.asyncio
async def test_weather_and_route_schema_describe_dates_and_mode():
    tools = {t.descriptor.name: t.descriptor for t in build_travel_read_tools(bundle()).tools}
    weather = tools["lookup_travel_weather"].input_schema["properties"]
    assert weather["date_start"]["description"] and weather["date_end"]["description"]
    route = tools["lookup_travel_route"].input_schema["properties"]
    assert "public_transport" in route["transport_mode"]["description"]


@pytest.mark.asyncio
async def test_route_resolves_both_endpoints():
    b = bundle()
    result = await handler(b, "lookup_travel_route")(origin="武汉", destination="西安")
    assert result["result"]["distance_km"] == 20
    assert b.geocoding.resolve_location.await_count == 2
    assert b.route.get_route.await_args.kwargs == {"transport_mode": "self_driving"}


@pytest.mark.asyncio
@pytest.mark.parametrize("input_mode,provider_mode", [
    ("driving", "self_driving"),
    ("self_driving", "self_driving"),
    ("public_transit", "public_transport"),
    ("public_transport", "public_transport"),
])
async def test_route_accepts_canonical_and_provider_mode_names(input_mode, provider_mode):
    b = bundle()
    await handler(b, "lookup_travel_route")(
        origin="武汉", destination="西安", transport_mode=input_mode)
    assert b.route.get_route.await_args.kwargs == {"transport_mode": provider_mode}


@pytest.mark.asyncio
async def test_upstream_secret_not_exposed():
    b = bundle()
    b.route.get_route.side_effect = RuntimeError("secret-key-private-url")
    with pytest.raises(Exception) as caught:
        await handler(b, "lookup_travel_route")(origin="武汉", destination="西安")
    assert "secret-key" not in str(caught.value)


@pytest.mark.asyncio
async def test_ambiguous_origin_does_not_choose_or_query_route():
    b = bundle()
    b.geocoding.resolve_location.return_value = SimpleNamespace(location=None, candidates=())
    result = await handler(b, "lookup_travel_route")(origin="东湖", destination="西安")
    assert result["result"]["status"] == "needs_clarification"
    b.route.get_route.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancellation_not_mapped_to_provider_failure():
    b = bundle()
    b.weather.get_weather_window.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await handler(b, "lookup_travel_weather")(place="西安")


@pytest.mark.parametrize("text,expected", [
    ("西安北站(地铁站)", "西安"),
    ("陕西省西安市西安北站", "西安"),
    ("成都东站", "成都"),
    ("武汉天河国际机场", "武汉"),
    ("西安", None),
    ("钟楼", None),
])
def test_infer_admin_hint_extracts_only_explicit_admin_or_hub_prefix(text, expected):
    assert infer_admin_hint(text) == expected


@pytest.mark.asyncio
async def test_route_passes_city_hint_for_station_names_only():
    b = bundle()
    await handler(b, "lookup_travel_route")(
        origin="西安北站(地铁站)", destination="钟楼")
    calls = b.geocoding.resolve_location.await_args_list
    assert calls[0].kwargs == {"admin_hint": "西安"}
    assert calls[1].kwargs == {}


@pytest.mark.asyncio
async def test_empty_hinted_geocode_falls_back_to_original_query():
    b = bundle()
    empty = SimpleNamespace(location=None, candidates=(), capability="failed")
    found = SimpleNamespace(location=LocationRef(raw_text="西安北站(地铁站)", name="西安北站"),
                            candidates=())
    b.geocoding.resolve_location.side_effect = [empty, found]
    result = await handler(b, "lookup_travel_weather")(
        place="西安北站(地铁站)", date_start="2026-09-28", date_end="2026-09-28")
    assert result["result"]["summary"] == "晴"
    calls = b.geocoding.resolve_location.await_args_list
    assert calls[0].kwargs == {"admin_hint": "西安"}
    assert calls[1].kwargs == {}


@pytest.mark.asyncio
async def test_route_accepts_coordinates_from_poi_detail():
    """POI 详情返回的「经度,纬度」可直接作为自驾起终点，不再二次地理编码。"""
    b = bundle()
    result = await handler(b, "lookup_travel_route")(
        origin="107.195212,34.347405", destination="106.872525,34.890975",
        transport_mode="self_driving")
    assert result["result"]["distance_km"] == 20
    b.geocoding.resolve_location.assert_not_awaited()
    origin, destinations = b.route.get_route.await_args.args[:2]
    destination = destinations[0]
    assert (origin.longitude, origin.latitude) == ("107.195212", "34.347405")
    assert destination.admin_region == ""


@pytest.mark.asyncio
async def test_public_transport_rejects_bare_coordinates_with_next_step():
    """公共交通需要城市上下文：坐标请求给出可行动说明，不用默认省份猜。"""
    b = bundle()
    result = await handler(b, "lookup_travel_route")(
        origin="107.195212,34.347405", destination="西安市",
        transport_mode="public_transport")
    assert result["result"]["status"] == "needs_clarification"
    assert "城市" in result["result"]["next_step"]
    b.route.get_route.assert_not_awaited()

@pytest.mark.asyncio
async def test_route_accepts_canonical_activity_mode_words():
    """词表统一：活动 mode 的 canonical 值（driving/public_transit）
    与 provider 词汇（self_driving/public_transport）同为合法输入，入
    provider 前归一到 provider 词汇；schema 同时声明两套同义词。"""
    b = bundle()
    await handler(b, "lookup_travel_route")(
        origin="武汉", destination="西安", transport_mode="driving")
    assert b.route.get_route.await_args.kwargs == {"transport_mode": "self_driving"}

    transit = await handler(b, "lookup_travel_route")(
        origin="武汉", destination="西安", transport_mode="public_transit")
    assert transit["result"]["distance_km"] == 20
    assert b.route.get_route.await_args.kwargs == {"transport_mode": "public_transport"}

    tools = {t.descriptor.name: t.descriptor
            for t in build_travel_read_tools(b).tools}
    mode = tools["lookup_travel_route"].input_schema["properties"]["transport_mode"]
    assert mode["enum"] == ["driving", "public_transit", "self_driving", "public_transport"]
    assert "driving" in mode["description"] and "public_transit" in mode["description"]


@pytest.mark.asyncio
async def test_route_still_rejects_unknown_mode_words():
    """词表外的取值（如 rail）仍被明确拒绝，不静默降级为自驾。"""
    b = bundle()
    with pytest.raises(HarnessRuntimeError) as caught:
        await handler(b, "lookup_travel_route")(
            origin="武汉", destination="西安", transport_mode="rail")
    assert "交通方式无效" in caught.value.error.message
    b.route.get_route.assert_not_awaited()
