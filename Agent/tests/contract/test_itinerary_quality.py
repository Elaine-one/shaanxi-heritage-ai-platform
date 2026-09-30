"""C54 路线事实缺口可见但不阻断工作稿保存（纯合成数据）。"""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from Agent.core.contracts import RevisionStatus
from Agent.domain.candidates.candidate_gates import adjudicate_accept, adjudicate_finalize
from Agent.domain.planning_draft.planning import PlanningDraftStatus
from Agent.domain.itinerary.travel_planning import (
    CandidateItinerary, InformationStatus, ItineraryDay, ItineraryLeg,
    ItineraryActivity, LocationRef, LocationPrecision, candidate_to_payload,
)
from Agent.domain.itinerary.itinerary_quality import transport_quality_blockers
from Agent.runtime import HarnessRuntimeError


def itinerary():
    origin = LocationRef(raw_text="起点", name="起点", longitude="108", latitude="34",
                         precision=LocationPrecision.EXACT)
    point = replace(origin, raw_text="场馆", name="场馆", longitude="109")
    item = ItineraryActivity(activity_id="activity-1", kind="heritage", title="场馆",
                             location="场馆", heritage_id="heritage-1",
                             location_ref=point, preference_priority="manual",
                             source="user_selected")
    leg = ItineraryLeg(from_location=origin, to_location=point,
                       transport_mode="self_driving", distance_km=100,
                       duration_minutes=120, to_activity_id=item.activity_id)
    return CandidateItinerary(itinerary_id="test-itin", draft_id="test-draft",
                              origin=origin, days=(ItineraryDay(day_index=1, items=(item,)),),
                              legs=(leg,))


@pytest.mark.parametrize("case", ["distance", "duration", "unavailable", "missing"])
@pytest.mark.parametrize("action", ["accept", "finalize"])
def test_route_gap_is_repairable_and_does_not_block_either_action(case, action):
    value = itinerary()
    leg = value.legs[0]
    updates = {
        "distance": {"distance_km": None},
        "duration": {"duration_minutes": None},
        "unavailable": {"information_status": InformationStatus.UNAVAILABLE},
    }
    value = replace(value, legs=() if case == "missing" else (replace(leg, **updates[case]),))
    revision = SimpleNamespace(payload=candidate_to_payload(value), status=RevisionStatus.APPROVED)
    assert transport_quality_blockers(value)
    if action == "accept":
        adjudicate_accept(draft_status=PlanningDraftStatus.CANDIDATE_READY,
                          revision=revision, acknowledge_open_items=True)
    else:
        adjudicate_finalize(draft_status=PlanningDraftStatus.APPROVED, revision=revision)


def test_stale_route_fact_is_rejected_until_requeried():
    value = itinerary()
    value = replace(value, legs=(replace(value.legs[0], from_location=value.days[0].items[0].location_ref),))
    revision = SimpleNamespace(payload=candidate_to_payload(value), status=RevisionStatus.APPROVED)
    with pytest.raises(HarnessRuntimeError):
        adjudicate_accept(draft_status=PlanningDraftStatus.CANDIDATE_READY,
                          revision=revision, acknowledge_open_items=True)


def test_complete_transport_can_be_accepted():
    revision = SimpleNamespace(payload=candidate_to_payload(itinerary()))
    assert adjudicate_accept(draft_status=PlanningDraftStatus.CANDIDATE_READY,
                             revision=revision, acknowledge_open_items=False) == ()


@pytest.mark.parametrize("action", ["accept", "finalize"])
def test_long_route_is_not_a_hard_480_minute_gate(action):
    value = itinerary()
    value = replace(value, legs=(replace(value.legs[0], duration_minutes=481),))
    revision = SimpleNamespace(payload=candidate_to_payload(value), status=RevisionStatus.APPROVED)
    assert not transport_quality_blockers(value)
    if action == "accept":
        adjudicate_accept(draft_status=PlanningDraftStatus.CANDIDATE_READY,
                          revision=revision, acknowledge_open_items=True)
    else:
        adjudicate_finalize(draft_status=PlanningDraftStatus.APPROVED, revision=revision)


def test_load_limit_boundary_remains_acceptable():
    value = itinerary()
    value = replace(value, legs=(replace(value.legs[0], duration_minutes=480),))
    assert adjudicate_accept(draft_status=PlanningDraftStatus.CANDIDATE_READY,
        revision=SimpleNamespace(payload=candidate_to_payload(value)),
        acknowledge_open_items=False) == ()
