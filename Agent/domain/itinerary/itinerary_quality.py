"""Advisory route findings and structural fact validation for itinerary items."""

from math import isfinite

from Agent.core.contracts import ErrorCode
from Agent.core.contracts import HarnessRuntimeError
from Agent.domain.itinerary.travel_planning import InformationStatus


def _name(item):
    return item.location_ref.name if item.location_ref else (item.location or item.title)


def transport_quality_blockers(itinerary) -> tuple[str, ...]:
    """Return repairable route findings for model/user feedback, never hard gates.

    Activity count, spacing, modeled duration and day density are planning choices.
    Only route facts already present are inspected for whether they still match
    the ordered items; missing routes remain findings, not blockers.
    """
    ordered = [item for day in itinerary.days for item in day.items
               if item.kind != "transport" and item.location_ref is not None]
    by_id = {item.activity_id: item for item in ordered}
    adjacent = {(None, ordered[0].activity_id)} if ordered else set()
    adjacent.update((a.activity_id, b.activity_id) for a, b in zip(ordered, ordered[1:]))
    legs = {(leg.from_activity_id, leg.to_activity_id): leg for leg in itinerary.legs
            if leg.to_activity_id is not None}
    findings = []
    for pair in adjacent:
        leg = legs.get(pair)
        if leg is None:
            findings.append("关键交通段缺少可靠的距离或时长")
        elif (leg.information_status not in (InformationStatus.CONFIRMED, InformationStatus.ESTIMATED)
              or leg.distance_km is None or leg.duration_minutes is None):
            findings.append("关键交通段缺少可靠的距离或时长")
    for (source_id, destination_id), leg in legs.items():
        destination = by_id.get(destination_id)
        source_name = itinerary.origin.name if source_id is None else (
            _name(by_id[source_id]) if source_id in by_id else None
        )
        if ((source_id, destination_id) not in adjacent or destination is None
                or source_name != leg.from_location.name
                or _name(destination) != leg.to_location.name):
            findings.append("已有路线事实与当前活动顺序或地点不一致")
    if itinerary.round_trip_required and itinerary.return_journey is None:
        findings.append("往返交通尚待查询与关联")
    elif itinerary.return_journey is not None:
        return_leg = itinerary.return_journey.leg
        last = ordered[-1] if ordered else None
        return_day = itinerary.return_journey.day_index
        if (last is None or return_leg.from_location.name != last.location_ref.name
                or return_leg.to_location.name != itinerary.origin.name
                or not itinerary.days or return_day != itinerary.days[-1].day_index):
            findings.append("返程路线与当前工作稿不一致")
        elif (return_leg.distance_km is None or return_leg.duration_minutes is None
              or return_leg.information_status not in (
                  InformationStatus.CONFIRMED, InformationStatus.ESTIMATED)):
            findings.append("返程缺少可靠路线事实")
    return tuple(dict.fromkeys(findings))


#: 可由"继续查询"修复的路线缺口：它们只作 findings 交回模型/用户，
#: 不构成硬门，也不得据此拒绝接受或制作报告。
REPAIRABLE_ROUTE_FINDINGS = (
    "路线段尚未查询或关联", "关键交通段缺少可靠的距离或时长",
    "往返交通尚待查询与关联", "返程缺少可靠路线事实",
)


def _has_invalid_route_numbers(itinerary) -> bool:
    """是否存在非有限或负数的路线数值（结构性问题，非可修复缺口）。"""
    return any(
        (leg.distance_km is not None and (not isfinite(leg.distance_km) or leg.distance_km < 0))
        or (leg.duration_minutes is not None
            and (not isfinite(leg.duration_minutes) or leg.duration_minutes < 0))
        for leg in (*itinerary.legs,
                    *((itinerary.return_journey.leg,) if itinerary.return_journey else ()))
    )


def transport_gate_findings(itinerary) -> tuple[str, ...]:
    """硬门 findings：**已有**事实自相矛盾（不包含可修复的缺失缺口）。

    与 :func:`transport_quality_blockers` 的差别是只保留已有事实的矛盾——
    缺失/未查询一律不进本函数，只有已存在却不匹配当前工作稿的路线事实才算。
    """
    return tuple(item for item in transport_quality_blockers(itinerary)
                 if item not in REPAIRABLE_ROUTE_FINDINGS)


def transport_gate_clear(itinerary) -> bool:
    """行程是否通过交通质量门（即 ``itinerary_ready`` 的判定口径）。

    门 = 有有效行程日 ∧ 无结构性矛盾 ∧ 无数值非法。可修复的距离/时长/开放
    信息缺口**不**计入门（见 ``REPAIRABLE_ROUTE_FINDINGS``）。判据与接受门
    （``adjudicate_accept``）同源，避免工具对模型的宣称与真实接受门漂移。
    """
    return (bool(itinerary.days)
            and not transport_gate_findings(itinerary)
            and not _has_invalid_route_numbers(itinerary))


def require_transport_complete(itinerary) -> None:
    """Reject malformed or inconsistent *present* route facts only.

    Missing facts and scheduling quality are deliberately non-blocking; callers
    can surface :func:`transport_quality_blockers` as an actionable finding.
    """
    stale = transport_gate_findings(itinerary)
    # Missing route data is repairable and therefore never a storage/accept gate.
    if stale or _has_invalid_route_numbers(itinerary):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR,
            message="已有路线事实与当前工作稿不一致，请查询并重新关联",
            details={"findings": list(stale)},
        )
