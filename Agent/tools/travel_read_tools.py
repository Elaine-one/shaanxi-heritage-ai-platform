"""Shared read-only travel tools for conversation and guide research.

Providers own credentials, transport and lifecycle. Tools accept place text, not
invented coordinates, and never create or mutate a planning draft.
"""
import re
from datetime import date, timedelta

from Agent.core.contracts import (
    ErrorCode,
    HarnessRuntimeError,
    ToolDescriptor,
    utc_now,
)
from Agent.core.contracts.clock import beijing_today
from Agent.domain.itinerary.provider_serialization import serialize_provider_result
from Agent.domain.itinerary.travel_planning import (
    LocationPrecision,
    LocationRef,
    LocationSource,
    provider_unavailable_error,
)
from Agent.domain.research.usability import coarse_route_endpoint
from Agent.runtime.tooling.tools import AsyncTool
from Agent.tools import ReadToolBundle


def _text(value, field):
    if not isinstance(value, str) or not value.strip() or len(value) > 300:
        raise ValueError(f"{field}必须为不超过300字的非空文本")
    return value.strip()


#: 交通方式词表统一：研究查询工具与活动 mode 使用同一 canonical 值，
#: 入 provider 前归一到 provider 查询词汇；provider 原生词保留为同义
#: 输入（同一词表内的别名归一，不形成两套并行口径）。
_TRANSPORT_MODE_TO_PROVIDER = {
    "driving": "self_driving",
    "public_transit": "public_transport",
}


_CITY_HINT_RE = re.compile(
    r"^(?:[\u4e00-\u9fa5]{2,8}(?:省|自治区))?"
    r"([\u4e00-\u9fa5]{2,8}(?:市|自治州|地区|盟))"
)
_STATION_HINT_RE = re.compile(r"^([\u4e00-\u9fa5]{2,4}?)(?:东|西|南|北)?站")
_AIRPORT_HINT_RE = re.compile(r"^([\u4e00-\u9fa5]{2,4}?)[\u4e00-\u9fa5]{0,10}机场")


def infer_admin_hint(text: str) -> str | None:
    """从地点原文提取行政区提示，供 geocoder 消歧（不替代原始文本）。

    高德对「西安北站(地铁站)」这类常见站名可能解析到外省同名站；原文
    本身已写明城市（「西安市…」「西安北站…」）时把城市名作为 city
    参数限定。提取不到行政区线索则返回 None，保持原查询不带偏置。
    """
    if not isinstance(text, str):
        return None
    value = text.strip()
    match = _CITY_HINT_RE.match(value)
    if match:
        hint = match.group(1)
        return hint[:-1] if hint.endswith("市") else hint
    match = _STATION_HINT_RE.match(value) or _AIRPORT_HINT_RE.match(value)
    if match:
        return match.group(1)
    return None


def _clarification_step(text) -> str:
    """歧义结果的下一步：告诉模型怎么把查询收窄，而不是重复同一查询。"""
    return (f"「{text}」有多个同名候选：在名称前加上地级市或区县（如「宝鸡市陇县…」）"
            "或改用具体 POI 名称重试；候选见 resolution.candidates。只去掉省级前缀"
            "会被缓存复用；补全市/区县、改用具体 POI 名，或改变交通方式/起终点才算新查询。")


_COORD_PAIR = re.compile(r"^\s*(-?\d{1,3}(?:\.\d+)?)\s*[,，]\s*(-?\d{1,2}(?:\.\d+)?)\s*$")


def _coordinate_location(text):
    """「经度,纬度」直接作为精确地点（POI 详情返回的 location 可原样复用）。"""
    match = _COORD_PAIR.match(text or "")
    if not match:
        return None
    return LocationRef(
        raw_text=text, name=text, longitude=match.group(1), latitude=match.group(2),
        admin_region="", precision=LocationPrecision.EXACT,
        source=LocationSource.PROVIDER)


def build_travel_read_tools(bundle):
    """Publish only installed capabilities; descriptors and handlers share owner."""
    if bundle is None:
        return ReadToolBundle()
    tools = []
    geocoding = getattr(bundle, "geocoding", None)

    async def resolve_location(text):
        # 行政区提示只用于消歧；提示下完全无结果时退回不带提示的原始
        # 查询，避免错误前缀把可解析地点挡成无结果。
        hint = infer_admin_hint(text)
        if not hint:
            return await geocoding.resolve_location(text)
        hinted = await geocoding.resolve_location(text, admin_hint=hint)
        if hinted.location is not None or hinted.candidates:
            return hinted
        fallback = await geocoding.resolve_location(text)
        return fallback if (fallback.location is not None or fallback.candidates) else hinted

    def clarification(text, result):
        return {"status": "needs_clarification", "resolution": serialize_provider_result(result),
                "next_step": _clarification_step(text)}

    async def resolve(text):
        coordinate = _coordinate_location(text)
        if coordinate is not None:
            return coordinate, None
        result = await resolve_location(_text(text, "地点"))
        if result.location is None:
            return None, clarification(text, result)
        return result.location, None

    def register(name, description, properties, required, handler, capability):
        async def safe(**kwargs):
            try:
                result = await handler(**kwargs)
            except HarnessRuntimeError:
                raise
            except ValueError as exc:
                # 保留具体输入原因（如日期窗口无效/交通方式无效），而不是泛化成
                # “参数不合法”；模型按原文能直接改对参数。
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message=str(exc).strip() or "旅行查询参数不合法，请修正地点、日期或交通方式",
                    details={"capability": capability}) from None
            except TypeError:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message="旅行查询参数不合法，请修正地点、日期或交通方式",
                    details={"capability": capability}) from None
            except Exception:
                raise provider_unavailable_error(details={"capability": capability}) from None
            return {"queried_at": utc_now().isoformat(), "result": serialize_provider_result(result)}

        tools.append(AsyncTool(ToolDescriptor(
            name=name, description=description,
            input_schema={"type": "object", "properties": properties,
                          "required": required, "additionalProperties": False},
            timeout_seconds=30, idempotent=True,
            # 四个旅行查询均为无副作用的 provider 读取：崩溃后未知回执可安全重试。
            recovery_safe=True,
        ), safe))

    text = {"type": "string", "minLength": 1, "maxLength": 300}
    if geocoding is not None:
        async def lookup_location(place):
            value = _text(place, "地点")
            result = await resolve_location(value)
            if result.location is None:
                return clarification(value, result)
            return result
        register("lookup_travel_location", "解析城市、行政区或具体地点；多候选时澄清，不编造精确坐标。",
                 {"place": text}, ["place"], lookup_location, "geocoding")

    weather = getattr(bundle, "weather", None)
    if weather is not None and geocoding is not None:
        async def lookup_weather(place, date_start=None, date_end=None):
            location, clarification = await resolve(place)
            if clarification:
                return clarification
            start = date.fromisoformat(date_start) if date_start else beijing_today()
            end = date.fromisoformat(date_end) if date_end else start
            if end < start or end - start > timedelta(days=14):
                raise ValueError("天气日期窗口无效")
            window = await weather.get_weather_window(location, start.isoformat(), end.isoformat())
            payload = serialize_provider_result(window)
            if isinstance(payload, dict):
                # 地点归属与天气窗口同源；供返程/同城判定复核，不是新的测量。
                payload = {**payload, "location": serialize_provider_result(location)}
            return payload
        register("lookup_travel_weather", "查询指定地点天气；未给日期查今天。超预报期如实说明，不能编造天气。",
                 {"place": text,
                  "date_start": {"type": "string", "format": "date",
                                 "description": "窗口起始日期 YYYY-MM-DD；缺省为今天"},
                  "date_end": {"type": "string", "format": "date",
                               "description": "窗口结束日期 YYYY-MM-DD（含）；缺省同起始日期"}},
                 ["place"], lookup_weather, "weather")

    for attr, name, description in (
        ("route", "lookup_travel_route", "查询两地点实际路线距离与耗时估算；不是完整行程生成。起终点写地点名，自驾也可直接写 POI 详情返回的「经度,纬度」。"),
        ("transit", "lookup_travel_transit", "查询两地点交通可达性与交通候选；不承诺票价、余票或预订。起终点需为城市或具体地点名称（公共交通需要城市信息）。"),
    ):
        provider = getattr(bundle, attr, None)
        if provider is None or geocoding is None:
            continue
        def make_handler(provider, attr):
            async def lookup(origin, destination, transport_mode="driving"):
                # 词表统一：活动 mode 的 canonical 值（driving/public_transit）
                # 与 provider 查询词汇（self_driving/public_transport）同为
                # 合法输入，入 provider 前归一到 provider 词汇。
                mode = _TRANSPORT_MODE_TO_PROVIDER.get(transport_mode, transport_mode)
                if mode not in ("self_driving", "public_transport"):
                    raise ValueError("交通方式无效")
                coordinate_needs_city = (
                    (attr == "transit" or mode == "public_transport")
                    and (_coordinate_location(origin) is not None
                         or _coordinate_location(destination) is not None))
                if coordinate_needs_city:
                    # 坐标没有城市上下文，公交整合接口必须知道起终城市；
                    # 与其用平台默认省份猜，不如让模型改用带行政区的地点名。
                    return {"status": "needs_clarification",
                            "next_step": ("公共交通需要城市信息：请把起终点写成城市或"
                                          "具体地点名称（坐标只用于自驾路线）。")}
                first, clarification = await resolve(origin)
                if clarification:
                    return {"endpoint": "origin", **clarification,
                            "next_step": _clarification_step(origin)}
                last, clarification = await resolve(destination)
                if clarification:
                    return {"endpoint": "destination", **clarification,
                            "next_step": _clarification_step(destination)}
                if attr == "route":
                    endpoints = {"origin": serialize_provider_result(first),
                                 "destination": serialize_provider_result(last)}
                    side = coarse_route_endpoint(endpoints, origin, destination)
                    if side:
                        return {"status": "needs_clarification", "endpoint": side,
                                "endpoints": endpoints,
                                "next_step": ("地点只解析到行政区域，不能据此推算具体接驳。"
                                              "用带区县的完整地点名重查，自驾也可用已核实的 POI 详情坐标。"
                                              "无法定位时保留原地点，标明耗时待核实。")}
                    result = await provider.get_route(first, (last,), transport_mode=mode)
                else:
                    result = await provider.get_transit_options(first, last)
                payload = serialize_provider_result(result)
                if isinstance(payload, dict):
                    # 解析后的两端是 provider 事实；与距离/时长一起持久化，
                    # 返程判定不再需要模型自报 city 字段。
                    payload = {**payload, "endpoints": {
                        "origin": serialize_provider_result(first),
                        "destination": serialize_provider_result(last)}}
                return payload
            return lookup
        properties = {"origin": text, "destination": text}
        handler = make_handler(provider, attr)
        if attr == "route":
            properties["transport_mode"] = {
                "type": "string",
                "enum": ["driving", "public_transit", "self_driving", "public_transport"],
                "description": "交通方式：driving（即 self_driving）=自驾（默认），public_transit（即 public_transport）=公共交通（起终点需城市或地点名，不能只给坐标）"}
        register(name, description, properties, ["origin", "destination"], handler, attr)

    # 模型面 POI 检索由薄注册的 amap_maps_around_search /
    # amap_maps_text_search 承接（tools/amap_mcp_tools.py，不并存
    # lookup_travel_places）。bundle.poi 保留：它是确定性引擎（用餐落点）
    # 的依赖注入端口，与 MCP/模型面正交。
    return ReadToolBundle(tuple(t.descriptor for t in tools), tuple(tools))
