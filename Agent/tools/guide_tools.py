# -*- coding: utf-8 -*-
"""攻略构建专用工具：按行程日查询沿线餐饮或住宿候选。

从 orchestration/guide_builder.py 迁入（F5）：工具实装应在 ``Agent/tools/``，
不应在编排层内联定义。锚点回退逻辑（当日最后条目 → 返程段 → 前一日最后条目）
是确定性逻辑，保留在工具内。
"""

from __future__ import annotations

from typing import Any

from Agent.core.contracts import ToolDescriptor, utc_now
from Agent.domain.itinerary.travel_planning import provider_unavailable_error
from Agent.runtime.tools import AsyncTool

__all__ = ["LOOKUP_DAY_NEARBY_PLACES", "build_lookup_day_nearby_places_tool"]

LOOKUP_DAY_NEARBY_PLACES = "lookup_day_nearby_places"


def build_lookup_day_nearby_places_tool(poi: Any) -> AsyncTool:
    """构造 ``lookup_day_nearby_places`` 工具（注入 POI provider）。

    ``poi`` 需实现 ``search_around(anchor, keywords, radius_meters, limit)``。
    """

    async def lookup_day_nearby_places(day_index, category, itinerary):
        if isinstance(day_index, bool) or not isinstance(day_index, int):
            raise ValueError("行程日必须为整数")
        if category not in ("food", "lodging"):
            raise ValueError("仅支持餐饮或住宿查询")
        day = next((d for d in itinerary.days if d.day_index == day_index), None)
        located = [item.location_ref for item in day.items
                   if item.location_ref is not None] if day is not None else []
        anchor = located[-1] if located else None
        if anchor is None and itinerary.return_journey:
            anchor = next((s.leg.to_location for s in itinerary.return_journey.segments
                           if s.day_index == day_index), None)
            if (anchor is None and not itinerary.return_journey.segments
                    and itinerary.return_journey.day_index == day_index):
                anchor = itinerary.return_journey.leg.to_location
        inferred_anchor = False
        if day is not None and anchor is None:
            previous = [d for d in itinerary.days if d.day_index < day_index
                        and any(item.location_ref for item in d.items)]
            if previous:
                anchor = [item.location_ref for item in previous[-1].items
                          if item.location_ref][-1]
                inferred_anchor = True
        if day is None or anchor is None:
            return {"status": "no_anchor", "places": []}
        try:
            result = await poi.search_around(
                anchor,
                keywords="餐饮" if category == "food" else "住宿",
                radius_meters=3000, limit=3,
            )
        except Exception:
            raise provider_unavailable_error(details={"capability": "poi"}) from None
        return {"status": "available" if result.capability.is_usable else "unavailable",
                "source": "map_poi", "queried_at": utc_now().isoformat(),
                "day_index": day_index, "category": category,
                "anchor": anchor.name,
                "anchor_basis": ("上一停靠区域参考，未确认驻留或住宿" if inferred_anchor
                                 else "已有行程地点"),
                "limitations": "仅地点检索；未核实营业、价格、预约或空房；不属于新增停靠",
                "places": [{"name": h.name, "address": h.address} for h in result.hits[:3]]}

    descriptor = ToolDescriptor(
        name=LOOKUP_DAY_NEARBY_PLACES,
        description=(
            "按**行程日**查询该日沿线餐饮或住宿候选（锚点自动取当日最后停靠，"
            "留白日回退到上一停靠区域）。与 lookup_travel_places 的分工：本工具用于"
            "「我知道要查哪一天」，lookup_travel_places 用于「我知道要查什么关键词」。"
            "建议不修改路线、不代表预订。"
        ),
        input_schema={"type": "object", "properties": {
            "day_index": {"type": "integer"},
            "category": {"type": "string", "enum": ["food", "lodging"]}},
            "required": ["day_index", "category"], "additionalProperties": False},
        timeout_seconds=10, idempotent=True,
    )
    return AsyncTool(descriptor, lookup_day_nearby_places)
