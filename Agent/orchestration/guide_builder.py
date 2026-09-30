"""攻略构建阶段：复用受控模型/工具循环，不拥有 Run 或保存事务。"""
from Agent.core.contracts import EventType, ToolDescriptor, utc_now
from Agent.infrastructure.llm.itinerary_narrator import ModelItineraryNarrator
from Agent.domain.itinerary.travel_planning import provider_unavailable_error
from Agent.runtime.tools import AsyncTool
from Agent.runtime.loop.controlled_model_stage import complete_model_stage
from Agent.tools.travel_read_tools import build_travel_read_tools


class _ProgressProjection:
    """内部 JSON 增量不进入聊天；工具执行投影为真实、安全的阶段进度。"""
    def __init__(self, emit):
        self._emit = emit

    def emit(self, *, type, payload=None, **kwargs):
        if type == EventType.TOOL_CALL and (payload or {}).get("name") == "lookup_guide_places":
            self._emit("正在查询攻略所需的地点资料", {})
        elif type == EventType.TOOL_RESULT:
            self._emit("地点查询已返回，正在完善攻略", {})


class GuideBuilder:
    """每次构建创建独立循环，查询范围绑定当前行程，不接受模型自报坐标。"""
    def __init__(self, *, model, limits, poi=None, travel=None):
        self._model, self._limits, self._poi = model, limits, poi
        self._read_tools = build_travel_read_tools(travel).tools

    async def build(self, itinerary, *, requirements, run_id, thread_id,
                    actor_user_id, emit, is_cancelled, conversation_context="", context_tools=()):
        async def lookup_guide_places(day_index, category):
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
                result = await self._poi.search_around(
                    anchor,
                    keywords="餐饮" if category == "food" else "住宿",
                    radius_meters=3000, limit=3,
                )
            except Exception:
                # 执行器的失败回填不能带厂商异常正文、URL 或密钥。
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
            name="lookup_guide_places",
            description="按行程日查询沿线餐饮或住宿候选，留白日可参考上一停靠区域；建议不修改路线、不代表预订。",
            input_schema={"type": "object", "properties": {
                "day_index": {"type": "integer"},
                "category": {"type": "string", "enum": ["food", "lodging"]}},
                "required": ["day_index", "category"], "additionalProperties": False},
            timeout_seconds=self._limits.tool_timeout_seconds, idempotent=True,
        )
        tools = [AsyncTool(descriptor, lookup_guide_places)] if self._poi is not None else []
        tools.extend(self._read_tools)
        tools.extend(context_tools)
        async def complete(prompt, *, system=""):
            return await complete_model_stage(
                model=self._model, limits=self._limits, system=system,
                prompt=prompt + conversation_context,
                stage="guide_build", run_id=run_id, thread_id=thread_id,
                actor_user_id=actor_user_id, is_cancelled=is_cancelled,
                tools=tools, projector=_ProgressProjection(emit),
            )

        return await ModelItineraryNarrator(complete).narrate(itinerary, requirements=requirements)
