# -*- coding: utf-8 -*-
"""研究记录可用性判据（领域层；自动绑定、显式校验与摘要共用一个实现）。

路线记录只有 capability.state ∈ {available, degraded} 才算事实有效；
缺失（如 needs_clarification 的歧义查询）或不可用都视为"查询未成功"，
不得被自动绑定，也不得在研究摘要里冒充可用测量。
"""
from __future__ import annotations

from typing import Mapping

from Agent.domain.itinerary.place_identity import same_route_endpoint

__all__ = ["route_observation_usable", "route_capability_state", "route_query_endpoints",
            "place_coordinate_index", "route_endpoint_compatible"]


def _route_payload(row) -> Mapping:
    result = row.get("result") if isinstance(row.get("result"), Mapping) else {}
    payload = result.get("result", result) if isinstance(result, Mapping) else {}
    return payload if isinstance(payload, Mapping) else {}


def route_capability_state(row):
    """路线记录的 capability.state；缺失/形状异常返回 None（按不可用处理）。"""
    payload = _route_payload(row)
    capability = payload.get("capability")
    if not isinstance(capability, Mapping):
        return None
    state = capability.get("state")
    return state if isinstance(state, str) else None


def route_observation_usable(row) -> bool:
    """路线记录可用于绑定/校验的唯一判据（与显式校验同源，防漂移）。"""
    return route_capability_state(row) in {"available", "degraded"}


def _endpoint_name(payload: Mapping, side: str, query: Mapping) -> str | None:
    endpoints = payload.get("endpoints")
    if isinstance(endpoints, Mapping):
        endpoint = endpoints.get(side)
        if isinstance(endpoint, Mapping):
            name = endpoint.get("name")
            if isinstance(name, str) and name.strip():
                return name.strip()
    value = query.get(side)
    return value if isinstance(value, str) and value.strip() else None


def route_query_endpoints(row) -> dict:
    """路线记录的有效起终点名：provider 实际解析结果优先，退回模型查询原文。

    查询原文可能与实际测量的地点不同（「陇县社火广场」被解析成
    「湖南省长沙市宁乡市社火广场」）；绑定与校验必须以真正测量到的端点为准，
    否则同名地点会被静默错绑。
    """
    query = row.get("query") if isinstance(row.get("query"), Mapping) else {}
    payload = _route_payload(row)
    return {"origin": _endpoint_name(payload, "origin", query),
            "destination": _endpoint_name(payload, "destination", query)}


def _unwrap_record_result(row):
    result = row.get("result") if isinstance(row, Mapping) else None
    if isinstance(result, Mapping) and isinstance(result.get("result"), Mapping):
        result = result["result"]
    return result if isinstance(result, Mapping) else {}


def _coord_text_from_location(value):
    if isinstance(value, Mapping):
        longitude = value.get("longitude")
        latitude = value.get("latitude")
        if isinstance(longitude, str) and isinstance(latitude, str) and longitude and latitude:
            return f"{longitude.strip()},{latitude.strip()}"
        location = value.get("location")
        if isinstance(location, str) and _COORD_PAIR.match(location.strip()):
            return location.strip()
        return None
    if isinstance(value, str) and _COORD_PAIR.match(value.strip()):
        return value.strip()
    return None


_COORD_PAIR = None
import re as _re
_COORD_PAIR = _re.compile(r"^\s*(-?\d{1,3}(?:\.\d+)?)\s*[,，]\s*(-?\d{1,2}(?:\.\d+)?)\s*$")


def place_coordinate_index(records) -> dict:
    """从线程研究记录中提取“地点名 → 坐标”索引。

    只接受 provider 已核实的 POI 详情或地点解析记录；坐标字符串本身不
    能证明实体相同，但可作为路线端点与工作稿地点之间的**候选关联**。
    """
    collected = {}
    for row in records or ():
        tool_name = row.get("tool_name") if isinstance(row, Mapping) else None
        if not isinstance(tool_name, str):
            tool_name = row.get("source") if isinstance(row, Mapping) else None
        result = _unwrap_record_result(row)
        if not isinstance(result, Mapping):
            continue
        if tool_name == "amap_maps_search_detail":
            name = result.get("name")
            coord = _coord_text_from_location(result)
            if isinstance(name, str) and name.strip() and coord:
                collected.setdefault(name.strip(), set()).add(coord)
        elif tool_name in {"lookup_travel_location"}:
            query = row.get("query") if isinstance(row.get("query"), Mapping) else {}
            place = query.get("place")
            location = result.get("location") if isinstance(result.get("location"), Mapping) else result
            coord = _coord_text_from_location(location)
            resolved_name = location.get("name") if isinstance(location, Mapping) else None
            if isinstance(place, str) and place.strip() and coord:
                collected.setdefault(place.strip(), set()).add(coord)
            if isinstance(resolved_name, str) and resolved_name.strip() and coord:
                collected.setdefault(resolved_name.strip(), set()).add(coord)
    # 同名地点对应多个不同坐标时视为歧义，不提供坐标关联，避免跨城/同名实体错绑。
    return {name: next(iter(coords)) for name, coords in collected.items()
            if len(coords) == 1}


def _normalize_coord_key(value):
    if not isinstance(value, str):
        return None
    match = _COORD_PAIR.match(value.strip()) if _COORD_PAIR else None
    if not match:
        return None
    try:
        return f"{float(match.group(1)):.6f},{float(match.group(2)):.6f}"
    except ValueError:
        return value.strip()


def route_endpoint_compatible(recorded, expected, records=None):
    """路线端点兼容判定，允许坐标与 POI 详情核实过的地点名关联。

    优先使用 :func:`same_route_endpoint` 的名称语义；当一侧是坐标、另一侧
    是地点名时，仅在研究记录里存在同坐标的 POI/地点解析证据时才视为兼容。
    """
    if same_route_endpoint(recorded, expected):
        return True
    recorded_coord = _normalize_coord_key(recorded)
    expected_coord = _normalize_coord_key(expected)
    if recorded_coord is None and expected_coord is None:
        return False
    index = place_coordinate_index(records) if records is not None else {}
    if recorded_coord is not None and expected_coord is None:
        expected_coord = _normalize_coord_key(index.get(str(expected).strip())) if isinstance(expected, str) else None
    if recorded_coord is None and expected_coord is not None and isinstance(recorded, str):
        recorded_coord = _normalize_coord_key(index.get(recorded.strip()))
    if recorded_coord is not None and expected_coord is not None:
        return recorded_coord == expected_coord
    return False
