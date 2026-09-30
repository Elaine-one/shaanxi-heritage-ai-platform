"""每日交通负荷规则：规划与提交共享，不拥有 provider 或业务状态。"""

MAX_TRAVEL_MINUTES_PER_DAY = 480


def daily_travel_minutes(daily_stops, legs):
    """按逐站交通链分配各日时长；未知值不估算，完整性由交通门校验。"""
    cursor = 0
    totals = []
    for stops in daily_stops:
        day_legs = legs[cursor:cursor + len(stops)]
        totals.append(sum(leg.duration_minutes or 0 for leg in day_legs))
        cursor += len(stops)
    return tuple(totals)


def travel_load_problems(daily_stops, legs):
    return tuple(
        f"第 {index + 1} 天交通时长约 {minutes} 分钟，超过当前每日"
        f" {MAX_TRAVEL_MINUTES_PER_DAY} 分钟的排程上限；请拆分长途、"
        "调整天数或交通方案后重新规划"
        for index, minutes in enumerate(daily_travel_minutes(daily_stops, legs))
        if minutes > MAX_TRAVEL_MINUTES_PER_DAY
    )
