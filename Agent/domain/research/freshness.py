# -*- coding: utf-8 -*-
"""研究记录新鲜度判据（领域层；摘要与记录读取共用一个实现）。

天气/路线/公交/步行骑行等记录是"查询时点的测量"，不是长期事实：旧预报、
旧路况、旧运营班次不能当最新事实复用。本模块按工具类别给出单一 TTL 判据，
基于记录 ``queried_at``（UTC ISO）计算新鲜度；**不删除记录、不把旧记录
直接判假**，只输出"需重查"提示，让模型知道这条记录不能当最新事实使用。

- TTL 常量只在此处定义；摘要与 ``read_thread_research`` 投影都必须经
  :func:`record_freshness` 取值，防止多处口径漂移；
- 时区缺失按 UTC 解释（存储口径为 ``utc_now().isoformat()``）；
- 时间戳缺失/解析失败/明显异常（晚于当前时间）按 ``unknown`` 保守处理，
  不抛异常、不武断标过期；
- 其余工具类别（图谱/知识库/网页线索/技能等）不标过期：它们不是时效
  测量，"旧"不等于"错"。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Mapping

__all__ = ["record_freshness", "record_is_stale", "FRESHNESS_TTL_HOURS"]

#: 易变记录的默认新鲜窗口（小时），按工具类别：
#: - 天气预报变化最快（provider 每日多次更新）→ 24h；
#: - 路线/公交/步行/骑行距离与可达性受路况、运营调整影响 → 7 天。
#: 新增易变工具类别时在此登记，读取面自动获得同一口径。
FRESHNESS_TTL_HOURS: dict[str, int] = {
    "lookup_travel_weather": 24,
    "lookup_travel_route": 24 * 7,
    "lookup_travel_transit": 24 * 7,
    "amap_maps_direction_walking": 24 * 7,
    "amap_maps_direction_bicycling": 24 * 7,
}

_UNKNOWN_NOTE = "查询时间缺失或无法解析，无法判断新鲜度；涉及时效的结论需重新查询核实。"


def _parse_queried_at(raw) -> datetime | None:
    """queried_at（UTC ISO 文本）→ aware UTC datetime；缺失/非法返回 None。"""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def record_is_stale(row) -> bool:
    """仅排除已知超期的测量，旧资料缺少时间戳时沿用原核验流程。"""
    return (record_freshness(row) or {}).get("state") == "stale"


def record_freshness(row, *, now: datetime | None = None) -> dict | None:
    """单条研究记录的新鲜度元数据；不适用 TTL 类别时返回 None。

    输出形如 ``{"state": "stale", "age_hours": 30.5, "ttl_hours": 24,
    "note": "..."}``；``state`` 取 ``fresh``/``stale``/``unknown``，
    时间不可判定时省略 ``age_hours``。调用方可传 ``now`` 注入当前时间
    （测试/回放用）；缺省取当前 UTC 时间。
    """
    tool = ""
    if isinstance(row, Mapping):
        tool = str(row.get("source") or row.get("tool_name") or "")
    ttl_hours = FRESHNESS_TTL_HOURS.get(tool)
    if ttl_hours is None:
        return None
    queried = _parse_queried_at(row.get("queried_at") if isinstance(row, Mapping) else None)
    if queried is None:
        return {"state": "unknown", "ttl_hours": ttl_hours, "note": _UNKNOWN_NOTE}
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    elapsed = (current - queried).total_seconds() / 3600.0
    if elapsed < -1.0:
        # 时间戳明显晚于当前时间（时钟偏移/脏数据）：不武断判定新鲜与否。
        return {"state": "unknown", "ttl_hours": ttl_hours,
                "note": "查询时间异常（晚于当前时间），无法判断新鲜度；涉及时效的结论需重新查询核实。"}
    age_hours = max(round(elapsed, 1), 0.0)
    if elapsed <= ttl_hours:
        return {"state": "fresh", "age_hours": age_hours, "ttl_hours": ttl_hours,
                "note": f"记录仍在 {ttl_hours} 小时新鲜窗口内。"}
    return {"state": "stale", "age_hours": age_hours, "ttl_hours": ttl_hours,
            "note": (f"记录已约 {age_hours:g} 小时、超过 {ttl_hours} 小时新鲜窗口；"
                     "天气/路况等可能已变化，不能当最新事实使用，涉及时效需重新查询。")}
