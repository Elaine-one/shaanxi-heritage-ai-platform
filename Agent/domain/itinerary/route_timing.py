"""路线证据耗时与日程时间的一致性校验。

工作稿保存与报告事实构建共用同一判定：绑定路线的估算耗时应作为该段
交通的有效时长；若活动自身声明的时长与路线不符，或按路线耗时推算的
到达时刻与后续有时刻的活动重叠，都必须作为结构化问题暴露，而不是
只依赖活动自己的 ``duration_minutes``。
"""
from __future__ import annotations

from typing import Mapping

from .activity_plan import ActivityPlan, REQUIRED_ROUTE_MEASUREMENT_MODES


def _hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _duration_minutes(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < 0:
        return None
    return int(round(number))


def route_schedule_issues(plan: ActivityPlan,
                          route_durations: Mapping[str, object] | None) -> list[dict]:
    """返回路线耗时与活动时长/后续日程不一致的结构化问题。

    ``route_durations`` 只应包含已经通过来源/端点/方式校验的路线记录；
    记录失效或不可用时不会进入该映射，由调用方按“路线未核实”另行处理，
    不会在这里被当成有效耗时。
    """
    durations: dict[str, int] = {}
    for key, value in (route_durations or {}).items():
        if not isinstance(key, str) or not key:
            continue
        minutes = _duration_minutes(value)
        if minutes is not None:
            durations[key] = minutes
    issues: list[dict] = []
    for day in plan.days:
        items = list(day.items)
        for index, item in enumerate(items):
            if (item.kind != "transport" or not item.route_record_id
                    or item.mode not in REQUIRED_ROUTE_MEASUREMENT_MODES):
                continue
            duration = durations.get(item.route_record_id)
            if duration is None:
                continue
            base = {
                "day_index": day.day_index,
                "day": day.day_index,
                "activity_id": item.activity_id,
                "title": item.title,
                "route_record_id": item.route_record_id,
                "route_duration_minutes": duration,
            }
            if (item.duration_minutes is not None
                    and int(item.duration_minutes) != duration):
                issues.append({
                    **base,
                    "kind": "route_duration_mismatch",
                    "activity_duration_minutes": int(item.duration_minutes),
                    "message": (
                        f"第 {day.day_index} 天「{item.title}」填写时长 "
                        f"{int(item.duration_minutes)} 分钟，与绑定路线估算 "
                        f"{duration} 分钟不一致；请统一为路线耗时（或清除活动时长），"
                        "再核对后续活动时间"),
                })
            if item.start_minute is None:
                continue
            arrival = item.start_minute + duration
            if arrival >= 1440:
                issues.append({
                    **base,
                    "kind": "route_time_overflow",
                    "departure": item.start_time,
                    "estimated_arrival": _hhmm(arrival),
                    "message": (
                        f"第 {day.day_index} 天「{item.title}」{item.start_time} 出发，"
                        f"按绑定路线 {duration} 分钟将到达或跨过午夜，请调整出发时间或拆分行程"),
                })
                continue
            next_item = next(
                (row for row in items[index + 1:] if row.start_minute is not None),
                None)
            if next_item is not None and next_item.start_minute < arrival:
                arrival_text = _hhmm(arrival)
                issues.append({
                    **base,
                    "kind": "route_time_conflict",
                    "departure": item.start_time,
                    "estimated_arrival": arrival_text,
                    "next_activity_id": next_item.activity_id,
                    "next_title": next_item.title,
                    "next_start": next_item.start_time,
                    "suggested_next_start": arrival_text,
                    "message": (
                        f"第 {day.day_index} 天「{item.title}」{item.start_time} 出发，"
                        f"按绑定路线约 {duration} 分钟预计 {arrival_text} 到达，"
                        f"与下一项「{next_item.title}」{next_item.start_time} 开始冲突；"
                        f"请把下一项调到 {arrival_text} 或之后，或提前出发/调整行程"),
                })
    return issues
