# -*- coding: utf-8 -*-
""" 地点归属 owner：只消费 provider 核实的研究记录，未知不冒充。"""
from __future__ import annotations

from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.orchestration.place_scope import build_place_scope

ACTOR = "owner-1"
THREAD = "thread-1"


def place(name, place_id=None):
    return {"place_id": place_id or name, "name": name}


def plan(names):
    return ActivityPlan.from_payload({
        "schema_version": 10, "requested_days": 2,
        "departure": place(names[0]),
        "days": [{"day_index": 1, "items": [
            {"activity_id": "t-1", "kind": "transport", "title": "出发",
             "origin": place(names[0]), "destination": place(names[1]),
             "mode": "driving", "provenance": {"source": "model"}}]}],
    })


class Store:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def list_for_thread(self, *, thread_id, actor_user_id, limit=5, tool_name=None,
                        record_ids=None, query_text=None, target_date=None,
                        targets=(), offset=0):
        self.calls.append({"thread_id": thread_id, "actor_user_id": actor_user_id,
                           "tool_name": tool_name, "offset": offset})
        rows = [row for row in self.rows
                if row.get("thread_id") == thread_id and row.get("owner") == actor_user_id]
        if tool_name:
            rows = [row for row in rows if row["tool_name"] == tool_name]
        if record_ids:
            rows = [row for row in rows if row["record_id"] in set(record_ids)]
        return rows[offset:offset + limit]


def location_row(record_id, text, region, *, name=None, state="available",
                 source="provider", queried_at="2026-10-27T10:00:00+00:00"):
    return {"record_id": record_id, "thread_id": THREAD, "owner": ACTOR,
            "run_id": "run-1", "tool_name": "lookup_travel_location",
            "queried_at": queried_at, "query": {"place": text},
            "result": {"queried_at": queried_at, "result": {
                "location": {"raw_text": text, "name": name or text,
                             "admin_region": region, "source": source,
                             "precision": "exact"},
                "candidates": [],
                "capability": {"state": state, "provider": "amap"}}}}


def route_row(record_id, origin, destination, origin_region, destination_region):
    def endpoint(text, region):
        return {"raw_text": text, "name": text, "admin_region": region,
                "source": "provider", "precision": "exact"}
    return {"record_id": record_id, "thread_id": THREAD, "owner": ACTOR,
            "run_id": "run-1", "tool_name": "lookup_travel_route",
            "queried_at": "2026-10-27T10:00:00+00:00",
            "query": {"origin": origin, "destination": destination,
                      "transport_mode": "self_driving"},
            "result": {"queried_at": "2026-10-27T10:00:00+00:00", "result": {
                "distance_km": 180.0, "duration_minutes": 150,
                "information_status": "estimated",
                "endpoints": {"origin": endpoint(origin, origin_region),
                              "destination": endpoint(destination, destination_region)}}}}


def weather_row(record_id, text, region):
    return {"record_id": record_id, "thread_id": THREAD, "owner": ACTOR,
            "run_id": "run-1", "tool_name": "lookup_travel_weather",
            "queried_at": "2026-10-27T10:00:00+00:00", "query": {"place": text},
            "result": {"queried_at": "2026-10-27T10:00:00+00:00", "result": {
                "location_name": text, "admin_region": region,
                "information_status": "estimated"}}}


def test_scope_uses_verified_location_and_route_endpoints():
    value = plan(["西安市", "宝鸡市"])
    store = Store([
        location_row("loc-baoji", "宝鸡市", "宝鸡市"),
        location_row("loc-xian", "西安市", "西安市"),
        route_row("route-1", "西安市", "宝鸡市", "西安市", "宝鸡市"),
    ])
    scope = build_place_scope(store, thread_id=THREAD, actor_user_id=ACTOR, plan=value)
    assert scope.departure_city == "西安市"
    assert scope.region_of(value.departure).city == "西安市"
    assert scope.region_of(value.days[0].items[0].destination).city == "宝鸡市"
    assert scope.membership(value.departure, value.departure) == "departure"
    assert scope.membership(value.days[0].items[0].destination, value.departure) == "away"


def test_route_endpoints_fill_places_without_explicit_location_query():
    value = plan(["西安市", "黄堡镇"])
    store = Store([
        location_row("loc-xian", "西安市", "西安市"),
        route_row("route-1", "铜川市", "黄堡镇", "铜川市", "陕西省铜川市耀州区"),
    ])
    scope = build_place_scope(store, thread_id=THREAD, actor_user_id=ACTOR, plan=value)
    assert scope.region_of(value.days[0].items[0].destination).city == "铜川市"


def test_weather_record_with_provider_region_is_accepted():
    value = plan(["西安市", "铜川市"])
    store = Store([
        location_row("loc-xian", "西安市", "西安市"),
        weather_row("weather-1", "铜川市", "铜川市"),
    ])
    scope = build_place_scope(store, thread_id=THREAD, actor_user_id=ACTOR, plan=value)
    assert scope.region_of(value.days[0].items[0].destination).city == "铜川市"


def test_conflicting_regions_for_same_name_are_ambiguous_not_picked():
    value = plan(["西安市", "西安区"])
    store = Store([
        location_row("loc-xian", "西安市", "西安市"),
        location_row("loc-a", "西安区", "黑龙江省牡丹江市西安区"),
        location_row("loc-b", "西安区", "吉林省辽源市西安区",
                     queried_at="2026-10-27T11:00:00+00:00"),
    ])
    scope = build_place_scope(store, thread_id=THREAD, actor_user_id=ACTOR, plan=value)
    region = scope.region_of(value.days[0].items[0].destination)
    assert region.confidence == "ambiguous"
    assert region.city is None
    assert set(region.city_candidates) == {"牡丹江市", "辽源市"}
    assert scope.membership(value.days[0].items[0].destination, value.departure) == "unknown"


def test_unavailable_or_non_provider_results_are_unknown():
    value = plan(["西安市", "宝鸡市"])
    store = Store([
        location_row("loc-xian", "西安市", "西安市"),
        location_row("loc-baoji", "宝鸡市", "宝鸡市", state="failed"),
        location_row("loc-model", "宝鸡市", "宝鸡市", source="user_input"),
    ])
    scope = build_place_scope(store, thread_id=THREAD, actor_user_id=ACTOR, plan=value)
    assert scope.region_of(value.days[0].items[0].destination) is None
    assert scope.membership(value.days[0].items[0].destination, value.departure) == "unknown"


def test_scope_never_reads_another_thread_or_owner():
    value = plan(["西安市", "宝鸡市"])
    foreign = location_row("loc-foreign", "宝鸡市", "宝鸡市")
    foreign["thread_id"] = "other-thread"
    store = Store([location_row("loc-xian", "西安市", "西安市"), foreign])
    scope = build_place_scope(store, thread_id=THREAD, actor_user_id=ACTOR, plan=value)
    assert scope.region_of(value.days[0].items[0].destination) is None
    assert {call["thread_id"] for call in store.calls} == {THREAD}
    assert {call["actor_user_id"] for call in store.calls} == {ACTOR}


def test_missing_geocoding_records_leave_departure_city_unknown():
    value = plan(["西安市", "宝鸡市"])
    scope = build_place_scope(Store([]), thread_id=THREAD, actor_user_id=ACTOR, plan=value)
    assert scope.departure_city is None
    assert scope.region_of(value.departure) is None


def test_structural_fallback_is_opt_in_only():
    value = plan(["西安市", "宝鸡市"])
    scope = build_place_scope(Store([]), thread_id=THREAD, actor_user_id=ACTOR, plan=value,
                              fallback="structural")
    assert scope.membership(value.days[0].items[0].destination, value.departure) == "away"
    assert scope.confidence_of(value.days[0].items[0].destination, value.departure) == "structural"


def test_working_place_scope_preserves_unwired_semantics_and_reuses_records():
    from Agent.orchestration.place_scope import working_place_scope

    value = plan(["西安市", "宝鸡市"])
    # 研究仓储未装配：保持既有 None（调用方降级为无地点作用域），不能因
    # 传入空 records 就悄悄变成 structural。
    assert working_place_scope(
        None, thread_id=THREAD, actor_user_id=ACTOR, plan=value, records=[]) is None
    store = Store([])
    scope = working_place_scope(
        store, thread_id=THREAD, actor_user_id=ACTOR, plan=value, records=[])
    assert scope is not None
    assert scope.fallback == "structural"
    assert store.calls == []


def detail_row(record_id, poi_id, name, city):
    return {"record_id": record_id, "thread_id": THREAD, "owner": ACTOR,
            "run_id": "run-1", "tool_name": "amap_maps_search_detail",
            "queried_at": "2026-12-18T06:50:00+00:00", "query": {"id": poi_id},
            "result": {"queried_at": "2026-12-18T06:50:00+00:00", "result": {
                "id": poi_id, "name": name, "city": city,
                "location": "106.872525,34.890975"}}}


def test_poi_detail_region_beats_semantic_route_fallback():
    """POI 详情归属优先：不能因为同名路线原文把宝鸡的 POI 归到长沙。"""
    value = plan(["宝鸡市", "社火广场"])
    store = Store([
        location_row("loc-bj", "宝鸡市", "宝鸡市"),
        route_row("route-wrong", "陇县社火广场", "宝鸡青铜器博物院",
                  "湖南省长沙市宁乡市", "陕西省宝鸡市渭滨区"),
        detail_row("poi-1", "B0MRZX5G4M", "社火广场", "宝鸡市"),
    ])
    scope = build_place_scope(store, thread_id=THREAD, actor_user_id=ACTOR, plan=value)
    assert scope.region_of(value.days[0].items[0].destination).city == "宝鸡市"
