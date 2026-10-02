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
from Agent.domain.itinerary.itinerary_quality import (
    require_transport_complete, transport_gate_clear, transport_quality_blockers,
)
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


def _accepted(value) -> bool:
    try:
        adjudicate_accept(draft_status=PlanningDraftStatus.CANDIDATE_READY,
                          revision=SimpleNamespace(payload=candidate_to_payload(value)),
                          acknowledge_open_items=True)
        return True
    except HarnessRuntimeError:
        return False


def test_ready_predicate_agrees_with_the_accept_gate():
    """工具对模型宣称的 ``itinerary_ready`` 必须与接受门同一判据（C69 / B07-C49）。

    ``transport_gate_clear`` 是模型面工具使用的谓词。它一旦与
    ``adjudicate_accept`` 的实际裁决漂移，就会出现"助手说工作稿可用、
    用户点接受却被拒"的对话内状态冲突。
    """
    repairable = itinerary()
    repairable = replace(repairable,
        legs=(replace(repairable.legs[0], distance_km=None),))
    stale = itinerary()
    stale = replace(stale, legs=(replace(stale.legs[0],
        from_location=stale.days[0].items[0].location_ref),))
    for value in (itinerary(), repairable, stale):
        assert transport_gate_clear(value) is _accepted(value)


def test_empty_itinerary_is_not_ready_even_though_facts_are_consistent():
    """空行程："无有效行程"是硬拦（C69），但不由交通事实检查承担。

    交通事实检查只审视**已存在**的事实，空行程对它不构成矛盾；"无有效行程"
    由接受门裁决。两者必须一致地表现为"未就绪"。
    """
    value = replace(itinerary(), days=(), legs=())
    assert not transport_gate_clear(value)
    require_transport_complete(value)  # 不抛错：它不负责空行程判定。
    assert not _accepted(value)
