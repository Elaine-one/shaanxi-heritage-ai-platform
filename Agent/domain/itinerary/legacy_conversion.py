"""Explicit v9 candidate → v10 working snapshot conversion (C71 §4).

旧 v9 候选（C54/C69 的 ``items`` 形态）只在显式命令下转换；本模块是纯函数，
不写库、不覆盖旧行。转换只重建**可解释的结构**：

- 日程日/活动/地点/时刻/时长原样搬入统一活动；
- 相邻活动间的 v9 路段只有在两端活动明确对应时才变成交通活动，且只在
  路段携带真实 ``research_record_id`` 时绑定路线事实（不重新估算数值）；
- v9 的审批态、偏好层级、总体知悉与叙述不被追认成用户确认——转换后的
  每个活动来源如实标 ``legacy`` 并携带来源版本；
- 相邻地点改变却没有对应交通（或路段两端对不上）属于结构冲突：拒绝转换
  并指出具体位置，绝不自动补一条编造的交通或挪动活动。
"""
from __future__ import annotations

from Agent.core.contracts import ErrorCode
from Agent.domain.itinerary.activity_plan import Activity, ActivityPlan, Day, Place, Provenance
from Agent.domain.itinerary.travel_planning import (
    CandidateItinerary,
    ItineraryActivity,
    ItineraryLeg,
    candidate_from_payload,
)
from Agent.runtime import HarnessRuntimeError

#: v9 开放交通方式词表 → v10 封闭活动方式；未映射一律拒绝（不猜）。
_MODE_MAP = {
    "self_driving": "driving", "charter": "driving", "driving": "driving",
    "walking_transfer": "walking", "walking": "walking",
    "public_transport": "public_transit", "public_transit": "public_transit",
    "high_speed_rail": "rail", "rail": "rail", "train": "rail",
    "flight": "flight", "bicycling": "bicycling", "cycling": "bicycling",
}


def _refuse(message):
    raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR, message=message)


def _place(location_ref, fallback_text):
    name = (location_ref.name or location_ref.raw_text) if location_ref is not None else fallback_text
    name = (name or "").strip()
    if not name:
        return None
    return Place(place_id=name[:300], name=name[:300])


def _leg_map(itinerary: CandidateItinerary) -> dict[tuple[str, str], ItineraryLeg]:
    legs = {}
    for leg in itinerary.legs:
        if leg.from_activity_id and leg.to_activity_id:
            legs[(leg.from_activity_id, leg.to_activity_id)] = leg
    return legs


def _leg_activity(leg: ItineraryLeg, *, index: int, legacy_revision_id: str) -> Activity:
    mode = _MODE_MAP.get(leg.transport_mode)
    if mode is None:
        _refuse(f"路段交通方式无法映射到统一活动：{leg.transport_mode}")
    record_id = leg.research_record_id
    return Activity(
        activity_id=f"legacy-transport-{index}",
        kind="transport", title=f"前往 {leg.to_location.name or leg.to_location.raw_text}",
        origin=_place(leg.from_location, ""), destination=_place(leg.to_location, ""),
        mode=mode,
        route_record_id=record_id if record_id else None,
        observation_ids=(record_id,) if record_id else (),
        provenance=Provenance(source="legacy", legacy_revision_id=legacy_revision_id),
    )


def _activity(activity: ItineraryActivity, place, *, legacy_revision_id: str) -> Activity:
    return Activity(
        activity_id=activity.activity_id, kind=activity.kind, title=activity.title,
        description=(activity.visit_note or activity.description)[:1000],
        place=place, start_time=activity.start_time,
        duration_minutes=activity.duration_minutes,
        heritage_id=activity.heritage_id,
        observation_ids=tuple(activity.research_record_ids),
        provenance=Provenance(source="legacy", legacy_revision_id=legacy_revision_id),
    )


def convert_v9_payload(payload, *, requirements_version: int, legacy_revision_id: str) -> ActivityPlan:
    """v9 候选 payload → v10 ActivityPlan；不可解释时 fail-closed 拒绝。"""
    if not isinstance(payload, dict) or payload.get("version") != 9:
        _refuse("只有 v9 工作稿需要显式转换")
    itinerary = candidate_from_payload(payload)
    legs = _leg_map(itinerary)
    # v9 的首段（出发地 → 首个活动）没有 from_activity_id；统一活动要求
    # 起点明确，故按 to_activity_id 单独索引。缺这一段就是无法解释的出发。
    arrivals = {leg.to_activity_id: leg for leg in itinerary.legs
                if leg.to_activity_id and not leg.from_activity_id}
    transport_index = [0]
    days = []
    # 相邻活动跨日也构成"地点改变"：前一日末活动 → 次日首活动必须有对应
    # 路段，否则统一活动链会出现无法解释的瞬移。
    previous: ItineraryActivity | None = None
    previous_place = _place(itinerary.origin, "")
    for day in itinerary.days:
        items: list[Activity] = []
        for activity in day.items:
            place = _place(activity.location_ref, activity.location)
            leg = None
            if previous is not None:
                leg = legs.get((previous.activity_id, activity.activity_id))
            elif activity.activity_id in arrivals:
                leg = arrivals[activity.activity_id]
            if leg is not None:
                transport = _leg_activity(leg, index=transport_index[0],
                                          legacy_revision_id=legacy_revision_id)
                transport_index[0] += 1
                if previous_place is not None and transport.origin is not None \
                        and transport.origin.place_id != previous_place.place_id:
                    _refuse(f"第 {day.day_index} 天路段起点与前一活动落点不一致")
                if place is not None and transport.destination is not None \
                        and transport.destination.place_id != place.place_id:
                    _refuse(f"第 {day.day_index} 天路段终点与后一活动地点不一致")
                items.append(transport)
                previous_place = transport.destination
            elif previous_place is not None and place is not None \
                    and place.place_id != previous_place.place_id:
                _refuse(f"第 {day.day_index} 天相邻活动地点改变但缺少交通活动："
                        f"{previous.activity_id if previous else '出发地'} → {activity.activity_id}")
            items.append(_activity(activity, place, legacy_revision_id=legacy_revision_id))
            previous, previous_place = activity, place
        days.append(Day(day_index=day.day_index, plan_date=day.plan_date,
                        theme=day.theme, items=tuple(items)))
    # 返程：v9 的 return_journey/segments 是派生展示；转换时必须落成显式交通
    # 活动（否则统一活动里没有返程），且沿用路段自带的路线记录引用。
    returns = []
    if itinerary.return_journey is not None:
        returns.extend(segments_for_return(itinerary.return_journey))
    by_day: dict[int, list] = {}
    for day_index, leg in returns:
        by_day.setdefault(day_index, []).append(leg)
    if by_day:
        replaced = []
        for day in days:
            legs_for_day = by_day.get(day.day_index, ())
            activities = list(day.items)
            for leg in legs_for_day:
                activities.append(_leg_activity(leg, index=transport_index[0],
                                                legacy_revision_id=legacy_revision_id))
                transport_index[0] += 1
            replaced.append(Day(day_index=day.day_index, plan_date=day.plan_date,
                                theme=day.theme, items=tuple(activities)))
        days = replaced
    departure = _place(itinerary.origin, "")
    departure_date = next((day.plan_date for day in days if day.plan_date), None)
    try:
        return ActivityPlan(
            requirements_version=requirements_version,
            departure=departure,
            departure_date=departure_date,
            requested_days=None,
            round_trip_required=bool(itinerary.round_trip_required or by_day),
            days=tuple(days),
        )
    except ValueError as exc:
        _refuse(f"转换后结构校验未通过：{exc}")


def segments_for_return(return_journey):
    """把 ReturnJourney（含多段）展开为 (day_index, leg) 序列。"""
    pairs = [(return_journey.day_index, return_journey.leg)]
    for segment in getattr(return_journey, "segments", ()) or ():
        pairs.append((segment.day_index, segment.leg))
    return pairs
