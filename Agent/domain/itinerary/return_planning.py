"""直接返程查询与时间轴装配；真实休息点/顺路停靠留给后续讨论。"""
from dataclasses import replace

from uuid import NAMESPACE_URL, uuid5

from Agent.domain.itinerary.travel_load import MAX_TRAVEL_MINUTES_PER_DAY
from Agent.domain.itinerary.travel_planning import (
    InformationStatus, ItineraryActivity, ItineraryLeg, ItineraryPendingItem,
    ReturnJourney,
)


async def query_return_leg(provider, departure, origin, mode, cancel_check=None):
    if cancel_check:
        cancel_check()
    summary = None
    if provider is not None:
        try:
            summary = await provider.get_route(departure, [origin], transport_mode=mode)
        except Exception:
            pass
    if cancel_check:
        cancel_check()
    usable = summary is not None and summary.capability.is_usable
    return ItineraryLeg(
        from_location=departure, to_location=origin, transport_mode=mode,
        distance_km=summary.distance_km if usable else None,
        duration_minutes=summary.duration_minutes if usable else None,
        information_status=summary.information_status if usable else InformationStatus.UNAVAILABLE,
        source="route_provider" if provider is not None else "",
    )


def needs_return_day(daily_stops, legs, leg):
    # Day grouping belongs to the model/user's editable work draft. This
    # compatibility query no longer silently allocates an extra day by a cap.
    return False


def attach_return(itinerary, leg, *, start_minutes=None):
    """Attach measured return facts and a clearly suggested transport item."""
    days = list(itinerary.days)
    day = days[-1]
    pending = list(itinerary.pending_items)
    minutes = leg.duration_minutes
    if (minutes is None or leg.distance_km is None
            or leg.information_status not in (InformationStatus.CONFIRMED, InformationStatus.ESTIMATED)):
        pending.append(ItineraryPendingItem(kind="provider_unavailable", reason="返程缺少可靠距离或时长，请重试交通查询"))
    elif (len(days) == 1
          and sum(item.duration_minutes or 0 for item in itinerary.legs) + minutes
          > MAX_TRAVEL_MINUTES_PER_DAY):
        # Soft repair feedback only: preserve the draft and actual route facts;
        # never reject or redistribute a model/user-authored schedule here.
        pending.append(ItineraryPendingItem(
            kind="other", reason="返程与当日交通负荷尚未协调，请模型或用户调整安排",
        ))
    start = (f"{start_minutes // 60:02d}:{start_minutes % 60:02d}"
             if start_minutes is not None else None)
    item = ItineraryActivity(
        activity_id=str(uuid5(NAMESPACE_URL, f"{itinerary.itinerary_id}:return:{day.day_index}")), kind="transport",
        title="前往 " + itinerary.origin.name + "（返程）",
        location=itinerary.origin.name,
        information_status=leg.information_status,
        start_time=start, duration_minutes=minutes,
        source="provider" if leg.source else "planner",
    )
    days[-1] = replace(day, items=day.items + (item,),
                       theme=day.theme or "直接返程")
    return replace(itinerary, days=tuple(days), round_trip_required=True,
                   return_journey=ReturnJourney(day_index=day.day_index, leg=leg),
                   pending_items=tuple(pending),
                   assumptions=itinerary.assumptions + ("行程天数包含直接返程；未编造沿途休息或住宿落点",))


async def attach_supported_return(itinerary, direct_leg, routes, poi,
                                  cancel_check=None, *, return_start_minutes=None):
    """Attach the actual direct route without auto-inserting lodging or days.

    POI/route providers remain available as explicit read tools. The planner no
    longer applies a fixed daily-load threshold to invent a rest-day placement.
    """
    if cancel_check:
        cancel_check()
    return attach_return(itinerary, direct_leg, start_minutes=return_start_minutes)
