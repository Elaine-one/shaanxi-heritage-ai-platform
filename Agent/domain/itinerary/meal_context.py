"""从计划时间轴确定用餐检索锚点；不推断用户实时位置。"""

from Agent.domain.itinerary.travel_planning import LocationPrecision


def meal_search_center(blocks, stops, meal_index):
    """只用餐前最近的明确到达/参观地点，不回退到另一站或城市质心。"""
    previous = next((
        block for block in reversed(blocks[:meal_index])
        if block.kind in {"travel", "visit"}
    ), None)
    if previous is None or previous.heritage_id is None:
        return None
    stop = next((stop for stop in stops
                 if stop.heritage_id == previous.heritage_id), None)
    if stop is None:
        return None
    location = stop.location
    if location.precision is not LocationPrecision.EXACT \
            or location.longitude is None or location.latitude is None:
        return None
    return location
