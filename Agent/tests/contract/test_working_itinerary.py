"""对话内排程工作稿：真实 runner/工具/循环，隔离存储与外部查询。"""
import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from Agent.tools.working_itinerary import build_working_itinerary_tool
from Agent.orchestration.travel_generation import TravelGenerationRunner
from Agent.domain.planning_draft.planning import FavoritePreference, PlanningDraft, PlanningRequirements, PlanningDraftStatus
from Agent.domain.itinerary.travel_planning import InformationStatus
from Agent.runtime.errors import HarnessRuntimeError
from Agent.runtime.tools import ToolExecutor
from Agent.tests.contract.test_travel_generation import (
    _make_draft, FakePlanningStore, FakePlanStore, FakePlanner, _resolved_resolution,
)
from Agent.tests.contract.test_return_planning import base
from Agent.runtime.model import ToolCallRequest


def tool_call(name, arguments):
    return ToolCallRequest(tool_call_id="working-call", name=name, arguments=arguments)


class VersionedStore(FakePlanningStore):
    def transition_status(self, draft_id, actor_user_id, *, expected_status, target_status,
                          expected_version=None):
        if expected_version is not None and self._draft.version != expected_version:
            return None
        return super().transition_status(draft_id, actor_user_id,
            expected_status=expected_status, target_status=target_status)


class WorkingPlanner(FakePlanner):
    async def plan_itinerary(self, draft, *, focus_ids=None, **kwargs):
        result = await super().plan_itinerary(draft, **kwargs)
        self.calls[-1]["focus_ids"] = focus_ids
        return result


def copy_draft(draft, **changes):
    values = {field: getattr(draft, field) for field in PlanningDraft.__slots__}
    values.update(changes)
    return PlanningDraft(**values)


def setup_work(status=PlanningDraftStatus.READY):
    draft = _make_draft(status=status)
    values = dict(draft.requirements.entries)
    values.update({"companion_count": {"value": 2, "source": "user_input"},
                   "budget_range": {"value": "暂不确定", "source": "user_input"}})
    draft = copy_draft(draft, requirements=PlanningRequirements(values))
    store, plans = VersionedStore(draft), FakePlanStore()
    itinerary = replace(base(), draft_id=draft.draft_id)
    planner = WorkingPlanner(itinerary)
    class Geocode:
        async def resolve_location(self, *args, **kwargs):
            return _resolved_resolution()
    class ForbiddenGuide:
        async def build(self, *args, **kwargs):
            pytest.fail("工作稿不能每次构建长篇报告")
    runner = TravelGenerationRunner(planning_store=store, plan_store=plans,
        planner=planner, geocoding=Geocode(), guide_builder=ForbiddenGuide())
    composition = SimpleNamespace(persistence=SimpleNamespace(planning_store=store, plan_store=plans),
                                  working_itinerary_runner=runner)
    tool = build_working_itinerary_tool(lambda: composition)
    return draft, store, plans, planner, tool


def call(tool, draft, **kwargs):
    return asyncio.run(tool.func(expected_version=draft.version, actor_user_id="u1",
        thread_id=draft.thread_id, run_id="chat-run", is_cancelled=lambda: False, **kwargs))


def test_chat_updates_actual_working_revision_without_report_or_new_run():
    draft, store, plans, planner, tool = setup_work()
    result = call(tool, draft)
    assert result["stage"] == "working_itinerary" and result["itinerary_ready"]
    assert not result["report_ready"]
    assert result["days"][0]["stops"] == ["场馆"]
    assert len(plans.added) == 1 and len(planner.calls) == 1
    assert store._draft.status is PlanningDraftStatus.CANDIDATE_READY
    assert plans.plans[0].committed_revision_id is None


def test_blocker_returns_to_model_instead_of_claiming_report_ready():
    draft, store, plans, planner, tool = setup_work()
    value = planner._itinerary
    planner._itinerary = replace(value, legs=(replace(value.legs[0], distance_km=None,
        duration_minutes=None, information_status=InformationStatus.UNAVAILABLE),))
    result = call(tool, draft)
    assert result["stage"] == "working_itinerary" and result["itinerary_ready"] is True
    assert not result["report_ready"]
    assert result["findings"]
    assert store._draft.status is PlanningDraftStatus.CANDIDATE_READY


def test_empty_itinerary_tells_the_model_it_is_not_ready():
    """空行程不得宣称就绪：``itinerary_ready`` 只表示交通质量门通过（B07-C49）。

    模型会照工具结果向用户复述状态。同一份结果里 ``days`` 为空而
    ``itinerary_ready`` 为真，就是用户可见的"一处说完整、一处说不完整"。
    """
    draft, store, plans, planner, tool = setup_work()
    planner._itinerary = replace(planner._itinerary, days=(), legs=())
    result = call(tool, draft)
    assert result["days"] == []
    assert result["itinerary_ready"] is False
    assert not result["report_ready"]


@pytest.mark.parametrize("status", [PlanningDraftStatus.APPROVED, PlanningDraftStatus.CONFIRMED])
def test_accepted_and_saved_work_not_implicitly_replaced(status):
    draft, _, plans, planner, tool = setup_work(status)
    with pytest.raises(HarnessRuntimeError):
        call(tool, draft)
    assert not plans.added and not planner.calls


def test_stale_version_has_zero_side_effects():
    draft, store, plans, planner, tool = setup_work()
    store._draft = copy_draft(draft, version=2)
    with pytest.raises(HarnessRuntimeError):
        call(tool, draft)
    assert not plans.added and not planner.calls and not store.transitions


def test_model_cannot_choose_another_users_thread():
    draft, store, plans, planner, tool = setup_work()
    executor = ToolExecutor([tool], default_timeout_seconds=120)
    result = asyncio.run(executor.execute_one(tool_call("refresh_working_itinerary", {
        "expected_version": 1, "actor_user_id": "u1", "thread_id": draft.thread_id,
        "run_id": "forged",
    }), actor_user_id="u2", thread_id="other-thread", run_id="actual",
        is_cancelled=lambda: False))
    assert not result.ok and not plans.added and not planner.calls


def test_cancellation_propagates_and_settles_working_status():
    draft, store, plans, planner, tool = setup_work()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(tool.func(expected_version=1, actor_user_id="u1", thread_id=draft.thread_id,
            run_id="chat", is_cancelled=lambda: True))
    assert store._draft.status is PlanningDraftStatus.CANCELLED and not plans.added


def test_missing_conditions_returns_question_target_without_generating():
    draft, store, plans, planner, tool = setup_work()
    store._draft = copy_draft(draft, requirements=PlanningRequirements({}),
                           status=PlanningDraftStatus.COLLECTING)
    result = call(tool, draft)
    assert result["stage"] == "collecting" and result["missing"]
    assert not plans.added and not planner.calls


def test_invalid_focus_cannot_remove_manual_mainline():
    draft, store, plans, planner, tool = setup_work()
    with pytest.raises(HarnessRuntimeError):
        call(tool, draft, focus_ids=["heritage-other"])
    assert not plans.added and not store.transitions


def test_repeat_recalculation_preserves_history():
    draft, store, plans, planner, tool = setup_work()
    call(tool, draft)
    second = call(tool, store._draft)
    assert len(plans.added) == 2 and plans.discards
    assert second["revision_id"] != plans.added[0].revision_id


def test_favorite_focus_subset_records_visible_omission():
    draft, store, plans, planner, tool = setup_work()
    def favorite(identity, name, position):
        return FavoritePreference(heritage_id=identity, name=name, category="传统技艺",
            region="陕西", image_ref=None, priority="favorites", position=position)
    store._draft = copy_draft(draft, manual_preferences=(), favorite_preferences=(
        favorite("heritage-1", "场馆", 0), favorite("heritage-2", "其他收藏", 1)))
    result = call(tool, store._draft, focus_ids=["heritage-1"])
    assert planner.calls[0]["focus_ids"] == ("heritage-1",)
    assert any("其他收藏" in note for note in result["tradeoffs"])


def test_model_loop_receives_diagnostic_and_can_recalculate_same_run():
    from Agent.runtime.loop import ControlledLoop
    from Agent.runtime.model import ModelResponse
    from Agent.runtime.events import RuntimeEventProjector
    from Agent.core.contracts import RuntimeLimitsConfig
    from Agent.tests.contract.test_guide_builder import limits
    from Agent.core.contracts.memory_impl import InMemoryRuntimeEventStore
    draft, store, plans, planner, tool = setup_work()
    good = planner._itinerary
    planner._itinerary = replace(good, legs=(replace(good.legs[0], distance_km=None,
        duration_minutes=None, information_status=InformationStatus.UNAVAILABLE),))
    class Model:
        calls = 0
        async def step(self, request):
            self.calls += 1
            if self.calls == 1:
                return ModelResponse(tool_calls=(tool_call("refresh_working_itinerary", {
                    "expected_version": draft.version}),))
            feedback = request.pending_tool_results[0]
            assert feedback.ok
            if self.calls == 2:
                assert feedback.content["stage"] == "working_itinerary"
                assert feedback.content["findings"]
                planner._itinerary = good  # 模拟助手依反馈查询修复事实。
                return ModelResponse(tool_calls=[tool_call("refresh_working_itinerary", {
                    "expected_version": feedback.content["version"]})])
            assert feedback.content["days"][0]["stops"] == ["场馆"]
            assert feedback.content["itinerary_ready"] and not feedback.content["report_ready"]
            return ModelResponse(content="工作稿已计算，可以继续讨论调整。", done=True)
    loop = ControlledLoop(model=Model(), executor=ToolExecutor([tool], default_timeout_seconds=120),
        projector=RuntimeEventProjector(InMemoryRuntimeEventStore()), limits=limits(),
        actor_user_id="u1", is_cancelled=lambda: False)
    result = asyncio.run(loop.run(run_id="chat", thread_id=draft.thread_id,
        user_input="先安排看看", allowed_tools=("refresh_working_itinerary",)))
    assert len(plans.added) == 2 and store._draft.status is PlanningDraftStatus.CANDIDATE_READY


def test_mysql_entry_cas_checks_version_under_lock_before_write():
    from unittest.mock import Mock
    from Agent.infrastructure.persistence.planning_store import MySqlPlanningDraftStore
    draft = _make_draft()
    store = MySqlPlanningDraftStore(Mock())
    store._fetch_draft = Mock(return_value=copy_draft(draft, version=2))
    cursor = Mock()
    result = store._transition_status_in(cursor, draft.draft_id, "u1",
        expected_status=PlanningDraftStatus.READY,
        target_status=PlanningDraftStatus.GENERATING, expected_version=1)
    assert result is None
    store._fetch_draft.assert_called_once_with(cursor, draft.draft_id, for_update=True)
    cursor.execute.assert_not_called()
