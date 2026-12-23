"""Travel advice and flexible-day behavior; mock model, no external calls."""
import asyncio
import json
from dataclasses import replace

from Agent.runtime.session.planning_model import PlanningStateModel
from Agent.core.contracts import ContextOutput
from Agent.domain.itinerary.travel_planning import WeatherWindow, InformationStatus
from Agent.runtime.models.model import ModelRequest, ModelResponse
from Agent.domain.planning_draft.planning import (
    PlanningDraft, PlanningDraftStatus, PlanningRequirements, compute_readiness,
)
from Agent.domain.planning_draft.planning import UserFavoriteEntry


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
    # system 提示分三段（静态核/日期 reminder/guidance reminder），
    # 断言取全量 system 正文（分段是缓存计费形态，不改变可见性）。
    def _source_value(section):
        source = section.get("source")
        return str(getattr(source, "value", source))

    text = "\n".join(str(section.get("text") or "")
                     for section in requests[0].context.sections
                     if _source_value(section) == "system_instruction")
    assert "ask_user" in text
    assert "天气查游览地点与对应行程日期" in text
    assert "不得虚构未调用过的工具结果" in text
    assert "没有草稿" in text
    assert not request.context.sections




def test_draft_instructions_are_state_specific_and_shorter():
    """工作流 SOP 已移交技能；domain 只留状态事实与 UI 事实。

 原断言检查 _GUIDANCE_RULES（草稿协作约定）的长度与内容——该常量已删除，
 其内容迁入 travel-planning 技能。此处改为断言 domain 引导文本**不含**
 工作流 SOP（防止 SOP 长回 domain），且技能里**含有**该 SOP（单一来源）。
 """
    from Agent.domain.planning_draft.planning import render_planning_guidance
    from Agent.prompts.skill_loader import FileSystemSkillLoader

    draft = PlanningDraft(
        draft_id="draft-1", thread_id="t1", actor_user_id="u1",
        status=PlanningDraftStatus.COLLECTING,
        requirements=PlanningRequirements({}),
        manual_preferences=(),
        favorite_preferences=(UserFavoriteEntry(
            heritage_id="heritage-1", name="安塞腰鼓", category="传统舞蹈",
            region="延安", image_ref=None, is_public=True,
        ),),
        version=1, created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
    )
    text = render_planning_guidance(draft, compute_readiness(draft))
    # domain 不再包含工作流 SOP
    assert "不按天数凑项目" not in text
    assert "update_draft 一次记录" not in text
    # 技能里包含该 SOP（单一来源）
    skill = FileSystemSkillLoader().load("travel-planning")
    assert "不按天数平均分配项目" in skill.body
