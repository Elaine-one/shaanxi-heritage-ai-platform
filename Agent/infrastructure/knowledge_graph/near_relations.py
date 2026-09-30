# -*- coding: utf-8 -*-
"""Heritage 邻近关系（NEAR）与源指纹的纯函数层。

语义来自旧栈 ``build_near_relations``（其代码已随旧栈退役，实现留档于
``D:\\Code\\cursor`` 的旧副本）：Haversine（R=6371 km）两两计算，距离
``<= 100 km`` 建立一条**单向** ``(:Heritage)-[:NEAR {distance_km}]->(:Heritage)``
关系，方向为“小 id → 大 id”。

与旧栈的差别（有意）：本模块只**计算**，不删除任何关系。旧实现每次先
``DELETE`` 全部 NEAR 再重建，属破坏性动作；canonical 的清理一律走显式
运维命令（见 ``Agent.scripts.prune_graph_stale_near_relations``）。

``source_fingerprint`` 是"源事实指纹"：16 个同步字段规范化后的 SHA-256，
用于判断"源没变就不同步"（旧栈用 ``sync_status.json`` 的 ``data_hash``
做同一件事；本实现把指纹写进图谱元节点，随图谱走）。
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

__all__ = [
    "EARTH_RADIUS_KM",
    "NEAR_MAX_DISTANCE_KM",
    "FINGERPRINT_VERSION",
    "NearPair",
    "haversine_km",
    "iter_near_pairs",
    "source_fingerprint",
    "SYNCED_FIELDS",
]

#: 地球半径（与旧实现一致；改动会改变全部 distance_km）。
EARTH_RADIUS_KM = 6371

#: NEAR 阈值（含边界：``<=``），与旧实现 ``max_distance_km=100`` 一致。
NEAR_MAX_DISTANCE_KM = 100.0

#: 参与同步的 Heritage 字段（写入器 SET 的属性全集；指纹覆盖同一集合）。
SYNCED_FIELDS = (
    "name", "pinyin_name", "level", "category", "region", "batch", "description",
    "history", "features", "value", "status", "protection_measures", "inheritors",
    "related_works", "latitude", "longitude",
)

#: 指纹版本：字段集合或规范化规则变更时必须递增（旧指纹即视为不同 → 重同步）。
FINGERPRINT_VERSION = "heritage-facts-v1"


@dataclass(frozen=True)
class NearPair:
    """一条待写入的 NEAR 关系（``from_id < to_id``，单向）。"""

    from_id: int
    to_id: int
    distance_km: float


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Haversine 球面距离（公里）。任一分量为 ``None`` 时返回 ``inf``。"""
    if None in (lat1, lon1, lat2, lon2):
        return float("inf")
    lat1_rad, lat2_rad = math.radians(lat1), math.radians(lat2)
    delta_lat = math.radians(lat2 - lat1)
    delta_lon = math.radians(lon2 - lon1)
    a = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1_rad) * math.cos(lat2_rad) * math.sin(delta_lon / 2) ** 2
    )
    return EARTH_RADIUS_KM * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _coordinate(row: Mapping[str, Any], key: str) -> float | None:
    value = row.get(key)
    if value is None or value == "":
        return None
    try:
        coordinate = float(value)
    except (TypeError, ValueError):
        return None
    return coordinate


def iter_near_pairs(
    rows: Collection[Mapping[str, Any]],
    *,
    max_distance_km: float = NEAR_MAX_DISTANCE_KM,
) -> tuple[NearPair, ...]:
    """按 id 升序、两两单向（小 id → 大 id）计算邻近对。

    确定性：输入顺序不影响结果（内部按 int(id) 排序）；距离四舍五入到
    两位小数（与旧实现 ``round(distance, 2)`` 一致）；缺坐标的行不参与。
    """
    ordered = sorted(rows, key=lambda row: int(row["id"]))
    points: list[tuple[int, float, float]] = []
    for row in ordered:
        latitude = _coordinate(row, "latitude")
        longitude = _coordinate(row, "longitude")
        if latitude is None or longitude is None:
            continue
        points.append((int(row["id"]), latitude, longitude))

    pairs: list[NearPair] = []
    for index, (from_id, lat1, lon1) in enumerate(points):
        for to_id, lat2, lon2 in points[index + 1:]:
            distance = haversine_km(lat1, lon1, lat2, lon2)
            if distance <= max_distance_km:
                pairs.append(NearPair(from_id, to_id, round(distance, 2)))
    return tuple(pairs)


def _normalize(value: Any) -> str:
    return "" if value is None else str(value).strip()


def source_fingerprint(rows: Collection[Mapping[str, Any]]) -> str:
    """源事实指纹：字段集合固定、行按 id 升序、值去空白后的 SHA-256。"""
    payload = [FINGERPRINT_VERSION]
    for row in sorted(rows, key=lambda row: int(row["id"])):
        normalized = {field: _normalize(row.get(field)) for field in SYNCED_FIELDS}
        normalized["id"] = str(int(row["id"]))
        payload.append(json.dumps(normalized, ensure_ascii=False, sort_keys=True))
    return hashlib.sha256("\n".join(payload).encode("utf-8")).hexdigest()
