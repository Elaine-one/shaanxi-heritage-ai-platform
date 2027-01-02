"""单日、定序、整数分钟的时间约束。只计算输入所支持的结论。"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Slot:
    minutes: int
    earliest: int = 0
    finish_by: int = 1440
    gap_before: int = 0
    preferred: int | None = None
    fixed: int | None = None


def clock(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def solve(slots: list[Slot]) -> dict:
    """前后传播给出精确可行区间，按改动项数、位移分钟数、起点序列择优。

    每项最晚起点也受下一项及其缓冲限制。区间内单个起点可达，
    不同项的余量不能相加。无解时返回首次失败的约束链。
    """
    if not 1 <= len(slots) <= 100:
        raise ValueError("需提供 1 至 100 项")
    lower, upper = [], []
    end = anchor = 0
    for i, s in enumerate(slots):
        if not (0 <= s.minutes <= 1440 and 0 <= s.gap_before <= 1440
                and 0 <= s.earliest < 1440 and 0 <= s.finish_by <= 1440
                and all(t is None or 0 <= t < 1440 for t in (s.fixed, s.preferred))):
            raise ValueError("时间或时长越界")
        floor = max(s.earliest, s.fixed or 0)
        ready = end + s.gap_before
        if floor >= ready:
            anchor = i
        start = max(ready, floor)
        limit = min(s.finish_by - s.minutes, s.fixed if s.fixed is not None else 1439)
        if start > limit:
            return {"feasible": False, "conflict": {
                "from_item": anchor + 1, "to_item": i + 1,
                "earliest_start_minute": start, "latest_start_minute": limit,
                "shortfall_minutes": start - limit,
            }}
        lower.append(start)
        upper.append(limit)
        end = start + s.minutes
    for i in range(len(slots) - 2, -1, -1):
        upper[i] = min(upper[i], upper[i + 1] - slots[i + 1].gap_before - slots[i].minutes)

    starts = (_least_change(slots, lower, upper)
              if any(s.preferred is not None for s in slots) else lower)
    timeline = []
    for i, t in enumerate(starts):
        row = {"item": i + 1, "start": clock(t), "end": clock(t + slots[i].minutes),
               "earliest": clock(lower[i]), "latest": clock(upper[i])}
        if i:
            gap = t - starts[i - 1] - slots[i - 1].minutes
            row.update(gap_minutes=gap, required_gap=slots[i].gap_before,
                       free_minutes=gap - slots[i].gap_before)
        timeline.append(row)
    return {"feasible": True, "timeline": timeline}


def _least_change(slots, lower, upper):
    # 后缀最优值只依赖此项最早可用时刻。倒序扫描维护后缀最小值，
    # 平局时取较早时刻。单项移位代价至多 1439，故权重大于总位移。
    weight = 1440 * len(slots)
    choices = []
    costs = [0] * 1441
    for i in reversed(range(len(slots))):
        item = slots[i]
        offset = item.minutes + (slots[i + 1].gap_before if i + 1 < len(slots) else 0)
        values = [0] * (upper[i] + 1)
        chosen = [0] * len(values)
        best = None
        for t in range(upper[i], lower[i] - 1, -1):
            cost = costs[t + offset]
            if item.preferred is not None and t != item.preferred:
                cost += weight + abs(item.preferred - t)
            if best is None or cost <= best:
                best, pick = cost, t
            values[t], chosen[t] = best, pick
        # 上一项可能在本项窗口打开之前很早就结束，仍须计入本项代价。
        values[:lower[i]] = [best] * lower[i]
        choices.append(chosen)
        costs = values
    end = 0
    starts = []
    for i, item in enumerate(slots):
        start = choices.pop()[max(lower[i], end + item.gap_before)]
        starts.append(start)
        end = start + item.minutes
    return starts
