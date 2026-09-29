"""分段返程的提交校验；不查询数据，不装配日程。"""
from math import isfinite

from Agent.domain.travel_load import MAX_TRAVEL_MINUTES_PER_DAY, daily_travel_minutes
from Agent.domain.travel_planning import InformationStatus, LocationSource, LocationPrecision


def _clock(value):
    return int(value[:2]) * 60 + int(value[3:])


def segmented_return_problems(itinerary):
    journey = itinerary.return_journey
    segments = journey.segments
    problems = []
    days = {day.day_index: day for day in itinerary.days}
    totals = dict(zip(days, daily_travel_minutes([day.stops for day in itinerary.days], itinerary.legs)))
    visits = [day.day_index for day in itinerary.days if day.stops]
    indices = [segment.day_index for segment in segments]
    if (len(segments) != 2 or indices != list(range(indices[0], indices[0] + len(indices)))
            or indices[-1] != journey.day_index or journey.day_index != itinerary.days[-1].day_index
            or indices[0] <= max(visits, default=0)):
        problems.append("返程分段日期与到访日程不一致")
    previous = journey.leg.from_location
    for index, segment in enumerate(segments):
        leg = segment.leg
        final = index == len(segments) - 1
        if leg.from_location != previous:
            problems.append("返程分段交通链不连续")
        previous = leg.to_location
        if not final and (previous.source is not LocationSource.PROVIDER
                          or previous.precision is not LocationPrecision.EXACT
                          or previous.longitude is None):
            problems.append("返程休息落点缺少真实地点依据")
        if (leg.distance_km is None or leg.duration_minutes is None
                or not isfinite(leg.distance_km) or not isfinite(leg.duration_minutes)
                or leg.duration_minutes <= 0
                or leg.information_status not in (InformationStatus.CONFIRMED, InformationStatus.ESTIMATED)):
            problems.append("返程分段缺少可靠距离或时长")
            continue
        if totals[segment.day_index] + leg.duration_minutes > MAX_TRAVEL_MINUTES_PER_DAY:
            problems.append("返程日交通负荷超过排程上限")
        day = days[segment.day_index]
        label = "前往 " + leg.to_location.name + ("（返程）" if final else "（返程中途休息）")
        travels = [block for block in day.blocks if block.kind == "travel"]
        if (len(travels) != 1 or travels[0].label != label
                or travels[0].duration_minutes != leg.duration_minutes
                or travels[0].distance_km != leg.distance_km
                or _clock(travels[0].end_time) - _clock(travels[0].start_time) != leg.duration_minutes):
            problems.append("返程分段尚未落实到每日时间轴")
        if not final and not any(
            block.kind == "rest" and leg.to_location.name in block.label
            and block.duration_minutes > 0
            and _clock(block.end_time) - _clock(block.start_time) == block.duration_minutes
            and travels and block.start_time >= travels[0].end_time
            for block in day.blocks
        ):
            problems.append("返程中途休息安排未落实")
    if previous != itinerary.origin:
        problems.append("返程分段终点不是出发地")
    if (journey.leg.distance_km is not None
            and all(s.leg.distance_km is not None for s in segments)
            and sum(s.leg.distance_km for s in segments) > journey.leg.distance_km * 1.3):
        problems.append("返程住宿落点绕行超过合理范围")
    if any(day.stops for day in itinerary.days if day.day_index > journey.day_index):
        problems.append("返程日期早于后续到访")
    return problems
