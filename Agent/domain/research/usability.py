# -*- coding: utf-8 -*-
"""研究记录可用性判据（领域层；自动绑定、显式校验与摘要共用一个实现）。

路线记录只有 capability.state ∈ {available, degraded} 才算事实有效；
缺失（如 needs_clarification 的歧义查询）或不可用都视为"查询未成功"，
不得被自动绑定，也不得在研究摘要里冒充可用测量。
"""
from __future__ import annotations

from typing import Mapping

from Agent.domain.itinerary.place_identity import (
    normalize_coordinate_text, parse_place_name, place_relation, same_route_endpoint,
)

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


def _coord_text_from_location(value) -> str | None:
    """地点载荷 → 规范化坐标；只认真实的经/纬度字段或「经度,纬度」文本。"""
    if isinstance(value, Mapping):
        longitude = value.get("longitude")
        latitude = value.get("latitude")
        if isinstance(longitude, str) and isinstance(latitude, str) and longitude and latitude:
            return normalize_coordinate_text(f"{longitude.strip()},{latitude.strip()}")
        return normalize_coordinate_text(value.get("location"))
    return normalize_coordinate_text(value)


def place_coordinate_index(records) -> dict:
    """从线程研究记录中提取“地点名 → 坐标”索引。

    只接受 provider 已核实的 POI 详情或地点解析记录；坐标字符串本身不
    能证明实体相同，但可作为路线端点与工作稿地点之间的**候选关联**。
    同名地点对应多个不同坐标时视为歧义，不提供关联（跨城同名实体
    不得凭名称猜一个坐标）。
    """
    collected: dict[str, set[str]] = {}
    for row in records or ():
        if not isinstance(row, Mapping):
            continue
        tool_name = row.get("tool_name") or row.get("source")
        result = _unwrap_record_result(row)
        if tool_name == "amap_maps_search_detail":
            name = result.get("name")
            coord = _coord_text_from_location(result)
            if isinstance(name, str) and name.strip() and coord:
                collected.setdefault(name.strip(), set()).add(coord)
        elif tool_name == "lookup_travel_location":
            query = row.get("query") if isinstance(row.get("query"), Mapping) else {}
            place = query.get("place")
            location = result.get("location") if isinstance(result.get("location"), Mapping) else result
            coord = _coord_text_from_location(location)
            resolved_name = location.get("name") if isinstance(location, Mapping) else None
            for name in (place, resolved_name):
                if isinstance(name, str) and name.strip() and coord:
                    collected.setdefault(name.strip(), set()).add(coord)
    return {name: next(iter(coords)) for name, coords in collected.items()
            if len(coords) == 1}


def _same_coordinate_identity(left: str, right: str) -> bool:
    """坐标关联用的严格同一身份：自然名核心必须逐字一致。

    比 :func:`place_relation` 的模糊核心匹配更严：共享「博物馆」这类通名
    的不同场馆（``社火博物馆`` / ``宝鸡民俗博物馆``）不得互相借坐标。
    核心一致后，行政区链只允许兼容（同城前缀、上级行政区补全）。
    """
    first, second = parse_place_name(left), parse_place_name(right)
    if first.core and second.core:
        if first.core != second.core:
            return False
        return place_relation(left, right) in {"same", "contains"}
    if not first.core and not second.core:
        return place_relation(left, right) == "same"
    return False


def _coordinate_for_name(index: Mapping, name: str) -> str | None:
    """名称 → 坐标：只在**唯一**同一身份候选时关联。

    同一身份要求自然名核心逐字一致，行政区前缀差异可关联；纯行政区名
    只接受同一地点。逐字同名同样参与集合比较：别名（``钟楼`` /
    ``洛阳市钟楼``）指向不同坐标时保持歧义，不因逐字命中就任选一个。
    """
    matches = {coord for key, coord in index.items()
               if key == name or _same_coordinate_identity(key, name)}
    return matches.pop() if len(matches) == 1 else None


def route_endpoint_compatible(recorded, expected, records=None, *, index=None):
    """路线端点兼容判定，允许坐标与 POI 详情核实过的地点名关联。

    优先使用 :func:`same_route_endpoint` 的名称语义；当一侧是坐标、另一侧
    是地点名时，仅在研究记录里存在同坐标的 POI/地点解析证据时才视为兼容。
    ``index`` 可传入已构建的 :func:`place_coordinate_index`（批量判定时
    避免重复扫描），未传时按需从 ``records`` 构建。
    """
    if same_route_endpoint(recorded, expected):
        return True
    recorded_coord = normalize_coordinate_text(recorded)
    expected_coord = normalize_coordinate_text(expected)
    if recorded_coord is None and expected_coord is None:
        return False
    if index is None:
        index = place_coordinate_index(records) if records is not None else {}
    if recorded_coord is not None and expected_coord is None and isinstance(expected, str):
        expected_coord = _coordinate_for_name(index, expected.strip())
    elif recorded_coord is None and expected_coord is not None and isinstance(recorded, str):
        recorded_coord = _coordinate_for_name(index, recorded.strip())
    return (recorded_coord is not None and expected_coord is not None
            and recorded_coord == expected_coord)
