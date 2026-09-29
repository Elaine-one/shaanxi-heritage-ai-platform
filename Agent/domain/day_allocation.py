"""按交通与体验负荷分日；不拥有地点查询、偏好选择或时间轴。"""
from dataclasses import dataclass


@dataclass(frozen=True)
class DayAllocationPolicy:
    activity_minutes: int
    flexible_minutes: int
    max_stops: int = 4

    @classmethod
    def from_requirements(cls, entries, *, max_stops=4):
        pace = entries.get("pace", {}).get("value", "balanced")
        interests = entries.get("interests", {}).get("value", [])
        # 平台排程参考，不是营业事实；美食偏好需要留出探索与用餐时间。
        return cls(
            activity_minutes={"relaxed": 420, "balanced": 540, "intensive": 600}.get(pace, 540),
            flexible_minutes=120 if "food" in interests else 60,
            max_stops=max_stops,
        )


def allocate_by_workload(ordered, travel_days, legs, visit_minutes, policy,
                         max_travel_minutes, cancel_check=None):
    """保留路线前缀，确保既有 legs 始终与停靠一一对应。

    未知交通仍保留供讨论，不把零代入负荷判定；该日会在时间轴和
    提交门被阻断。单段自身超限也不伪装成可行的多日行驶。
    返回顺延/未纳入索引，由调用方生成领域取舍说明。
    """
    days = [[] for _ in range(travel_days)]
    shifted, dropped = [], []
    day_index = kept = driving = activity = 0
    unknown = False
    for index, item in enumerate(ordered):
        if cancel_check:
            cancel_check()
        minutes = legs[index].duration_minutes if index < len(legs) else None
        visit = visit_minutes[index]
        occupied = bool(days[day_index])
        capacity_full = len(days[day_index]) >= policy.max_stops
        load_full = occupied and (
            unknown or minutes is None
            or driving + minutes > max_travel_minutes
            or activity + minutes + visit + policy.flexible_minutes > policy.activity_minutes
        )
        if capacity_full or load_full:
            if day_index + 1 == travel_days:
                # 只截尾，不跳过中间点后沿用错误的旧路线段。
                dropped.extend(range(index, len(ordered)))
                break
            day_index += 1
            driving = activity = 0
            unknown = False
            if load_full:
                shifted.append(index)
        days[day_index].append(item.stop)
        unknown = unknown or minutes is None
        if minutes is not None:
            driving += minutes
            activity += minutes
        activity += visit
        kept += 1
    return kept, days, shifted, dropped
