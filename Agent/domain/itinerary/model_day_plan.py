"""模型分日建议的结构校验；不决定每天放几个项目，不接触模型 SDK。"""
from dataclasses import dataclass
import re

from Agent.domain.itinerary.return_planning import query_return_leg
from Agent.domain.itinerary.travel_load import daily_travel_minutes, MAX_TRAVEL_MINUTES_PER_DAY
from Agent.domain.itinerary.travel_planning import ItineraryPendingItem
from Agent.core.contracts import ErrorCode
from Agent.core.contracts import HarnessRuntimeError


@dataclass(frozen=True)
class ModelDay:
    stop_ids: tuple[str, ...]
    start_minutes: int
    theme: str
    visit_minutes: dict[str, int]
    meal_note: str = ""


def parse_day_plan(payload, *, allowed_ids, day_count) -> tuple[ModelDay, ...]:
    """集合守卫只防伪造/遗漏，不做密度、分组或顺序决策。"""
    if not isinstance(payload, dict) or set(payload) != {"days"}:
        raise ValueError("输出须为仅含 days 的 JSON 对象")
    days = payload["days"]
    if not isinstance(days, list) or len(days) != day_count:
        raise ValueError("days 长度必须与包含往返的总天数一致")
    result, seen = [], []
    for day in days:
        # meal_note（E1）是唯一可选键：当日餐饮安排/建议，只能来自模型对
        # nearby_food 事实的选择或条件化建议——呈现层按"未核实"标注。
        if not isinstance(day, dict) or set(day) - {"meal_note"} != {"stop_ids", "start_time", "theme", "visit_minutes"}:
            raise ValueError("每日须含 stop_ids/start_time/theme/visit_minutes（meal_note 可选）")
        ids, start, theme, visits = (day[key] for key in
                                     ("stop_ids", "start_time", "theme", "visit_minutes"))
        if not isinstance(ids, list) or any(not isinstance(value, str) for value in ids):
            raise ValueError("stop_ids 必须为项目 ID 数组")
        if not isinstance(start, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", start):
            raise ValueError("start_time 必须为当日 HH:MM")
        if not isinstance(theme, str) or not theme.strip() or len(theme) > 1200:
            raise ValueError("每日须有简明安排说明，不能以空白占位")
        if not isinstance(visits, dict) or set(visits) != set(ids):
            raise ValueError("visit_minutes 须对应当天所有项目")
        if any(isinstance(value, bool) or not isinstance(value, int) or not 0 < value < 1440
               for value in visits.values()):
            raise ValueError("体验时长须为当日有效的正整数分钟")
        meal_note = day.get("meal_note", "")
        if not isinstance(meal_note, str) or len(meal_note) > 200:
            raise ValueError("meal_note 须为不超过 200 字的字符串")
        hour, minute = map(int, start.split(":"))
        result.append(ModelDay(tuple(ids), hour * 60 + minute, theme.strip(), dict(visits),
                               meal_note.strip()))
        seen.extend(ids)
    if len(seen) != len(set(seen)) or set(seen) != set(allowed_ids):
        raise ValueError("须保留给定项目各一次，不得伪造、重复或静默遗漏")
    return tuple(result)


async def arrange_model_days(callback, *, draft, origin, ordered, legs, facts,
                             day_count, mode, routes, build_legs, visit_minutes,
                             cancel_check, initial_pending=(), poi_lookup=None):
    """模型编排 → 实际测距 → 一次反馈修订；不退回配额或前缀截断。

    ``poi_lookup``（E1 事实前供给）：async callable ``(LocationRef) ->
    序列[str]``——按停靠点检索周边餐饮候选的**服务**；检索失败降级为空
    列表（与 C37 同纪律：不阻塞、不生成待确认项）。用不用候选、当天
    午餐怎么安排是模型的决策（``meal_note``），产出呈现层标"未核实"。
    """
    lookup = {item.stop.heritage_id: item for item in ordered}
    return_leg = await query_return_leg(routes, ordered[-1].stop.location, origin, mode, cancel_check)
    feedback = []
    pending = list(initial_pending)
    nearby_food: dict[str, list] = {}
    if poi_lookup is not None:
        for item in ordered:
            if cancel_check:
                cancel_check()
            try:
                nearby_food[item.stop.heritage_id] = [
                    str(name) for name in await poi_lookup(item.stop.location) if str(name).strip()
                ]
            except Exception:
                # 事实供给失败降级为空：分日本身不依赖餐饮候选（不阻塞）。
                nearby_food[item.stop.heritage_id] = []
    for attempt in range(2):
        if cancel_check:
            cancel_check()
        context = {
            "requirements": {key: dict(value) for key, value in draft.requirements.entries.items()},
            "day_count": day_count, "transport_mode": mode,
            "origin": {"name": origin.name, "longitude": origin.longitude, "latitude": origin.latitude},
            "stops": [{"heritage_id": item.stop.heritage_id,
                       "name": item.stop.location.name, "region": item.stop.location.admin_region,
                       "longitude": item.stop.location.longitude, "latitude": item.stop.location.latitude,
                       "reference_visit_minutes": visit_minutes(facts.get(item.stop.heritage_id)),
                       "nearby_food": nearby_food.get(item.stop.heritage_id, [])}
                      for item in ordered],
            "route_reference": [{"from": leg.from_location.name, "to": leg.to_location.name,
                                 "distance_km": leg.distance_km, "duration_minutes": leg.duration_minutes}
                                for leg in legs],
            "return_reference": {"from": ordered[-1].stop.location.name,
                                 "duration_minutes": getattr(return_leg, "duration_minutes", None)},
            "feedback": feedback,
        }
        model_days = await callback(context)
        # 即使 callback 不是标准应用服务，也不能跳过授权集合守卫。
        model_days = parse_day_plan({"days": [
            {"stop_ids": list(day.stop_ids),
             "start_time": f"{day.start_minutes // 60:02d}:{day.start_minutes % 60:02d}",
             "theme": day.theme, "visit_minutes": day.visit_minutes,
             **({"meal_note": day.meal_note} if day.meal_note else {})}
            for day in model_days
        ]}, allowed_ids=lookup, day_count=day_count)
        daily = [[lookup[value].stop for value in day.stop_ids] for day in model_days]
        new_order = [lookup[value] for day in model_days for value in day.stop_ids]
        if [item.stop.heritage_id for item in new_order] != [item.stop.heritage_id for item in ordered]:
            legs, pending = await build_legs(origin, new_order, mode, cancel_check)
            return_leg = await query_return_leg(routes, new_order[-1].stop.location, origin, mode, cancel_check)
        ordered = new_order
        loads = daily_travel_minutes(daily, legs)
        feedback = []
        for index, (day, load) in enumerate(zip(model_days, loads)):
            returning = getattr(return_leg, "duration_minutes", None) if index == day_count - 1 else 0
            if load + (returning or 0) > MAX_TRAVEL_MINUTES_PER_DAY:
                prefix = "返程与当日交通负荷" if returning else "当日交通负荷"
                feedback.append(
                    f"{prefix}约{load + (returning or 0)}分钟，请重新分组或调整出发安排"
                )
            end = day.start_minutes + load + sum(day.visit_minutes.values()) + (returning or 0)
            if day.stop_ids and day.start_minutes < 870 and end >= 720:
                end += 60  # 时间轴含参考午餐，不是密度规则。
            if end >= 1440:
                feedback.append(f"第{index + 1}天体验与交通跨越午夜，请调整分组或出发时刻")
        if not feedback or attempt == 1:
            if any("午夜" in problem for problem in feedback):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message="每日安排仍跨越午夜，请继续讨论节奏或调整交通，原版本已保留",
                )
            pending.extend(
                ItineraryPendingItem(kind="other", reason=problem)
                for problem in feedback
            )
            return model_days, ordered, daily, legs, return_leg, pending
