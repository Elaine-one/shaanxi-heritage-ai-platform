"""对当前线程可用的路线测量进行绑定校验，供试算和提交共用。"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from Agent.domain.itinerary.activity_plan import REQUIRED_ROUTE_MEASUREMENT_MODES
from Agent.domain.itinerary.route_timing import route_minutes
from Agent.domain.research.freshness import record_is_stale
from Agent.domain.research.usability import (
    coordinate_evidence_rows, coordinates_for_name, normalize_route_transport_mode,
    route_endpoint_compatible, route_evidence_purpose, route_observation_usable,
    route_precision_issue, route_query_endpoints,
)


@dataclass
class BoundRoutes:
    durations: dict[str, int]
    purposes: dict[str, str]
    issues: list[dict]


#: 路线记录的最大扫描量（自动绑定按工具过滤分页，读到不足一页即停）。
_MAX_EVIDENCE_SCAN = 200


class RouteEvidence:
    """一次编辑内共享的路线和坐标证据缓存，避免逐活动重复查询。

    每个地名按工具分页读取研究记录（:func:`coordinate_evidence_rows`）：
    读尽才采信；出现多个坐标或达到读取上限时保守返回 ``None``，不凭已读
    首页认定唯一。
    """

    def __init__(self, persistence, draft, actor):
        self._store = getattr(persistence, "research_store", None)
        self._thread_id = draft.thread_id
        self._actor = actor
        self._rows: dict[str, list] = {}
        self._coords: dict[str, str | None] = {}
        self._routes = None

    def routes(self):
        if self._routes is None:
            self._routes = self._read_routes()
        return self._routes

    def _read_routes(self):
        rows = []
        try:
            for offset in range(0, _MAX_EVIDENCE_SCAN, 20):
                batch = self._store.list_for_thread(
                    thread_id=self._thread_id, actor_user_id=self._actor,
                    tool_name="lookup_travel_route", limit=20, offset=offset) or ()
                rows.extend(batch)
                if len(batch) < 20:
                    return rows
        except Exception:  # noqa: BLE001 — 无法读尽时不推断唯一性，仍可显式引用。
            return []
        return []

    def coordinate(self, name):
        if not isinstance(name, str) or not name.strip():
            return None
        name = name.strip()
        if name not in self._coords:
            coords = coordinates_for_name(self.details(name), name)
            self._coords[name] = next(iter(coords)) if len(coords) == 1 else None
        return self._coords[name]

    def matches(self, recorded, expected):
        return route_endpoint_compatible(recorded, expected, lookup=self.coordinate, details=self.details)

    def details(self, name):
        if name not in self._rows:
            self._rows[name] = self._resolve(name)
        return self._rows[name]

    def _resolve(self, name):
        lister = getattr(self._store, "list_for_thread", None)
        if lister is None:
            return []

        def bound(**filters):
            return lister(thread_id=self._thread_id, actor_user_id=self._actor, **filters)

        try:
            rows, complete = coordinate_evidence_rows(bound, name)
            return rows if complete else []
        except Exception:  # noqa: BLE001 — 证据读取失败按缺失处理（保守不绑定）
            return []

    def bound_routes(self, days) -> BoundRoutes:
        """失效关联返回问题，过期或粒度不够的记录不提供分钟数。"""
        store = self._store
        durations: dict[str, int] = {}
        route_purposes: dict[str, str] = {}
        issues: list[dict] = []
        for day in days:
            for item in day.items:
                if (item.kind != "transport" or not item.route_record_id
                        or item.mode not in REQUIRED_ROUTE_MEASUREMENT_MODES):
                    continue
                record = None
                try:
                    record = store.get_owned_record(
                        thread_id=self._thread_id, actor_user_id=self._actor,
                        record_id=item.route_record_id)
                except Exception:  # noqa: BLE001 — 缺失/不可访问按绑定失效处理
                    record = None
                query = record["query"] if record and isinstance(record.get("query"), Mapping) else {}
                resolved = route_query_endpoints(record) if record else {}
                recorded = {
                    "tool_name": record.get("tool_name") if record else None,
                    "origin": resolved.get("origin") or query.get("origin"),
                    "destination": resolved.get("destination") or query.get("destination"),
                    "transport_mode": normalize_route_transport_mode(
                        query.get("transport_mode"), default="self_driving"),
                }
                expected_mode = ROUTE_QUERY_MODE[item.mode]
                mismatch = (
                    not record
                    or record.get("tool_name") != "lookup_travel_route"
                    or recorded["transport_mode"] != expected_mode
                    or not self.matches(
                        recorded["origin"], item.origin.name)
                    or not self.matches(
                        recorded["destination"], item.destination.name)
                )
                if mismatch:
                    issues.append({
                        "kind": "route_binding_invalid",
                        "reason": "route_record_missing" if not record else "route_observation_mismatch",
                        "day_index": day.day_index, "day": day.day_index,
                        "activity_id": item.activity_id, "title": item.title,
                        "route_record_id": item.route_record_id,
                        "expected": {
                            "origin": item.origin.name,
                            "destination": item.destination.name,
                            "transport_mode": expected_mode,
                        },
                        "recorded": recorded,
                        "message": (
                            f"第 {day.day_index} 天「{item.title}」绑定的路线记录已失效，"
                            "与当前起终点或交通方式不再一致"),
                    })
                    continue
                if not route_observation_usable(record):
                    payload = record.get("result") if isinstance(record, Mapping) else {}
                    payload = (payload.get("result", payload)
                               if isinstance(payload, Mapping) else {})
                    issues.append({
                        "kind": "route_binding_invalid",
                        "reason": "route_observation_unavailable",
                        "day_index": day.day_index, "day": day.day_index,
                        "activity_id": item.activity_id, "title": item.title,
                        "route_record_id": item.route_record_id,
                        "capability": payload.get("capability") if isinstance(payload, Mapping) else None,
                        "message": (
                            f"第 {day.day_index} 天「{item.title}」绑定的路线记录没有可用测量结果"),
                    })
                    continue
                result = record.get("result") if isinstance(record, Mapping) else {}
                payload = (result.get("result", result)
                           if isinstance(result, Mapping) else {})
                if record_is_stale(record) or route_precision_issue(record, item.origin.name, item.destination.name):
                    # 旧稿可继续编辑，但过期测量和区域估算不能参与接驳时间校验。
                    continue
                minutes = route_minutes(payload.get("duration_minutes")) if isinstance(payload, Mapping) else None
                if minutes is not None:
                    durations[item.route_record_id] = minutes
                    route_purposes[item.route_record_id] = route_evidence_purpose(record)
        return BoundRoutes(durations, route_purposes, issues)


#: 能绑定 lookup_travel_route 测量的活动方式 → provider 查询方式。
#: 步行/骑行/航班没有对应测量工具（provider 只产出自驾/公共交通），不得借用
#: 自驾或公交测量冒充自身耗时；铁路同样不得借用综合公交估算（车次与时长
#: 以 12306 为准），因此不在此映射内。
ROUTE_QUERY_MODE = {"driving": "self_driving",
                     "public_transit": "public_transport"}
