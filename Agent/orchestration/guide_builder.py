"""攻略构建阶段：复用受控模型/工具循环，不拥有 Run 或保存事务。

``lookup_day_nearby_places`` 工具已迁至 ``Agent/tools/guide_tools.py``（F5）：
工具实装应在 ``tools/``，不应在编排层内联定义。
"""
from Agent.core.contracts import EventType
from Agent.infrastructure.llm.itinerary_narrator import ModelItineraryNarrator
from Agent.runtime.loop.controlled_model_stage import complete_model_stage
from Agent.tools.travel_read_tools import build_travel_read_tools
from Agent.tools.guide_tools import build_lookup_day_nearby_places_tool


class _ProgressProjection:
    """内部 JSON 增量不进入聊天；工具执行投影为真实、安全的阶段进度。"""
    def __init__(self, emit):
        self._emit = emit

    def emit(self, *, type, payload=None, **kwargs):
        if type == EventType.TOOL_CALL and (payload or {}).get("name") == "lookup_day_nearby_places":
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
        # lookup_day_nearby_places 工具已迁至 Agent/tools/guide_tools.py（F5）
        guide_tool = None
        if self._poi is not None:
            base_tool = build_lookup_day_nearby_places_tool(self._poi)
            # 包装：注入 itinerary 闭包（工具签名要求 day_index, category, itinerary）
            async def lookup_day_nearby_places(day_index, category):
                return await base_tool.func(day_index, category, itinerary)
            from Agent.runtime.tools import AsyncTool
            guide_tool = AsyncTool(base_tool.descriptor, lookup_day_nearby_places)
        tools = [guide_tool] if guide_tool is not None else []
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
