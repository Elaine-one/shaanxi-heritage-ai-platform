"""地点归属 owner：从 provider 核实记录构建返程推导所需的 PlaceScope。

边界：

- 只读现有研究记录（``lookup_travel_location`` / 路线 / 天气）并按
  thread+owner 读取；不信任模型自报的 city 字段。
- 同一地点名出现不同城市（含同名跨省）时标记为 ``ambiguous``，不任选。
- 报告生成前可按需用既有 geocoding 能力补核实未解析地点，并把结果写回
  同一个研究 owner；解析失败/超时只留下未知，不伪造归属。
"""
from __future__ import annotations

import asyncio
from time import monotonic

from Agent.core.contracts import utc_now
from Agent.domain.itinerary.activity_plan import ActivityPlan, Place
from Agent.domain.itinerary.provider_serialization import serialize_provider_result
from Agent.domain.itinerary.return_facts import PlaceRegion, PlaceScope
from Agent.domain.itinerary.location_disambiguation import city_of, is_province_name, province_of

__all__ = ["build_place_scope", "load_place_scope_records",
           "place_scope_from_records", "verify_plan_places", "working_place_scope"]

_LOCATION_TOOLS = ("lookup_travel_location", "lookup_travel_route",
                   "lookup_travel_transit", "lookup_travel_weather",
                   "amap_maps_search_detail")
_MAX_ROWS_PER_TOOL = 60
_MAX_PLACES_TO_VERIFY = 24


def _unwrap(row):
    result = row.get("result") if isinstance(row, dict) else None
    if isinstance(result, dict) and isinstance(result.get("result"), (dict, list)):
        result = result["result"]
    return result if isinstance(result, dict) else {}


def _capability_ok(result):
    capability = result.get("capability") if isinstance(result, dict) else None
    state = capability.get("state") if isinstance(capability, dict) else None
    return state in (None, "available", "degraded")


def _region(admin_region, *, source, record_id, queried_at, raw_text="", resolved_name=""):
    city = city_of(admin_region)
    if not city:
        return None
    province = province_of(admin_region)
    if not is_province_name(province):
        province = ""
    return (city, province, source, record_id, queried_at, raw_text, resolved_name)


def _location_region(location, *, source, record_id, queried_at):
    if not isinstance(location, dict):
        return None
    if location.get("source") != "provider":
        return None
    admin_region = location.get("admin_region")
    if not isinstance(admin_region, str) or not admin_region.strip():
        return None
    return _region(admin_region, source=source, record_id=record_id,
                   queried_at=queried_at, raw_text=str(location.get("raw_text") or ""),
                   resolved_name=str(location.get("name") or ""))


def _record_evidence(row):
    """一条研究记录里的 (地点名, 归属候选) 列表。"""
    tool_name = row.get("tool_name") or row.get("source")
    record_id = row.get("record_id")
    queried_at = row.get("queried_at")
    query = row.get("query") if isinstance(row.get("query"), dict) else {}
    result = _unwrap(row)
    if not _capability_ok(result):
        return []
    evidence = []
    if tool_name == "lookup_travel_location":
        query_text = str(query.get("place") or "").strip()
        region = _location_region(result.get("location"), source="provider_location",
                                  record_id=record_id, queried_at=queried_at)
        if region is not None:
            evidence.append((query_text, region))
            evidence.append((str(result["location"].get("raw_text") or "").strip(), region))
        for candidate in result.get("candidates") or ():
            candidate_region = _location_region(candidate, source="provider_location",
                                                record_id=record_id, queried_at=queried_at)
            if candidate_region is not None:
                evidence.append((query_text, candidate_region))
        return [(name, region) for name, region in evidence if name]
    if tool_name in {"lookup_travel_route", "lookup_travel_transit"}:
        endpoints = result.get("endpoints") if isinstance(result.get("endpoints"), dict) else {}
        for side in ("origin", "destination"):
            endpoint = endpoints.get(side)
            query_text = str(query.get(side) or "").strip()
            region = _location_region(endpoint, source="provider_route",
                                      record_id=record_id, queried_at=queried_at)
            if region is not None:
                evidence.append((query_text, region))
                evidence.append((str(endpoint.get("raw_text") or "").strip(), region))
        return [(name, region) for name, region in evidence if name]
    if tool_name == "amap_maps_search_detail":
        # POI 详情自带 city/坐标：这是 POI 名称最权威的归属证据。没有它时，
        # 同名地点只能靠路线原文做语义回退（「社火广场」曾被归到
        # 「陇县社火广场」解析出的长沙市）。
        name = str(result.get("name") or "").strip()
        city = str(result.get("city") or "").strip()
        if name and city:
            region = _region(city, source="provider_poi", record_id=record_id,
                             queried_at=queried_at,
                             raw_text=str(query.get("id") or ""),
                             resolved_name=name)
            if region is not None:
                evidence.append((name, region))
        return evidence
    if tool_name == "lookup_travel_weather":
        query_text = str(query.get("place") or "").strip()
        # 真实天气 payload 的归属在 result["location"]（admin_region/name）；
        # 旧代码读顶层 admin_region/location_name，是永远取不到的死分支。
        location = result.get("location") if isinstance(result.get("location"), dict) else {}
        admin_region = location.get("admin_region") or result.get("admin_region")
        location_name = str(location.get("name") or result.get("location_name") or "")
        if isinstance(admin_region, str) and admin_region.strip():
            region = _region(admin_region, source="provider_weather", record_id=record_id,
                             queried_at=queried_at, raw_text=query_text,
                             resolved_name=location_name)
            if region is not None:
                if query_text:
                    evidence.append((query_text, region))
                if location_name:
                    evidence.append((location_name, region))
                raw_text = str(location.get("raw_text") or "").strip()
                if raw_text:
                    evidence.append((raw_text, region))
        return evidence
    return []


def _merge(evidence):
    """同名地点：唯一城市才 verified；多城市/同名跨省为 ambiguous。"""
    grouped: dict[str, list[tuple]] = {}
    for name, region in evidence:
        grouped.setdefault(name.strip(), []).append(region)
    regions = {}
    for name, rows in grouped.items():
        distinct = {(row[0], row[1]) for row in rows}
        cities = {row[0] for row in rows}
        latest = max(rows, key=lambda row: str(row[4] or ""))
        if len(distinct) == 1:
            city, province, source, record_id, queried_at, raw_text, resolved_name = rows[0]
            regions[name] = PlaceRegion(city=city, province=province, source=source,
                                        confidence="verified", record_id=record_id,
                                        queried_at=queried_at, raw_text=raw_text,
                                        resolved_name=resolved_name)
        elif len(cities) > 1 or len({row[1] for row in rows}) > 1:
            regions[name] = PlaceRegion(city=None, source=latest[2],
                                        confidence="ambiguous", record_id=None,
                                        queried_at=latest[4],
                                        city_candidates=tuple(sorted(cities)))
        else:
            # 城市名相同但省份信息不完整：不制造同城确定性。
            regions[name] = PlaceRegion(city=None, source=latest[2],
                                        confidence="ambiguous", record_id=None)
    return regions


def load_place_scope_records(research_store, *, thread_id, actor_user_id):
    """按工具读取最多 60 条地点相关研究记录；长会话不被最新 200 条截断。"""
    rows = []
    for tool_name in _LOCATION_TOOLS:
        offset = 0
        while offset < _MAX_ROWS_PER_TOOL:
            batch = research_store.list_for_thread(thread_id=thread_id,
                actor_user_id=actor_user_id, limit=20, tool_name=tool_name, offset=offset)
            rows.extend(batch)
            if len(batch) < 20:
                break
            offset += 20
    return rows


def build_place_scope(research_store, *, thread_id, actor_user_id, plan: ActivityPlan,
                      fallback="unknown") -> PlaceScope:
    """读取 thread/owner 内的 provider 记录，构建地点归属。"""
    rows = load_place_scope_records(
        research_store, thread_id=thread_id, actor_user_id=actor_user_id)
    return place_scope_from_records(rows, plan, fallback=fallback)


def place_scope_from_records(rows, plan: ActivityPlan, *, fallback="unknown") -> PlaceScope:
    """从已读取的研究记录行构建地点归属（报告组合与工作稿读模型共用）。"""
    evidence = []
    for row in rows or ():
        evidence.extend(_record_evidence(row))
    regions = _merge(evidence)
    departure = plan.departure
    departure_region = None
    if departure is not None:
        for key in ((departure.name or "").strip(), (departure.place_id or "").strip()):
            if key and key in regions:
                departure_region = regions[key]
                break
    return PlaceScope(regions=regions,
                      departure_city=(departure_region.city
                                      if departure_region is not None and departure_region.known
                                      else None),
                      departure_province=(departure_region.province
                                          if departure_region is not None else ""),
                      fallback=fallback)


def working_place_scope(research_store, *, thread_id, actor_user_id, plan,
                        records=None):
    """工作稿读模型用的地点归属；不可用时返回 ``None`` 保持结构性假设。

    读模型不是交付路径：研究仓储未装配或读取失败时降级为旧的结构性
    身份推导（``findings`` 会标注地点未核实），不阻断工作稿读取。
    调用方已加载研究记录时可传 ``records``，避免同一视图重复查询仓储。
    """
    if research_store is None or plan is None:
        return None
    try:
        if records is not None:
            return place_scope_from_records(records, plan, fallback="structural")
        return build_place_scope(
            research_store, thread_id=thread_id,
            actor_user_id=actor_user_id, plan=plan, fallback="structural")
    except Exception:  # noqa: BLE001 — 读模型降级，不伪装成已核实
        return None


def _places_to_verify(plan: ActivityPlan):
    """出发地优先，其次交通两端与活动地点；去重并保持顺序。"""
    names = []
    def add(place: Place | None):
        if place is None:
            return
        name = (place.name or "").strip()
        if name and name not in names:
            names.append(name)
    add(plan.departure)
    for day in plan.days:
        for item in day.items:
            add(item.origin)
            add(item.destination)
            add(item.place)
    return names[:_MAX_PLACES_TO_VERIFY]


async def verify_plan_places(research_store, geocoder, *, thread_id, actor_user_id,
                             run_id, plan: ActivityPlan, timeout_seconds=20.0) -> dict:
    """用既有 geocoding 能力补核实计划地点，并写回研究 owner。

    已有 verified/ambiguous 记录不重复请求；失败只计未知，不影响工作稿或
    报告生成。返回有界摘要供诊断，不包含地址全文。
    """
    if geocoder is None:
        return {"state": "unavailable", "resolved": 0, "skipped": 0, "failed": 0}
    existing = build_place_scope(research_store, thread_id=thread_id,
        actor_user_id=actor_user_id, plan=plan).regions
    resolved = skipped = failed = 0
    started = monotonic()
    for name in _places_to_verify(plan):
        if name in existing:
            skipped += 1
            continue
        if monotonic() - started > timeout_seconds:
            break
        try:
            resolution = await asyncio.wait_for(geocoder.resolve_location(name), timeout=6.0)
        except Exception:  # noqa: BLE001 — 能力失败是未知，不是交付异常
            failed += 1
            continue
        research_store.record(thread_id=thread_id, actor_user_id=actor_user_id,
            run_id=run_id, tool_name="lookup_travel_location",
            query={"place": name, "source": "server_report_place_verification"},
            result={"queried_at": utc_now().isoformat(),
                    "result": serialize_provider_result(resolution)})
        resolved += 1
    return {"state": "checked", "resolved": resolved, "skipped": skipped,
            "failed": failed}
