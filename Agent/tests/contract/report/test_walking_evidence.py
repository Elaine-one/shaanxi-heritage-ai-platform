"""步行测量必须能从活动两端追溯到同向的地图查询和结果。"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.orchestration.report.magazine_report import render_magazine_report_html
from Agent.orchestration.report.professional_report import render_professional_report_html
from Agent.orchestration.report.simplified_report import (
    ReportSections, assess_report, build_report_days, build_trip_facts,
)


def _walk(next_time="09:07"):
    start = {"place_id": "p1", "name": "博物馆东门"}
    end = {"place_id": "p2", "name": "展厅西门"}
    items = [
        {"activity_id": "a1", "kind": "transport", "title": "步行去展厅",
         "provenance": {"source": "model"}, "mode": "walking", "start_time": "09:00",
         "origin": start, "destination": end},
        {"activity_id": "a2", "kind": "poi", "title": "参观展厅",
         "provenance": {"source": "model"}, "place": end, "start_time": next_time},
    ]
    plan = {"schema_version": 10, "requested_days": 1, "departure": start,
            "days": [{"day_index": 1, "plan_date": "2026-11-01", "items": items}]}
    points = {"origin": "108.92,34.2", "destination": "108.924,34.201"}
    records = [
        {"record_id": key, "source": "amap_maps_search_detail",
         "provider_verified": True, "query": {"id": place["place_id"]},
         "result": {"id": place["place_id"], "name": place["name"], "location": points[key]}}
        for key, place in (("origin", start), ("destination", end))
    ]
    records.append({
        "record_id": "walk", "source": "amap_maps_direction_walking", "provider_verified": True,
        "queried_at": datetime.now(timezone.utc).isoformat(), "query": points,
        "result": {"route": {**points, "origin": "108.920000,34.200000",
                             "paths": [{"distance": 480, "duration": 384}]}},
    })
    return plan, records


def test_directional_walking_evidence_contributes_once_without_editing_plan():
    plan, records = _walk()
    original = deepcopy(plan)
    facts = build_trip_facts(plan, records)
    assert plan == original
    assert facts["route"]["provider_verified_count"] == 1
    assert facts["route"]["advisory_count"] == 0
    assert facts["route"]["duration_total_minutes"] == 6.4
    assert set(facts["research"]["referenced_record_ids"]) == {"origin", "destination", "walk"}
    days = build_report_days(plan, records, facts)
    row = days[0]["items"][0]
    assert "480 米" in row["route"] and "6 分 24 秒" in row["route"]
    assert "36 秒" in row["route"]
    assert row["end_time"] == "09:07"
    for render in (render_professional_report_html, render_magazine_report_html):
        html = render(days, ReportSections("概览", {1: "展厅"}), title="步行参观",
                      meta="", assessment="complete", facts=facts)
        assert row["route"] in html
        assert "路线尚未测量" not in html


def test_same_measurement_repeated_does_not_double_count_or_shorten_planned_walk():
    plan, records = _walk(next_time="09:12")
    plan["days"][0]["items"][0]["duration_minutes"] = 10
    records.append({**records[-1], "record_id": "walk2"})
    facts = build_trip_facts(plan, records)
    assert facts["route"]["provider_verified_count"] == 1
    assert facts["route"]["route_time_conflict_count"] == 0
    assert build_report_days(plan, records, facts)[0]["items"][0]["end_time"] == "09:10"


@pytest.mark.parametrize(("changes", "kind"), [
    ({"duration_minutes": 5}, "route_duration_mismatch"),
    ({"start_time": "23:57"}, "route_time_overflow"),
])
def test_walking_evidence_checks_last_activity(changes, kind):
    plan, records = _walk()
    plan["days"][0]["items"].pop()
    plan["days"][0]["items"][0].update(changes)
    facts = build_trip_facts(plan, records)
    assert facts["route"]["route_time_conflicts"][0]["kind"] == kind


def test_walking_estimate_overruns_available_interval():
    plan, records = _walk(next_time="09:06")
    facts = build_trip_facts(plan, records)
    days = build_report_days(plan, records, facts)
    assert facts["route"]["route_time_conflict_count"] == 1
    assert "24 秒" in days[0]["items"][0]["warning"]
    assert assess_report(ActivityPlan.from_payload(plan), days, facts=facts)[0] == "needs_decision"


@pytest.mark.parametrize("case", [
    "other_mode", "unverified_point", "unverified_route", "wrong_identity", "wrong_name",
    "conflicting_point", "reverse_query", "reverse_result", "stale", "unknown_time",
    "different_tool", "ambiguous_path", "conflicting_route", "invalid_seconds", "zero_distance",
    "bad_coordinates", "wrong_query_id", "old_binding",
])
def test_walking_unusable_evidence_remains_advisory(case):
    plan, records = _walk()
    walk = records[-1]
    route = walk["result"]["route"]
    if case == "other_mode":
        plan["days"][0]["items"][0]["mode"] = "bicycling"
    elif case == "unverified_point":
        records[0]["provider_verified"] = False
    elif case == "unverified_route":
        walk["provider_verified"] = False
    elif case == "wrong_identity":
        records[0]["result"]["id"] = "another"
    elif case == "wrong_query_id":
        records[0]["query"]["id"] = "another"
    elif case == "bad_coordinates":
        records[0]["result"]["location"] = walk["query"]["origin"] = route["origin"] = "234,35"
    elif case == "old_binding":
        plan["days"][0]["items"][0].update(
            route_record_id="driving", observation_ids=["driving"])
    elif case == "wrong_name":
        records[0]["result"]["name"] = "博物馆西门"
    elif case == "conflicting_point":
        records.append({**deepcopy(records[0]), "record_id": "other"})
        records[-1]["result"]["location"] = "108.9,34.1"
    elif case in {"reverse_query", "reverse_result"}:
        target = walk["query"] if case == "reverse_query" else route
        target["origin"], target["destination"] = target["destination"], target["origin"]
    elif case == "stale":
        walk["queried_at"] = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    elif case == "unknown_time":
        walk.pop("queried_at")
    elif case == "different_tool":
        walk["source"] = "amap_maps_direction_bicycling"
    elif case == "ambiguous_path":
        route["paths"].append({"distance": 100, "duration": 120})
    elif case == "conflicting_route":
        records.append({**deepcopy(walk), "record_id": "other"})
        records[-1]["result"]["route"]["paths"][0]["duration"] += 60
    elif case == "invalid_seconds":
        route["paths"][0]["duration"] = True
    elif case == "zero_distance":
        route["paths"][0]["distance"] = 0
    facts = build_trip_facts(plan, records)
    assert facts["route"]["status"] == "advisory_only"
    assert facts["route"]["verified_count"] == 0
    assert "路线尚未测量" in build_report_days(plan, records, facts)[0]["items"][0]["route"]
