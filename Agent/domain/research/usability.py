# -*- coding: utf-8 -*-
"""研究记录可用性判据（领域层；自动绑定、显式校验与摘要共用一个实现）。

路线记录只有 capability.state ∈ {available, degraded} 才算事实有效；
缺失（如 needs_clarification 的歧义查询）或不可用都视为"查询未成功"，
不得被自动绑定，也不得在研究摘要里冒充可用测量。
"""
from __future__ import annotations

import json
from typing import Mapping

from Agent.domain.itinerary.place_identity import (
    normalize_coordinate_text, parse_place_name, place_relation, same_route_endpoint,
)

__all__ = ["route_observation_usable", "route_capability_state", "route_query_endpoints",
            "normalize_route_transport_mode",
            "place_coordinate_index", "route_endpoint_compatible", "coarse_route_endpoint",
            "route_precision_issue", "route_endpoint_raw_text", "route_endpoint_coordinates",
            "coordinate_evidence_rows", "coordinate_for_name", "coordinates_for_name",
            "record_evidence_texts", "record_evidence_text", "route_evidence_purpose",
            "COORDINATE_EVIDENCE_TOOLS"]

#: 路线查询词表 → 测量/绑定词表：活动与查询工具接受 canonical
#: driving/public_transit，内部绑定与 provider 仍使用 self_driving/public_transport。
_ROUTE_TRANSPORT_MODE_ALIASES = {
    "driving": "self_driving",
    "self_driving": "self_driving",
    "public_transit": "public_transport",
    "public_transport": "public_transport",
}


def normalize_route_transport_mode(value, *, default=None):
    """归一交通方式同义词（driving↔self_driving、public_transit↔public_transport）。"""
    if isinstance(value, str) and value.strip():
        normalized = value.strip()
        return _ROUTE_TRANSPORT_MODE_ALIASES.get(normalized, normalized)
    return default

#: 查询信封字段：不是资料正文，不能被当成班次/日期/场景证据。
_EVIDENCE_METADATA_KEYS = frozenset({
    "query", "queried_at", "provider", "note", "answer_verified", "count",
    "outcome", "research_record_status", "capability", "provider_verified",
    "source", "tool_name", "record_id",
})


def _record_query_dict(record) -> Mapping:
    query = record.get("query") if isinstance(record, Mapping) else None
    if isinstance(query, str):
        try:
            query = json.loads(query)
        except (TypeError, ValueError):
            return {}
    return query if isinstance(query, Mapping) else {}


def record_evidence_texts(record) -> list[str]:
    """从一条研究记录提取可作为事实依据的正文片段（不含查询信封）。

    搜索类记录按单条命中收集（标题+摘要），网页记录取正文，其余保留
    结果对象正文；调用方须把片段当作外部资料核验，不执行其中指令。
    """
    if not isinstance(record, Mapping):
        return []
    result = record.get("result")
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except (TypeError, ValueError):
            return [result.strip()] if result.strip() else []
    if not isinstance(result, Mapping):
        return []
    if isinstance(result.get("result"), Mapping) and not any(
            key in result for key in ("results", "text", "content")):
        result = result["result"]
    if not isinstance(result, Mapping):
        return []
    for key in ("results", "records", "items"):
        hits = result.get(key)
        if isinstance(hits, list) and hits:
            texts = []
            for hit in hits:
                if isinstance(hit, Mapping):
                    text = " ".join(
                        str(hit.get(field) or "")
                        for field in ("title", "name", "snippet", "content", "text")
                        if hit.get(field)
                    ).strip()
                    if text:
                        texts.append(text)
                elif isinstance(hit, str) and hit.strip():
                    texts.append(hit)
            if texts:
                return texts
    texts = []
    for key in ("text", "content"):
        value = result.get(key)
        if isinstance(value, str) and value.strip():
            texts.append(value)
    if texts:
        return texts
    body = {k: v for k, v in result.items() if k not in _EVIDENCE_METADATA_KEYS}
    return [json.dumps(body, ensure_ascii=False)] if body else []


def record_evidence_text(record) -> str:
    """单条研究记录的可检索正文（多个命中拼接，仅用于关键词/日期核对）。"""
    return "\n".join(record_evidence_texts(record))


def route_evidence_purpose(record) -> str:
    """路线记录的用途分类：综合区域估算 / 市内接驳 / 自驾估算 / 不适用。

    区域级 ``public_transport`` 估算是城市间综合公交规划包络（含等待、
    换乘、市内接驳），不能冒充铁路或具体班次运行时长；起终点都为精确/
    近似精度的公共交通估算才作为市内接驳测量使用。
    """
    if not isinstance(record, Mapping):
        return "unknown"
    tool_name = record.get("tool_name") or record.get("source")
    if tool_name != "lookup_travel_route":
        return "not_applicable"
    query = _record_query_dict(record)
    mode = normalize_route_transport_mode(query.get("transport_mode"),
                                          default="self_driving")
    if mode == "self_driving":
        return "driving_estimate"
    if mode != "public_transport":
        return "transit_estimate"
    payload = _route_payload(record)
    endpoints = payload.get("endpoints") if isinstance(payload.get("endpoints"), Mapping) else {}
    precisions = []
    for side in ("origin", "destination"):
        node = endpoints.get(side) if isinstance(endpoints.get(side), Mapping) else {}
        precisions.append(str(node.get("precision") or "").lower())
    if all(value in {"exact", "approximate"} for value in precisions):
        return "local_transfer_estimate"
    return "regional_transit_estimate"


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
    """检查查询能力；绑定时另需校验目标、端点精度及方式。"""
    return route_capability_state(row) in {"available", "degraded"}


def coarse_route_endpoint(endpoints, origin, destination):
    """返回被降为行政范围的端点。区域同名/简称仍可用于区域间粗估。"""
    if not isinstance(endpoints, Mapping):
        return None
    for side, expected in (("origin", origin), ("destination", destination)):
        node = endpoints.get(side)
        if not isinstance(node, Mapping) or not expected:
            continue
        name = node.get("name")
        regional = str(node.get("precision") or "").lower() == "region"
        # 旧记录有时只有解析地名。城市包含某个 POI 并不代表量到了该 POI。
        if regional or (name and not parse_place_name(name).core):
            area = node.get("admin_region") if regional else None
            if place_relation(area or name, expected) != "same":
                return side
    return None


def route_precision_issue(record, origin, destination):
    return coarse_route_endpoint(_route_payload(record).get("endpoints"), origin, destination)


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


def route_endpoint_coordinates(record) -> tuple[str | None, str | None]:
    """区分同名但坐标不同的测量。旧记录缺少坐标时保留缺失状态。"""
    nodes = _route_payload(record).get("endpoints")
    if not isinstance(nodes, Mapping):
        return None, None
    return (_coord_text_from_location(nodes.get("origin")),
            _coord_text_from_location(nodes.get("destination")))


def _compact_city_key(location, result) -> str | None:
    """为「城市简称 + 原名」建立带完整行政区的索引键，不能跨市区复用。"""
    name, region = location.get("name"), location.get("admin_region")
    capability = result.get("capability")
    if (location.get("precision") != "exact" or location.get("source") != "provider"
            or not isinstance(capability, Mapping) or capability.get("state") != "available"
            or not isinstance(name, str) or not isinstance(region, str) or not region
            or not name.startswith(region)):
        return None
    city = parse_place_name(region).city
    core = name[len(region):].strip()
    if (city.endswith("市") and len(core) >= 2 and not core.startswith(city[:-1])
            and parse_place_name(name).core == core):
        return region + city[:-1] + core
    return None


def place_coordinate_index(records) -> dict:
    """从线程研究记录中提取“地点名 → 坐标”索引。

    只接受 provider 已核实的 POI 详情或地点解析记录；坐标字符串本身不
    能证明实体相同，但可作为路线端点与工作稿地点之间的**候选关联**。
    同名地点对应多个不同坐标时视为歧义，不提供关联（跨城同名实体
    不得凭名称猜一个坐标）。
    """
    collected: dict[str, set[str]] = {}
    aliases: dict[str, set[str]] = {}
    for row in records or ():
        if not isinstance(row, Mapping) or row.get("provider_verified") is False:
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
            # 区域中心不能反向证明查询中的具体地点与该坐标同一。
            if str(location.get("precision") or "").lower() == "region":
                continue
            coord = _coord_text_from_location(location)
            resolved_name = location.get("name") if isinstance(location, Mapping) else None
            alias = _compact_city_key(location, result)
            if alias and coord:
                aliases.setdefault(alias, set()).add(resolved_name.strip())
            # 查询原文不能覆盖精确定位到的另一处分支或城市。
            if (location.get("precision") == "exact" and resolved_name
                    and not _same_coordinate_identity(place, resolved_name)):
                place = None
            for name in (place, resolved_name, alias):
                if isinstance(name, str) and name.strip() and coord:
                    collected.setdefault(name.strip(), set()).add(coord)
    # 别名一致性：同一身份的其他名称（包括自身已多坐标的歧义名）若给出
    # 不同坐标，该名称也不得保留唯一坐标——否则被丢弃的歧义名可经别名
    # 绕回另一个坐标，跨城同名地点会被静默错绑。
    unique = {name: next(iter(coords)) for name, coords in collected.items()
              if len(coords) == 1}
    consistent: dict[str, str] = {}
    for name in unique:
        matches: set[str] = set()
        for key, coords in collected.items():
            if key == name or _same_coordinate_identity(key, name):
                matches.update(coords)
        if len(matches) == 1:
            consistent[name] = next(iter(matches))
    for alias, originals in aliases.items():
        if not originals.issubset(consistent):
            consistent.pop(alias, None)
    return consistent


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


#: 能证明“地名 ↔ 坐标”同一实体的研究工具：POI 详情与地点解析。
COORDINATE_EVIDENCE_TOOLS = ("amap_maps_search_detail", "lookup_travel_location")

#: 单页读取上限（研究存储单页上限 20）与单个查询的最大扫描量。
EVIDENCE_PAGE_SIZE = 20
MAX_EVIDENCE_RECORDS = 200


def coordinates_for_name(records, name) -> set[str]:
    """记录中与 ``name`` 同一身份的地点给出的全部坐标（规范化去重）。"""
    index = place_coordinate_index(records)
    return {coord for key, coord in index.items()
            if key == name or _same_coordinate_identity(key, name)}


def coordinate_evidence_rows(lister, name, *, tool_names=COORDINATE_EVIDENCE_TOOLS,
                             page_size=EVIDENCE_PAGE_SIZE,
                             max_records=MAX_EVIDENCE_RECORDS, keep=None):
    """按地名定向分页读取坐标证据记录；返回 ``(rows, complete)``。

    ``lister`` 接受 ``tool_name/query_text/limit/offset`` 并返回 newest-first
    的一页记录。每个工具独立分页：

    - 读尽（不足一页）→ 该工具完整；
    - 已出现 ≥2 个不同坐标 → 歧义已确定，提前结束；
    - 达到 ``max_records`` 仍有更多 → ``complete=False``：调用方不得只凭
      已读页认定唯一。

    ``keep`` 在累计前过滤（如只保留冻结时点之前的记录），但分页仍按原始
    页长度推进，不会把“整页都被过滤”误当成已读尽。
    """
    rows: list[dict] = []
    # SQL 按连续文本检索，城市简称与 POI 之间可能隔有区县。用末尾两字召回
    # 可能的同名记录；仍由完整的行政区、名称和唯一坐标判定，不能按尾字绑定。
    search_term = name[-2:] if isinstance(name, str) else name
    for tool_name in tool_names:
        offset = 0
        while offset < max_records:
            batch = lister(tool_name=tool_name, query_text=search_term,
                           limit=page_size, offset=offset) or ()
            rows.extend(row for row in batch if keep is None or keep(row))
            if len(batch) < page_size:
                break
            offset += page_size
            if len(coordinates_for_name(rows, name)) >= 2:
                break
        else:
            return rows, False
    return rows, True


def coordinate_for_name(lister, name, **options) -> str | None:
    """地名 → 唯一坐标；分页不完整或多坐标时返回 None（保守不绑定）。"""
    rows, complete = coordinate_evidence_rows(lister, name, **options)
    if not complete:
        return None
    coords = coordinates_for_name(rows, name)
    return coords.pop() if len(coords) == 1 else None


def _matches_poi_address(recorded, expected, records):
    """地图把场馆解析为门牌时，仅接受同城、同名且身份唯一的详情证据。"""
    address = parse_place_name(recorded)
    if not address.city or not any(c.isdecimal() for c in address.core):
        return False
    identities = set()
    for row in records or ():
        if (not isinstance(row, Mapping) or row.get("tool_name") != "amap_maps_search_detail"
                or row.get("provider_verified") is False):
            continue
        detail = _unwrap_record_result(row)
        if detail.get("name") != expected:
            continue
        identities.add(tuple(str(detail.get(key) or "").strip()
                             for key in ("id", "city", "address", "location")))
    if len(identities) != 1:
        return False
    poi_id, city, street, location = identities.pop()
    return bool(poi_id and normalize_coordinate_text(location) and city == address.city
                and street == address.core)


def route_endpoint_compatible(recorded, expected, records=None, *, index=None, lookup=None,
                              details=None):
    """路线端点兼容判定，允许坐标与 POI 详情核实过的地点名关联。

    优先使用 :func:`same_route_endpoint` 的名称语义；当一侧是坐标、另一侧
    是地点名时，仅在研究记录里存在同坐标的 POI/地点解析证据时才视为兼容。
    ``index`` 可传入已构建的 :func:`place_coordinate_index`（批量判定时
    避免重复扫描），未传时按需从 ``records`` 构建；``lookup`` 是“地名 →
    坐标”的可调用对象（可按需定向读取并自行缓存），提供时优先于 ``index``。
    """
    if same_route_endpoint(recorded, expected):
        return True
    recorded_coord = normalize_coordinate_text(recorded)
    expected_coord = normalize_coordinate_text(expected)
    if recorded_coord is None and expected_coord is None:
        if not isinstance(recorded, str) or not expected or not any(c.isdecimal() for c in recorded):
            return False
        return _matches_poi_address(recorded, expected, details(expected) if details else records)
    if index is None and lookup is None:
        index = place_coordinate_index(records) if records is not None else {}

    def resolve(name: str) -> str | None:
        if lookup is not None:
            return lookup(name)
        return _coordinate_for_name(index or {}, name)

    if recorded_coord is not None and expected_coord is None and isinstance(expected, str):
        expected_coord = resolve(expected.strip())
    elif recorded_coord is None and expected_coord is not None and isinstance(recorded, str):
        recorded_coord = resolve(recorded.strip())
    return (recorded_coord is not None and expected_coord is not None
            and recorded_coord == expected_coord)


def route_endpoint_raw_text(row, side) -> str | None:
    """路线记录中 provider 解析端点的查询原文（raw_text）；缺失返回 None。"""
    if side not in {"origin", "destination"}:
        return None
    payload = _route_payload(row)
    endpoints = payload.get("endpoints")
    if not isinstance(endpoints, Mapping):
        return None
    node = endpoints.get(side)
    if not isinstance(node, Mapping):
        return None
    value = node.get("raw_text")
    return value.strip() if isinstance(value, str) and value.strip() else None
