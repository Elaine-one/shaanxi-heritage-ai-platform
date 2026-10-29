# -*- coding: utf-8 -*-
"""C71 §4 历史工作稿显式转换：只重建可解释结构，不追认旧审批/偏好。

覆盖：跨日路段映射为交通活动、真实路线记录引用保留、缺失交通/未知方式/
非 v9 输入 fail-closed、返程落成显式活动、旧行由调用方保留（本模块纯函数）。
"""
from __future__ import annotations

import pytest

from Agent.core.contracts import ErrorCode
from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.itinerary.legacy_conversion import convert_v9_payload
from Agent.domain.itinerary.travel_planning import (
    CandidateItinerary,
    InformationStatus,
    ItineraryActivity,
    ItineraryDay,
    ItineraryLeg,
    LocationPrecision,
    LocationRef,
    LocationSource,
    ReturnJourney,
    candidate_to_payload,
)
from Agent.runtime import HarnessRuntimeError


def _ref(name):
    return LocationRef(raw_text=name, name=name, longitude="109.0", latitude="36.0",
                       precision=LocationPrecision.REGION, source=LocationSource.KNOWLEDGE_BASE)


def _activity(activity_id, kind, title, place, **changes):
    values = dict(activity_id=activity_id, kind=kind, title=title,
                  location=place, location_ref=_ref(place),
                  information_status=InformationStatus.NEEDS_CONFIRMATION,
                  heritage_id="heritage-12345678" if kind == "heritage" else None,
                  source="model")
    values.update(changes)
    return ItineraryActivity(**values)


def _payload(*, days, legs=(), round_trip_required=False, return_journey=None, version=9):
    itinerary = CandidateItinerary(itinerary_id="itin-legacy", draft_id="draft-legacy",
        origin=_ref("西安"), days=tuple(days), legs=tuple(legs),
        round_trip_required=round_trip_required, return_journey=return_journey)
    payload = candidate_to_payload(itinerary)
    payload["version"] = version
    return payload


def _leg(origin, destination, *, from_id, to_id, mode="self_driving", record_id=None):
    return ItineraryLeg(from_location=_ref(origin), to_location=_ref(destination),
        transport_mode=mode, distance_km=129.4, duration_minutes=112,
        information_status=InformationStatus.ESTIMATED, source="amap",
        from_activity_id=from_id, to_activity_id=to_id, research_record_id=record_id)


def _two_day_payload(legs, arrival=True):
    days = (
        ItineraryDay(day_index=1, plan_date="2026-11-01",
            items=(_activity("a1", "heritage", "安塞腰鼓", "延安"),)),
        ItineraryDay(day_index=2, plan_date="2026-11-02",
            items=(_activity("a2", "dining", "陕北小吃", "西安"),
                   _activity("a3", "poi", "城墙", "西安"))),
    )
    all_legs = list(legs)
    if arrival:
        # v9 首段：出发地 → 首个活动（无 from_activity_id）
        all_legs.insert(0, _leg("西安", "延安", from_id=None, to_id="a1",
                                mode="self_driving", record_id="rec-arrival"))
    return _payload(days=days, legs=all_legs)


def test_cross_day_leg_becomes_explicit_transport_with_real_record():
    payload = _two_day_payload([_leg("延安", "西安", from_id="a1", to_id="a2",
                                     mode="high_speed_rail", record_id="rec-route-1")])
    plan = convert_v9_payload(payload, requirements_version=7, legacy_revision_id="rev-legacy")
    assert isinstance(plan, ActivityPlan) and plan.requirements_version == 7
    day2 = next(day for day in plan.days if day.day_index == 2)
    transport = day2.items[0]
    assert transport.kind == "transport" and transport.mode == "rail"
    assert transport.route_record_id == "rec-route-1"
    assert transport.observation_ids == ("rec-route-1",)
    assert (transport.origin.name, transport.destination.name) == ("延安", "西安")
    # 转换来源如实标 legacy 并携带旧版本；不追认用户/模型确认
    assert all(item.provenance.source == "legacy"
               and item.provenance.legacy_revision_id == "rev-legacy"
               for day in plan.days for item in day.items)
    assert plan.position_chain()[0]["end"]["name"] == "延安"
    assert plan.position_chain()[1]["end"]["name"] == "西安"


def test_missing_transport_between_changed_places_is_refused_not_invented():
    payload = _two_day_payload([])  # 有到达段，但缺 延安→西安 的跨日段
    with pytest.raises(HarnessRuntimeError) as error:
        convert_v9_payload(payload, requirements_version=1, legacy_revision_id="rev")
    assert error.value.code is ErrorCode.VALIDATION_ERROR
    assert "缺少交通活动" in error.value.error.message


def test_unmapped_transport_mode_is_refused():
    payload = _two_day_payload([_leg("延安", "西安", from_id="a1", to_id="a2",
                                     mode="charter_flight", record_id=None)],
                               arrival=False)
    # 构造期已拒绝未知方式时，本用例覆盖转换侧同样的 fail-closed 语义
    with pytest.raises(HarnessRuntimeError):
        convert_v9_payload(payload, requirements_version=1, legacy_revision_id="rev")


def test_non_v9_input_is_refused():
    payload = _two_day_payload([])
    payload["version"] = 10
    with pytest.raises(HarnessRuntimeError) as error:
        convert_v9_payload(payload, requirements_version=1, legacy_revision_id="rev")
    assert "只有 v9" in error.value.error.message


def test_return_journey_becomes_explicit_transport_activity():
    days = (ItineraryDay(day_index=1, plan_date="2026-11-01",
        items=(_activity("a1", "heritage", "安塞腰鼓", "延安"),)),)
    return_leg = _leg("延安", "西安", from_id="a1", to_id=None, mode="rail",
                      record_id="rec-return")
    arrival = _leg("西安", "延安", from_id=None, to_id="a1", mode="self_driving",
                   record_id="rec-arrival")
    payload = _payload(days=days, legs=[arrival], round_trip_required=True,
                       return_journey=ReturnJourney(day_index=1, leg=return_leg))
    plan = convert_v9_payload(payload, requirements_version=1, legacy_revision_id="rev")
    transport = plan.days[0].items[-1]
    assert transport.kind == "transport" and transport.destination.name == "西安"
    assert transport.route_record_id == "rec-return"
    assert plan.return_day == 1 and plan.round_trip_required is True
