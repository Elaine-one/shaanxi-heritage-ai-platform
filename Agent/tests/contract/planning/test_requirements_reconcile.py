# -*- coding: utf-8 -*-
"""需求增量更新后的影响分类、工作稿同步与报告交付闭环。"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from test_working_draft import (
    ACTOR, THREAD, Composition, DraftStore, ResearchStore, _draft,
    _shrunk_days_composition, saved, submit,
)
from Agent.core.contracts import ErrorCode
from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.itinerary.working_plan import working_snapshot, working_view
from Agent.domain.plan_artifacts.plan import InMemoryPlanRepository
from Agent.domain.planning_draft.planning import TravelPlanningCoordinator
from Agent.domain.planning_draft.requirements_impact import requirement_changes
from Agent.orchestration.requirements_reconcile import reconcile_working_plan
from Agent.runtime.execution.errors import HarnessRuntimeError
from Agent.tools.agent_tools import (
    build_start_planning_tool, build_update_draft_tool,
)


@pytest.fixture
def composition():
    draft_store = DraftStore(_draft())
    return Composition(SimpleNamespace(
        plan_store=InMemoryPlanRepository(
            requirements_reader=draft_store.get_by_thread),
        planning_store=draft_store,
        research_store=ResearchStore(),
    ))


def _tool_store(store):
    """DraftStore 补齐 update_draft 使用的 get(draft_id, actor) 入口。"""
    def get(draft_id, actor):
        if store.draft.draft_id != draft_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.PLANNING_DRAFT_NOT_FOUND,
                message=f"规划草稿不存在: {draft_id}")
        if store.draft.actor_user_id != actor:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN, message="无权访问该规划草稿")
        return store.draft
    store.get = get

    def create_or_get(draft, actor):
        if store.draft.thread_id != draft.thread_id or store.draft.actor_user_id != actor:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN, message="无权访问该规划草稿")
        return store.draft, False
    store.create_or_get = create_or_get
    return store


def _apply_requirements(draft, updates):
    return TravelPlanningCoordinator.apply_updates(draft, updates)


async def _save_one_day(composition):
    accepted = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [{"kind": "rest", "title": "午间休息"}]},
    ])
    assert accepted.ok, accepted.error_message
    return accepted


def test_requirement_impact_classifies_soft_structural_and_source_only():
    base = _draft()
    soft = _apply_requirements(base, [{
        "field": "budget_range", "value": "1万元", "source": "user_input"}])
    soft_impact = requirement_changes(base, soft)
    assert soft_impact["changed_fields"] == ["budget_range"]
    assert soft_impact["soft_review_fields"] == ["budget_range"]
    assert soft_impact["structural_review_fields"] == []
    assert soft_impact["auto_synced_fields"] == []
    assert soft_impact["requires_itinerary_review"] is True

    structural = _apply_requirements(base, [{
        "field": "travel_days", "value": 2, "source": "user_input"}])
    review_impact = requirement_changes(base, structural)
    assert review_impact["review_fields"] == ["travel_days"]
    assert review_impact["structural_review_fields"] == ["travel_days"]
    assert review_impact["requires_itinerary_review"] is True

    source_only = type(base)(
        **{**{name: getattr(base, name) for name in base.__slots__},
           "requirements": base.requirements.with_update(
               "departure_location", "西安", "choice_card")})
    source_impact = requirement_changes(base, source_only)
    assert source_impact["changed_fields"] == []
    assert source_impact["source_only_fields"] == ["departure_location"]
    assert source_impact["requires_itinerary_review"] is False

    # 等值表达（1万元 / 10000）只是表示变化，不算行程约束变化。
    first = _apply_requirements(base, [{
        "field": "budget_range", "value": "1万元", "source": "user_input"}])
    same = _apply_requirements(first, [{
        "field": "budget_range", "value": "10000", "source": "user_input"}])
    equivalent = requirement_changes(first, same)
    assert equivalent["changed_fields"] == []
    assert equivalent["source_only_fields"] == ["budget_range"]
    assert equivalent["requires_itinerary_review"] is False


def test_budget_equivalence_distinguishes_qualifiers():
    from Agent.domain.planning_draft.explicit_input import budget_values_equivalent

    for left, right in (
        ("1万元", "10000"), ("1W预算吧", "1万元"), ("3000元", "3千"),
        ("1万5", "15000"), ("预算一万五", "1.5万元"),
        ("一百零五", "105"),
        ("1万元以内", "1万元以下"), ("大约1万元", "1万元左右"),
        ("人均1万元", "每人1万元"), ("不含交通1万元", "不包含交通1万元"),
        ("全程1万元", "1万元"), ("预算1万元吧", "10000元"),
    ):
        assert budget_values_equivalent(left, right) is True, (left, right)
    for left, right in (
        ("1万元", "人均1万元"), ("1万元", "每天1万元"),
        ("1万元", "不含交通1万元"), ("1万元以内", "1万元左右"),
        ("1万元", "1万元左右"), ("不含税1万元", "不含交通1万元"),
        ("1万元", "1万5"), ("不设上限", "1万"),
        ("3000元含住宿", "3000元含住宿和保险"),
        ("3000元", "约3000元"),
        ("一百零五", "150"), ("3000+", "3000"), ("<3000", "3000"),
        ("每人3000元、每日200元", "每人200元、每日3000元"),
    ):
        assert budget_values_equivalent(left, right) is False, (left, right)


@pytest.mark.asyncio
async def test_soft_budget_change_requires_review_then_confirm_reconciles(composition):
    accepted = await _save_one_day(composition)
    before = saved(composition, accepted)
    store = composition.persistence.planning_store
    draft = store.draft
    updated = _apply_requirements(draft, [{
        "field": "budget_range", "value": "1万元", "source": "user_input"}])
    stored = store.update(updated, expected_version=draft.version)

    outcome = reconcile_working_plan(
        plan_store=composition.persistence.plan_store, draft=stored,
        previous_draft=draft, actor_user_id=ACTOR,
    )
    assert outcome["status"] == "needs_itinerary_review"
    assert outcome["review_kind"] == "soft"
    assert outcome["soft_review_fields"] == ["budget_range"]
    assert "confirm_itinerary=true" in outcome["next_step"]
    plan = composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR)[0]
    assert plan.working_revision_id == before.revision_id

    confirmed = reconcile_working_plan(
        plan_store=composition.persistence.plan_store, draft=stored,
        actor_user_id=ACTOR, confirm=True)
    assert confirmed["status"] == "reconciled"
    assert confirmed["delivery"]["can_generate_report"] is True
    assert confirmed["delivery"]["blockers"] == []
    plan = composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR)[0]
    assert plan.working_revision_id != before.revision_id
    after = composition.persistence.plan_store.get_revision(
        plan.working_revision_id, ACTOR)
    assert after.payload["requirements_version"] == stored.version
    # 确认不改写逐日行程内容。
    assert after.payload["days"] == before.payload["days"]
    view = working_view(
        stored, plan, after, ActivityPlan.from_payload(after.payload))
    assert view["delivery"]["can_generate_report"] is True
    assert view["delivery"]["itinerary_state"] != "needs_review"


@pytest.mark.asyncio
async def test_structural_change_requires_itinerary_review_without_revision(composition):
    accepted = await _save_one_day(composition)
    before = saved(composition, accepted)
    store = composition.persistence.planning_store
    draft = store.draft
    updated = _apply_requirements(draft, [{
        "field": "travel_days", "value": 2, "source": "user_input"}])
    stored = store.update(updated, expected_version=draft.version)

    outcome = reconcile_working_plan(
        plan_store=composition.persistence.plan_store, draft=stored,
        previous_draft=draft, actor_user_id=ACTOR,
    )
    assert outcome["status"] == "needs_itinerary_review"
    assert outcome["review_fields"] == ["travel_days"]
    assert "只调整受影响" in outcome["next_step"]
    plan = composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR)[0]
    assert plan.working_revision_id == before.revision_id
    revision = composition.persistence.plan_store.get_revision(
        plan.working_revision_id, ACTOR)
    view = working_view(
        stored, plan, revision, ActivityPlan.from_payload(revision.payload))
    assert view["delivery"]["can_generate_report"] is False
    assert view["delivery"]["blockers"][0]["code"] == "requirements_changed"
    assert view["delivery"]["itinerary_state"] == "needs_review"


@pytest.mark.asyncio
async def test_structural_change_before_any_plan_is_not_applicable(composition):
    store = composition.persistence.planning_store
    draft = store.draft
    updated = _apply_requirements(draft, [{
        "field": "travel_days", "value": 2, "source": "user_input"}])
    stored = store.update(updated, expected_version=draft.version)
    outcome = reconcile_working_plan(
        plan_store=composition.persistence.plan_store, draft=stored,
        previous_draft=draft, actor_user_id=ACTOR,
    )
    assert outcome["status"] == "not_applicable"


@pytest.mark.asyncio
async def test_empty_field_defer_and_withdraw_keep_itinerary_synced(composition):
    before = saved(composition, await _save_one_day(composition))
    store = _tool_store(composition.persistence.planning_store)
    plan_store = composition.persistence.plan_store
    tool = build_update_draft_tool(
        lambda: store,
        working_plan_reconciler=lambda **kwargs: reconcile_working_plan(
            plan_store=plan_store, **kwargs),
    )
    for action, quote in (("defer", "预算先不定"), ("withdraw", "取消预算暂置")):
        previous_version = store.draft.version
        out = await tool.func(
            draft_id=store.draft.draft_id, fields={}, actor_user_id=ACTOR,
            execution_context={"_user_input": quote},
            **{action: {"budget_range": {"quote": quote, "expected_value": None}}},
        )
        assert out["ok"] and out["changed"]
        sync = out["working_plan_sync"]
        assert sync["status"] == "reconciled"
        assert sync["lifecycle_only_fields"] == ["budget_range"]
        assert sync["changed_fields"] == sync["source_only_fields"] == []
        assert sync["delivery"]["can_generate_report"] is True
        draft, plan, revision, itinerary = working_snapshot(store, plan_store, THREAD, ACTOR)
        assert ("budget_range" in draft.requirements.deferred) == (action == "defer")
        assert revision.payload["requirements_version"] == draft.version == previous_version + 1
        assert revision.payload["days"] == before.payload["days"]
        assert working_view(draft, plan, revision, itinerary)["delivery"]["blockers"] == []


@pytest.mark.asyncio
async def test_defer_cannot_bypass_pending_review_or_drop_an_existing_budget(composition):
    before = saved(composition, await _save_one_day(composition))
    store = composition.persistence.planning_store
    plan_store = composition.persistence.plan_store
    previous = store.draft
    budget = _apply_requirements(previous, [
        {"field": "budget_range", "value": "1万元", "source": "user_input"}])
    store.update(budget, expected_version=previous.version)
    for field, reason in (("pace", "existing_requirements_unsynced"), ("budget_range", None)):
        previous = store.draft
        deferred = _apply_requirements(previous, [{"field": field, "action": "defer"}])
        stored = store.update(deferred, expected_version=previous.version)
        outcome = reconcile_working_plan(
            plan_store=plan_store, draft=stored, previous_draft=previous, actor_user_id=ACTOR)
        assert outcome["status"] == "needs_itinerary_review"
        if reason:
            assert outcome["reason"] == reason
        else:
            assert outcome["review_fields"] == ["budget_range"]
            assert outcome["lifecycle_only_fields"] == []
        assert plan_store.list_plans_by_thread(THREAD, ACTOR)[0].working_revision_id == before.revision_id


@pytest.mark.asyncio
async def test_update_draft_tool_soft_change_review_then_confirm(composition):
    await _save_one_day(composition)
    store = _tool_store(composition.persistence.planning_store)
    plan_store = composition.persistence.plan_store
    tool = build_update_draft_tool(
        lambda: store,
        working_plan_reconciler=lambda **kwargs: reconcile_working_plan(
            plan_store=plan_store, **kwargs),
    )
    out = await tool.func(
        draft_id=store.draft.draft_id,
        fields={"budget_range": {"value": "1万元", "quote": "1W预算吧"}},
        actor_user_id=ACTOR,
        execution_context={"_user_input": "1W预算吧"},
    )
    assert out["ok"] is True and out["changed"] is True
    assert store.draft.requirements.entries["budget_range"] == {
        "value": "1万元", "source": "user_input"}
    assert out["working_plan_sync"]["status"] == "needs_itinerary_review"
    assert out["working_plan_sync"]["review_kind"] == "soft"
    assert "confirm_itinerary=true" in out["working_plan_sync"]["next_step"]
    confirmed = await tool.func(
        draft_id=store.draft.draft_id, fields={},
        actor_user_id=ACTOR, confirm_itinerary=True,
    )
    assert confirmed["ok"] is True and confirmed["changed"] is False
    assert confirmed["working_plan_sync"]["status"] == "reconciled"
    assert confirmed["working_plan_sync"]["delivery"]["can_generate_report"] is True
    snapshot = working_snapshot(store, plan_store, THREAD, ACTOR)
    assert snapshot[3] is not None
    assert working_view(
        store.draft, snapshot[1], snapshot[2], snapshot[3],
    )["delivery"]["can_generate_report"] is True


@pytest.mark.asyncio
async def test_update_draft_tool_structural_change_guides_partial_adjustment(composition):
    accepted = await _save_one_day(composition)
    before = saved(composition, accepted)
    store = _tool_store(composition.persistence.planning_store)
    plan_store = composition.persistence.plan_store
    tool = build_update_draft_tool(
        lambda: store,
        working_plan_reconciler=lambda **kwargs: reconcile_working_plan(
            plan_store=plan_store, **kwargs),
    )
    out = await tool.func(
        draft_id=store.draft.draft_id,
        fields={"travel_days": {"value": 2, "quote": "改成两天",
                                "kind": "day_count"}},
        actor_user_id=ACTOR, execution_context={"_user_input": "改成两天"},
    )
    assert out["ok"] is True and out["changed"] is True
    assert out["working_plan_sync"]["status"] == "needs_itinerary_review"
    assert out["working_plan_sync"]["review_fields"] == ["travel_days"]
    assert "只调整受影响" in out["working_plan_sync"]["next_step"]
    plan = plan_store.list_plans_by_thread(THREAD, ACTOR)[0]
    assert plan.working_revision_id == before.revision_id


@pytest.mark.asyncio
async def test_equivalent_budget_change_after_unsynced_structural_stays_review(composition):
    """结构性变更未核对时，即便只是等值表达变化也不能抹掉待核对检查。"""
    accepted = await _save_one_day(composition)
    before = saved(composition, accepted)
    store = composition.persistence.planning_store
    plan_store = composition.persistence.plan_store
    draft = store.draft
    structural = _apply_requirements(draft, [{
        "field": "travel_days", "value": 2, "source": "user_input"}])
    store.update(structural, expected_version=draft.version)
    # 草稿 v2 另有预算记录；v3 把同一金额改为不同写法（应视为仅表达变化）。
    with_budget = _apply_requirements(store.draft, [{
        "field": "budget_range", "value": "1万元", "source": "user_input"}])
    store.update(with_budget, expected_version=store.draft.version)
    previous = store.draft
    rephrased = _apply_requirements(previous, [{
        "field": "budget_range", "value": "10000", "source": "user_input"}])
    stored = store.update(rephrased, expected_version=previous.version)
    outcome = reconcile_working_plan(
        plan_store=plan_store, draft=stored,
        previous_draft=previous, actor_user_id=ACTOR,
    )
    assert outcome["status"] == "needs_itinerary_review"
    assert outcome["reason"] == "existing_requirements_unsynced"
    plan = plan_store.list_plans_by_thread(THREAD, ACTOR)[0]
    assert plan.working_revision_id == before.revision_id


def test_confirm_itinerary_requires_isolated_call(composition):
    """确认现有行程必须单独调用，不能和 fields/assumptions 同批绕过核对。"""
    store = _tool_store(composition.persistence.planning_store)
    tool = build_update_draft_tool(lambda: store)
    with pytest.raises(HarnessRuntimeError) as exc:
        asyncio.run(tool.func(
            draft_id=store.draft.draft_id,
            fields={"budget_range": {"value": "1万元", "quote": "1W预算吧"}},
            actor_user_id=ACTOR, confirm_itinerary=True,
        ))
    assert exc.value.code is ErrorCode.VALIDATION_ERROR


def test_multiple_working_plans_conflict_instead_of_guessing(composition):
    draft = _draft()
    updated = _apply_requirements(draft, [{
        "field": "budget_range", "value": "1万元", "source": "user_input"}])

    class _TwoPlans:
        def list_plans_by_thread(self, thread_id, actor):
            return [
                SimpleNamespace(working_revision_id="rev-a", plan_id="a"),
                SimpleNamespace(working_revision_id="rev-b", plan_id="b"),
            ]

    outcome = reconcile_working_plan(
        plan_store=_TwoPlans(), draft=updated, previous_draft=draft,
        actor_user_id=ACTOR,
    )
    assert outcome["status"] == "needs_itinerary_review"
    assert outcome["reason"] == "multiple_plans"


@pytest.mark.asyncio
async def test_confirm_rejects_extra_activities_until_shorter_itinerary_is_saved():
    composition, plan_store, before = _shrunk_days_composition()
    draft = composition.persistence.planning_store.draft
    blocked = reconcile_working_plan(
        plan_store=plan_store, draft=draft, actor_user_id=ACTOR, confirm=True)
    assert blocked["status"] == "needs_itinerary_review"
    assert blocked["reason"] == "itinerary_exceeds_requested_days"
    assert "4" in blocked["message"]
    assert plan_store.list_plans_by_thread(THREAD, ACTOR)[0].working_revision_id == before.revision_id
    updated = await submit(composition, "replace_days", revision=before.revision_id, days=[
        {"day_index": day, "items": [{"kind": "rest", "title": f"第{day}天休息"}]}
        for day in (1, 2, 3)])
    assert updated.ok, updated.error_message
    confirmed = reconcile_working_plan(
        plan_store=plan_store, draft=draft, actor_user_id=ACTOR, confirm=True)
    assert confirmed["status"] == "reconciled"
    assert confirmed["working_revision_id"] == updated.content["working_revision_id"]


@pytest.mark.asyncio
async def test_confirm_rejects_missing_requested_day(composition):
    """确认不能只盖版本戳：请求天数未被工作稿覆盖时必须继续待核对。"""
    accepted = await _save_one_day(composition)
    before = saved(composition, accepted)
    store = composition.persistence.planning_store
    draft = store.draft
    updated = _apply_requirements(draft, [{
        "field": "travel_days", "value": 2, "source": "user_input"}])
    stored = store.update(updated, expected_version=draft.version)
    outcome = reconcile_working_plan(
        plan_store=composition.persistence.plan_store, draft=stored,
        actor_user_id=ACTOR, confirm=True,
    )
    assert outcome["status"] == "needs_itinerary_review"
    assert outcome["reason"] == "itinerary_incomplete"
    assert "2" in outcome["message"]
    plan = composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR)[0]
    assert plan.working_revision_id == before.revision_id


@pytest.mark.asyncio
async def test_start_planning_existing_draft_reconciles_soft_change(composition):
    await _save_one_day(composition)
    store = _tool_store(composition.persistence.planning_store)
    plan_store = composition.persistence.plan_store
    tool = build_start_planning_tool(
        lambda: store,
        working_plan_reconciler=lambda **kwargs: reconcile_working_plan(
            plan_store=plan_store, **kwargs),
    )
    out = await tool.func(
        actor_user_id=ACTOR, thread_id=THREAD,
        fields={"budget_range": {"value": "1万元", "quote": "1W预算吧"}},
        execution_context={
            "_user_input": "1W预算吧",
            "planning_favorites": {
                "actor_user_id": ACTOR, "status": "available", "items": [],
            },
        },
    )
    assert out["created"] is False
    assert store.draft.requirements.entries["budget_range"] == {
        "value": "1万元", "source": "user_input"}
    assert out["working_plan_sync"]["status"] == "needs_itinerary_review"
    assert out["working_plan_sync"]["review_kind"] == "soft"
    plan = plan_store.list_plans_by_thread(THREAD, ACTOR)[0]
    assert working_snapshot(
        store, plan_store, THREAD, ACTOR)[2].payload["requirements_version"] == 1


@pytest.mark.asyncio
async def test_confirm_rejects_explicit_plan_date_not_aligned_on_itinerary(composition):
    """用户明确给出新出发日期而工作稿尚未对齐日期时不得确认已核对。"""
    await _save_one_day(composition)
    before = composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR)[0]
    store = composition.persistence.planning_store
    draft = store.draft
    updated = _apply_requirements(draft, [{
        "field": "plan_date", "value": "2026-12-31", "source": "user_input"}])
    stored = store.update(updated, expected_version=draft.version)
    outcome = reconcile_working_plan(
        plan_store=composition.persistence.plan_store, draft=stored,
        actor_user_id=ACTOR, confirm=True,
    )
    assert outcome["status"] == "needs_itinerary_review"
    assert outcome["reason"] == "itinerary_date_mismatch"
    assert "2026-12-31" in outcome["message"]
    after = composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR)[0]
    assert after.working_revision_id == before.working_revision_id
