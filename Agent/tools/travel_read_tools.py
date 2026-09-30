"""Shared read-only travel tools for conversation and guide research.

Providers own credentials, transport and lifecycle. Tools accept place text, not
invented coordinates, and never create or mutate a planning draft.
"""
from dataclasses import asdict, is_dataclass
from datetime import date, datetime, timedelta
from enum import Enum

from Agent.core.contracts import ToolDescriptor, utc_now
from Agent.domain.itinerary.travel_planning import provider_unavailable_error
from Agent.runtime.tools import AsyncTool
from Agent.tools.heritage_tools import HeritageReadTools


def _public(value):
    if is_dataclass(value):
        return _public(asdict(value))
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _public(v) for k, v in value.items() if k != "detail"}
    if isinstance(value, (tuple, list)):
        return [_public(v) for v in value]
    return value


def _text(value, field):
    if not isinstance(value, str) or not value.strip() or len(value) > 300:
        raise ValueError(f"{field}必须为不超过300字的非空文本")
    return value.strip()


def build_travel_read_tools(bundle):
    """Publish only installed capabilities; descriptors and handlers share owner."""
    if bundle is None:
        return HeritageReadTools()
    tools = []
    geocoding = getattr(bundle, "geocoding", None)

    async def resolve(text):
        result = await geocoding.resolve_location(_text(text, "地点"))
        if result.location is None:
            return None, {"status": "needs_clarification",
                          "resolution": _public(result)}
        return result.location, None

    def register(name, description, properties, required, handler, capability):
        async def safe(**kwargs):
            try:
                result = await handler(**kwargs)
            except (ValueError, TypeError):
                raise ValueError("旅行查询参数不合法，请修正地点、日期或交通方式") from None
            except Exception:
                raise provider_unavailable_error(details={"capability": capability}) from None
            return {"queried_at": utc_now().isoformat(), "result": _public(result)}

        tools.append(AsyncTool(ToolDescriptor(
            name=name, description=description,
            input_schema={"type": "object", "properties": properties,
                          "required": required, "additionalProperties": False},
            timeout_seconds=30, idempotent=True,
        ), safe))

    text = {"type": "string", "minLength": 1, "maxLength": 300}
    if geocoding is not None:
        async def lookup_location(place):
            return await geocoding.resolve_location(_text(place, "地点"))
        register("lookup_travel_location", "解析城市、行政区或具体地点；多候选时澄清，不编造精确坐标。",
                 {"place": text}, ["place"], lookup_location, "geocoding")

    weather = getattr(bundle, "weather", None)
    if weather is not None and geocoding is not None:
        async def lookup_weather(place, date_start=None, date_end=None):
            location, clarification = await resolve(place)
            if clarification:
                return clarification
            start = date.fromisoformat(date_start) if date_start else date.today()
            end = date.fromisoformat(date_end) if date_end else start
            if end < start or end - start > timedelta(days=14):
                raise ValueError("天气日期窗口无效")
            return await weather.get_weather_window(location, start.isoformat(), end.isoformat())
        register("lookup_travel_weather", "查询指定地点天气；未给日期查今天。超预报期如实说明，不能编造天气。",
                 {"place": text, "date_start": {"type": "string", "format": "date"},
                  "date_end": {"type": "string", "format": "date"}},
                 ["place"], lookup_weather, "weather")

    for attr, name, description in (
        ("route", "lookup_travel_route", "查询两地点实际路线距离与耗时估算；不是完整行程生成。"),
        ("transit", "lookup_travel_transit", "查询两地点交通可达性与交通候选；不承诺票价、余票或预订。"),
    ):
        provider = getattr(bundle, attr, None)
        if provider is None or geocoding is None:
            continue
        def make_handler(provider, attr):
            async def lookup(origin, destination, transport_mode="self_driving"):
                if transport_mode not in ("self_driving", "public_transport"):
                    raise ValueError("交通方式无效")
                first, clarification = await resolve(origin)
                if clarification:
                    return {"endpoint": "origin", **clarification}
                last, clarification = await resolve(destination)
                if clarification:
                    return {"endpoint": "destination", **clarification}
                if attr == "route":
                    return await provider.get_route(first, (last,), transport_mode=transport_mode)
                return await provider.get_transit_options(first, last)
            return lookup
        properties = {"origin": text, "destination": text}
        handler = make_handler(provider, attr)
        if attr == "route":
            properties["transport_mode"] = {"type": "string", "enum": ["self_driving", "public_transport"]}
        register(name, description, properties, ["origin", "destination"], handler, attr)

    poi = getattr(bundle, "poi", None)
    if poi is not None:
        async def lookup_places(keywords, city=""):
            if not isinstance(city, str) or len(city) > 100:
                raise ValueError("城市无效")
            result = await poi.search_keyword(_text(keywords, "关键词"), city=city, limit=5)
            return {"places": _public(result),
                    "limitations": "地图地点检索；不证明营业、场次、价格或可预约。"}
        register("lookup_travel_places", "检索真实餐饮、住宿、景点或体验地点；地图检索不等于营业/预约核实。",
                 {"keywords": text, "city": {"type": "string", "maxLength": 100}},
                 ["keywords"], lookup_places, "poi")
    return HeritageReadTools(tuple(t.descriptor for t in tools), tuple(tools))
