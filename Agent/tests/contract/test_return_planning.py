"""直接返程贯穿领域、提交门、HTTP 投影和报告；全部合成数据。"""
import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from Agent.core.contracts import RevisionStatus
from Agent.domain.planning_draft.planning import PlanningDraftStatus
from Agent.domain.candidates.candidate_gates import adjudicate_accept, adjudicate_finalize
from Agent.domain.itinerary.itinerary_quality import require_transport_complete
from Agent.domain.itinerary.return_planning import attach_return, query_return_leg, needs_return_day
from Agent.domain.itinerary.travel_planning import (
    CandidateItinerary, LocationRef, LocationPrecision, ItineraryDay,
    ItineraryActivity, ItineraryLeg, InformationStatus,
    CapabilityStatus, CapabilityState, RouteSummary, ReturnJourney,
    candidate_to_payload, candidate_from_payload,
)
from Agent.infrastructure.rendering.html_report_renderer import HtmlReportRenderer
from Agent.runtime import HarnessRuntimeError


def base():
    origin = LocationRef(raw_text="起点", name="起点", longitude="108", latitude="34",
                         precision=LocationPrecision.EXACT)
    point = replace(origin, raw_text="场馆", name="场馆", longitude="109")
    item = ItineraryActivity(activity_id="activity-1", kind="heritage", title="场馆",
                             location="场馆", heritage_id="heritage-1", location_ref=point,
                             preference_priority="manual", start_time="11:00",
                             duration_minutes=60, source="user_selected")
    leg = ItineraryLeg(from_location=origin, to_location=point, transport_mode="self_driving",
                       distance_km=100, duration_minutes=120, to_activity_id=item.activity_id)
    day = ItineraryDay(day_index=1, items=(item,), plan_date="2026-09-28", theme="到访场馆")
    return CandidateItinerary(itinerary_id="itin", draft_id="draft", origin=origin,
                              days=(day,), legs=(leg,))


def return_leg(itinerary, minutes=90):
    return ItineraryLeg(from_location=itinerary.days[0].items[0].location_ref,
                        to_location=itinerary.origin, transport_mode="self_driving",
                        distance_km=110, duration_minutes=minutes,
                        from_activity_id=itinerary.days[0].items[0].activity_id)


def test_query_uses_return_direction_and_never_copies_outbound_distance():
    value = base()
    calls = []
    class Routes:
        async def get_route(self, origin, stops, *, transport_mode):
            calls.append((origin, stops, transport_mode))
            return RouteSummary(capability=CapabilityStatus(state=CapabilityState.AVAILABLE, provider="fake"),
                                transport_mode=transport_mode, distance_km=110,
                                duration_minutes=90, information_status=InformationStatus.ESTIMATED)
    result = asyncio.run(query_return_leg(Routes(), value.days[0].items[0].location_ref,
                                         value.origin, "self_driving"))
    assert calls == [(value.days[0].items[0].location_ref, [value.origin], "self_driving")]
    assert result.distance_km == 110 != value.legs[0].distance_km


def test_return_same_day_is_an_ordered_item_and_renders_from_items():
    value = base()
    result = attach_return(value, return_leg(value))
    require_transport_complete(result)
    assert len(result.days) == 1 and result.days[0].plan_date == "2026-09-28"
    assert result.days[0].items[-1].kind == "transport"
    assert result.days[0].items[-1].duration_minutes == 90
    assert result.days[0].items[-1].start_time is None
    assert result.legs == value.legs and len(result.all_legs) == 2
    assert candidate_from_payload(candidate_to_payload(result)) == result
    from Agent.domain.itinerary.travel_planning import ItineraryRevision
    content = HtmlReportRenderer().render(ItineraryRevision(
        revision_id="rev", itinerary_id=result.itinerary_id, itinerary=result,
        status=RevisionStatus.COMMITTED,
    )).content
    assert "起点（返程）" in content
    assert "约 100 公里" in content and "约 110 公里" in content


@pytest.mark.parametrize("action", ["accept", "finalize"])
@pytest.mark.parametrize("case", ["missing", "unknown", "overload"])
def test_return_route_gaps_are_repairable_not_hard_gates(action, case):
    value = base()
    leg = return_leg(value)
    if case == "unknown":
        leg = replace(leg, duration_minutes=None, distance_km=None,
                      information_status=InformationStatus.UNAVAILABLE)
    if case == "overload":
        leg = replace(leg, duration_minutes=400)
    result = attach_return(value, leg)
    if case == "missing":
        result = replace(result, return_journey=None)
    revision = SimpleNamespace(payload=candidate_to_payload(result), status=RevisionStatus.APPROVED)
    if action == "accept":
        adjudicate_accept(draft_status=PlanningDraftStatus.CANDIDATE_READY,
                          revision=revision, acknowledge_open_items=True)
    else:
        adjudicate_finalize(draft_status=PlanningDraftStatus.APPROVED, revision=revision)


def test_stale_return_fact_is_rejected_until_requeried():
    value = base()
    leg = replace(return_leg(value), to_location=return_leg(value).from_location)
    result = attach_return(value, leg)
    revision = SimpleNamespace(payload=candidate_to_payload(result), status=RevisionStatus.APPROVED)
    with pytest.raises(HarnessRuntimeError):
        adjudicate_accept(draft_status=PlanningDraftStatus.CANDIDATE_READY,
                          revision=revision, acknowledge_open_items=True)


def test_return_does_not_reserve_a_day_and_old_dev_payload_is_not_compatible():
    value = base()
    assert not needs_return_day([value.days[0].items], value.legs, return_leg(value, 400))
    assert not needs_return_day([value.days[0].items], value.legs, return_leg(value))
    payload = candidate_to_payload(value)
    payload["version"] = 5
    payload.pop("return_journey")
    payload.pop("round_trip_required")
    with pytest.raises(HarnessRuntimeError):
        candidate_from_payload(payload)


def test_candidate_api_exposes_return_without_changing_outbound_chain():
    from Agent.api_v1.planning_routes import _candidate_payload
    value = base()
    result = attach_return(value, return_leg(value))
    draft = SimpleNamespace(draft_id="00000000-0000-0000-0000-000000000001", thread_id="thread",
                            status=PlanningDraftStatus.CANDIDATE_READY)
    response = _candidate_payload(draft, SimpleNamespace(plan_id="plan"),
                                  SimpleNamespace(revision_id="rev", status=RevisionStatus.CANDIDATE), result)
    assert len(response.legs) == 1
    assert response.return_journey.day_index == 1
    assert response.return_journey.leg.to_name == "起点"
    assert response.round_trip_required


def test_invalid_return_day_is_rejected_and_unconfigured_query_is_unavailable():
    value = base()
    with pytest.raises(HarnessRuntimeError):
        replace(value, round_trip_required=True, return_journey=ReturnJourney(9, return_leg(value)))
    leg = asyncio.run(query_return_leg(None, value.days[0].items[0].location_ref,
                                       value.origin, "self_driving"))
    assert leg.distance_km is None and leg.duration_minutes is None
    assert leg.information_status is InformationStatus.UNAVAILABLE


def test_return_provider_failure_does_not_leak_or_fabricate_distance():
    value = base()
    class FailedRoutes:
        async def get_route(self, *args, **kwargs):
            raise RuntimeError("sensitive upstream details")
    leg = asyncio.run(query_return_leg(FailedRoutes(), value.days[0].items[0].location_ref,
                                       value.origin, "self_driving"))
    result = attach_return(value, leg)
    assert leg.distance_km is None and leg.duration_minutes is None
    assert "sensitive" not in str(result)


def test_return_cancellation_stops_before_network_call():
    value = base()
    class Routes:
        async def get_route(self, *args, **kwargs):
            pytest.fail("cancelled query must not call provider")
    def cancelled():
        raise asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(query_return_leg(Routes(), value.days[0].items[0].location_ref,
                                    value.origin, "self_driving", cancelled))
