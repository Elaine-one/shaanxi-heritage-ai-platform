from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from Agent.api_v1.planning_routes import _candidate_payload
from Agent.tools.working_draft import (
    build_edit_working_draft_tool, build_read_working_draft_tool,
)
from Agent.core.contracts import ErrorCode, RevisionStatus
from Agent.domain.plan_artifacts.plan import InMemoryPlanRepository
from Agent.domain.planning_draft.planning import (
    FavoritePreference, PlanningDraft, PlanningDraftStatus, PlanningRequirements,
    validate_status_transition,
)
from Agent.domain.itinerary.travel_planning import candidate_from_payload
from Agent.infrastructure.rendering.html_report_renderer import HtmlReportRenderer
from Agent.runtime.errors import HarnessRuntimeError
from Agent.runtime.tools import ToolCallRequest, ToolExecutor


ACTOR, THREAD, RUN = str(uuid4()), str(uuid4()), str(uuid4())


def _draft(status=PlanningDraftStatus.COLLECTING, version=1, manual=()):
    return PlanningDraft(
        draft_id=str(uuid4()), thread_id=THREAD, actor_user_id=ACTOR,
        status=status,
        requirements=PlanningRequirements().with_update(
            "departure_location", "西安", "user_input",
        ),
        manual_preferences=manual, favorite_preferences=(), version=version,
        created_at="2026-09-28T00:00:00+00:00", updated_at="2026-09-28T00:00:00+00:00",
    )


def _draft_copy(draft, *, status=None, version=None):
    return PlanningDraft(
        draft_id=draft.draft_id, thread_id=draft.thread_id,
        actor_user_id=draft.actor_user_id, status=status or draft.status,
        requirements=draft.requirements,
        manual_preferences=draft.manual_preferences,
        favorite_preferences=draft.favorite_preferences,
        version=draft.version + 1 if version is None else version,
        created_at=draft.created_at, updated_at=datetime.now(timezone.utc).isoformat(),
    )


class DraftStore:
    def __init__(self, draft):
        self.draft = draft

    def get_by_thread(self, thread_id, actor):
        if thread_id != self.draft.thread_id or actor != self.draft.actor_user_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN, message="无权访问该规划草稿",
            )
        return self.draft

    def transition_status(self, draft_id, actor, *, expected_status, target_status,
                          expected_version=None):
        current = self.draft
        if (draft_id != current.draft_id or actor != current.actor_user_id
                or current.status is not expected_status
                or (expected_version is not None and current.version != expected_version)):
            return None
        validate_status_transition(expected_status, target_status)
        self.draft = _draft_copy(current, status=target_status)
        return self.draft

    def update(self, draft, *, expected_version):
        if self.draft.version != expected_version:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.PLANNING_DRAFT_CONFLICT, message="stale draft",
            )
        self.draft = draft
        return draft


class ResearchStore:
    def __init__(self):
        self.rows = {}

    def record(self, *, thread_id, actor_user_id, run_id, tool_name, query, result):
        record_id = str(uuid4())
        self.rows[record_id] = dict(
            record_id=record_id, thread_id=thread_id, actor_user_id=actor_user_id,
            run_id=run_id, tool_name=tool_name, query=query, result=result,
            queried_at=datetime.now(timezone.utc).isoformat(),
        )
        return record_id

    def validate_ids(self, *, thread_id, actor_user_id, record_ids):
        for record_id in record_ids:
            row = self.rows.get(record_id)
            if not row or row["thread_id"] != thread_id or row["actor_user_id"] != actor_user_id:
                raise ValueError("unknown research record")

    def get_owned_record(self, *, thread_id, actor_user_id, record_id):
        row = self.rows.get(record_id)
        if row and row["thread_id"] == thread_id and row["actor_user_id"] == actor_user_id:
            return row
        return None


@dataclass
class Composition:
    persistence: object


@pytest.fixture
def composition():
    return Composition(SimpleNamespace(
        plan_store=InMemoryPlanRepository(),
        planning_store=DraftStore(_draft()),
        research_store=ResearchStore(),
    ))


def _executor(composition):
    resolver = lambda: composition
    return ToolExecutor([
        build_read_working_draft_tool(resolver),
        build_edit_working_draft_tool(resolver),
    ], default_timeout_seconds=3)


@pytest.mark.asyncio
async def test_blank_draft_edit_then_cross_run_read_and_report_projection(composition):
    executor = _executor(composition)
    empty = await executor.execute_one(ToolCallRequest(
        tool_call_id="read-1", name="read_working_draft", arguments={},
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False)
    assert empty.ok and empty.content["stage"] == "empty_working_draft"

    first = await executor.execute_one(ToolCallRequest(
        tool_call_id="add-1", name="edit_working_draft", arguments={
            "operation": "add", "day_index": 1, "expected_draft_version": 1,
            "kind": "dining", "title": "街区午餐", "location": "钟楼附近",
            "start_time": "12:00", "duration_minutes": 60,
        },
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False)
    assert first.ok, first.content
    revision_id = first.content["revision_id"]
    assert first.content["days"][0]["items"][0]["kind"] == "dining"

    second = await executor.execute_one(ToolCallRequest(
        tool_call_id="add-2", name="edit_working_draft", arguments={
            "operation": "add", "day_index": 2,
            "expected_revision_id": revision_id,
            "expected_draft_version": 2,
            "kind": "rest", "title": "休息时间", "duration_minutes": 45,
        },
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=str(uuid4()),
        is_cancelled=lambda: False)
    assert second.ok, second.content
    plan = composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR)[0]
    current = composition.persistence.plan_store.get_revision(plan.candidate_revision_id, ACTOR)
    itinerary = candidate_from_payload(current.payload)
    assert [len(day.items) for day in itinerary.days] == [1, 1]
    assert composition.persistence.planning_store.draft.status is PlanningDraftStatus.CANDIDATE_READY

    response = _candidate_payload(composition.persistence.planning_store.draft, plan, current, itinerary)
    assert response.days[0].items[0].title == "街区午餐"
    from Agent.domain.itinerary.travel_planning import ItineraryNarration, ItineraryRevision
    itinerary = replace(itinerary, narration=ItineraryNarration(overview="工作稿报告"))
    html = HtmlReportRenderer().render_preview(ItineraryRevision(
        revision_id=current.revision_id, itinerary_id=itinerary.itinerary_id,
        itinerary=itinerary, status=current.status,
    )).content
    assert "街区午餐" in html and "休息时间" in html


@pytest.mark.asyncio
async def test_local_update_keeps_other_day_and_version_conflict_is_reported(composition):
    executor = _executor(composition)
    add = await executor.execute_one(ToolCallRequest(
        tool_call_id="add", name="edit_working_draft", arguments={
            "operation": "add", "day_index": 1, "expected_draft_version": 1,
            "kind": "poi", "title": "博物馆", "location": "西安",
        },
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False)
    assert add.ok
    add2 = await executor.execute_one(ToolCallRequest(
        tool_call_id="add2", name="edit_working_draft", arguments={
            "operation": "add", "day_index": 2,
            "expected_revision_id": add.content["revision_id"],
            "expected_draft_version": 2,
            "kind": "rest", "title": "自由休息",
        },
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False)
    assert add2.ok
    item_id = add.content["activity_id"]
    update = await executor.execute_one(ToolCallRequest(
        tool_call_id="update", name="edit_working_draft", arguments={
            "operation": "update", "day_index": 1, "activity_id": item_id,
            "title": "西安博物馆", "expected_revision_id": add2.content["revision_id"],
            "expected_draft_version": 3,
        },
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False)
    assert update.ok
    stale = await executor.execute_one(ToolCallRequest(
        tool_call_id="stale", name="edit_working_draft", arguments={
            "operation": "remove", "day_index": 1, "activity_id": item_id,
            "expected_revision_id": add2.content["revision_id"],
            "expected_draft_version": 3,
        },
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False)
    assert not stale.ok
    assert "版本已变化" in stale.error_message
    plan = composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR)[0]
    latest = composition.persistence.plan_store.get_revision(plan.candidate_revision_id, ACTOR)
    itinerary = candidate_from_payload(latest.payload)
    assert itinerary.days[0].items[0].title == "西安博物馆"
    assert itinerary.days[1].items[0].title == "自由休息"


@pytest.mark.asyncio
async def test_route_fact_must_be_adjacent_and_can_be_reassociated_after_edit(composition):
    executor = _executor(composition)
    added = await executor.execute_one(ToolCallRequest(
        tool_call_id="add-route-target", name="edit_working_draft", arguments={
            "operation": "add", "day_index": 1, "expected_draft_version": 1,
            "kind": "poi", "title": "钟楼", "location": "钟楼附近",
        },
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False)
    assert added.ok

    def route_record(destination):
        return composition.persistence.research_store.record(
            thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
            tool_name="lookup_travel_route",
            query={"origin": "西安", "destination": destination,
                   "transport_mode": "self_driving"},
            result={"result": {
                "capability": {"state": "available"},
                "information_status": "estimated",
                "distance_km": 4.2, "duration_minutes": 18,
            }},
        )

    facts1 = route_record("钟楼附近")
    attach1 = await executor.execute_one(ToolCallRequest(
        tool_call_id="attach-route", name="edit_working_draft", arguments={
            "operation": "attach_route_fact", "day_index": 1,
            "to_activity_id": added.content["activity_id"],
            "research_record_id": facts1,
            "expected_revision_id": added.content["revision_id"],
            "expected_draft_version": 2,
        },
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False)
    assert attach1.ok, attach1.content
    plan = composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR)[0]
    revision = composition.persistence.plan_store.get_revision(plan.candidate_revision_id, ACTOR)
    assert len(candidate_from_payload(revision.payload).legs) == 1

    moved = await executor.execute_one(ToolCallRequest(
        tool_call_id="update-location", name="edit_working_draft", arguments={
            "operation": "update", "day_index": 1,
            "activity_id": added.content["activity_id"], "location": "新街区",
            "expected_revision_id": revision.revision_id,
            "expected_draft_version": 3,
        },
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False)
    assert moved.ok and moved.content["route_fact_feedback"]
    plan = composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR)[0]
    revision = composition.persistence.plan_store.get_revision(plan.candidate_revision_id, ACTOR)
    assert candidate_from_payload(revision.payload).legs == ()

    facts2 = route_record("新街区")
    reattach = await executor.execute_one(ToolCallRequest(
        tool_call_id="reattach-route", name="edit_working_draft", arguments={
            "operation": "attach_route_fact", "day_index": 1,
            "to_activity_id": added.content["activity_id"],
            "research_record_id": facts2,
            "expected_revision_id": revision.revision_id,
            "expected_draft_version": 4,
        },
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False)
    assert reattach.ok
    plan = composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR)[0]
    revision = composition.persistence.plan_store.get_revision(plan.candidate_revision_id, ACTOR)
    final = candidate_from_payload(revision.payload)
    assert len(final.legs) == 1 and final.legs[0].research_record_id == facts2


@pytest.mark.asyncio
async def test_cancel_and_wrong_owner_leave_blank_draft_unmodified(composition):
    executor = _executor(composition)
    call = ToolCallRequest(
        tool_call_id="cancel-add", name="edit_working_draft", arguments={
            "operation": "add", "day_index": 1, "expected_draft_version": 1,
            "kind": "rest", "title": "取消的编辑",
        },
    )
    cancelled = await executor.execute_one(
        call, actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: True,
    )
    assert not cancelled.ok and "已取消" in cancelled.error_message
    forbidden = await executor.execute_one(
        ToolCallRequest(tool_call_id="owner-read", name="read_working_draft", arguments={}),
        actor_user_id=str(uuid4()), thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False,
    )
    assert not forbidden.ok and "无权访问" in forbidden.error_message
    assert composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR) == []
    assert composition.persistence.planning_store.draft.version == 1


@pytest.mark.asyncio
async def test_user_selected_identity_is_protected_but_details_can_be_refined(composition):
    draft = composition.persistence.planning_store.draft
    selected = FavoritePreference(
        heritage_id="heritage-1", name="用户手选非遗", category="",
        region="陕西", image_ref=None, priority="manual", position=0,
    )
    composition.persistence.planning_store.draft = _draft_copy(draft)
    composition.persistence.planning_store.draft = PlanningDraft(
        draft_id=draft.draft_id, thread_id=draft.thread_id,
        actor_user_id=draft.actor_user_id, status=draft.status,
        requirements=draft.requirements, manual_preferences=(selected,),
        favorite_preferences=(), version=draft.version,
        created_at=draft.created_at, updated_at=draft.updated_at,
    )
    executor = _executor(composition)
    added = await executor.execute_one(ToolCallRequest(
        tool_call_id="selected-add", name="edit_working_draft", arguments={
            "operation": "add", "day_index": 1, "expected_draft_version": 1,
            "kind": "heritage", "title": "用户手选非遗", "heritage_id": "heritage-1",
        },
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False)
    assert added.ok
    refined = await executor.execute_one(ToolCallRequest(
        tool_call_id="selected-refine", name="edit_working_draft", arguments={
            "operation": "update", "day_index": 1,
            "activity_id": added.content["activity_id"], "expected_revision_id": added.content["revision_id"],
            "expected_draft_version": 2, "title": "优化后的展示名称", "location": "实际到访入口",
        },
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False)
    assert refined.ok
    changed_id = await executor.execute_one(ToolCallRequest(
        tool_call_id="selected-id-change", name="edit_working_draft", arguments={
            "operation": "update", "day_index": 1,
            "activity_id": added.content["activity_id"], "expected_revision_id": refined.content["revision_id"],
            "expected_draft_version": 3, "heritage_id": "heritage-2",
        },
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False)
    assert not changed_id.ok and "实体 ID 受保护" in changed_id.error_message


@pytest.mark.asyncio
async def test_edit_after_save_creates_candidate_based_on_saved_revision(composition):
    executor = _executor(composition)
    added = await executor.execute_one(ToolCallRequest(
        tool_call_id="draft-add", name="edit_working_draft", arguments={
            "operation": "add", "day_index": 1, "expected_draft_version": 1,
            "kind": "poi", "title": "旧路线景点",
        },
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False)
    plan_store = composition.persistence.plan_store
    plan = plan_store.list_plans_by_thread(THREAD, ACTOR)[0]
    plan_store.transition_status(plan.plan_id, added.content["revision_id"], RevisionStatus.PREVIEW, ACTOR)
    plan_store.transition_status(plan.plan_id, added.content["revision_id"], RevisionStatus.APPROVED, ACTOR)
    saved = plan_store.commit(plan.plan_id, added.content["revision_id"], None, ACTOR)
    saved_payload = saved.payload
    edited = await executor.execute_one(ToolCallRequest(
        tool_call_id="post-save-edit", name="edit_working_draft", arguments={
            "operation": "update", "day_index": 1,
            "activity_id": added.content["activity_id"], "expected_draft_version": 2,
            "title": "新候选景点",
        },
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False)
    assert edited.ok
    current_plan = plan_store.list_plans_by_thread(THREAD, ACTOR)[0]
    candidate = plan_store.get_revision(current_plan.candidate_revision_id, ACTOR)
    assert candidate.based_on_revision_id == saved.revision_id
    assert plan_store.get_revision(saved.revision_id, ACTOR).payload == saved_payload


@pytest.mark.asyncio
async def test_edit_discards_previous_revision_and_report_stays_unprepared(composition):
    """编辑后：旧候选落 DISCARDED，报告仍是"未准备"态。

    这条覆盖原先只挂在已删除的 ``edit_working_activity`` 用例上的两处守卫
    （``require_prepared_report`` 与 DISCARDED）——删除 C54 已取代的死代码时
    按后继工具 ``edit_working_draft`` 重写，避免覆盖真空。
    """
    from Agent.domain.plan_artifacts.report_workflow import require_prepared_report

    executor = _executor(composition)
    first = await executor.execute_one(ToolCallRequest(
        tool_call_id="add-first", name="edit_working_draft", arguments={
            "operation": "add", "day_index": 1, "expected_draft_version": 1,
            "kind": "poi", "title": "钟楼", "location": "钟楼附近",
        },
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN, is_cancelled=lambda: False)
    assert first.ok, first.content

    second = await executor.execute_one(ToolCallRequest(
        tool_call_id="add-second", name="edit_working_draft", arguments={
            "operation": "add", "day_index": 1, "expected_draft_version": 2,
            "expected_revision_id": first.content["revision_id"],
            "kind": "rest", "title": "休息", "location": "钟楼附近",
        },
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN, is_cancelled=lambda: False)
    assert second.ok, second.content

    plan_store = composition.persistence.plan_store
    plan = plan_store.list_plans_by_thread(THREAD, ACTOR)[0]
    current = plan_store.get_revision(plan.candidate_revision_id, ACTOR)
    updated = candidate_from_payload(current.payload)
    assert updated.narration is None
    with pytest.raises(HarnessRuntimeError):
        require_prepared_report(updated)
    assert plan_store.get_revision(
        first.content["revision_id"], ACTOR).status is RevisionStatus.DISCARDED



@pytest.mark.parametrize("operation", [
    "add", "update", "remove", "reorder", "move", "attach_route_fact",
])
@pytest.mark.asyncio
async def test_missing_day_index_is_rejected_at_the_boundary(composition, operation):
    """``day_index`` 必须在**执行器边界**被拒，而不是深层报错。

    真机教训（2026-10-04）：schema 的 ``required`` 只有 operation 与
    expected_draft_version，而实现要求 add/update/remove/reorder/move/
    attach_route_fact 都有目标日——模型严格按 schema 调用（不传 day_index），
    于是**必然被实现拒绝**，在真实对话里连续失败并触发重试。

    「说明书的承诺集合必须与实现的接受集合同源推导」：这里钉住 schema
    声明的必填集合确实覆盖了实现的真实要求。
    """
    executor = _executor(composition)
    result = await executor.execute_one(ToolCallRequest(
        tool_call_id=f"no-day-{operation}", name="edit_working_draft",
        arguments={"operation": operation, "expected_draft_version": 1},
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False)
    assert result.ok is False, f"{operation} 缺 day_index 竟被接受"
    assert result.error_code is ErrorCode.VALIDATION_ERROR
