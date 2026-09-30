import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from Agent.tools.travel_read_tools import build_travel_read_tools
from Agent.domain.itinerary.travel_planning import LocationRef


def bundle():
    return SimpleNamespace(
        geocoding=SimpleNamespace(resolve_location=AsyncMock(return_value=SimpleNamespace(
            location=LocationRef(raw_text="西安", name="西安"), candidates=()))),
        route=SimpleNamespace(get_route=AsyncMock(return_value={"distance_km": 20})),
        weather=SimpleNamespace(get_weather_window=AsyncMock(return_value={"summary": "晴"})),
        transit=SimpleNamespace(get_transit_options=AsyncMock(return_value={"options": []})),
        poi=SimpleNamespace(search_keyword=AsyncMock(return_value={"hits": []})),
    )


def handler(b, name):
    return next(t.func for t in build_travel_read_tools(b).tools if t.descriptor.name == name)


def test_absent_capabilities_not_advertised():
    assert not build_travel_read_tools(None).tools
    assert not build_travel_read_tools(SimpleNamespace()).descriptors


def test_catalog_and_executor_same_source():
    tools = build_travel_read_tools(bundle())
    assert len(tools.tools) == 5
    assert [d.name for d in tools.descriptors] == [t.descriptor.name for t in tools.tools]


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
    with pytest.raises(ValueError):
        await handler(b, "lookup_travel_weather")(
            place="西安", date_start="2026-10-10", date_end="2026-09-28")
    b.weather.get_weather_window.assert_not_awaited()


@pytest.mark.asyncio
async def test_route_resolves_both_endpoints():
    b = bundle()
    result = await handler(b, "lookup_travel_route")(origin="武汉", destination="西安")
    assert result["result"]["distance_km"] == 20
    assert b.geocoding.resolve_location.await_count == 2
    assert b.route.get_route.await_args.kwargs == {"transport_mode": "self_driving"}


@pytest.mark.asyncio
async def test_upstream_secret_not_exposed():
    b = bundle()
    b.route.get_route.side_effect = RuntimeError("secret-key-private-url")
    with pytest.raises(Exception) as caught:
        await handler(b, "lookup_travel_route")(origin="武汉", destination="西安")
    assert "secret-key" not in str(caught.value)


@pytest.mark.asyncio
async def test_place_search_bounded():
    b = bundle()
    await handler(b, "lookup_travel_places")(keywords="小吃", city="西安")
    b.poi.search_keyword.assert_awaited_once_with("小吃", city="西安", limit=5)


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
