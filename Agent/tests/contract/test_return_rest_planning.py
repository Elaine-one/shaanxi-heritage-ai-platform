"""真实分段语义用合成 POI/路线验证，无数据库或外部请求。"""
import asyncio
from dataclasses import replace

import pytest

from Agent.domain.itinerary.return_planning import attach_supported_return
from Agent.domain.itinerary.itinerary_quality import require_transport_complete
from Agent.domain.itinerary.travel_planning import (
    ItineraryDay, PoiHit, PoiDetail, PoiSearchResult, LocationSource,
    CapabilityState, CapabilityStatus, InformationStatus, RouteSummary,
    candidate_to_payload, candidate_from_payload,
)
from Agent.runtime import HarnessRuntimeError
from test_return_planning import base, return_leg


CAPABILITY = CapabilityStatus(state=CapabilityState.AVAILABLE, provider="fake")


class Poi:
    def __init__(self, *, coords=True, fail=False):
        self.coords, self.fail = coords, fail
        self.centers, self.details = [], []

    async def search_around(self, center, **kwargs):
        self.centers.append(center)
        assert kwargs == {"keywords": "住宿", "radius_meters": 50000, "limit": 3}
        if self.fail:
            raise RuntimeError("sensitive upstream failure")
        return PoiSearchResult(capability=CAPABILITY, hits=(PoiHit(poi_id="hotel-1", name="住宿候选"),))

    async def get_poi_detail(self, poi_id):
        self.details.append(poi_id)
        return PoiDetail(capability=CAPABILITY, hit=PoiHit(
            poi_id=poi_id, name="真实测试旅馆", address="测试路", admin_region="测试地区",
            longitude="108.6" if self.coords else None,
            latitude="34" if self.coords else None,
        ))


class Routes:
    def __init__(self, *, minutes=300, distance=400, fail=False):
        self.minutes, self.distance, self.fail = minutes, distance, fail
        self.calls = []

    async def get_route(self, origin, stops, *, transport_mode):
        self.calls.append((origin, stops[0], transport_mode))
        if self.fail:
            raise RuntimeError("private provider error")
        return RouteSummary(
            capability=CAPABILITY, transport_mode=transport_mode,
            distance_km=self.distance, duration_minutes=self.minutes,
            information_status=InformationStatus.ESTIMATED,
        )


def fixture():
    value = base()
    value = replace(value, days=(value.days[0], ItineraryDay(day_index=2, plan_date="2026-09-29"),
                                ItineraryDay(day_index=3, plan_date="2026-09-30")))
    direct = replace(return_leg(value, 600), distance_km=900)
    return value, direct


def build(**kwargs):
    value, direct = fixture()
    return asyncio.run(attach_supported_return(value, direct, **kwargs))


def test_return_attachment_preserves_model_days_and_does_not_invent_lodging():
    poi, routes = Poi(), Routes()
    result = build(routes=routes, poi=poi)
    require_transport_complete(result)
    assert len(result.days) == 3
    assert result.return_journey.segments == ()
    assert result.return_journey.day_index == result.days[-1].day_index
    assert result.days[-1].items[-1].kind == "transport"
    assert result.days[-1].items[-1].title.endswith("（返程）")
    assert not poi.centers and not poi.details and not routes.calls
    assert result.all_legs[-1].to_location == result.origin
    assert candidate_from_payload(candidate_to_payload(result)) == result


@pytest.mark.parametrize("field", ["distance_km", "duration_minutes"])
def test_missing_return_measurement_is_visible_and_repairable(field):
    from Agent.domain.itinerary.itinerary_quality import transport_quality_blockers
    value, direct = fixture()
    result = asyncio.run(attach_supported_return(
        value, replace(direct, **{field: None}), Routes(), Poi()))
    assert result.return_journey is not None
    assert any("返程缺少可靠" in item for item in transport_quality_blockers(result))
    # 缺失事实是对话中的可修复提示，不是接受/保存的硬异常。
    require_transport_complete(result)
    assert "sensitive" not in str(candidate_to_payload(result))
    assert "private" not in str(candidate_to_payload(result))


def test_two_occupied_days_do_not_get_overwritten_or_extended():
    value, direct = fixture()
    value = replace(value, days=(value.days[0], replace(value.days[0], day_index=2)))
    poi = Poi()
    result = asyncio.run(attach_supported_return(value, direct, Routes(), poi))
    assert len(result.days) == 2
    assert tuple(item for item in result.days[1].items if item.kind != "transport") == value.days[1].items
    assert not poi.centers and not result.return_journey.segments
    assert result.days[-1].items[-1].kind == "transport"


def test_cancel_after_search_does_not_continue_to_details_or_routes():
    poi, routes = Poi(), Routes()
    def cancel():
        raise asyncio.CancelledError()
    value, direct = fixture()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(attach_supported_return(value, direct, routes, poi, cancel))
    assert not poi.details and not routes.calls


@pytest.mark.parametrize("defect", ["day", "endpoint"])
def test_inconsistent_direct_return_is_rejected_as_stale_fact(defect):
    result = build(routes=Routes(), poi=Poi())
    journey = result.return_journey
    leg = journey.leg
    if defect == "day":
        journey = replace(journey, day_index=journey.day_index - 1)
    else:
        leg = replace(leg, to_location=leg.from_location)
        journey = replace(journey, leg=leg)
    with pytest.raises(HarnessRuntimeError):
        require_transport_complete(replace(result, return_journey=journey))


def test_current_payload_round_trip_has_direct_return_and_no_legacy_shape():
    from Agent.domain.itinerary.return_planning import attach_return
    value = base()
    result = attach_return(value, return_leg(value))
    payload = candidate_to_payload(result)
    assert payload["version"] == 10
    assert payload["return_journey"]["segments"] == []
    assert candidate_from_payload(payload) == result


def test_api_and_report_show_direct_return_without_invented_rest_segments():
    from Agent.api_v1.planning_routes import _candidate_payload
    from Agent.infrastructure.rendering.html_report_renderer import HtmlReportRenderer
    from Agent.domain.itinerary.travel_planning import ItineraryRevision
    from Agent.core.contracts import RevisionStatus
    from types import SimpleNamespace
    result = build(routes=Routes(), poi=Poi())
    from Agent.domain.planning_draft.planning import PlanningDraftStatus
    draft = SimpleNamespace(draft_id="00000000-0000-0000-0000-000000000001", thread_id="thread",
                            status=PlanningDraftStatus.CANDIDATE_READY)
    revision = SimpleNamespace(revision_id="rev", status=RevisionStatus.CANDIDATE)
    response = _candidate_payload(draft, SimpleNamespace(plan_id="plan"), revision, result)
    assert response.return_journey.segments == []
    assert response.findings == []
    content = HtmlReportRenderer().render(ItineraryRevision(
        revision_id="rev", itinerary_id=result.itinerary_id, itinerary=result,
        status=RevisionStatus.COMMITTED,
    )).content
    assert "（返程）" in content
    assert "真实测试旅馆" not in content and "休息与住宿准备" not in content
