"""Focused regressions for multi-day draft coverage and atomic edits."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from test_working_draft import (
    ACTOR, RUN, THREAD, Composition, DraftStore, ResearchStore, _draft, _executor,
)
from Agent.domain.plan_artifacts.plan import InMemoryPlanRepository
from Agent.domain.planning_draft.planning import FavoritePreference
from Agent.runtime.tools import ToolCallRequest


def _copy_draft(draft, **changes):
    values = {name: getattr(draft, name) for name in draft.__slots__}
    values.update(changes)
    return type(draft)(**values)


@pytest.fixture
def composition():
    draft_store = DraftStore(_draft())
    return Composition(SimpleNamespace(
        plan_store=InMemoryPlanRepository(requirements_reader=draft_store.get_by_thread), planning_store=draft_store,
        research_store=ResearchStore(),
    ))


@pytest.mark.asyncio
async def test_add_many_edits_multiple_days_in_one_revision_and_reports_missing_days(composition):
    draft = composition.persistence.planning_store.draft
    composition.persistence.planning_store.draft = _copy_draft(
        draft, requirements=draft.requirements.with_update("travel_days", 4, "user_input"),
    )
    result = await _executor(composition).execute_one(ToolCallRequest(
        tool_call_id="batch", name="edit_working_draft", arguments={
            # day_index 是 schema 顶层必填（执行器边界校验，真机教训见
            # test_working_draft.py 的边界守卫）；add_many 实际按每条
            # activities 自带的 day_index 落日，这个顶层值被忽略。
            "operation": "add_many", "expected_draft_version": 1, "day_index": 1,
            "activities": [
                {"day_index": 2, "kind": "dining", "title": "午餐", "place": {"place_id": "西安", "name": "西安"}},
                {"day_index": 4, "kind": "rest", "title": "休息日"},
            ],
        },
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False)

    assert result.ok, result.error_message
    assert result.content["requested_days"] == [1, 2, 3, 4]
    assert result.content["planned_day_indices"] == [2, 4]
    assert result.content["missing_day_indices"] == [1, 3]
    assert len(result.content["activity_ids"]) == 2
    assert result.content["working_revision_id"]


@pytest.mark.asyncio
async def test_favorite_heritage_can_be_added_without_fabricated_query_record(composition):
    draft = composition.persistence.planning_store.draft
    favorite = FavoritePreference(
        heritage_id="heritage-999", name="收藏非遗", category="craft",
        region="陕西", image_ref=None, priority="favorites", position=0,
    )
    composition.persistence.planning_store.draft = _copy_draft(
        draft, favorite_preferences=(favorite,),
    )
    result = await _executor(composition).execute_one(ToolCallRequest(
        tool_call_id="favorite", name="edit_working_draft", arguments={
            "operation": "add", "day_index": 1, "expected_draft_version": 1,
            "kind": "heritage", "title": "收藏非遗", "heritage_id": "heritage-999",
        },
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False)

    assert result.ok, result.error_message
    item = result.content["days"][0]["items"][0]
    assert item["heritage_id"] == "heritage-999"
    assert item["provenance"]["source"] == "model"
