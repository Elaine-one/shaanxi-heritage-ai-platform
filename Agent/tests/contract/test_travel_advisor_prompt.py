"""Travel advice and flexible-day behavior; mock model, no external calls."""
import asyncio
import json
from dataclasses import replace

from Agent.runtime.planning_model import PlanningStateModel
from Agent.core.contracts import ContextOutput
from Agent.domain.itinerary.travel_planning import ItineraryDay, WeatherWindow, InformationStatus
from Agent.infrastructure.llm.itinerary_narrator import ModelItineraryNarrator
from Agent.runtime.model import ModelRequest, ModelResponse
from Agent.tests.contract.test_return_planning import base


def test_weather_consultation_gets_advisor_instruction_without_draft():
    requests = []
    class Model:
        async def step(self, request):
            requests.append(request)
            return ModelResponse(content="ok", done=True)
    wrapper = PlanningStateModel(Model(), lambda *args: "没有草稿，尚未记录行程")
    request = ModelRequest(run_id="r", thread_id="t", actor_user_id="u",
                           context=ContextOutput(thread_id="t", sections=[], total_tokens=0))
    asyncio.run(wrapper.step(request))
    text = requests[0].context.sections[0]["text"]
    assert "不需要开启规划" in text
    assert "天气查游览地点与对应行程日期" in text
    assert "可用工具不支持时坦诚说明" in text
    assert "没有草稿" in text
    assert not request.context.sections


def test_forecast_and_flexible_day_reach_guide_with_useful_advice():
    value = base()
    value = replace(value, days=value.days + (ItineraryDay(day_index=2, plan_date="2026-09-29"),),
        weather=(WeatherWindow(date_start="2026-09-29", date_end="2026-09-29", summary="有雨",
            information_status=InformationStatus.ESTIMATED, location_name="场馆区域"),))
    captured = []
    async def complete(prompt, *, system):
        captured.append(prompt)
        assert "有雨" in prompt and "可靠性：estimated" in prompt
        assert "无固定活动，允许休息" in prompt
        assert "不因留白强塞项目" in prompt
        return json.dumps({"overview": "保留舒适节奏", "days": [{"day_index": 2,
            "title": "雨天机动", "note": "有雨时可在上一停靠区域休息，或选择室内体验；无需固定打卡。"}],
            "stops": [], "unverified": []}, ensure_ascii=False)
    narration = asyncio.run(ModelItineraryNarrator(complete).narrate(value))
    assert narration is not None and "雨" in narration.days[0].note
    assert not value.days[1].stops and not value.days[1].blocks


def test_draft_instructions_are_state_specific_and_shorter():
    from Agent.domain.planning_draft.planning import _GUIDANCE_RULES
    assert len(_GUIDANCE_RULES) < 1300
    assert "不按天数凑项目" in _GUIDANCE_RULES
