from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from Agent.domain.itinerary.working_plan import delivery_status, working_view
from Agent.tools.working_draft import (
    build_edit_working_draft_tools, build_read_working_draft_tool,
    edit_working_draft_descriptors,
)
from Agent.core.contracts import ErrorCode, RevisionStatus
from Agent.domain.plan_artifacts.plan import InMemoryPlanRepository
from Agent.domain.planning_draft.planning import (
    FavoritePreference, PlanningDraft, PlanningDraftStatus, PlanningRequirements,
    validate_status_transition,
)
from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.runtime.execution.errors import HarnessRuntimeError
from Agent.runtime.tooling.tool_names import EDIT_TOOL_BY_OPERATION
from Agent.runtime.tooling.tools import ToolCallRequest, ToolExecutor


ACTOR, THREAD, RUN = str(uuid4()), str(uuid4()), str(uuid4())


@pytest.mark.asyncio
async def test_first_write_rejects_empty_revision_and_accepts_null(composition):
    executor = _executor(composition)
    proposal = {
        "expected_draft_version": 1,
        "days": [{"day_index": 1, "items": [{"kind": "rest", "title": "午间休息"}]}],
    }
    invalid = await executor.execute_one(ToolCallRequest(
        tool_call_id="empty-revision", name="replace_itinerary_days",
        arguments={**proposal, "expected_revision_id": ""},
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN, is_cancelled=lambda: False)
    assert not invalid.ok
    assert invalid.error_code is ErrorCode.VALIDATION_ERROR
    assert composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR) == []
    valid = await executor.execute_one(ToolCallRequest(
        tool_call_id="null-revision", name="replace_itinerary_days",
        arguments={**proposal, "expected_revision_id": None},
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN, is_cancelled=lambda: False)
    assert valid.ok
    assert valid.content["working_revision_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("activities", [
    [{"day_index": 1, "kind": "rest", "title": "交通期间休息", "start_time": "09:30", "duration_minutes": 87},
     {"day_index": 1, "kind": "poi", "title": "已到达后的活动", "start_time": "09:30", "duration_minutes": 60}],
    [{"day_index": 1, "kind": "transport", "title": "未给两端的跨城移动"}],
    [{"day_index": 1, "kind": "poi", "title": "越过当天结束", "start_time": "23:30", "duration_minutes": 120}],
])
async def test_structurally_invalid_activity_proposal_has_no_revision(composition, activities):
    """结构矛盾的活动提案整体拒绝，不保存为新的工作稿版本。"""
    executor = _executor(composition)
    result = await executor.execute_one(ToolCallRequest(
        tool_call_id="invalid-proposal", name="add_activities", arguments={
            "expected_draft_version": 1, "expected_revision_id": None, "day_index": 1,
            "activities": activities,
        },
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN, is_cancelled=lambda: False)
    assert not result.ok, "结构矛盾不得保存为有效工作版本"
    assert composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR) == []


@pytest.mark.asyncio
async def test_heritage_activity_without_identity_names_day_position_and_title(composition):
    """真实准备会话只看到“非遗活动需要真实项目引用”会放弃落稿；错误必须可定位。"""
    executor = _executor(composition)
    result = await executor.execute_one(ToolCallRequest(
        tool_call_id="heritage-without-id", name="replace_itinerary_days", arguments={
            "expected_draft_version": 1, "expected_revision_id": None,
            "days": [{"day_index": 1, "items": [
                {"kind": "heritage", "title": "社火脸谱观摩"}]}],
        },
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN, is_cancelled=lambda: False)
    assert not result.ok
    details = result.details
    assert details["kind"] == "heritage_id_missing"
    assert details["activity"]["day_index"] == 1
    assert details["activity"]["position"] == 1
    assert details["activity"]["title"] == "社火脸谱观摩"
    assert "heritage_id" in details["next_step"]
    assert composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR) == []


def test_location_failure_reaches_model_with_actionable_positions_and_no_write(composition):
    result = asyncio.run(submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [transport("错误起点", "华阴"),
         {"kind": "poi", "title": "博物馆", "place": place("博物馆")}]},
        {"day_index": 2, "items": [transport("华阴", "西安")]}]))
    assert not result.ok and result.details["kind"] == "position_chain_conflict"
    # 硬冲突只剩交通起点不符（POI 换点改为隐式移动，放宽）
    assert result.details["conflict_count"] == 2
    assert [(row["day_index"], row["position"]) for row in result.details["conflicts"]] == [(1, 1), (2, 1)]
    from Agent.runtime.loop.model_history import decode_history_messages, tool_exchange_entry
    native = tool_exchange_entry(content="", calls=[ToolCallRequest(result.tool_call_id,
        "replace_itinerary_days", {})], results=[result])
    rendered = decode_history_messages([native])[-1]["content"]
    assert "expected_place" in rendered and "博物馆" in rendered and "next_step" in rendered
    assert "前一落点" in rendered
    assert composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR) == []


def test_position_chain_error_names_previous_and_proposed_places(composition):
    result = asyncio.run(submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [transport("西安", "华阴"),
                                   {"kind": "rest", "title": "地铁回住处"}]},
        {"day_index": 2, "items": [transport("西安", "渭南")]}]))
    assert not result.ok and result.details["kind"] == "position_chain_conflict"
    assert "华阴" in result.error_message and "西安" in result.error_message
    assert "rest/lodging" in result.details["next_step"]
    assert "接驳交通" in result.details["next_step"]
    assert "schedule.origin/destination" in result.details["next_step"]
    assert "不要重发整份行程" in result.details["next_step"]


def test_unknown_lodging_can_use_city_name_without_fake_hotel_poi(composition):
    accepted = asyncio.run(submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [
            transport("西安", "华阴"),
            {"kind": "rest", "title": "回住处（酒店待定）",
             "place": {"place_id": "西安市", "name": "西安市"}},
        ]},
        {"day_index": 2, "items": [transport("西安市", "渭南")]}]))
    assert accepted.ok, accepted.error_message


@pytest.mark.asyncio
async def test_split_write_after_time_conflict_keeps_unknown_prior_day_open(composition):
    first_day = {"day_index": 1, "items": [transport("西安", "凤翔")]}
    second_day = {"day_index": 2, "items": [dict(
        transport("凤翔", "韩城"), start_time="09:00", duration_minutes=260),
        {"kind": "dining", "title": "午餐", "start_time": "12:30", "duration_minutes": 45}]}

    rejected = await submit(composition, "replace_days", days=[first_day, second_day])
    assert not rejected.ok and "活动时间重叠" in rejected.error_message
    assert not composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR)

    second_day["items"][1]["start_time"] = "13:30"
    partial = await submit(composition, "replace_days", days=[second_day])
    assert partial.ok, partial.error_message
    partial_view = await read_view(composition)
    assert partial_view.content["positions"][0]["start"] is None
    revision = partial.content["working_revision_id"]

    mismatch = await submit(composition, "replace_days", revision=revision,
                            days=[{"day_index": 1, "items": [transport("西安", "宝鸡")]}])
    assert not mismatch.ok and mismatch.details["kind"] == "position_chain_conflict"
    assert mismatch.details["conflicts"][0]["day_index"] == 2
    plan = composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR)[0]
    assert plan.working_revision_id == revision

    joined = await submit(composition, "replace_days", revision=revision, days=[first_day])
    assert joined.ok, joined.error_message
    joined_view = await read_view(composition)
    assert joined_view.content["positions"][1]["start"]["place_id"] == "凤翔"


def test_unknown_lodging_without_place_keeps_previous_location(composition):
    accepted = asyncio.run(submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [
            transport("西安", "华阴"),
            {"kind": "rest", "title": "回住处（酒店待定）"},
        ]},
        {"day_index": 2, "items": [transport("华阴", "渭南")]}]))
    assert accepted.ok, accepted.error_message


def test_place_identity_conflict_reports_id_and_names(composition):
    result = asyncio.run(submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [
            {"kind": "poi", "title": "北院门",
             "place": {"place_id": "p-shared", "name": "北院门"}},
            {"kind": "poi", "title": "东影社",
             "place": {"place_id": "p-shared", "name": "东影社"}},
        ]}]))
    assert not result.ok
    assert result.details["kind"] == "place_identity_conflict"
    assert result.details["place_id"] == "p-shared"
    assert "北院门" in result.error_message and "东影社" in result.error_message
    assert "不要重发整份行程" in result.details["next_step"]
    assert composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR) == []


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

    def list_for_thread(self, *, thread_id, actor_user_id, limit=5, tool_name=None,
                        record_ids=None, query_text=None, target_date=None,
                        targets=(), offset=0):
        rows = [row for row in self.rows.values()
                if row["thread_id"] == thread_id and row["actor_user_id"] == actor_user_id]
        if tool_name:
            rows = [row for row in rows if row["tool_name"] == tool_name]
        if record_ids:
            rows = [row for row in rows if row["record_id"] in set(record_ids)]
        if query_text:
            needle = str(query_text)
            rows = [row for row in rows if needle in json.dumps(
                [row["query"], row["result"]], ensure_ascii=False, default=str)]
        rows.sort(key=lambda row: row["queried_at"], reverse=True)
        return [dict(row, source=row["tool_name"]) for row in rows[offset:offset + limit]]


@dataclass
class Composition:
    persistence: object


@pytest.fixture
def composition():
    draft_store = DraftStore(_draft())
    return Composition(SimpleNamespace(
        plan_store=InMemoryPlanRepository(requirements_reader=draft_store.get_by_thread),
        planning_store=draft_store,
        research_store=ResearchStore(),
    ))


def _executor(composition):
    resolver = lambda: composition
    return ToolExecutor([
        build_read_working_draft_tool(resolver),
        *build_edit_working_draft_tools(resolver),
    ], default_timeout_seconds=3)


async def read_view(composition):
    return await _executor(composition).execute_one(ToolCallRequest(
        tool_call_id=str(uuid4()), name="read_working_draft", arguments={}),
        actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN, is_cancelled=lambda: False)


async def submit(composition, operation="add", *, revision=None, actor=ACTOR, cancelled=False, **arguments):
    # 旧单活动形状（add 的字段平铺）按新工具契约组装为 activities 数组。
    if operation == "add" and "activities" not in arguments:
        arguments = {"activities": [dict(arguments)]}
    return await _executor(composition).execute_one(ToolCallRequest(
        tool_call_id=str(uuid4()), name=EDIT_TOOL_BY_OPERATION[operation], arguments={
            "expected_draft_version": composition.persistence.planning_store.draft.version,
            "expected_revision_id": revision, **arguments,
        }), actor_user_id=actor, thread_id=THREAD, run_id=RUN, is_cancelled=lambda: cancelled)


@pytest.mark.asyncio
async def test_report_task_context_blocks_working_draft_edits(composition):
    """报告任务进行中禁止改工作稿。

 报告 Run 里改稿会让 report_operation 被 superseded(source_changed)，模型
 重开报告再改再作废，单会话烧掉上百万 token 且一份都没保存。
 """
    result = await _executor(composition).execute_one(ToolCallRequest(
        tool_call_id=str(uuid4()), name="add_activities",
        arguments={"expected_draft_version": 1, "expected_revision_id": None,
                   "activities": [{"day_index": 1, "kind": "rest", "title": "休息"}]},
        ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False,
        execution_context={"report_action": {"purpose": "攻略"}})
    assert not result.ok
    assert result.error_code is ErrorCode.VALIDATION_ERROR
    assert result.details["kind"] == "report_task_read_only"
    assert "报告任务进行中" in result.error_message


@pytest.mark.asyncio
@pytest.mark.parametrize("operation_run, blocked", [(RUN, True), ("previous-report-run", False)])
async def test_report_edit_boundary_belongs_to_its_run(composition, operation_run, blocked):
    class Operations:
        def latest_for_run(self, run_id, actor):
            assert actor == ACTOR
            return {"status": "open", "thread_id": THREAD} if run_id == operation_run else None

        def latest_for_thread(self, *args):
            raise AssertionError("历史报告不能决定当前 Run 的编辑权限")

    composition.deps = SimpleNamespace(report_service=SimpleNamespace(operations=Operations()))
    result = await submit(composition, "replace_days", days=[{
        "day_index": 1, "items": [{"kind": "rest", "title": "午间休息"}]}])
    assert result.ok is not blocked
    if blocked:
        assert result.details["kind"] == "report_task_read_only"


def saved(composition, result):
    return composition.persistence.plan_store.get_revision(result.content["working_revision_id"], ACTOR)


def place(name="西安"):
    return {"place_id": name, "name": name}


def copy_draft(draft, **fields):
    return PlanningDraft(**{**{name: getattr(draft, name) for name in draft.__slots__}, **fields})


def transport(origin="西安", destination="华阴", **fields):
    return {"kind": "transport", "title": "跨城交通", "origin": place(origin),
            "destination": place(destination), "mode": "driving", **fields}


@pytest.mark.asyncio
async def test_city_poi_sequence_saves_and_reports_implicit_moves(composition):
    """主诉：市内多个 POI 不补交通也能落稿。

 放宽前每个 POI 前都必须有一条"从城市出发"的交通活动，一轮 7 处冲突、
 4 次提交失败、工作稿永远为空 → 报告入口不出现。放宽后：保存成功，
 `read_working_draft` 返回 implicit_moves 供模型自查；声明的交通若起点
 不是隐式落点仍硬拒（另有用例）。
 """
    accepted = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [
            {"kind": "poi", "title": "易俗社文化街区", "place": place("易俗社文化街区")},
            {"kind": "dining", "title": "午餐", "place": place("永兴坊")},
        ]},
    ])
    assert accepted.ok, accepted.error_message
    read = await _executor(composition).execute_one(
        ToolCallRequest(tool_call_id="read", name="read_working_draft", arguments={}),
        actor_user_id=ACTOR, thread_id=THREAD, run_id=str(uuid4()))
    assert read.ok
    assert [row["to"]["name"] for row in read.content["implicit_moves"]] == [
        "易俗社文化街区", "永兴坊"]
    assert read.content["omitted_implicit_moves"] == 0
    assert read.content["delivery"]["can_generate_report"] is True


@pytest.mark.asyncio
async def test_requirements_change_blocks_report_until_draft_resubmitted(composition):
    """需求更新后工作稿未重校验 → 交付资格必须为 False。

 报告 owner 会以 PLANNING_DRAFT_CONFLICT 拒绝；若前端仍显示「生成攻略」，
 用户点了必失败且看不到原因。资格判定必须与 owner 门槛一致。
 """
    accepted = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [
            {"kind": "poi", "title": "易俗社文化街区", "place": place()},
        ]},
    ])
    assert accepted.ok, accepted.error_message
    revision = saved(composition, accepted)
    draft = composition.persistence.planning_store.draft
    bumped = copy_draft(draft, version=draft.version + 1)
    plan = ActivityPlan.from_payload(revision.payload)
    status = delivery_status(bumped, revision, plan)
    assert status["can_generate_report"] is False
    assert status["blockers"][0]["code"] == "requirements_changed"
    assert status["itinerary_state"] == "needs_review"
    assert status["state_label"] == "行程待核对"
    # 需求版本一致时恢复可生成
    assert delivery_status(draft, revision, plan)["can_generate_report"] is True


@pytest.mark.asyncio
async def test_return_unclosed_is_report_blocker_before_generation(composition):
    """返程未闭环必须在生成入口预检。

 返程 ambiguous 会让报告 owner 以 plan_fact_missing 拒绝；在生成入口
 预检可在启动报告 Run 前暴露缺口，避免进入报告任务后反复重试仍无法保存。
 """
    accepted = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [transport("西安", "宝鸡")]},
        {"day_index": 2, "items": [
            {"kind": "rest", "title": "住宿宝鸡", "place": place("宝鸡市")},
        ]},
    ])
    assert accepted.ok, accepted.error_message
    revision = saved(composition, accepted)
    draft = composition.persistence.planning_store.draft
    plan = ActivityPlan.from_payload(revision.payload)
    status = delivery_status(draft, revision, plan)
    # advisory 而非 blocker：city_poi_sequence 场景证明返程未闭环可 partial 保存，
    # 直接阻断可能拒绝有效编辑；生成失败时由 _guard_draft_issue 终止（两层配合）。
    assert status["can_generate_report"] is True
    codes = [item["code"] for item in status["advisories"]]
    assert "return_unclosed" in codes
    assert "出发地" in status["advisories"][-1]["next_step"]


def test_return_endpoint_unverified_is_verification_not_decision(composition):
    """有返程交通但终点归属未核实：advisory 改写且不计入 pending_count。"""
    from Agent.domain.itinerary.return_facts import PlaceScope
    draft = copy_draft(composition.persistence.planning_store.draft)
    payload = {
        "schema_version": 10, "requested_days": 2, "round_trip_required": True,
        "departure": place("西安市"),
        "days": [
            {"day_index": 1, "items": [transport("西安市", "延安站", mode="rail",
                activity_id="t1", provenance={"source": "model"})]},
            {"day_index": 2, "items": [transport("延安站", "西安北站", mode="rail",
                activity_id="t2", provenance={"source": "model"})]},
        ],
    }
    plan = ActivityPlan.from_payload(payload)
    revision = SimpleNamespace(revision_id="rev-return", payload=payload)
    view = working_view(draft, SimpleNamespace(plan_id="p1", latest_report_id=None),
                        revision, plan,
                        place_scope=PlaceScope.structural(departure_city="西安市"))
    finding_codes = [item["code"] for item in view["findings"]]
    assert "return_unverified" in finding_codes
    assert "return_missing" not in finding_codes
    assert view["delivery"]["issue_counts"]["pending_count"] == 0
    advisory = next(item for item in view["delivery"]["advisories"]
                    if item["code"] == "return_unclosed")
    assert advisory["label"] == "返程地点归属待核实"
    assert "返程交通已安排" in advisory["message"]
    assert "归属尚未核实" in advisory["message"]
    assert "尚未安排返回出发地的明确交通" not in advisory["message"]


def test_requested_days_incomplete_is_visible_as_advisory(composition):
    payload = {
        "schema_version": 10, "requested_days": 2,
        "days": [{"day_index": 2, "items": [
            {"activity_id": "a2", "kind": "rest", "title": "只排了第二天",
             "provenance": {"source": "model"}},
        ]}],
    }
    plan = ActivityPlan.from_payload(payload)
    draft = composition.persistence.planning_store.draft
    revision = SimpleNamespace(revision_id="rev-partial", payload=payload)
    status = delivery_status(draft, revision, plan)
    assert status["can_generate_report"] is True
    codes = [item["code"] for item in status["advisories"]]
    assert "requested_days_incomplete" in codes
    row = next(item for item in status["advisories"]
               if item["code"] == "requested_days_incomplete")
    assert "不能视为完整规划" in row["message"]
    assert "第 2 天" in row["message"]
    from Agent.domain.itinerary.working_plan import working_view
    view = working_view(draft, SimpleNamespace(plan_id="p1", latest_report_id=None),
                        revision, plan)
    assert view["missing_day_indices"] == [1]
    assert "requested_days_incomplete" in [
        item["code"] for item in view["delivery"]["advisories"]]


@pytest.mark.asyncio
async def test_transport_after_implicit_move_must_start_at_last_stop(composition):
    """声明交通的起点必须是隐式移动后的落点（证据链：不能把 A 段数据安到 B 段）。"""
    denied = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [
            {"kind": "poi", "title": "易俗社文化街区", "place": place("易俗社文化街区")},
            transport("西安", "永兴坊"),
        ]},
    ])
    assert not denied.ok and denied.details["kind"] == "position_chain_conflict"
    assert denied.details["conflict_count"] == 1
    conflict = denied.details["conflicts"][0]
    assert conflict["expected_place"]["name"] == "易俗社文化街区"
    assert conflict["proposed_place"]["name"] == "西安"


@pytest.mark.asyncio
async def test_blank_draft_cross_run_read_has_one_working_snapshot(composition):
    first = await submit(composition, day_index=1, kind="dining", title="午餐", place=place(), start_time="12:00", duration_minutes=60)
    assert first.ok, first.error_message
    revision = saved(composition, first)
    assert revision.status is RevisionStatus.WORKING
    assert composition.persistence.planning_store.draft.version == 1
    read = await _executor(composition).execute_one(ToolCallRequest(tool_call_id="read", name="read_working_draft", arguments={}), actor_user_id=ACTOR, thread_id=THREAD, run_id=str(uuid4()))
    assert read.ok
    assert read.content["days"][0]["items"][0]["title"] == "午餐"
    assert read.content["requirements_version"] == 1
    assert ActivityPlan.from_payload(revision.payload).days[0].items[0].end_time == "13:00"
    assert first.content["latest_report_id"] is None


@pytest.mark.asyncio
async def test_local_update_keeps_other_day_and_rejects_stale_revision(composition):
    first = await submit(composition, "replace_days", days=[
        {"day_index": 1, "items": [{"kind": "rest", "title": "休息"}]},
        {"day_index": 2, "items": [{"kind": "dining", "title": "午餐", "place": place()}]},
    ])
    assert first.ok, first.error_message
    first_revision = saved(composition, first)
    identity = saved(composition, first).payload["days"][0]["items"][0]["activity_id"]
    second = await submit(composition, "update", revision=first_revision.revision_id, day_index=1, activity_id=identity, title="稍作休息")
    assert second.ok, second.error_message
    second_revision = saved(composition, second)
    assert second_revision.payload["days"][1] == first_revision.payload["days"][1]
    assert composition.persistence.plan_store.get_revision(first_revision.revision_id, ACTOR) == first_revision
    stale = await submit(composition, "remove", revision=first_revision.revision_id, day_index=1, activity_id=identity)
    assert not stale.ok and stale.error_code is ErrorCode.PLAN_REVISION_CONFLICT
    assert composition.persistence.plan_store.get_plan(second_revision.plan_id, ACTOR).working_revision_id == second_revision.revision_id


@pytest.mark.asyncio
async def test_successful_edit_returns_change_summary_for_final_reply(composition):
    first = await submit(composition, "replace_days", days=[
        {"day_index": 1, "items": [
            {"kind": "transport", "title": "西安 → 凤翔", "origin": place("西安"),
             "destination": place("宝鸡市凤翔区"), "mode": "public_transit",
             "start_time": "08:30", "duration_minutes": 195},
        ]},
    ])
    assert first.ok, first.error_message
    revision = saved(composition, first)
    identity = saved(composition, first).payload["days"][0]["items"][0]["activity_id"]
    second = await submit(composition, "update", revision=revision.revision_id,
                          day_index=1, activity_id=identity,
                          start_time="09:30", duration_minutes=180)
    assert second.ok, second.error_message
    summary = second.content["change_summary"]
    assert summary["operation"] == "update"
    assert summary["working_revision_id"] == saved(composition, second).revision_id
    assert summary["day_index"] == 1
    assert summary["start_time"] == "09:30"
    assert summary["changed_fields"]["start_time"] == {"old": "08:30", "new": "09:30"}
    assert summary["changed_fields"]["duration_minutes"] == {"old": 195, "new": 180}
    # 保存状态权威表述：先失败后成功时，模型曾把
    # 早期失败当成最终状态、把已落稿说成"未保存成功"——成功回执必须携带
    # 不可被历史失败覆盖的表述。
    assert "已保存" in summary["saved_statement"]
    assert "此前失败的尝试不改变" in summary["saved_statement"]
    # 归档缺失（无 execution_context）时不得宣称已获得整轮差异
    assert "since_run_start" not in summary


@pytest.mark.asyncio
async def test_route_reference_must_match_endpoints_and_invalidates_only_changed_transport(composition):
    store = composition.persistence.research_store
    key = store.record(thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN, tool_name="lookup_travel_route",
        query={"origin": "西安", "destination": "华阴", "transport_mode": "self_driving"},
        result={"result": {"capability": {"state": "available"}, "duration_minutes": 87, "distance_km": 120}})
    first = await submit(composition, "add_many", activities=[dict(day_index=1, **transport(route_record_id=key, observation_ids=[key])),
        {"day_index": 2, "kind": "rest", "title": "休息"}])
    assert first.ok, first.error_message
    before = saved(composition, first)
    identity = saved(composition, first).payload["days"][0]["items"][0]["activity_id"]
    # 端点变化后模型仍携带旧 route_record_id：旧路线绑定必须被确定性清掉，
    # 不能把"改起点就撞位置链、改回起点就撞路线"的循环留给模型。
    stale = await submit(composition, "update", revision=before.revision_id, day_index=1, activity_id=identity,
                         destination=place("韩城"), route_record_id=key, observation_ids=[key])
    assert stale.ok, stale.error_message
    plan = ActivityPlan.from_payload(saved(composition, stale).payload)
    assert plan.days[0].items[0].route_record_id is None
    assert key not in plan.days[0].items[0].observation_ids
    assert plan.days[1] == ActivityPlan.from_payload(before.payload).days[1]


@pytest.mark.asyncio
async def test_bound_route_duration_conflicts_with_next_activity_are_rejected(composition):
    store = composition.persistence.research_store
    key = store.record(thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_route",
        query={"origin": "西安", "destination": "华阴", "transport_mode": "self_driving"},
        result={"result": {"capability": {"state": "available"},
                           "duration_minutes": 65, "distance_km": 120}})
    denied = await submit(composition, operation="replace_days", days=[{
        "day_index": 1, "items": [
            dict(transport(start_time="15:45", route_record_id=key, observation_ids=[key])),
            {"kind": "dining", "title": "晚餐", "start_time": "16:45", "duration_minutes": 40},
        ],
    }])
    assert not denied.ok and denied.error_code is ErrorCode.VALIDATION_ERROR
    assert denied.details["kind"] == "route_time_conflict"
    issue = denied.details["issues"][0]
    assert issue["route_duration_minutes"] == 65
    assert issue["estimated_arrival"] == "16:50"
    assert issue["next_start"] == "16:45"
    assert issue["suggested_next_start"] == "16:50"
    assert composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR) == []

    accepted = await submit(composition, operation="replace_days", days=[{
        "day_index": 1, "items": [
            dict(transport(start_time="15:45", route_record_id=key, observation_ids=[key])),
            {"kind": "dining", "title": "晚餐", "start_time": "16:50", "duration_minutes": 40},
        ],
    }])
    assert accepted.ok, accepted.error_message


@pytest.mark.asyncio
async def test_unknown_route_time_cannot_create_binding_or_block_old_draft_edit(composition):
    key = _record_route(composition, "西安", "华阴")
    original = await submit(composition, "replace_days",
                            days=[{"day_index": 1, "items": [transport()]}])
    revision = saved(composition, original)
    item = revision.payload["days"][0]["items"][0]
    assert item["route_record_id"] == key
    _set_record_time(composition, key, None)
    edited = await submit(composition, "update", revision=revision.revision_id,
                          day_index=1, activity_id=item["activity_id"], title="上午出发")
    assert edited.ok, edited.error_message
    current = saved(composition, edited).revision_id
    explicit = await submit(composition, "replace_days", revision=current,
                            days=[{"day_index": 1, "items": [transport(route_record_id=key)]}])
    assert not explicit.ok and explicit.details["kind"] == "route_time_unknown"
    auto = await submit(composition, "replace_days", revision=current,
                        days=[{"day_index": 1, "items": [transport()]}])
    assert auto.ok and not saved(composition, auto).payload["days"][0]["items"][0]["route_record_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["origin", "destination"])
async def test_identical_route_names_require_consistent_endpoint_coordinates(composition, side):
    keys = [_record_route(composition, "西安", "华阴") for _ in range(2)]
    records = composition.persistence.research_store.rows
    for key, lng in zip(keys, ("108.10", "108.11")):
        records[key]["result"]["result"]["endpoints"][side].update(
            longitude=lng, latitude="34.1", precision="exact")
    ambiguous = await submit(composition, "replace_days",
                             days=[{"day_index": 1, "items": [transport()]}])
    revision = saved(composition, ambiguous)
    assert revision.payload["days"][0]["items"][0]["route_record_id"] is None
    records[keys[1]]["result"]["result"]["endpoints"][side]["longitude"] = "108.100000"
    equal = await submit(composition, "replace_days", revision=revision.revision_id,
                         days=[{"day_index": 1, "items": [transport()]}])
    assert saved(composition, equal).payload["days"][0]["items"][0]["route_record_id"] in keys


@pytest.mark.asyncio
async def test_expired_route_requires_new_measurement_but_allows_old_title_edit(composition):
    key = _record_route(composition, "西安", "华阴")
    row = composition.persistence.research_store.rows[key]
    row["queried_at"] = datetime.now(timezone.utc).isoformat()
    initial = await submit(composition, "replace_days",
                           days=[{"day_index": 1, "items": [transport()]}])
    revision = saved(composition, initial)
    item = revision.payload["days"][0]["items"][0]
    assert item["route_record_id"] == key
    row["queried_at"] = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    edited = await submit(composition, "update", revision=revision.revision_id,
                          day_index=1, activity_id=item["activity_id"], title="上午出发")
    assert edited.ok, edited.error_message
    current = saved(composition, edited).revision_id
    explicit = await submit(composition, "replace_days", revision=current,
                            days=[{"day_index": 1, "items": [transport(route_record_id=key)]}])
    assert not explicit.ok and explicit.details["kind"] == "route_record_stale"
    auto = await submit(composition, "replace_days", revision=current,
                        days=[{"day_index": 1, "items": [transport()]}])
    assert auto.ok and not saved(composition, auto).payload["days"][0]["items"][0]["route_record_id"]


@pytest.mark.asyncio
async def test_route_duration_mismatch_and_local_update_revalidate_schedule(composition):
    store = composition.persistence.research_store
    key = store.record(thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_route",
        query={"origin": "西安", "destination": "华阴", "transport_mode": "self_driving"},
        result={"result": {"capability": {"state": "available"},
                           "duration_minutes": 65, "distance_km": 120}})
    mismatch = await submit(composition, operation="replace_days", days=[{
        "day_index": 1, "items": [
            dict(transport(start_time="15:45", duration_minutes=30,
                           route_record_id=key, observation_ids=[key])),
            {"kind": "dining", "title": "晚餐", "start_time": "17:00"},
        ],
    }])
    assert not mismatch.ok and mismatch.details["kind"] == "route_duration_mismatch"
    assert mismatch.details["issues"][0]["activity_duration_minutes"] == 30
    assert "duration_minutes: null" in mismatch.details["next_step"]

    accepted = await submit(composition, operation="replace_days", days=[{
        "day_index": 1, "items": [
            dict(transport(start_time="15:45", route_record_id=key, observation_ids=[key])),
            {"kind": "dining", "title": "晚餐", "start_time": "16:50"},
        ],
    }])
    assert accepted.ok, accepted.error_message
    revision = saved(composition, accepted)
    dining_id = revision.payload["days"][0]["items"][1]["activity_id"]
    # 局部修改后续活动时间也会重新校验当天已绑定路线。
    denied = await submit(composition, "update", revision=revision.revision_id,
                          day_index=1, activity_id=dining_id, start_time="16:45")
    assert not denied.ok and denied.details["kind"] == "route_time_conflict"
    unchanged = composition.persistence.plan_store.get_revision(revision.revision_id, ACTOR)
    assert unchanged.payload == revision.payload


@pytest.mark.asyncio
async def test_route_mode_change_and_invalid_binding_are_revalidated(composition):
    store = composition.persistence.research_store
    key = store.record(thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_route",
        query={"origin": "西安", "destination": "华阴", "transport_mode": "self_driving"},
        result={"result": {"capability": {"state": "available"},
                           "duration_minutes": 65, "distance_km": 120}})
    accepted = await submit(composition, operation="replace_days", days=[{
        "day_index": 1, "items": [
            dict(transport(start_time="15:45", route_record_id=key, observation_ids=[key])),
            {"kind": "dining", "title": "晚餐", "start_time": "16:50"},
        ],
    }])
    assert accepted.ok, accepted.error_message
    revision = saved(composition, accepted)
    transport_id = revision.payload["days"][0]["items"][0]["activity_id"]
    # 交通方式变化会清掉旧绑定，不再沿用旧路线耗时冲突。
    changed = await submit(composition, "update", revision=revision.revision_id,
                           day_index=1, activity_id=transport_id, mode="walking",
                           route_record_id=key, observation_ids=[key])
    assert changed.ok, changed.error_message
    assert ActivityPlan.from_payload(saved(composition, changed).payload).days[0].items[0].route_record_id is None
    revision = saved(composition, changed)
    transport_id = revision.payload["days"][0]["items"][0]["activity_id"]
    restored = await submit(composition, "update", revision=revision.revision_id,
                            day_index=1, activity_id=transport_id, mode="driving",
                            route_record_id=key, observation_ids=[key])
    assert restored.ok, restored.error_message
    revision = saved(composition, restored)
    # 绑定路线记录被删除/失效后，后续任何编辑都要重新校验并拒绝落稿。
    store.rows.pop(key)
    denied = await submit(composition, "update", revision=revision.revision_id,
                          day_index=1, activity_id=revision.payload["days"][0]["items"][1]["activity_id"],
                          start_time="17:00")
    assert not denied.ok and denied.details["kind"] == "route_binding_invalid"
    assert composition.persistence.plan_store.get_revision(revision.revision_id, ACTOR).payload == revision.payload


@pytest.mark.asyncio
async def test_route_mismatch_with_a_different_record_is_still_rejected(composition):
    """端点变化后只清理旧绑定的 route_record_id；不匹配的新路线仍必须拒绝。"""
    store = composition.persistence.research_store
    key = store.record(thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN, tool_name="lookup_travel_route",
        query={"origin": "西安", "destination": "渭南", "transport_mode": "self_driving"},
        result={"result": {"capability": {"state": "available"}, "duration_minutes": 50}})
    denied = await submit(composition, "add", day_index=1,
        **transport(destination="华阴", route_record_id=key, observation_ids=[key]))
    assert not denied.ok and denied.error_code is ErrorCode.VALIDATION_ERROR
    assert denied.details["kind"] == "route_observation_mismatch"
    assert composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR) == []


@pytest.mark.asyncio
async def test_cancel_and_wrong_owner_leave_blank_draft_unmodified(composition):
    activity = dict(day_index=1, kind="rest", title="休息")
    # 入口取消直接终止 Run。工具内部仍须独立保护准入后收到的取消。
    with pytest.raises(HarnessRuntimeError) as cancelled:
        await submit(composition, cancelled=True, **activity)
    assert cancelled.value.error.code is ErrorCode.RUN_CANCELLED
    add = next(t for t in build_edit_working_draft_tools(lambda: composition)
               if t.descriptor.name == EDIT_TOOL_BY_OPERATION["add"])
    with pytest.raises(HarnessRuntimeError) as interrupted:
        await add.func(actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
                       is_cancelled=lambda: True, activities=[activity],
                       expected_draft_version=1, expected_revision_id=None)
    assert interrupted.value.error.code is ErrorCode.RUN_CANCELLED
    result = await submit(composition, actor=str(uuid4()), **activity)
    assert not result.ok
    assert composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR) == []
    assert composition.persistence.planning_store.draft.version == 1


@pytest.mark.asyncio
async def test_user_selected_identity_protection_and_trusted_removal(composition):
    pref = FavoritePreference(heritage_id="heritage-1", name="手选项目", category="", region="陕西", image_ref=None, priority="manual", position=0)
    store = composition.persistence.planning_store
    store.draft = copy_draft(store.draft, manual_preferences=(pref,))
    first = await submit(composition, day_index=1, kind="heritage", title="手选项目", heritage_id="heritage-1")
    assert first.ok, first.error_message
    revision = first.content["working_revision_id"]
    identity = saved(composition, first).payload["days"][0]["items"][0]["activity_id"]
    for op, fields in [("remove", {}), ("update", {"kind": "poi", "heritage_id": None})]:
        denied = await submit(composition, op, revision=revision, day_index=1, activity_id=identity, **fields)
        assert not denied.ok and denied.error_code is ErrorCode.VALIDATION_ERROR
    detail = await submit(composition, "update", revision=revision, day_index=1, activity_id=identity, description="补充看点")
    assert detail.ok
    store.draft = copy_draft(store.draft, manual_preferences=(), version=2)
    removed = await submit(composition, "remove", revision=detail.content["working_revision_id"], day_index=1, activity_id=identity)
    assert removed.ok, removed.error_message


@pytest.mark.asyncio
async def test_report_pointer_never_changes_when_editing_and_old_working_is_not_discarded(composition):
    first = await submit(composition, day_index=1, kind="rest", title="休息")
    assert first.ok
    old = saved(composition, first)
    store = composition.persistence.plan_store
    artifact = str(uuid4())
    # Synthetic persisted report fact, not a call to the old approval coordinator.
    store._plans[old.plan_id] = store.get_plan(old.plan_id, ACTOR).copy_with(latest_report_id=artifact)
    second = await submit(composition, day_index=2, kind="rest", title="返程后休息", revision=old.revision_id)
    assert second.ok, second.error_message
    plan = store.get_plan(old.plan_id, ACTOR)
    assert plan.latest_report_id == artifact
    assert store.get_revision(old.revision_id, ACTOR).status is RevisionStatus.WORKING
    assert saved(composition, second).based_on_revision_id == old.revision_id


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,extra", [("add", {"kind": "rest", "title": "休息"}), ("move", {"activity_id": "missing", "target_day_index": 2}), ("remove", {"activity_id": "missing"}), ("reorder", {"activity_ids": []})])
async def test_operations_requiring_target_day_reject_missing_day(composition, operation, extra):
    result = await submit(composition, operation, **extra)
    assert not result.ok and result.error_code is ErrorCode.VALIDATION_ERROR
    assert composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR) == []


@pytest.mark.asyncio
async def test_model_cannot_mark_proposal_as_user_fact_or_submit_unknown_heritage(composition):
    for fields in [{"kind": "rest", "title": "休息", "provenance": {"source": "user", "message_id": str(uuid4())}},
                   {"kind": "heritage", "title": "编造项目", "heritage_id": "invented"}]:
        result = await submit(composition, day_index=1, **fields)
        assert not result.ok and result.error_code is ErrorCode.VALIDATION_ERROR
    assert composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["query_heritage_graph", "search_heritage_knowledge", "query_heritage"])
async def test_queried_heritage_without_observation_ids_reports_the_exact_record_to_cite(composition, source):
    """查询项目缺引用时，返回可执行路径（字段 + 本会话真实 record_id），补齐后成功。"""
    store = composition.persistence.research_store
    record_id = store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN, tool_name=source,
        query={"heritage_id": "heritage-19"},
        result={"ok": True, "count": 1, ("evidence" if source == "search_heritage_knowledge" else "items"): [
            {"heritage_id": "heritage-19", "name": "凤翔木版年画传习场所"}]},
    )
    # 证据绑定收回服务端：唯一匹配的本会话查询记录自动绑定，不再要求模型抄 ID。
    accepted = await submit(composition, day_index=1, kind="heritage",
                            title="凤翔木版年画传习场所", heritage_id="heritage-19")
    assert accepted.ok, accepted.error_message
    plan = ActivityPlan.from_payload(saved(composition, accepted).payload)
    item = plan.days[0].items[0]
    assert item.heritage_id == "heritage-19"
    assert item.observation_ids == (record_id,)


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [False, True])
async def test_project_identity_can_use_one_of_multiple_records_but_keeps_explicit_source(
        composition, explicit):
    store = composition.persistence.research_store
    ids = [store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN, tool_name="query_heritage_graph",
        query={"heritage_id": "heritage-19"},
        result={"items": [{"heritage_id": "heritage-19", "name": "凤翔木版年画",
                           "introduction": text}]})
        for text in ("工序", "项目沿革")]
    store.rows[ids[0]]["queried_at"] = "2020-01-01T00:00:00+00:00"
    result = await submit(composition, day_index=1, kind="heritage", title="观察纹样",
                          heritage_id="heritage-19",
                          **({"observation_ids": [ids[0]]} if explicit else {}))
    assert result.ok, result.error_message
    item = ActivityPlan.from_payload(saved(composition, result).payload).days[0].items[0]
    assert item.observation_ids == (ids[0] if explicit else ids[1],)


@pytest.mark.asyncio
async def test_heritage_without_any_session_record_still_requires_query_first(composition):
    denied = await submit(composition, day_index=1, kind="heritage",
                          title="凤翔木版年画传习场所", heritage_id="heritage-19")
    assert not denied.ok and denied.error_code is ErrorCode.VALIDATION_ERROR
    assert "observation_ids" in denied.error_message
    assert composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR) == []


@pytest.mark.asyncio
async def test_heritage_reference_from_another_project_is_rejected_with_specific_reason(composition):
    store = composition.persistence.research_store
    other_project = store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN, tool_name="query_heritage",
        query={"heritage_id": "heritage-2"},
        result={"ok": True, "count": 1, "items": [
            {"heritage_id": "heritage-2", "name": "宝鸡民间社火博物馆"}]},
    )
    denied = await submit(composition, day_index=1, kind="heritage",
                          title="凤翔木版年画传习场所", heritage_id="heritage-19",
                          observation_ids=[other_project])
    assert not denied.ok and denied.error_code is ErrorCode.VALIDATION_ERROR
    assert "heritage-19" in denied.error_message
    assert other_project in denied.error_message
    assert composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR) == []


@pytest.mark.asyncio
async def test_heritage_reference_from_another_owner_or_thread_is_rejected_without_partial_revision(composition):
    store = composition.persistence.research_store
    foreign = store.record(
        thread_id=THREAD, actor_user_id=str(uuid4()), run_id=RUN, tool_name="query_heritage",
        query={"heritage_id": "heritage-19"},
        result={"ok": True, "count": 1, "items": [
            {"heritage_id": "heritage-19", "name": "凤翔木版年画传习场所"}]},
    )
    denied = await submit(composition, day_index=1, kind="heritage",
                          title="凤翔木版年画传习场所", heritage_id="heritage-19",
                          observation_ids=[foreign])
    assert not denied.ok and denied.error_code is ErrorCode.VALIDATION_ERROR
    assert composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR) == []


@pytest.mark.asyncio
async def test_favorite_heritage_still_writes_without_query_evidence(composition):
    pref = FavoritePreference(heritage_id="heritage-2", name="宝鸡民间社火博物馆",
                              category="", region="陕西", image_ref=None,
                              priority="favorites", position=0)
    store = composition.persistence.planning_store
    store.draft = copy_draft(store.draft, favorite_preferences=(pref,))
    accepted = await submit(composition, day_index=1, kind="heritage",
                            title="宝鸡民间社火博物馆", heritage_id="heritage-2")
    assert accepted.ok, accepted.error_message
    plan = ActivityPlan.from_payload(saved(composition, accepted).payload)
    assert plan.days[0].items[0].heritage_id == "heritage-2"

@pytest.mark.asyncio
async def test_route_record_without_observation_ids_is_auto_bound(composition):
    """route_record_id 已说明"用了哪条记录"，自动并入 observation_ids 完成绑定。"""
    store = composition.persistence.research_store
    key = store.record(thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_route",
        query={"origin": "西安", "destination": "华阴", "transport_mode": "self_driving"},
        result={"result": {"capability": {"state": "available"}, "duration_minutes": 87}})
    accepted = await submit(composition, "add", day_index=1,
        **transport(route_record_id=key))
    assert accepted.ok, accepted.error_message
    item = ActivityPlan.from_payload(saved(composition, accepted).payload).days[0].items[0]
    assert item.route_record_id == key
    assert key in item.observation_ids


@pytest.mark.asyncio
async def test_public_transit_route_uses_the_provider_mode_name(composition):
    store = composition.persistence.research_store
    key = store.record(thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_route",
        query={"origin": "西安", "destination": "华阴", "transport_mode": "public_transport"},
        result={"result": {"capability": {"state": "available"}, "duration_minutes": 130}})
    accepted = await submit(composition, "add", day_index=1,
        **transport(route_record_id=key, observation_ids=[key], mode="public_transit"))
    assert accepted.ok, accepted.error_message
    item = ActivityPlan.from_payload(saved(composition, accepted).payload).days[0].items[0]
    assert item.mode == "public_transit" and item.route_record_id == key


@pytest.mark.asyncio
@pytest.mark.parametrize("query_mode,activity_mode", [
    ("driving", "driving"),
    ("public_transit", "public_transit"),
])
async def test_canonical_route_query_modes_bind_and_revalidate(composition, query_mode, activity_mode):
    """查询工具接受 canonical 词表后，持久化记录中的 driving/public_transit 必须可绑定。"""
    store = composition.persistence.research_store
    key = store.record(thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_route",
        query={"origin": "西安", "destination": "华阴", "transport_mode": query_mode},
        result={"result": {"capability": {"state": "available"},
                           "duration_minutes": 130, "distance_km": 120}})
    accepted = await submit(composition, "add", day_index=1,
        **transport(route_record_id=key, observation_ids=[key], mode=activity_mode))
    assert accepted.ok, accepted.error_message
    item = ActivityPlan.from_payload(saved(composition, accepted).payload).days[0].items[0]
    assert item.mode == activity_mode and item.route_record_id == key
    # 后续编辑仍须通过路线绑定校验（日程与绑定失效校验共用归一逻辑）。
    revision = saved(composition, accepted)
    dining = await submit(composition, "add", revision=revision.revision_id, day_index=1,
                          kind="rest", title="休息")
    assert dining.ok, dining.error_message


@pytest.mark.asyncio
async def test_auto_route_binding_accepts_canonical_query_mode(composition):
    store = composition.persistence.research_store
    key = store.record(thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_route",
        query={"origin": "西安", "destination": "华阴", "transport_mode": "driving"},
        result={"result": {
            "endpoints": {"origin": {"name": "西安", "admin_region": ""},
                          "destination": {"name": "华阴", "admin_region": ""}},
            "capability": {"state": "available"},
            "duration_minutes": 65, "distance_km": 120}})
    accepted = await submit(composition, "add", day_index=1, **transport())
    assert accepted.ok, accepted.error_message
    item = ActivityPlan.from_payload(saved(composition, accepted).payload).days[0].items[0]
    assert item.mode == "driving" and item.route_record_id == key


@pytest.mark.asyncio
async def test_walking_route_binding_rejected_as_not_measurable(composition):
    """步行/骑行/航班没有可绑定的路线测量：不得把自驾/公交记录绑到它们上。"""
    store = composition.persistence.research_store
    key = store.record(thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_route",
        query={"origin": "西安", "destination": "华阴", "transport_mode": "self_driving"},
        result={"result": {"capability": {"state": "available"}}})
    denied = await submit(composition, "add", day_index=1,
        **transport(route_record_id=key, observation_ids=[key], mode="walking"))
    assert not denied.ok and denied.error_code is ErrorCode.VALIDATION_ERROR
    assert denied.details["kind"] == "route_observation_mismatch"
    assert denied.details["expected"]["transport_mode"] == "walking"
    assert "步行" in denied.details["next_step"]


@pytest.mark.asyncio
async def test_walking_transport_saves_unmeasured_without_auto_binding(composition):
    """步行不绑定（也不自动绑定）任何路线测量，编辑照常保存。"""
    store = composition.persistence.research_store
    store.record(thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_route",
        query={"origin": "西安", "destination": "华阴", "transport_mode": "self_driving"},
        result={"result": {"capability": {"state": "available"}}})
    accepted = await submit(composition, "add", day_index=1,
        **transport(mode="walking"))
    assert accepted.ok, accepted.error_message
    item = ActivityPlan.from_payload(saved(composition, accepted).payload).days[0].items[0]
    assert item.mode == "walking" and item.route_record_id is None


@pytest.mark.asyncio
async def test_rail_does_not_bind_public_transport_and_saves_unmeasured(composition):
    """铁路不得借用综合公交/自驾估算；不绑定路线时按未测量保存。"""
    store = composition.persistence.research_store
    driving = store.record(thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_route",
        query={"origin": "西安", "destination": "华阴", "transport_mode": "self_driving"},
        result={"result": {"capability": {"state": "available"}}})
    transit = store.record(thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_route",
        query={"origin": "西安", "destination": "华阴", "transport_mode": "public_transport"},
        result={"result": {"capability": {"state": "available"}}})
    for key in (driving, transit):
        denied = await submit(composition, "add", day_index=1,
            **transport(route_record_id=key, observation_ids=[key], mode="rail"))
        assert not denied.ok and denied.error_code is ErrorCode.VALIDATION_ERROR
        assert denied.details["kind"] == "route_observation_mismatch"
        assert denied.details["expected"]["transport_mode"] == "rail"
        assert "12306" in denied.details["next_step"]
    accepted = await submit(composition, "add", day_index=1,
        **transport(mode="rail"))
    assert accepted.ok, accepted.error_message
    item = ActivityPlan.from_payload(saved(composition, accepted).payload).days[0].items[0]
    assert item.mode == "rail" and item.route_record_id is None


@pytest.mark.asyncio
async def test_route_mode_mismatch_reports_expected_and_recorded_values(composition):
    store = composition.persistence.research_store
    key = store.record(thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_route",
        query={"origin": "西安", "destination": "华阴", "transport_mode": "public_transport"},
        result={"result": {"capability": {"state": "available"}}})
    denied = await submit(composition, "add", day_index=1,
        **transport(route_record_id=key, observation_ids=[key], mode="driving"))
    assert not denied.ok and denied.error_code is ErrorCode.VALIDATION_ERROR
    assert denied.details["kind"] == "route_observation_mismatch"
    assert denied.details["expected"]["transport_mode"] == "self_driving"
    assert denied.details["recorded"]["transport_mode"] == "public_transport"
    assert "lookup_travel_route" in denied.details["next_step"]


@pytest.mark.asyncio
async def test_route_provider_admin_prefix_is_the_same_place(composition):
    """provider 返回带省/市前缀的地点，活动写自然名时不得判成不同路线。"""
    store = composition.persistence.research_store
    key = store.record(thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_route",
        query={"origin": "陕西省西安市", "destination": "陕西省渭南市华阴市",
               "transport_mode": "self_driving"},
        result={"result": {"capability": {"state": "available"}}})
    accepted = await submit(composition, "add", day_index=1,
        **transport(origin="西安", destination="华阴市", route_record_id=key,
                    observation_ids=[key], mode="driving"))
    assert accepted.ok, accepted.error_message
    item = ActivityPlan.from_payload(saved(composition, accepted).payload).days[0].items[0]
    assert item.route_record_id == key


def test_route_same_place_with_different_natural_names_is_accepted():
    """同一地点的不同叫法必须认。

 provider 记 `西安易俗社` / `陕西省西安市碑林区城墙`，活动写
 `易俗社文化街区` / `西安城墙`——逐字比较会判不同，模型只能反复重排，
 一轮 4 次 edit 失败 + 8 次路线重查，烧掉 46 万 token 后"额度用完"。
 """
    from Agent.domain.itinerary.place_identity import same_route_place

    assert same_route_place("西安易俗社", "易俗社文化街区") is True
    assert same_route_place("陕西省西安市碑林区城墙", "西安城墙") is True
    assert same_route_place("陕西省渭南市韩城市韩城古城", "韩城古城") is True


def test_route_place_identity_rejects_city_versus_its_station():
    """放宽边界：城市名与其车站/不同景点仍判不同（不能把市内数字安到别处）。"""
    from Agent.domain.itinerary.place_identity import same_route_place

    assert same_route_place("西安", "西安北站") is False
    assert same_route_place("钟楼", "鼓楼") is False
    assert same_route_place("华清宫", "华清池") is False
    assert same_route_place("咸阳市", "咸阳") is True
    # 同园区分支/不同门：路线数据不能跨段复用
    assert same_route_place("大雁塔南广场", "大雁塔北广场") is False
    assert same_route_place("陕西历史博物馆", "陕西历史博物馆(秦汉馆)") is False
    assert same_route_place("西安城墙(朝阳门)", "西安城墙(永宁门)") is False
    assert same_route_place("西安城墙(永宁门)", "西安城墙(永宁门)") is True


@pytest.mark.asyncio
async def test_route_different_destination_is_still_rejected(composition):
    store = composition.persistence.research_store
    key = store.record(thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_route",
        query={"origin": "陕西省西安市", "destination": "陕西省渭南市华阴市",
               "transport_mode": "self_driving"},
        result={"result": {"capability": {"state": "available"}}})
    denied = await submit(composition, "add", day_index=1,
        **transport(origin="西安", destination="韩城市", route_record_id=key,
                    observation_ids=[key], mode="driving"))
    assert not denied.ok and denied.error_code is ErrorCode.VALIDATION_ERROR
    assert denied.details["kind"] == "route_observation_mismatch"


@pytest.mark.asyncio
async def test_time_overlap_reports_the_day_activity_and_times_without_a_revision(composition):
    denied = await submit(composition, "add_many", day_index=1, activities=[
        {"kind": "rest", "title": "早餐", "start_time": "09:30", "duration_minutes": 87},
        {"kind": "poi", "title": "博物馆", "start_time": "09:30", "duration_minutes": 60},
    ])
    assert not denied.ok and denied.error_code is ErrorCode.VALIDATION_ERROR
    assert "活动时间重叠" in denied.error_message
    assert "第 1 天" in denied.error_message and "第 2 个" in denied.error_message
    assert denied.details["kind"] == "activity_validation"
    assert composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR) == []


@pytest.mark.asyncio
async def test_failed_update_leaves_the_previous_revision_untouched(composition):
    first = await submit(composition, "add_many", day_index=1, activities=[
        {"kind": "rest", "title": "早餐", "start_time": "09:00", "duration_minutes": 60},
        {"kind": "rest", "title": "午休", "start_time": "10:30", "duration_minutes": 60},
    ])
    assert first.ok, first.error_message
    revision = saved(composition, first)
    item_id = ActivityPlan.from_payload(revision.payload).days[0].items[1].activity_id
    denied = await submit(composition, "update", revision=revision.revision_id,
        day_index=1, activity_id=item_id, start_time="09:30")
    assert not denied.ok and denied.error_code is ErrorCode.VALIDATION_ERROR
    assert "活动时间重叠" in denied.error_message
    after = composition.persistence.plan_store.get_plan(revision.plan_id, ACTOR)
    assert after.working_revision_id == revision.revision_id
    assert composition.persistence.plan_store.get_revision(
        revision.revision_id, ACTOR) == revision

@pytest.mark.asyncio
async def test_synthetic_replay_of_the_real_edit_failures_converges(composition):
    """Replay the observed rejection classes with real tool/domain/store paths.

 Each rejected proposal must leave the working revision untouched, cite the
 exact field/record/time to fix, and the next bounded edit must succeed.
 """
    store = composition.persistence.research_store
    heritage = store.record(thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="query_heritage", query={"heritage_id": "heritage-19"},
        result={"ok": True, "items": [{"heritage_id": "heritage-19",
                                       "name": "凤翔木版年画传习场所"}]})
    first = await submit(composition, "add", day_index=1, kind="heritage",
        title="凤翔木版年画传习场所", heritage_id="heritage-19", place=place("西安"))
    assert first.ok, first.error_message
    revision = saved(composition, first)
    bound = ActivityPlan.from_payload(revision.payload).days[0].items[0]
    assert bound.observation_ids == (heritage,)

    route = store.record(thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_route",
        query={"origin": "西安", "destination": "华阴", "transport_mode": "public_transport"},
        result={"result": {"capability": {"state": "available"}, "duration_minutes": 130}})
    binding = await submit(composition, "add", revision=revision.revision_id, day_index=1,
        **transport(route_record_id=route))
    # route_record_id 自动并入 observation_ids 后，剩下的错误若是路线不匹配
    # （记录是 public_transport，活动是 driving），直接报路线不匹配而非手工绑定提示。
    assert not binding.ok and binding.details["kind"] == "route_observation_mismatch"
    moved = await submit(composition, "add", revision=revision.revision_id, day_index=1,
        **transport(destination="华阴", route_record_id=route, observation_ids=[route],
                    mode="public_transit"))
    assert moved.ok, moved.error_message
    revision = saved(composition, moved)

    overlap = await submit(composition, "add_many", revision=revision.revision_id, day_index=1, activities=[
        {"kind": "rest", "title": "第一批休息", "start_time": "09:00", "duration_minutes": 60},
        {"kind": "rest", "title": "第二批休息", "start_time": "09:30", "duration_minutes": 60},
    ])
    assert not overlap.ok and "活动时间重叠" in overlap.error_message
    assert composition.persistence.plan_store.get_plan(revision.plan_id, ACTOR).working_revision_id == revision.revision_id
    rests = await submit(composition, "add_many", revision=revision.revision_id, day_index=1, activities=[
        {"kind": "rest", "title": "第一批休息", "start_time": "09:00", "duration_minutes": 60},
        {"kind": "rest", "title": "第二批休息", "start_time": "10:00", "duration_minutes": 60},
    ])
    assert rests.ok, rests.error_message
    revision = saved(composition, rests)
    second_rest = ActivityPlan.from_payload(revision.payload).days[0].items[3]
    update = await submit(composition, "update", revision=revision.revision_id, day_index=1,
        activity_id=second_rest.activity_id, title="第二批休息（已核对）")
    assert update.ok, update.error_message
    final = saved(composition, update)
    assert final.based_on_revision_id == revision.revision_id
    plan = ActivityPlan.from_payload(final.payload)
    assert plan.days[0].items[3].title == "第二批休息（已核对）"
    assert composition.persistence.plan_store.get_revision(revision.revision_id, ACTOR) == revision
    assert composition.persistence.plan_store.get_plan(final.plan_id, ACTOR).latest_report_id is None



@pytest.mark.asyncio
async def test_update_by_activity_id_infers_day_and_changes_only_that_activity(composition):
    """真实会话回归：按 activity_id 逐项修正时，不应因缺 day_index 而失败。"""
    first = await submit(composition, day_index=1, kind="dining", title="午餐",
                         place=place(), start_time="12:00", duration_minutes=60)
    assert first.ok, first.error_message
    revision = first.content["working_revision_id"]
    activity_id = saved(composition, first).payload["days"][0]["items"][0]["activity_id"]
    updated = await submit(composition, operation="update", revision=revision,
                           activity_id=activity_id, title="午餐（改）", duration_minutes=45)
    assert updated.ok, updated.error_message
    payload = saved(composition, updated).payload
    assert payload["days"][0]["items"][0]["title"] == "午餐（改）"
    assert payload["days"][0]["items"][0]["duration_minutes"] == 45
    assert payload["days"][0]["items"][0]["start_time"] == "12:00"


@pytest.mark.asyncio
async def test_remove_by_activity_id_infers_day(composition):
    first = await submit(composition, day_index=2, kind="rest", title="休息")
    assert first.ok, first.error_message
    revision = first.content["working_revision_id"]
    activity_id = saved(composition, first).payload["days"][0]["items"][0]["activity_id"]
    removed = await submit(composition, operation="remove", revision=revision,
                           activity_id=activity_id)
    assert removed.ok, removed.error_message
    assert list(saved(composition, removed).payload["days"][0]["items"]) == []


def _shrunk_days_composition():
    from Agent.domain.plan_artifacts.plan import PlanRevision

    draft = copy_draft(
        _draft(version=1),
        requirements=(PlanningRequirements()
                      .with_update("departure_location", "西安", "user_input")
                      .with_update("travel_days", 4, "user_input")),
    )
    store = DraftStore(draft)
    plan_store = InMemoryPlanRepository(requirements_reader=store.get_by_thread)
    comp = Composition(SimpleNamespace(
        plan_store=plan_store, planning_store=store, research_store=ResearchStore()))
    plan = plan_store.create_plan(str(uuid4()), THREAD, ACTOR)
    payload = {
        "schema_version": 10, "requirements_version": 1, "requested_days": 4,
        "departure": place("西安"),
        "days": [
            {"day_index": day, "items": [{
                "activity_id": f"a{day}", "kind": "rest", "title": f"第{day}天休息",
                "provenance": {"source": "model"},
            }]} for day in range(1, 5)
        ],
    }
    revision = PlanRevision(
        revision_id=str(uuid4()), plan_id=plan.plan_id, thread_id=THREAD,
        status=RevisionStatus.WORKING, payload=payload, created_by_user_id=ACTOR)
    plan_store.append_working_revision(
        revision, ACTOR, expected_revision_id=None, expected_requirements_version=1)
    # 模拟用户随后把天数由 4 天改为 3 天：需求版本推进但工作稿仍是旧版本。
    store.draft = copy_draft(
        draft, version=2,
        requirements=draft.requirements.with_update(
            "travel_days", 3, "user_input"))
    return comp, plan_store, revision


@pytest.mark.asyncio
async def test_reducing_travel_days_lets_replace_days_drop_stale_day():
    comp, plan_store, revision = _shrunk_days_composition()
    result = await submit(comp, "replace_days", revision=revision.revision_id, days=[
        {"day_index": day, "items": [{"kind": "rest", "title": f"新第{day}天"}]}
        for day in (1, 2, 3)])
    assert result.ok, result.error_message
    saved_revision = plan_store.get_revision(result.content["working_revision_id"], ACTOR)
    assert saved_revision.payload["requirements_version"] == 2
    assert saved_revision.payload["requested_days"] == 3
    assert [day["day_index"] for day in saved_revision.payload["days"]] == [1, 2, 3]
    assert result.content["change_summary"]["dropped_days"] == [4]


@pytest.mark.asyncio
@pytest.mark.parametrize("as_batch", [False, True])
async def test_reducing_travel_days_lets_remove_target_stale_day(as_batch):
    comp, plan_store, revision = _shrunk_days_composition()
    arguments = ({"activity_ids": ["a4"]} if as_batch else {"activity_id": "a4"})
    result = await submit(comp, "remove", revision=revision.revision_id, **arguments)
    assert result.ok, result.error_message
    saved_revision = plan_store.get_revision(result.content["working_revision_id"], ACTOR)
    assert saved_revision.payload["requirements_version"] == 2
    assert saved_revision.payload["requested_days"] == 3
    assert [day["day_index"] for day in saved_revision.payload["days"]] == [1, 2, 3]
    assert result.content["change_summary"]["dropped_days"] == [4]


@pytest.mark.asyncio
async def test_converting_heritage_to_rest_drops_heritage_identity(composition):
    """把非遗活动改成休息时，旧 heritage_id/observation_ids 不能拖着模型反复失败。"""
    from Agent.domain.plan_artifacts.plan import PlanRevision
    draft = composition.persistence.planning_store.draft
    payload = ActivityPlan.from_payload({
        "schema_version": 10, "requirements_version": draft.version,
        "departure": place("西安"),
        "days": [{"day_index": 1, "items": [{
            "activity_id": "h1", "kind": "heritage", "title": "社火脸谱观摩",
            "heritage_id": "heritage-2", "place": place("西安"),
            "start_time": "09:00", "duration_minutes": 90,
            "provenance": {"source": "model"}}]}]}).to_payload()
    plan = composition.persistence.plan_store.create_plan(str(uuid4()), THREAD, ACTOR)
    revision = PlanRevision(revision_id=str(uuid4()), plan_id=plan.plan_id, thread_id=THREAD,
        status=RevisionStatus.WORKING, payload=payload, created_by_user_id=ACTOR)
    composition.persistence.plan_store.append_working_revision(revision, ACTOR,
        expected_revision_id=None, expected_requirements_version=draft.version)
    result = await submit(composition, operation="update", revision=revision.revision_id,
                          activity_id="h1", kind="rest", title="上午自由休息")
    assert result.ok, result.error_message
    item = saved(composition, result).payload["days"][0]["items"][0]
    assert item["kind"] == "rest" and item["heritage_id"] is None
    assert list(item["observation_ids"]) == []


@pytest.mark.asyncio
async def test_new_non_heritage_activity_cannot_carry_heritage_id(composition):
    result = await submit(composition, day_index=1, kind="rest", title="休息",
                          heritage_id="heritage-2")
    assert not result.ok
    assert result.details["field"] == "heritage_id"
    assert "heritage" in result.error_message


@pytest.mark.asyncio
async def test_update_locates_activity_by_unique_title_when_id_is_stale(composition):
    """模型用标题/旧 ID 时，唯一匹配可自动定位；不得误编辑。"""
    accepted = await submit(composition, "replace_days", days=[
        {"day_index": 1, "items": [
            {"kind": "poi", "title": "社火博物馆", "place": place("社火博物馆"),
             "start_time": "10:00", "duration_minutes": 60},
            {"kind": "rest", "title": "午后休息", "start_time": "14:00", "duration_minutes": 60},
        ]},
    ])
    assert accepted.ok, accepted.error_message
    before = saved(composition, accepted)
    changed = await submit(composition, "update", revision=before.revision_id,
                           activity_id="社火博物馆", start_time="11:00")
    assert changed.ok, changed.error_message
    plan = ActivityPlan.from_payload(saved(composition, changed).payload)
    first = plan.days[0].items[0]
    assert first.start_time == "11:00" and first.title == "社火博物馆"
    assert plan.days[0].items[1].title == "午后休息"


@pytest.mark.asyncio
async def test_update_refuses_ambiguous_title_instead_of_guessing(composition):
    accepted = await submit(composition, "replace_days", days=[
        {"day_index": 1, "items": [{"kind": "rest", "title": "休息"}]},
        {"day_index": 2, "items": [{"kind": "rest", "title": "休息"}]},
    ])
    assert accepted.ok, accepted.error_message
    before = saved(composition, accepted)
    denied = await submit(composition, "update", revision=before.revision_id,
                          activity_id="休息", start_time="11:00")
    assert not denied.ok and denied.error_code is ErrorCode.VALIDATION_ERROR
    assert denied.details["kind"] == "activity_ambiguous"
    assert len(denied.details["candidates"]) == 2
    after = composition.persistence.plan_store.get_plan(
        composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR)[0].plan_id, ACTOR)
    assert after.working_revision_id == before.revision_id


@pytest.mark.asyncio
async def test_fail_then_success_keeps_saved_revision_and_success_receipt(composition):
    """先失败后成功：成功落稿保留，成功回执对收尾可见。

 同一轮里多次提交时，保存状态以最后一次成功回执为准——早前的失败
 （这里用与已有时段重叠的 edit）不改变其后成功的结果，成功回执带
 saved_statement 供模型分层收尾。
 """
    first = await submit(composition, "replace_days", days=[
        {"day_index": 1, "items": [
            {"kind": "transport", "title": "西安 → 凤翔", "origin": place("西安"),
             "destination": place("宝鸡市凤翔区"), "mode": "public_transit",
             "start_time": "08:30", "duration_minutes": 195},
            {"kind": "dining", "title": "凤翔午饭", "start_time": "12:40", "duration_minutes": 60},
        ]},
    ])
    assert first.ok, first.error_message
    revision = saved(composition, first)
    identity = saved(composition, first).payload["days"][0]["items"][0]["activity_id"]
    # 失败尝试：把交通开始时间改到与午饭重叠（12:40 前未结束）
    failed = await submit(composition, "update", revision=revision.revision_id,
                          day_index=1, activity_id=identity,
                          start_time="11:30", duration_minutes=195)
    assert not failed.ok
    # 成功尝试：合法时间
    success = await submit(composition, "update", revision=revision.revision_id,
                           day_index=1, activity_id=identity,
                           start_time="09:30", duration_minutes=180)
    assert success.ok, success.error_message
    summary = success.content["change_summary"]
    assert "已保存" in summary["saved_statement"]
    # 成功落稿仍在：工作稿指向新 revision，内容为 09:30
    saved_revision = saved(composition, success)
    plan = composition.persistence.plan_store.get_plan(saved_revision.plan_id, ACTOR)
    assert plan.working_revision_id == saved_revision.revision_id
    assert saved_revision.payload["days"][0]["items"][0]["start_time"] == "09:30"
    # 失败尝试没有留下 revision（历史里只有最初成功 + 最后成功）
    revisions = composition.persistence.plan_store.list_revisions(
        saved_revision.plan_id, ACTOR)
    assert len(revisions) == 2


@pytest.mark.asyncio
async def test_success_then_failure_keeps_saved_revision(composition):
    """先成功后失败：后续失败不把已保存的落稿回滚。"""
    first = await submit(composition, "replace_days", days=[
        {"day_index": 1, "items": [
            {"kind": "transport", "title": "西安 → 凤翔", "origin": place("西安"),
             "destination": place("宝鸡市凤翔区"), "mode": "public_transit",
             "start_time": "08:30", "duration_minutes": 195},
            {"kind": "dining", "title": "凤翔午饭", "start_time": "12:40", "duration_minutes": 60},
        ]},
    ])
    assert first.ok, first.error_message
    revision = saved(composition, first)
    identity = saved(composition, first).payload["days"][0]["items"][0]["activity_id"]
    # 成功：09:30 出发
    success = await submit(composition, "update", revision=revision.revision_id,
                           day_index=1, activity_id=identity,
                           start_time="09:30", duration_minutes=180)
    assert success.ok, success.error_message
    saved_revision = saved(composition, success)
    # 后续失败尝试（起点与前一落点不符）
    failed = await submit(composition, "update", revision=saved_revision.revision_id,
                          day_index=1, activity_id=identity,
                          origin=place("咸阳市"))
    assert not failed.ok
    # 工作稿仍指向成功落稿，内容不变
    plan = composition.persistence.plan_store.get_plan(saved_revision.plan_id, ACTOR)
    assert plan.working_revision_id == saved_revision.revision_id
    current = composition.persistence.plan_store.get_revision(
        plan.working_revision_id, ACTOR)
    assert current.payload["days"][0]["items"][0]["start_time"] == "09:30"


@pytest.mark.asyncio
async def test_change_summary_reports_whole_run_against_baseline(composition):
    """整轮变化以"请求开始时的工作稿"为基准。

 同一 Run 多次提交（徒步 240→150→90 分钟）时，最后一次回执的
 since_run_start 必须对比基线（240）而不是上一次提交（150）——
 否则回复会把"4 小时→1.5 小时"说成"只少 30 分钟"。
 """
    import json as _json

    first = await submit(composition, "replace_days", days=[
        {"day_index": 1, "items": [
            {"kind": "transport", "title": "西安 → 凤翔", "origin": place("西安"),
             "destination": place("宝鸡市凤翔区"), "mode": "public_transit",
             "start_time": "08:30", "duration_minutes": 195},
        ]},
        {"day_index": 2, "items": [
            {"kind": "poi", "title": "太平国家森林公园徒步（轻松版）",
             "start_time": "09:30", "duration_minutes": 240},
        ]},
    ])
    assert first.ok, first.error_message
    baseline = saved(composition, first).revision_id
    identity = saved(composition, first).payload["days"][1]["items"][0]["activity_id"]

    class _Reader:
        def read(self, **kwargs):
            body = {"calls": [{"name": "read_working_draft",
                               "arguments": {}}],
                    "results": [{"ok": True, "content": {
                        "working_revision_id": baseline}}]}
            return {"entries": [{"text": _json.dumps(body, ensure_ascii=False)}],
                    "total_entries": 1, "next_start_index": None}

    context = {"_execution_history_reader": _Reader()}

    tool = next(t for t in build_edit_working_draft_tools(lambda: composition)
                if t.descriptor.name == "update_activity")

    async def edit(**arguments):
        return await tool.func(
            expected_draft_version=composition.persistence.planning_store.draft.version,
            actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
            is_cancelled=lambda: False, execution_context=context, **arguments)

    second = await edit(expected_revision_id=baseline,
                        day_index=2, activity_id=identity, duration_minutes=150)
    assert second["change_summary"]["working_revision_id"]
    step2 = second["change_summary"]["working_revision_id"]
    # 第二次提交（模型视角：只改 90）——回执必须给出 240→90 的整轮差异
    third = await edit(expected_revision_id=step2,
                       day_index=2, activity_id=identity, duration_minutes=90)
    summary = third["change_summary"]["since_run_start"]
    assert summary["baseline_revision_id"] == baseline
    assert summary["changed_days"] == [2]
    assert summary["unchanged_days"] == [1]
    walked = [row for row in summary["changed_activities"]
              if row["change"] == "modified"
              and row["changed_fields"].get("duration_minutes")]
    assert walked, summary
    assert walked[0]["changed_fields"]["duration_minutes"] == {"old": 240, "new": 90}


def test_iter_history_entries_reads_truncated_entry_across_segments():
    """归档条目 >2,000 字符时按 next_text_offset 续读后解析。

 真实 ExecutionHistoryReader 单条最多返回 2,000 字符；消费方只读一次会
 拿到截断 JSON（解析失败、基线/已读进度丢失）。这里用真实 reader 与
 超长条目验证跨段拼接，同时确认读取有界。
 """
    from Agent.runtime.execution.run_context import ExecutionHistoryReader, iter_history_entries

    big = {"calls": [{"name": "read_working_draft", "arguments": {}}],
           "results": [{"ok": True, "content": {
               "working_revision_id": "rev-abc",
               "pad": "x" * 8000}}]}
    assert len(json.dumps(big, ensure_ascii=False)) > 8000
    reader = ExecutionHistoryReader([big], run_id="r1", thread_id="t1",
                                     actor_user_id="u1")
    bodies = [body for _index, body in iter_history_entries(
        reader, run_id="r1", thread_id="t1", actor_user_id="u1")]
    assert len(bodies) == 1
    assert bodies[0]["results"][0]["content"]["working_revision_id"] == "rev-abc"
    assert len(bodies[0]["results"][0]["content"]["pad"]) == 8000
    # 有界读取：条目数上限生效（3 条只取 2 条）
    reader3 = ExecutionHistoryReader([big, big, big], run_id="r1", thread_id="t1",
                                     actor_user_id="u1")
    limited = list(iter_history_entries(
        reader3, run_id="r1", thread_id="t1", actor_user_id="u1", max_entries=2))
    assert len(limited) == 2


@pytest.mark.asyncio
async def test_unreliable_kind_pairing_reports_added_removed_not_duration(composition):
    """同 kind 同顺序不足以证明同一活动。

 baseline day2 的 poi「甲馆参观」与最终稿的 poi「乙园体验」标题无共同
 证据：不得配对成"时长变化"，应如实列为删除+新增并给出 pairing_note。
 """
    first = await submit(composition, "replace_days", days=[
        {"day_index": 1, "items": [
            {"kind": "poi", "title": "甲馆参观", "start_time": "09:00",
             "duration_minutes": 120},
        ]},
        {"day_index": 2, "items": [
            {"kind": "poi", "title": "乙园体验", "start_time": "14:00",
             "duration_minutes": 90},
        ]},
    ])
    assert first.ok, first.error_message
    baseline = saved(composition, first).revision_id

    class _Reader:
        def read(self, **kwargs):
            body = {"calls": [{"name": "read_working_draft", "arguments": {}}],
                    "results": [{"ok": True, "content": {
                        "working_revision_id": baseline}}]}
            return {"entries": [{"text": json.dumps(body, ensure_ascii=False)}],
                    "total_entries": 1, "next_start_index": None}

    tool = next(t for t in build_edit_working_draft_tools(lambda: composition)
                if t.descriptor.name == "replace_itinerary_days")

    async def edit(**arguments):
        return await tool.func(
            expected_draft_version=composition.persistence.planning_store.draft.version,
            actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
            is_cancelled=lambda: False,
            execution_context={"_execution_history_reader": _Reader()},
            **arguments)

    # 把 day2 的「乙园体验」替换成另一个活动（标题无共同证据）
    updated_days = [
        {"day_index": 1, "items": [
            {"kind": "poi", "title": "甲馆参观", "start_time": "09:00",
             "duration_minutes": 120},
        ]},
        {"day_index": 2, "items": [
            {"kind": "poi", "title": "丙山登顶", "start_time": "08:00",
             "duration_minutes": 240},
        ]},
    ]
    result = await edit(expected_revision_id=baseline,
                        days=updated_days)
    summary = result["change_summary"]["since_run_start"]
    assert summary["changed_days"] == [2]
    changes = {(row["change"], row["title"]) for row in summary["changed_activities"]}
    assert ("added", "丙山登顶") in changes
    assert ("removed", "乙园体验") in changes
    assert not any("duration_minutes" in (row.get("changed_fields") or {})
                   for row in summary["changed_activities"])
    assert "pairing_note" in summary


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["absent", "timeout", "empty", "other", "oversize", "match"])
async def test_opening_hours_only_come_from_matching_detail(composition, mode):
    """模型回传的时段与其它 POI 的详情均不能成为地图原文。"""
    class Provider:
        async def get_poi_detail(self, poi_id):
            if mode == "timeout":
                raise TimeoutError
            hit = SimpleNamespace(poi_id="P2" if mode == "other" else poi_id,
                                  opening_hours="开" * 501 if mode == "oversize" else "每天 09:00-17:00")
            return SimpleNamespace(hit=None if mode == "empty" else hit)

    tools = build_edit_working_draft_tools(
        lambda: composition, poi_provider=None if mode == "absent" else Provider())
    add = next(t for t in tools if t.descriptor.name == "add_activities")
    result = await add.func(
        expected_draft_version=1, expected_revision_id=None, day_index=1,
        actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN, is_cancelled=lambda: False,
        activities=[{"kind": "poi", "title": "手艺馆参观",
                     "place": {"place_id": "P1", "name": "手艺馆",
                               "opening_hours": "全年 全天不开放"}}])
    saved = composition.persistence.plan_store.get_revision(result["working_revision_id"], ACTOR)
    location = ActivityPlan.from_payload(saved.payload).days[0].items[0].place
    assert location.place_id == "P1"
    assert location.opening_hours == ("每天 09:00-17:00" if mode == "match" else "")


@pytest.mark.asyncio
async def test_edit_enriches_opening_hours_and_surfaces_conflict():
    """落稿时按 place_id 补营业时间原文；闭馆日参观保存但记为冲突发现项。"""
    from Agent.domain.itinerary.travel_planning import (
        CapabilityState, CapabilityStatus, PoiDetail, PoiHit)
    from Agent.domain.itinerary.working_plan import planning_completion_gap

    requirements = (PlanningRequirements()
                    .with_update("departure_location", "西安", "user_input")
                    .with_update("plan_date", "2026-12-14", "user_input")
                    .with_update("travel_days", 1, "user_input"))
    draft = PlanningDraft(
        draft_id=str(uuid4()), thread_id=THREAD, actor_user_id=ACTOR,
        status=PlanningDraftStatus.COLLECTING, requirements=requirements,
        manual_preferences=(), favorite_preferences=(), version=1,
        created_at="2026-09-28T00:00:00+00:00", updated_at="2026-09-28T00:00:00+00:00")
    store = DraftStore(draft)
    comp = Composition(SimpleNamespace(
        plan_store=InMemoryPlanRepository(requirements_reader=store.get_by_thread),
        planning_store=store, research_store=ResearchStore()))

    class _Poi:
        async def get_poi_detail(self, poi_id):
            return PoiDetail(
                capability=CapabilityStatus(
                    state=CapabilityState.AVAILABLE, provider="fake_poi"),
                hit=PoiHit(
                    poi_id=poi_id, name="西安关中民俗艺术博物院",
                    opening_hours="全年 周二–周日 09:00–17:00开放；全年 周一 全天不开放"))

    tool = next(t for t in build_edit_working_draft_tools(
        lambda: comp, poi_provider=lambda: _Poi())
        if t.descriptor.name == "replace_itinerary_days")
    result = await tool.func(
        expected_draft_version=1,
        expected_revision_id=None,
        days=[{"day_index": 1, "items": [
            {"kind": "poi", "title": "西安关中民俗艺术博物院：关中宅院与民俗器物",
             "place": {"place_id": "B001TEST", "name": "西安关中民俗艺术博物院"},
             "start_time": "14:00", "duration_minutes": 150},
        ]}],
        actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False)
    assert result["working_revision_id"]
    saved = comp.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR)[0]
    revision = comp.persistence.plan_store.get_revision(
        saved.working_revision_id, ACTOR)
    plan = ActivityPlan.from_payload(revision.payload)
    item = plan.days[0].items[0]
    assert "周一" in item.place.opening_hours
    conflicts = [f for f in plan.findings() if f.code == "opening_hours_conflict"]
    assert len(conflicts) == 1
    assert "不开放" in conflicts[0].message
    gap = planning_completion_gap(draft, plan)
    assert gap is not None and "不开放" in gap


@pytest.mark.asyncio
async def test_edit_reuses_saved_opening_hours_and_only_fetches_new_place():
    """局部编辑不得重查全量 POI 详情：已保存时段直接复用，只补新地点。"""
    from Agent.domain.itinerary.travel_planning import (
        CapabilityState, CapabilityStatus, PoiDetail, PoiHit)

    requirements = (PlanningRequirements()
                    .with_update("departure_location", "西安", "user_input")
                    .with_update("plan_date", "2026-12-14", "user_input")
                    .with_update("travel_days", 1, "user_input"))
    draft = PlanningDraft(
        draft_id=str(uuid4()), thread_id=THREAD, actor_user_id=ACTOR,
        status=PlanningDraftStatus.COLLECTING, requirements=requirements,
        manual_preferences=(), favorite_preferences=(), version=1,
        created_at="2026-09-28T00:00:00+00:00", updated_at="2026-09-28T00:00:00+00:00")
    store = DraftStore(draft)
    comp = Composition(SimpleNamespace(
        plan_store=InMemoryPlanRepository(requirements_reader=store.get_by_thread),
        planning_store=store, research_store=ResearchStore()))

    calls = []

    class _Poi:
        async def get_poi_detail(self, poi_id):
            calls.append(poi_id)
            return PoiDetail(
                capability=CapabilityStatus(
                    state=CapabilityState.AVAILABLE, provider="fake_poi"),
                hit=PoiHit(poi_id=poi_id, name=poi_id,
                           opening_hours=f"{poi_id} 09:00-17:00"))

    tools = {tool.descriptor.name: tool for tool in build_edit_working_draft_tools(
        lambda: comp, poi_provider=lambda: _Poi())}
    replace = tools["replace_itinerary_days"]
    update = tools["update_activity"]
    add = tools["add_activities"]
    common = dict(actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
                  is_cancelled=lambda: False)

    first = await replace.func(
        expected_draft_version=1, expected_revision_id=None,
        days=[{"day_index": 1, "items": [
            {"kind": "poi", "title": "甲", "place": {"place_id": "P1", "name": "甲"},
             "start_time": "09:00", "duration_minutes": 60},
            {"kind": "poi", "title": "乙", "place": {"place_id": "P2", "name": "乙"},
             "start_time": "10:00", "duration_minutes": 60},
        ]}], **common)
    assert sorted(calls) == ["P1", "P2"]
    revision = comp.persistence.plan_store.get_revision(first["working_revision_id"], ACTOR)
    item_id = ActivityPlan.from_payload(revision.payload).days[0].items[0].activity_id

    calls.clear()
    updated = await update.func(
        expected_draft_version=1, expected_revision_id=revision.revision_id,
        activity_id=item_id, title="甲改", **common)
    assert calls == [], "修改活动标题不得重查已有地点的营业时间"
    after_update = comp.persistence.plan_store.get_revision(
        updated["working_revision_id"], ACTOR)
    hours = {item.place.place_id: item.place.opening_hours
             for item in ActivityPlan.from_payload(after_update.payload).days[0].items}
    assert hours == {"P1": "P1 09:00-17:00", "P2": "P2 09:00-17:00"}

    added = await add.func(
        expected_draft_version=1, expected_revision_id=after_update.revision_id,
        day_index=1, activities=[{
            "kind": "poi", "title": "丙", "place": {"place_id": "P3", "name": "丙"},
            "start_time": "11:00", "duration_minutes": 60}], **common)
    assert calls == ["P3"], "新增活动只应查询新增地点的详情"
    final = comp.persistence.plan_store.get_revision(added["working_revision_id"], ACTOR)
    hours = {item.place.place_id: item.place.opening_hours
             for item in ActivityPlan.from_payload(final.payload).days[0].items}
    assert hours == {"P1": "P1 09:00-17:00", "P2": "P2 09:00-17:00",
                     "P3": "P3 09:00-17:00"}

    calls.clear()
    changed = await update.func(
        expected_draft_version=1, expected_revision_id=final.revision_id,
        activity_id=item_id, place={"place_id": "P1", "name": "甲",
                                   "opening_hours": "全天开放"}, **common)
    assert not calls
    saved = comp.persistence.plan_store.get_revision(changed["working_revision_id"], ACTOR)
    assert ActivityPlan.from_payload(saved.payload).days[0].items[0].place.opening_hours == hours["P1"]


def test_edit_descriptors_keep_version_optional_and_new_items_forbid_activity_id():
    """编辑工具契约：版本参数可选（服务端按 Run 快照对齐，执行期 CAS 不变）；
    新活动不暴露 activity_id（由服务端生成）。"""
    descriptors = {d.name: d for d in edit_working_draft_descriptors()}
    for name in ("replace_itinerary_days", "add_activities", "update_activity",
                 "remove_activities", "reorder_activities", "move_activity"):
        schema = descriptors[name].input_schema
        assert "expected_revision_id" not in schema.get("required", []), name
        assert "expected_revision_id" in schema["properties"], name
        assert "expected_draft_version" in schema["properties"], name
    replace_item = (descriptors["replace_itinerary_days"].input_schema["properties"]
                    ["days"]["items"]["properties"]["items"]["items"])
    add_item = (descriptors["add_activities"].input_schema["properties"]
                ["activities"]["items"])
    assert "activity_id" not in replace_item["properties"]
    assert "activity_id" not in add_item["properties"]
    # 修改已有活动仍用 update_activity 的顶层 activity_id 定位
    assert "activity_id" in descriptors["update_activity"].input_schema["properties"]
    assert "activity_id" in descriptors["update_activity"].input_schema["required"]


@pytest.mark.asyncio
async def test_new_item_activity_id_is_rejected_by_tool_schema(composition):
    """真实执行器路径：新活动带 activity_id 被 JSON Schema 拒绝且不产生 revision。"""
    executor = _executor(composition)
    result = await executor.execute_one(ToolCallRequest(
        tool_call_id="schema-activity-id", name="replace_itinerary_days",
        arguments={"expected_draft_version": 1, "expected_revision_id": None,
                   "days": [{"day_index": 1, "items": [
                       {"activity_id": "d1-a1", "kind": "rest", "title": "休整"}]}]},
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN, is_cancelled=lambda: False)
    assert not result.ok
    assert result.error_code is ErrorCode.VALIDATION_ERROR
    assert result.details["violations"]
    violations = result.details["violations"]
    extra = next(v for v in violations if v["constraint"] == "additionalProperties")
    assert extra["unexpected_fields"] == ["activity_id"]
    assert "unexpected_fields" in result.details["next_step"]
    assert composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR) == []


@pytest.mark.asyncio
async def test_edit_tool_requires_expected_revision_id_argument(composition):
    executor = _executor(composition)
    result = await executor.execute_one(ToolCallRequest(
        tool_call_id="missing-revision", name="replace_itinerary_days",
        arguments={"expected_draft_version": 1,
                   "days": [{"day_index": 1, "items": [{"kind": "rest", "title": "休息"}]}]},
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN, is_cancelled=lambda: False)
    assert not result.ok
    assert "expected_revision_id" in (result.error_message or "")


@pytest.mark.asyncio
async def test_new_item_activity_id_is_rejected_with_actionable_detail(composition):
    """直接调用工具实现（绕过 schema）也要给可执行原因，而不是无细节的引用错误。"""
    tool = build_edit_working_draft_tools(lambda: composition)[0]
    with pytest.raises(HarnessRuntimeError) as exc_info:
        await tool.func(
            expected_draft_version=1, expected_revision_id=None,
            days=[{"day_index": 1, "items": [
                {"activity_id": "d1-a1", "kind": "rest", "title": "渭南市区休整"}]}],
            actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
            is_cancelled=lambda: False,
        )
    details = exc_info.value.error.details or {}
    assert details["kind"] == "activity_id_not_allowed"
    assert details["activity"]["title"] == "渭南市区休整"
    assert "update_activity" in exc_info.value.error.message


@pytest.mark.asyncio
@pytest.mark.parametrize("with_day_index", [False, True])
async def test_truncated_activity_id_reports_full_uuid_candidate(composition, with_day_index):
    """模型截断 activity_id 时，错误应给出完整 UUID 候选而不是只说目标不存在。"""
    first = await submit(composition, "replace_days", days=[
        {"day_index": 1, "items": [{"kind": "rest", "title": "午间休息"}]}])
    assert first.ok, first.error_message
    revision = saved(composition, first)
    full_id = ActivityPlan.from_payload(revision.payload).days[0].items[0].activity_id
    arguments = {"activity_id": full_id[:8], "time_note": "午间休息改"}
    if with_day_index:
        arguments["day_index"] = 1
    denied = await submit(composition, "update", revision=revision.revision_id,
                          **arguments)
    assert not denied.ok and denied.error_code is ErrorCode.VALIDATION_ERROR
    details = denied.details
    assert details["kind"] == "activity_id_incomplete"
    assert details["candidate"]["activity_id"] == full_id
    assert "完整 UUID" in details["next_step"]
    assert full_id in denied.error_message


def test_edit_operation_value_error_keeps_specific_reason(composition):
    result = asyncio.run(submit(composition, "replace_days", days=[
        {"day_index": 1, "items": [{"kind": "rest", "title": "安排一"}]},
        {"day_index": 1, "items": [{"kind": "rest", "title": "安排二"}]},
    ]))
    assert not result.ok
    assert result.details["kind"] == "edit_request_invalid"
    assert "重复指定日期" in result.error_message
    assert "重复指定日期" in result.details["reason"]


def _requirements(**fields):
    requirements = PlanningRequirements()
    for field, value in fields.items():
        requirements = requirements.with_update(field, value, "user_input")
    return requirements


@pytest.mark.asyncio
async def test_limited_visit_protects_boundaries_and_excludes_self_arranged(composition):
    store = composition.persistence.planning_store
    req = _requirements(travel_days=2, self_arranged=["往返", "餐饮", "住宿"],
                        time_windows=["1@09:30-11:30", "2@14:00-16:00"])
    store.draft = copy_draft(store.draft, requirements=req)
    items = [{"kind": "poi", "place": place("展厅"), "title": "参观",
              "start_time": "09:30", "duration_minutes": 120}]
    days = [{"day_index": 1, "items": items}, {"day_index": 2, "items": [
        {**items[0], "start_time": "14:00"}]}]
    for start in ("09:29", "09:31", "11:30"):
        items[0]["start_time"] = start
        response = await submit(composition, "replace_days", days=days)
        assert not response.ok and response.details["kind"] == "outside_visit_window"
    items[0]["start_time"] = "09:30"
    response = await submit(composition, "replace_days", days=days)
    assert response.ok, response.error_message
    revision = saved(composition, response)
    plan = ActivityPlan.from_payload(revision.payload)
    delivery = delivery_status(store.draft, revision, plan)
    assert delivery["readiness_ready"] and not delivery["meal_gap_days"]
    assert not {"return_unclosed", "meal_uncovered", "lodging_coverage_incomplete"}.intersection(
        row["code"] for row in delivery["advisories"])
    from Agent.orchestration.report.simplified_report import build_trip_facts
    facts = build_trip_facts(plan.to_payload(), [])
    assert facts["lodging"]["self_arranged_nights"] == 1
    assert not facts["coverage"]["meal_gap_days"]
    assert not list(plan.scope_findings())


def _working_payload(day_items, *, requested_days=1, plan_date="2026-12-14",
                     requirements_version=1):
    return {
        "schema_version": 10,
        "requirements_version": requirements_version,
        "requested_days": requested_days,
        "departure": place("西安"),
        "round_trip_required": False,
        "days": [{"day_index": 1, "plan_date": plan_date, "items": day_items}],
    }


def test_report_readiness_distinguishes_coverage_from_arrangement_and_verification(composition):
    """日期覆盖（partial）、事实核实（verification）与报告就绪是不同维度。"""
    from Agent.domain.itinerary.working_plan import working_view
    draft = copy_draft(
        composition.persistence.planning_store.draft,
        requirements=_requirements(
            departure_location="西安", travel_days=2, travel_mode="public_transport"))
    payload = _working_payload([{
        "activity_id": "a1", "kind": "rest", "title": "休息",
        "provenance": {"source": "model"},
    }], requested_days=2, requirements_version=draft.version)
    plan = ActivityPlan.from_payload(payload)
    revision = SimpleNamespace(revision_id="rev-partial", payload=payload)
    status = delivery_status(draft, revision, plan)
    assert status["can_generate_report"] is True
    assert status["itinerary_state"] == "partial"
    assert status["state_label"] == "部分日期已安排"
    assert status["report_readiness"] == "partial"
    assert status["planned_days"] == [1]
    advisory = next(item for item in status["advisories"]
                    if item["code"] == "requested_days_incomplete")
    assert advisory["label"] == "第 2 天未安排"
    view = working_view(draft, SimpleNamespace(plan_id="p1", latest_report_id=None),
                        revision, plan)
    assert view["missing_day_indices"] == [2]
    assert view["delivery"]["report_readiness"] == "partial"


def test_complete_day_coverage_has_complete_readiness_without_claiming_verification(composition):
    draft = copy_draft(
        composition.persistence.planning_store.draft,
        requirements=_requirements(
            departure_location="西安", travel_days=1, travel_mode="public_transport"))
    payload = _working_payload([{
        "activity_id": "a1", "kind": "rest", "title": "休息",
        "provenance": {"source": "model"},
    }], requirements_version=draft.version)
    plan = ActivityPlan.from_payload(payload)
    status = delivery_status(draft, SimpleNamespace(revision_id="rev", payload=payload), plan)
    assert status["can_generate_report"] is True
    assert status["itinerary_state"] == "ready"
    assert status["state_label"] == "全部日期已安排"
    assert status["report_readiness"] == "complete"
    # 非关键建议项缺失仍在 advisories 中提示，但不阻塞就绪
    assert any(item["code"] == "requirement_missing" for item in status["advisories"])


def test_opening_hours_conflict_separates_decision_from_optional_candidate(composition):
    from Agent.domain.itinerary.working_plan import planning_completion_gap, working_view
    draft = copy_draft(
        composition.persistence.planning_store.draft,
        requirements=_requirements(
            departure_location="西安", travel_days=1, travel_mode="public_transport"))
    museum = {**place("博物馆"), "opening_hours": "周一至周日 09:00-12:00,15:00-18:00"}

    def build(kind):
        payload = _working_payload([{
            "activity_id": "a1", "kind": kind, "title": "参观博物馆",
            "place": museum, "start_time": "13:30", "duration_minutes": 120,
            "provenance": {"source": "model"},
        }], requirements_version=draft.version)
        plan = ActivityPlan.from_payload(payload)
        revision = SimpleNamespace(revision_id="rev", payload=payload)
        return payload, plan, revision

    payload, plan, revision = build("poi")
    status = delivery_status(draft, revision, plan)
    assert status["report_readiness"] == "needs_decision"
    assert status["state_label"] == "全部日期已安排"
    assert planning_completion_gap(draft, plan) is not None
    view = working_view(draft, SimpleNamespace(plan_id="p1", latest_report_id=None),
                        revision, plan)
    row = next(item for item in view["findings"]
               if item["code"] == "opening_hours_conflict")
    assert row["category"] == "decision"

    optional_payload, optional_plan, optional_revision = build("optional")
    optional_status = delivery_status(draft, optional_revision, optional_plan)
    assert optional_status["report_readiness"] == "complete"
    assert planning_completion_gap(draft, optional_plan) is None


def test_unmeasured_route_is_partial_and_verification_not_decision(composition):
    from Agent.domain.itinerary.working_plan import working_view
    draft = copy_draft(
        composition.persistence.planning_store.draft,
        requirements=_requirements(
            departure_location="西安", travel_days=1, travel_mode="public_transport"))
    payload = _working_payload([{
        "activity_id": "t1", "kind": "transport", "title": "西安 → 华阴",
        "origin": place("西安"), "destination": place("华阴"),
        "mode": "public_transit", "provenance": {"source": "model"},
    }], requirements_version=draft.version)
    plan = ActivityPlan.from_payload(payload)
    revision = SimpleNamespace(revision_id="rev-route", payload=payload)
    status = delivery_status(draft, revision, plan)
    assert status["can_generate_report"] is True
    assert status["report_readiness"] == "partial"
    assert status["issue_counts"] == {
        "pending_count": 0, "route_unmeasured_count": 1, "verification_count": 0}
    route_advisory = next(item for item in status["advisories"]
                          if item["code"] == "route_unmeasured")
    assert "1 段交通路线未测量" in route_advisory["label"]
    view = working_view(draft, SimpleNamespace(plan_id="p1", latest_report_id=None),
                        revision, plan)
    route = next(item for item in view["findings"] if item["code"] == "route_unmeasured")
    assert route["category"] == "verification"


def test_core_experience_finding_message_is_user_facing_only(composition):
    """核心体验 finding 是用户提示；模型执行指引只留在 advisory.next_step。"""
    from Agent.domain.itinerary.working_plan import working_view
    draft = copy_draft(composition.persistence.planning_store.draft)
    payload = _working_payload([{
        "activity_id": "a1", "kind": "poi", "title": "延安曲艺馆：陕北说书",
        "place": place("延安曲艺馆"), "start_time": "14:00",
        "provenance": {"source": "model"},
    }])
    plan = ActivityPlan.from_payload(payload)
    revision = SimpleNamespace(revision_id="rev-exp", payload=payload)
    prediction = {
        "readiness": "partial",
        "performance_unverified": [{
            "day": 1, "activity_id": "a1", "title": "延安曲艺馆：陕北说书",
            "schedule_note": "演出场次未确认：资料只覆盖场馆地址与营业时间",
        }],
    }
    view = working_view(draft, SimpleNamespace(plan_id="p1", latest_report_id=None),
                        revision, plan, report_prediction=prediction)
    row = next(item for item in view["findings"]
               if item["code"] == "core_experience_unverified")
    assert "第 1 天" in row["message"] and "延安曲艺馆" in row["message"]
    assert "出发前请以场馆官方公告为准" in row["message"]
    assert "资料只覆盖场馆地址与营业时间" in row["message"]
    for banned in ("请先查", "主动研究", "ask_user", "编辑工具", "补齐记录",
                   "说明证据与不确定性", "替代方案"):
        assert banned not in row["message"]
    advisory = next(item for item in view["delivery"]["advisories"]
                    if item["code"] == "core_experience_unverified")
    assert "ask_user" in advisory["next_step"]
    assert "主动研究" in advisory["next_step"]


def test_working_view_route_coverage_counts_both_kinds_without_duplicates(composition):
    """传入报告 route_coverage 时，工作台与报告共用同一未测量口径。"""
    from Agent.domain.itinerary.working_plan import working_view
    draft = copy_draft(composition.persistence.planning_store.draft)
    payload = _working_payload([
        {"activity_id": "t1", "kind": "transport", "title": "公交：西安 → 华阴",
         "origin": place("西安"), "destination": place("华阴"),
         "mode": "public_transit", "route_record_id": None,
         "provenance": {"source": "model"}},
        {"activity_id": "t2", "kind": "transport", "title": "打车：华阴 → 华山",
         "origin": place("华阴"), "destination": place("华山"),
         "mode": "driving", "route_record_id": "r2",
         "observation_ids": ["r2"], "provenance": {"source": "model"}},
    ])
    plan = ActivityPlan.from_payload(payload)
    revision = SimpleNamespace(revision_id="rev-coverage", payload=payload)
    prediction = {
        "readiness": "partial",
        "route_coverage": {
            "route_unmeasured_count": 2, "route_record_missing_count": 1,
            "route_measurement_missing_count": 1, "rail_advisory_count": 0,
            "advisory_count": 0,
            "rows": [
                {"day": 1, "activity_id": "t1", "title": "公交：西安 → 华阴",
                 "reason": "route_record_missing"},
                {"day": 1, "activity_id": "t2", "title": "打车：华阴 → 华山",
                 "reason": "route_measurement_missing"},
            ],
        },
    }
    view = working_view(draft, SimpleNamespace(plan_id="p1", latest_report_id=None),
                        revision, plan, report_prediction=prediction)
    assert view["delivery"]["issue_counts"]["route_unmeasured_count"] == 2
    rows = [item for item in view["findings"] if item["code"] == "route_unmeasured"]
    assert len(rows) == 2
    assert {item["activity_id"] for item in rows} == {"t1", "t2"}
    assert all("第 1 天" in item["message"] for item in rows)


@pytest.mark.asyncio
async def test_incremental_update_preserves_activity_identity_fields_and_revision_lineage(composition):
    first = await submit(composition, "add_many", revision=None, activities=[
        {"day_index": 1, "kind": "rest", "title": "休息", "description": "原说明",
         "start_time": "12:00", "duration_minutes": 30},
        {"day_index": 2, "kind": "rest", "title": "第二天休息"},
    ])
    assert first.ok, first.error_message
    before = saved(composition, first)
    day1_id = saved(composition, first).payload["days"][0]["items"][0]["activity_id"]
    before_activity = ActivityPlan.from_payload(before.payload).days[0].items[0]
    updated = await submit(composition, "update", revision=before.revision_id,
                           activity_id=day1_id, title="午间休息")
    assert updated.ok, updated.error_message
    after = saved(composition, updated)
    after_plan = ActivityPlan.from_payload(after.payload)
    after_activity = after_plan.days[0].items[0]
    assert after_activity.activity_id == before_activity.activity_id == day1_id
    assert after_activity.title == "午间休息"
    assert after_activity.description == "原说明"
    assert after_activity.start_time == "12:00"
    assert after_activity.duration_minutes == 30
    assert after_activity.provenance == before_activity.provenance
    assert after_plan.days[1] == ActivityPlan.from_payload(before.payload).days[1]
    assert after.based_on_revision_id == before.revision_id
    assert after.revision_id != before.revision_id
    assert composition.persistence.plan_store.get_revision(before.revision_id, ACTOR) == before


def test_missing_return_is_partial_like_report_assessment(composition):
    """返程未闭环与报告层 assess_report 同口径：预览 partial，而非 needs_decision。"""
    draft = copy_draft(
        composition.persistence.planning_store.draft,
        requirements=_requirements(
            departure_location="西安", travel_days=1, travel_mode="public_transport"))
    payload = _working_payload([{
        "activity_id": "a1", "kind": "rest", "title": "休息",
        "provenance": {"source": "model"},
    }], requirements_version=draft.version)
    payload["round_trip_required"] = True
    payload["requested_days"] = 1
    plan = ActivityPlan.from_payload(payload)
    status = delivery_status(draft, SimpleNamespace(revision_id="rev-return", payload=payload), plan)
    assert status["report_readiness"] == "partial"
    assert status["can_generate_report"] is True


def test_location_only_gap_cannot_be_fixed_with_time_notes(composition):
    draft = composition.persistence.planning_store.draft
    payload = _working_payload([{
        "activity_id": "a1", "kind": "poi", "title": "交流",
        "start_time": "14:00", "time_note": "在小组借用的房间",
        "provenance": {"source": "model"},
    }], requirements_version=draft.version)
    status = delivery_status(draft, SimpleNamespace(revision_id="r1", payload=payload),
                             ActivityPlan.from_payload(payload))
    assert status["arrangement_gaps"][0]["missing"] == ["place"]
    advisory = next(item for item in status["advisories"]
                    if item["code"] == "core_arrangements_incomplete")
    assert "time_note" not in advisory["next_step"]
    assert "place" in advisory["next_step"]
    assert "时间" not in advisory["label"]


def test_verification_findings_surface_as_advisory_without_blocking(composition):
    draft = copy_draft(
        composition.persistence.planning_store.draft,
        requirements=_requirements(
            departure_location="西安", travel_days=1, travel_mode="public_transport"))
    payload = _working_payload([{
        "activity_id": "a1", "kind": "poi", "title": "待核实活动",
        "provenance": {"source": "model"},
    }], requirements_version=draft.version)
    plan = ActivityPlan.from_payload(payload)
    status = delivery_status(draft, SimpleNamespace(revision_id="rev-verify", payload=payload), plan)
    # 无地点/无时间的核心活动：待核实不阻塞保存或生成预览，但不能判为最终完整。
    assert status["can_generate_report"] is True
    assert status["report_readiness"] == "partial"
    assert any(item["code"] == "verification_pending" for item in status["advisories"])
    arrangement = next(item for item in status["advisories"]
                       if item["code"] == "core_arrangements_incomplete")
    assert "1 项核心安排待补地点或时间" in arrangement["label"]
    assert status["arrangement_gaps"][0]["missing"] == ["place", "start_time"]
    assert plan.delivery_gaps()[0]["missing"] == ["place", "start_time"]


def test_working_view_does_not_upgrade_partial_readiness_to_predicted_complete(composition):
    from Agent.domain.itinerary.working_plan import working_view
    draft = copy_draft(
        composition.persistence.planning_store.draft,
        requirements=_requirements(
            departure_location="西安", travel_days=1, travel_mode="public_transport"))
    payload = _working_payload([{
        "activity_id": "a1", "kind": "poi", "title": "待核实活动",
        "provenance": {"source": "model"},
    }], requirements_version=draft.version)
    plan = ActivityPlan.from_payload(payload)
    view = working_view(
        draft, SimpleNamespace(plan_id="p1", latest_report_id=None),
        SimpleNamespace(revision_id="rev-gap", payload=payload), plan,
        report_prediction={"readiness": "complete", "reason": "core_requirements_satisfied"})
    assert view["delivery"]["report_readiness"] == "partial"


def test_optional_dependency_is_partial_without_blocking_preview(composition):
    from Agent.domain.itinerary.working_plan import planning_completion_gap
    draft = copy_draft(
        composition.persistence.planning_store.draft,
        requirements=_requirements(
            departure_location="西安市", travel_days=1, travel_mode="public_transport"))
    payload = _working_payload([
        {"activity_id": "m1", "kind": "poi", "title": "秦腔博物馆",
         "start_time": "13:30", "duration_minutes": 90,
         "place": {"place_id": "M", "name": "中国秦腔艺术博物馆"},
         "provenance": {"source": "model"}},
        {"activity_id": "o1", "kind": "optional", "title": "秦风源剧场（场次待核实）",
         "place": {"place_id": "T", "name": "秦风源非遗剧场"},
         "provenance": {"source": "model"}},
        {"activity_id": "w1", "kind": "transport", "title": "步行前往永宁门",
         "start_time": "18:30", "mode": "walking",
         "origin": {"place_id": "T", "name": "秦风源非遗剧场"},
         "destination": {"place_id": "W", "name": "西安城墙永宁门"},
         "provenance": {"source": "model"}},
    ], requirements_version=draft.version)
    plan = ActivityPlan.from_payload(payload)
    status = delivery_status(draft, SimpleNamespace(revision_id="rev-dep", payload=payload), plan)
    assert status["can_generate_report"] is True
    assert status["report_readiness"] == "partial"
    assert status["optional_dependencies"][0]["activity_id"] == "w1"
    advisory = next(item for item in status["advisories"]
                    if item["code"] == "optional_dependency")
    assert "依赖备选活动" in advisory["label"]
    assert "从备选活动" in planning_completion_gap(draft, plan)


def test_optional_at_already_confirmed_place_is_not_a_dependency(composition):
    from Agent.domain.itinerary.working_plan import delivery_status
    draft = copy_draft(
        composition.persistence.planning_store.draft,
        requirements=_requirements(
            departure_location="西安市", travel_days=1, travel_mode="public_transport"))
    payload = _working_payload([
        {"activity_id": "m1", "kind": "poi", "title": "秦腔博物馆",
         "start_time": "09:00", "duration_minutes": 90,
         "place": {"place_id": "T", "name": "秦风源非遗剧场"},
         "provenance": {"source": "model"}},
        {"activity_id": "o1", "kind": "optional", "title": "可选演出",
         "place": {"place_id": "T", "name": "秦风源非遗剧场"},
         "provenance": {"source": "model"}},
        {"activity_id": "w1", "kind": "transport", "title": "步行前往永宁门",
         "start_time": "18:30", "mode": "walking",
         "origin": {"place_id": "T", "name": "秦风源非遗剧场"},
         "destination": {"place_id": "W", "name": "西安城墙永宁门"},
         "provenance": {"source": "model"}},
    ], requirements_version=draft.version)
    plan = ActivityPlan.from_payload(payload)
    assert plan.optional_dependencies() == ()
    status = delivery_status(draft, SimpleNamespace(revision_id="rev-same-place", payload=payload), plan)
    assert status["optional_dependencies"] == []
    assert not any(item["code"] == "optional_dependency" for item in status["advisories"])


def test_unknown_travel_days_never_claims_complete(composition):
    draft = copy_draft(
        composition.persistence.planning_store.draft,
        requirements=_requirements(
            departure_location="西安", travel_mode="public_transport"))
    payload = {
        "schema_version": 10, "requirements_version": draft.version,
        "departure": place("西安"), "round_trip_required": False,
        "days": [{"day_index": 1, "items": [{
            "activity_id": "a1", "kind": "rest", "title": "休息",
            "provenance": {"source": "model"}}]}],
    }
    plan = ActivityPlan.from_payload(payload)
    revision = SimpleNamespace(revision_id="rev-unknown-days", payload=payload)
    status = delivery_status(draft, revision, plan)
    assert status["itinerary_state"] == "partial"
    assert status["state_label"] == "行程天数未确定"
    assert status["report_readiness"] == "partial"
    view = working_view(draft, SimpleNamespace(plan_id="p1", latest_report_id=None),
                        revision, plan,
                        report_prediction={"readiness": "complete", "reason": "x"})
    assert view["delivery"]["report_readiness"] == "partial"


def test_report_readiness_uses_report_layer_prediction_for_records_and_routes():
    """记录中的开放时间与无效路线记录同报告层判定一致。"""
    from Agent.orchestration.report.report_readiness import predict_report_readiness
    from Agent.domain.planning_draft.planning import (
        PlanningDraft, PlanningDraftStatus, PlanningRequirements,
    )
    requirements = _requirements(
        departure_location="西安", travel_days=1, travel_mode="public_transport")
    draft = PlanningDraft(
        draft_id="d1", thread_id=THREAD, actor_user_id=ACTOR,
        status=PlanningDraftStatus.COLLECTING, requirements=requirements,
        manual_preferences=(), favorite_preferences=(), version=1,
        created_at="2026-09-28T00:00:00+00:00", updated_at="2026-09-28T00:00:00+00:00")

    # 1) 营业时间只在研究记录里：工作稿自身 findings 看不到，报告层会判 needs_decision
    hours_payload = _working_payload([{
        "activity_id": "a1", "kind": "poi", "title": "参观博物馆",
        "place": {"place_id": "p1", "name": "社火博物馆"},
        "start_time": "13:00", "duration_minutes": 75,
        "provenance": {"source": "model"},
    }], requirements_version=draft.version)
    hours_records = [{
        "record_id": "r-hours", "source": "amap_maps_search_detail",
        "result": {"name": "社火博物馆", "open_time": "08:30-12:00 14:00-18:00"},
    }]
    prediction = predict_report_readiness(hours_payload, hours_records)
    assert prediction["readiness"] == "needs_decision"
    hours_plan = ActivityPlan.from_payload(hours_payload)
    hours_revision = SimpleNamespace(revision_id="rev-hours", payload=hours_payload)
    view = working_view(draft, SimpleNamespace(plan_id="p1", latest_report_id=None),
                        hours_revision, hours_plan, report_prediction=prediction)
    assert view["delivery"]["report_readiness"] == "needs_decision"

    # 2) 绑定了非路线测量记录：报告层判路线不可用 partial
    route_payload = _working_payload([{
        "activity_id": "t1", "kind": "transport", "title": "西安 → 渭南",
        "origin": place("西安"), "destination": place("渭南"),
        "mode": "public_transit", "route_record_id": "r-bad",
        "observation_ids": ["r-bad"], "provenance": {"source": "model"},
    }], requirements_version=draft.version)
    bad_records = [{
        "record_id": "r-bad", "source": "lookup_travel_location",
        "result": {"name": "渭南"}, "provider_verified": True,
    }]
    route_prediction = predict_report_readiness(route_payload, bad_records)
    assert route_prediction["readiness"] == "partial"
    route_plan = ActivityPlan.from_payload(route_payload)
    route_revision = SimpleNamespace(revision_id="rev-route-bad", payload=route_payload)
    route_view = working_view(draft, SimpleNamespace(plan_id="p1", latest_report_id=None),
                              route_revision, route_plan,
                              report_prediction=route_prediction)
    assert route_view["delivery"]["report_readiness"] == "partial"

    # 3) 返程未闭环：两边一致为 partial
    return_payload = _working_payload([{
        "activity_id": "a2", "kind": "rest", "title": "休息",
        "provenance": {"source": "model"},
    }], requirements_version=draft.version)
    return_payload["round_trip_required"] = True
    assert predict_report_readiness(return_payload, [])["readiness"] == "partial"


def test_working_view_projects_stale_theme_to_item_derived_title(composition):
    from Agent.domain.itinerary.working_plan import working_view
    draft = composition.persistence.planning_store.draft
    payload = _working_payload([{
        "activity_id": "a1", "kind": "poi", "title": "东湖公园轻松散步",
        "place": place("东湖"), "provenance": {"source": "model"},
    }], requirements_version=draft.version)
    payload["days"][0]["theme"] = "六营村凤翔泥塑手作体验 + 凤翔区博物馆"
    plan = ActivityPlan.from_payload(payload)
    revision = SimpleNamespace(revision_id="rev", payload=payload)
    view = working_view(draft, SimpleNamespace(plan_id="p1", latest_report_id=None),
                        revision, plan)
    assert view["days"][0]["display_title"] == "东湖公园轻松散步"
    assert view["days"][0]["theme"] == "东湖公园轻松散步"
    assert "凤翔区博物馆" not in str(view["days"][0])


@pytest.mark.asyncio
async def test_update_place_clears_stale_evidence_and_reports_place_and_description(composition):
    store = composition.persistence.research_store
    obs = store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_location", query={"place": "博物馆"},
        result={"result": {"location": {"name": "博物馆", "latitude": "34.5",
                                        "longitude": "107.4"}}})
    first = await submit(composition, "add", day_index=1, kind="poi",
                         title="博物馆参观", place=place("博物馆"),
                         observation_ids=[obs])
    assert first.ok, first.error_message
    revision = saved(composition, first)
    activity_id = saved(composition, first).payload["days"][0]["items"][0]["activity_id"]
    updated = await submit(
        composition, "update", revision=revision.revision_id,
        activity_id=activity_id, title="东湖公园轻松散步",
        place=place("东湖"), description="转去东湖沿湖散步")
    assert updated.ok, updated.error_message
    plan = ActivityPlan.from_payload(saved(composition, updated).payload)
    item = plan.days[0].items[0]
    assert item.place.name == "东湖"
    assert list(item.observation_ids) == []
    fields = updated.content["change_summary"]["changed_fields"]
    assert fields["place"]["old"]["name"] == "博物馆"
    assert fields["place"]["new"]["name"] == "东湖"
    assert fields["description"] == {"old": "", "new": "转去东湖沿湖散步"}
    assert "observation_ids" in fields and list(fields["observation_ids"]["new"]) == []


@pytest.mark.asyncio
async def test_update_title_only_preserves_bound_evidence(composition):
    store = composition.persistence.research_store
    obs = store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_location", query={"place": "博物馆"},
        result={"result": {"location": {"name": "博物馆"}}})
    first = await submit(composition, "add", day_index=1, kind="poi",
                         title="博物馆参观", place=place("博物馆"),
                         observation_ids=[obs])
    assert first.ok, first.error_message
    revision = saved(composition, first)
    activity_id = saved(composition, first).payload["days"][0]["items"][0]["activity_id"]
    updated = await submit(composition, "update", revision=revision.revision_id,
                           activity_id=activity_id, title="博物馆参观（已核对）")
    assert updated.ok, updated.error_message
    plan = ActivityPlan.from_payload(saved(composition, updated).payload)
    assert list(plan.days[0].items[0].observation_ids) == [obs]
    assert "observation_ids" not in updated.content["change_summary"]["changed_fields"]


@pytest.mark.asyncio
async def test_update_kind_change_clears_evidence_unless_new_requested(composition):
    store = composition.persistence.research_store
    obs = store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_location", query={"place": "博物馆"},
        result={"result": {"location": {"name": "博物馆"}}})
    first = await submit(composition, "add", day_index=1, kind="poi",
                         title="博物馆参观", place=place("博物馆"),
                         observation_ids=[obs])
    assert first.ok, first.error_message
    revision = saved(composition, first)
    activity_id = saved(composition, first).payload["days"][0]["items"][0]["activity_id"]
    updated = await submit(composition, "update", revision=revision.revision_id,
                           activity_id=activity_id, kind="rest",
                           title="在博物馆附近休息")
    assert updated.ok, updated.error_message
    plan = ActivityPlan.from_payload(saved(composition, updated).payload)
    item = plan.days[0].items[0]
    assert item.kind == "rest"
    assert list(item.observation_ids) == []
    assert "kind" in updated.content["change_summary"]["changed_fields"]


@pytest.mark.asyncio
async def test_successful_edit_receipt_is_slim_and_full_view_read_on_demand(composition):
    first = await submit(composition, "replace_days", days=[
        {"day_index": 1, "items": [{"kind": "rest", "title": "午间休息"}]},
    ])
    assert first.ok, first.error_message
    assert first.content["saved"] is True
    assert first.content["change_summary"]["saved_statement"]
    assert first.content["delivery"]["can_generate_report"] in {True, False}
    assert "days" not in first.content and "positions" not in first.content
    assert "read_working_draft" in first.content["view_note"]
    view = await read_view(composition)
    assert view.ok
    assert view.content["working_revision_id"] == first.content["working_revision_id"]
    assert view.content["days"][0]["items"][0]["title"] == "午间休息"


def test_working_view_does_not_reuse_stale_theme_for_rest_only_day(composition):
    from Agent.domain.itinerary.working_plan import working_view
    draft = composition.persistence.planning_store.draft
    payload = _working_payload([{
        "activity_id": "r1", "kind": "rest", "title": "午间休息",
        "provenance": {"source": "model"},
    }], requirements_version=draft.version)
    payload["days"][0]["theme"] = "凤翔区博物馆参观"
    plan = ActivityPlan.from_payload(payload)
    revision = SimpleNamespace(revision_id="rev", payload=payload)
    view = working_view(draft, SimpleNamespace(plan_id="p1", latest_report_id=None),
                        revision, plan)
    assert view["days"][0]["display_title"] == "午间休息"
    assert "博物馆" not in str(view["days"][0])


@pytest.mark.asyncio
async def test_update_from_lodging_to_rest_clears_lodging_arrangement(composition):
    first = await submit(composition, "add", day_index=1, kind="lodging",
                         title="夜间火车", lodging_arrangement="none")
    assert first.ok, first.error_message
    revision = saved(composition, first)
    identity = saved(composition, first).payload["days"][0]["items"][0]["activity_id"]
    updated = await submit(composition, "update", revision=revision.revision_id,
                           day_index=1, activity_id=identity, kind="rest", title="改为休息")
    assert updated.ok, updated.error_message
    plan = ActivityPlan.from_payload(saved(composition, updated).payload)
    item = plan.days[0].items[0]
    assert item.kind == "rest" and item.lodging_arrangement is None
    changed = updated.content["change_summary"]["changed_fields"]
    assert "kind" in changed and "lodging_arrangement" in changed


@pytest.mark.asyncio
async def test_edit_version_omitted_uses_run_receipt_snapshot(composition):
    """版本对齐收回服务端：省略 expected_* 时使用本 Run 最近读取/保存快照。"""
    executor = _executor(composition)
    view = (await read_view(composition)).content
    read_ctx = {"_working_receipts": {"read": {
        "revision_id": view["working_revision_id"],
        "requirements_version": view["requirements_version"]}}}
    first = await executor.execute_one(ToolCallRequest(
        tool_call_id="omit-version-1", name="add_activities",
        arguments={"activities": [{"day_index": 1, "kind": "rest", "title": "休息"}]},
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False, execution_context=read_ctx)
    assert first.ok, first.error_message
    write_ctx = {"_working_receipts": {"write": {
        "revision_id": first.content["working_revision_id"],
        "requirements_version": first.content["requirements_version"]}}}
    second = await executor.execute_one(ToolCallRequest(
        tool_call_id="omit-version-2", name="update_activity",
        arguments={"activity_id": first.content["activity_ids"][0],
                   "title": "调整后的休息"},
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False, execution_context=write_ctx)
    assert second.ok, second.error_message
    assert second.content["working_revision_id"] != first.content["working_revision_id"]


@pytest.mark.asyncio
async def test_edit_version_omitted_without_or_with_stale_receipt_fails_safely(composition):
    executor = _executor(composition)
    missing = await executor.execute_one(ToolCallRequest(
        tool_call_id="no-receipt", name="add_activities",
        arguments={"activities": [{"day_index": 1, "kind": "rest", "title": "休息"}]},
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN, is_cancelled=lambda: False)
    assert not missing.ok
    assert missing.details["kind"] == "edit_version_required"
    assert composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR) == []

    first = await submit(composition, day_index=1, kind="rest", title="初始")
    assert first.ok
    stale = await executor.execute_one(ToolCallRequest(
        tool_call_id="stale-receipt", name="add_activities",
        arguments={"activities": [{"day_index": 1, "kind": "rest", "title": "追加"}]},
    ), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False,
        execution_context={"_working_receipts": {"read": {
            "revision_id": None, "requirements_version": 1}}})
    assert not stale.ok and stale.error_code is ErrorCode.PLAN_REVISION_CONFLICT


@pytest.mark.asyncio
async def test_route_evidence_is_auto_bound_when_unambiguous(composition):
    store = composition.persistence.research_store
    route_id = store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_route",
        query={"origin": "西安", "destination": "华阴", "transport_mode": "self_driving"},
        result={"result": {"capability": {"state": "available"}, "duration_minutes": 120}})
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [transport("西安", "华阴")]}])
    assert result.ok, result.error_message
    item = ActivityPlan.from_payload(saved(composition, result).payload).days[0].items[0]
    assert item.route_record_id == route_id
    assert route_id in item.observation_ids


@pytest.mark.asyncio
async def test_ambiguous_route_evidence_is_not_auto_bound(composition):
    store = composition.persistence.research_store
    for origin, destination in (("西安", "华阴"), ("西安市", "华阴市")):
        store.record(
            thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
            tool_name="lookup_travel_route",
            query={"origin": origin, "destination": destination,
                   "transport_mode": "self_driving"},
            result={"result": {"capability": {"state": "available"},
                               "duration_minutes": 120}})
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [transport("西安", "华阴")]}])
    assert result.ok, result.error_message
    item = ActivityPlan.from_payload(saved(composition, result).payload).days[0].items[0]
    assert item.route_record_id is None


def _transport_between(origin, destination, **fields):
    return {"kind": "transport", "title": "跨城交通", "origin": origin,
            "destination": destination, "mode": "driving", **fields}


@pytest.mark.asyncio
async def test_transport_mode_alias_is_normalized(composition):
    """研究查询词汇 self_driving 是活动枚举 driving 的同义词：服务端精确
    别名归一，模型不必维护两套枚举。"""
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [transport("西安", "华阴", mode="self_driving")]}])
    assert result.ok, result.error_message
    item = saved(composition, result).payload["days"][0]["items"][0]
    assert item["mode"] == "driving"


@pytest.mark.asyncio
async def test_transport_missing_fields_error_names_fields_and_mode_values(composition):
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [{"kind": "transport", "title": "跨城交通"}]}])
    assert not result.ok
    message = result.error_message
    for needle in ("origin(起点)", "destination(终点)", "mode(方式)",
                   "driving|walking|bicycling|public_transit|rail|flight"):
        assert needle in message, message


@pytest.mark.asyncio
async def test_place_identity_accepts_admin_prefix_variants(composition):
    """同一 place_id 的行政区层级写法差异（西安/陕西省西安市）是同一地点：
    不冲突、不要求改名，各自原表达保留。"""
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [
            {"kind": "poi", "title": "出发城市参考点",
             "place": {"place_id": "西安", "name": "西安"}},
            _transport_between({"place_id": "西安", "name": "陕西省西安市"},
                               {"place_id": "宝鸡", "name": "宝鸡市"}),
        ]}])
    assert result.ok, result.error_message
    items = saved(composition, result).payload["days"][0]["items"]
    assert items[0]["place"]["name"] == "西安"
    assert items[1]["origin"]["name"] == "陕西省西安市"


@pytest.mark.asyncio
async def test_place_identity_branch_names_still_conflict(composition):
    """同一 place_id 写成同园区不同分支（南广场/北广场）仍是地点冲突。"""
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [
            {"kind": "poi", "title": "南广场",
             "place": {"place_id": "dayanta", "name": "大雁塔南广场"}},
            {"kind": "poi", "title": "北广场",
             "place": {"place_id": "dayanta", "name": "大雁塔北广场"}},
        ]}])
    assert not result.ok
    assert "地点身份" in result.error_message and "同时指向" in result.error_message


@pytest.mark.asyncio
async def test_regional_route_cannot_bind_to_a_specific_place(composition):
    key = composition.persistence.research_store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN, tool_name="lookup_travel_route",
        query={"origin": "西安", "destination": "甲市机场"},
        result={"result": {"capability": {"state": "available"}, "duration_minutes": 21,
                           "endpoints": {"origin": {"name": "西安", "precision": "exact"},
                                         "destination": {"name": "甲市", "precision": "region"}}}})
    denied = await submit(composition, "add", day_index=1, **transport(
        "西安", "甲市机场", route_record_id=key, observation_ids=[key]))
    assert not denied.ok and denied.details["kind"] == "route_endpoint_too_coarse"
    result = await submit(composition, "add", day_index=1, **transport("西安", "甲市机场"))
    assert result.ok, result.error_message
    assert saved(composition, result).payload["days"][0]["items"][0]["route_record_id"] is None


@pytest.mark.asyncio
async def test_auto_route_skips_needs_clarification_and_keeps_unmeasured(composition):
    """查失败的路线记录（needs_clarification/无 capability）不得被自动绑定：
    无有效证据时交通保持未测量，编辑照常保存（避免绑定无效路线记录）。"""
    composition.persistence.research_store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_route",
        query={"origin": "西安", "destination": "华阴", "transport_mode": "self_driving"},
        result={"result": {"status": "needs_clarification",
                           "candidates": ["黑龙江省西安区", "陕西省西安市"]}})
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [transport("西安", "华阴")]}])
    assert result.ok, result.error_message
    item = saved(composition, result).payload["days"][0]["items"][0]
    assert item["route_record_id"] is None


@pytest.mark.asyncio
async def test_explicit_route_reference_to_failed_query_still_rejected(composition):
    """显式引用失败查询记录仍被拒绝：自动绑定与显式校验共用同一判据。"""
    bad_id = composition.persistence.research_store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_route",
        query={"origin": "西安", "destination": "华阴", "transport_mode": "self_driving"},
        result={"result": {"status": "needs_clarification"}})
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [transport("西安", "华阴", route_record_id=bad_id,
                                             observation_ids=[bad_id])]}])
    assert not result.ok
    assert "路线观察没有有效结果" in result.error_message


@pytest.mark.asyncio
async def test_schema_violation_error_names_field_path_and_expected(composition):
    result = await submit(composition, operation="replace_days", days="不是数组的字符串")
    assert not result.ok
    assert "参数不符合完整契约" in result.error_message
    assert "days" in result.error_message
    assert "array" in result.error_message


@pytest.mark.asyncio
async def test_numeric_draft_fields_normalization_at_tool_layer():
    """start_planning/update_draft 工具层机械归一：数字串/单位后缀/单个
    中文数字 → int；无法解析（两三个/3天左右）保持原样交领域 422。
    API PATCH 不走此路径，仍严格 422（契约 test_travel_days_string_rejected_422）。"""
    from Agent.tools.agent_tools import _normalize_numeric_fields
    normalized = _normalize_numeric_fields({
        "companion_count": "2", "travel_days": "3",
        "budget_range": "3000 元左右", "departure_location": "西安"})
    assert normalized["companion_count"] == 2
    assert normalized["travel_days"] == 3
    assert normalized["budget_range"] == "3000 元左右"  # 非数字字段不动
    # 字符串+单位归一与 float 归一分开断言：同一 dict 里重复键会让后者覆盖
    # 前者，测试看似覆盖实际只验证了一种形态。
    assert _normalize_numeric_fields(
        {"companion_count": "2人", "travel_days": "两天"}) == {
        "companion_count": 2, "travel_days": 2}
    assert _normalize_numeric_fields(
        {"companion_count": 2.0, "travel_days": 2.0}) == {
        "companion_count": 2, "travel_days": 2}
    untouched = _normalize_numeric_fields({"companion_count": "两三个",
                                           "travel_days": "3天左右"})
    assert untouched == {"companion_count": "两三个", "travel_days": "3天左右"}



@pytest.mark.asyncio
async def test_place_identity_same_city_districts_still_conflict(composition):
    """同一 place_id 下"宝鸡市陈仓区"与"宝鸡市陇县"是不同地点：不得合并。"""
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [
            {"kind": "poi", "title": "陈仓区点",
             "place": {"place_id": "bj", "name": "宝鸡市陈仓区"}},
            {"kind": "poi", "title": "陇县点",
             "place": {"place_id": "bj", "name": "宝鸡市陇县"}},
        ]}])
    assert not result.ok
    assert "地点身份" in result.error_message


@pytest.mark.asyncio
async def test_place_identity_admin_prefix_variants_ok(composition):
    """陕西省西安市/西安市/西安 为同一地点的不同行政区前缀写法。"""
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [
            {"kind": "poi", "title": "a",
             "place": {"place_id": "xa", "name": "陕西省西安市"}},
            {"kind": "poi", "title": "b", "place": {"place_id": "xa", "name": "西安"}},
        ]}])
    assert result.ok, result.error_message


@pytest.mark.asyncio
async def test_multi_day_replace_reports_every_bad_day_and_saves_nothing(composition):
    """一处时间重叠不再是唯一可见错误：逐日聚合，且不做部分提交。"""
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [
            {"kind": "rest", "title": "上午休息", "start_time": "09:00", "duration_minutes": 90},
            {"kind": "rest", "title": "重叠休息", "start_time": "10:00", "duration_minutes": 30},
        ]},
        {"day_index": 2, "items": [
            {"kind": "rest", "title": "下午休息", "start_time": "14:00", "duration_minutes": 90},
            {"kind": "rest", "title": "另一处重叠", "start_time": "15:00", "duration_minutes": 30},
        ]},
    ])
    assert not result.ok
    assert "第 1 天" in result.error_message and "第 2 天" in result.error_message
    # 原子性：失败提案不产生任何工作稿修订（回执只有错误与可执行的下一步）
    assert result.details["kind"] == "activity_validation"
    assert {row["path"][1] for row in result.details["violations"]} == {1, 2}
    assert "未保存任何内容" in result.details["next_step"]


def test_route_endpoint_identity_prefers_resolved_provider_endpoint():
    """路线端点以 provider 实际解析结果为准，不被查询原文的同名巧合掩盖。"""
    from Agent.domain.research.usability import route_query_endpoints
    row = {"query": {"origin": "陇县社火广场", "destination": "宝鸡青铜器博物院",
                     "transport_mode": "self_driving"},
           "result": {"result": {
               "endpoints": {
                   "origin": {"name": "湖南省长沙市宁乡市社火广场",
                              "admin_region": "湖南省长沙市宁乡市"},
                   "destination": {"name": "陕西省宝鸡市渭滨区宝鸡青铜器博物院",
                                   "admin_region": "陕西省宝鸡市渭滨区"}},
               "capability": {"state": "available"}}}}
    endpoints = route_query_endpoints(row)
    assert endpoints["origin"] == "湖南省长沙市宁乡市社火广场"
    assert endpoints["destination"] == "陕西省宝鸡市渭滨区宝鸡青铜器博物院"
    # 解析结果缺失时退回查询原文，不伪造。
    assert route_query_endpoints({"query": {"origin": "西安"}})["origin"] == "西安"


@pytest.mark.asyncio
async def test_coordinate_route_evidence_binds_to_verified_place(composition):
    """POI 详情坐标 → 路线查询坐标 → 工作稿地点：同一份路线证据可自动绑定。"""
    composition.persistence.research_store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="amap_maps_search_detail",
        query={"id": "XIAN"},
        result={"result": {"name": "西安", "location": "108.940000,34.260000"}})
    composition.persistence.research_store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="amap_maps_search_detail",
        query={"id": "LONGXIAN"},
        result={"result": {"name": "陇县社火广场", "location": "106.872525,34.890975"}})
    route_id = composition.persistence.research_store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_route",
        query={"origin": "108.940000,34.260000", "destination": "106.872525,34.890975",
               "transport_mode": "self_driving"},
        result={"result": {"endpoints": {
            "origin": {"name": "108.940000,34.260000", "admin_region": ""},
            "destination": {"name": "106.872525,34.890975", "admin_region": ""}},
            "capability": {"state": "available"}, "distance_km": 12.3, "duration_minutes": 20}})
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [transport("西安", "陇县社火广场")]}])
    assert result.ok, result.error_message
    item = saved(composition, result).payload["days"][0]["items"][0]
    assert item["route_record_id"] == route_id


@pytest.mark.asyncio
async def test_coordinate_route_evidence_wrong_place_not_bound(composition):
    """坐标与工作稿地点无核实关联时，不得自动绑定路线证据。"""
    composition.persistence.research_store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="amap_maps_search_detail",
        query={"id": "B0MRZX5G4M"},
        result={"result": {"name": "陇县社火广场", "location": "106.872525,34.890975"}})
    composition.persistence.research_store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_route",
        query={"origin": "106.872525,34.890975", "destination": "108.940000,34.260000",
               "transport_mode": "self_driving"},
        result={"result": {"endpoints": {
            "origin": {"name": "106.872525,34.890975", "admin_region": ""},
            "destination": {"name": "108.940000,34.260000", "admin_region": ""}},
            "capability": {"state": "available"}, "distance_km": 12.3, "duration_minutes": 20}})
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [transport("西安", "宝鸡")]}])
    assert result.ok, result.error_message
    item = saved(composition, result).payload["days"][0]["items"][0]
    assert item["route_record_id"] is None


def _record_detail(composition, name, location, *, run_id=RUN, record_id="X"):
    return composition.persistence.research_store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=run_id,
        tool_name="amap_maps_search_detail", query={"id": record_id},
        result={"id": record_id, "name": name, "city": "宝鸡市", "location": location})


def _record_route(composition, origin, destination, *, mode="self_driving", run_id=RUN):
    return composition.persistence.research_store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=run_id,
        tool_name="lookup_travel_route",
        query={"origin": origin, "destination": destination, "transport_mode": mode},
        result={"queried_at": "2026-12-18T07:00:00+00:00", "result": {
            "endpoints": {"origin": {"name": origin, "admin_region": ""},
                          "destination": {"name": destination, "admin_region": ""}},
            "capability": {"state": "available"},
            "distance_km": 12.3, "duration_minutes": 20}})


@pytest.mark.asyncio
async def test_coordinate_route_evidence_reused_across_runs_with_real_shapes(composition):
    """真实记录形状（详情顶层 name/location；解析在 result.location）+ 跨 Run 复用。"""
    _record_detail(composition, "陇县社火广场", "106.872525,34.890975",
                   run_id="previous-run")
    composition.persistence.research_store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id="previous-run",
        tool_name="lookup_travel_location", query={"place": "西安"},
        result={"queried_at": "2026-12-18T06:50:00+00:00", "result": {
            "location": {"name": "陕西省西安市", "longitude": "108.939645",
                         "latitude": "34.343207", "admin_region": "陕西省西安市",
                         "precision": "city", "source": "provider"},
            "candidates": [], "capability": {"state": "available"}}})
    route_id = _record_route(composition, "108.939645,34.343207",
                             "106.872525,34.890975", run_id="previous-run")
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [transport("西安", "陇县社火广场")]}])
    assert result.ok, result.error_message
    item = saved(composition, result).payload["days"][0]["items"][0]
    assert item["route_record_id"] == route_id


@pytest.mark.asyncio
async def test_coordinate_route_evidence_ambiguous_same_name_not_bound(composition):
    """同名地点有两座城市的坐标证据：歧义，不得任选一个绑定。"""
    _record_detail(composition, "钟楼", "108.948000,34.260000", record_id="XA")
    _record_detail(composition, "钟楼", "108.710000,34.330000", record_id="LY")
    _record_detail(composition, "陇县社火广场", "106.872525,34.890975", record_id="LX")
    _record_route(composition, "108.948000,34.260000", "106.872525,34.890975")
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [
            {"kind": "poi", "title": "钟楼", "place": place("钟楼")},
            transport("钟楼", "陇县社火广场")]}])
    assert result.ok, result.error_message
    item = saved(composition, result).payload["days"][0]["items"][1]
    assert item["route_record_id"] is None


@pytest.mark.asyncio
async def test_coordinate_route_evidence_beyond_scan_window_still_binds(composition):
    """证据早于大量后续记录时仍可定向找到（不依赖固定条数的历史扫描窗口）。"""
    _record_detail(composition, "西安", "108.939645,34.343207", record_id="XA")
    _record_detail(composition, "陇县社火广场", "106.872525,34.890975", record_id="LX")
    for index in range(250):
        composition.persistence.research_store.record(
            thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
            tool_name="amap_maps_text_search", query={"keywords": f"无关检索{index}"},
            result={"pois": []})
    route_id = _record_route(composition, "108.939645,34.343207", "106.872525,34.890975")
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [transport("西安", "陇县社火广场")]}])
    assert result.ok, result.error_message
    item = saved(composition, result).payload["days"][0]["items"][0]
    assert item["route_record_id"] == route_id


@pytest.mark.asyncio
async def test_route_mode_change_invalidates_previous_evidence(composition):
    """出行方式改变后旧路线证据失效：自驾记录不能绑到公交活动。"""
    route_id = _record_route(composition, "西安", "华阴")
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [transport("西安", "华阴", mode="public_transit")]}])
    assert result.ok, result.error_message
    item = saved(composition, result).payload["days"][0]["items"][0]
    assert item["route_record_id"] is None
    denied = await submit(composition, operation="replace_days",
                          revision=saved(composition, result).revision_id, days=[
        {"day_index": 1, "items": [transport("西安", "华阴", mode="public_transit",
                                             route_record_id=route_id)]}])
    assert not denied.ok
    assert (denied.details or {}).get("kind") == "route_observation_mismatch", (
        denied.error_message, denied.details)


@pytest.mark.asyncio
async def test_coordinate_route_evidence_wrong_endpoint_explicitly_rejected(composition):
    """显式引用坐标路线证据时，端点无核实关联必须拒绝而不是静默接受。"""
    _record_detail(composition, "陇县社火广场", "106.872525,34.890975", record_id="LX")
    route_id = _record_route(composition, "106.872525,34.890975", "108.940000,34.260000")
    denied = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [transport("西安", "陇县社火广场",
                                             route_record_id=route_id)]}])
    assert not denied.ok
    assert denied.details["kind"] == "route_observation_mismatch"


@pytest.mark.asyncio
async def test_route_mismatch_reports_missing_coordinate_evidence_per_endpoint(composition):
    """坐标路线绑定名称活动时，错误要指出哪一端缺少名称→坐标证据。"""
    route_id = composition.persistence.research_store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_route",
        query={"origin": "108.947010,34.251573",
               "destination": "108.932851,34.269615",
               "transport_mode": "self_driving"},
        result={"result": {
            "endpoints": {
                "origin": {"name": "108.947010,34.251573", "precision": "exact",
                           "longitude": "108.947010", "latitude": "34.251573"},
                "destination": {"name": "108.932851,34.269615", "precision": "exact",
                                "longitude": "108.932851", "latitude": "34.269615"}},
            "capability": {"state": "available"},
            "distance_km": 2.1, "duration_minutes": 8}})
    denied = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [transport(
            "西安城墙永宁门城楼", "洒金桥", route_record_id=route_id)]}])
    assert not denied.ok
    details = denied.details
    assert details["kind"] == "route_observation_mismatch"
    rows = {row["endpoint"]: row for row in details["mismatched_endpoints"]}
    assert set(rows) == {"origin", "destination"}
    assert rows["origin"]["expected"] == "西安城墙永宁门城楼"
    assert rows["origin"]["recorded"] == "108.947010,34.251573"
    assert rows["origin"]["reason"] == "coordinate_evidence_missing"
    assert "坐标证据" in rows["origin"]["next_step"]
    assert "端点不一致" in denied.error_message
    assert "起点" in denied.error_message


@pytest.mark.asyncio
async def test_route_mismatch_reports_provider_resolved_name_and_raw_text(composition):
    """provider 解析名与查询原文不同（如西仓市集/西仓市集文创公园）时给出原因。"""
    route_id = composition.persistence.research_store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_route",
        query={"origin": "西仓市集文创公园", "destination": "易俗社文化街区",
               "transport_mode": "self_driving"},
        result={"result": {
            "endpoints": {
                "origin": {"name": "陕西省西安市莲湖区西仓市集",
                           "raw_text": "西仓市集文创公园", "precision": "exact",
                           "admin_region": "陕西省西安市莲湖区",
                           "longitude": "108.935120", "latitude": "34.264428"},
                "destination": {"name": "陕西省西安市新城区易俗社文化街区",
                                "raw_text": "易俗社文化街区", "precision": "exact",
                                "admin_region": "陕西省西安市新城区",
                                "longitude": "108.948601", "latitude": "34.261727"}},
            "capability": {"state": "available"},
            "distance_km": 2.6, "duration_minutes": 12}})
    denied = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [transport(
            "西仓市集文创公园", "易俗社文化街区", route_record_id=route_id)]}])
    assert not denied.ok
    details = denied.details
    assert details["kind"] == "route_observation_mismatch"
    assert len(details["mismatched_endpoints"]) == 1
    row = details["mismatched_endpoints"][0]
    assert row["endpoint"] == "origin"
    assert row["recorded"] == "陕西省西安市莲湖区西仓市集"
    assert row["raw_text"] == "西仓市集文创公园"
    assert row["reason"] == "provider_name_mismatch"
    assert "provider 原文" in denied.error_message


@pytest.mark.asyncio
async def test_named_route_validation_does_not_scan_research_history(composition):
    """名称端点直接按身份判定，不为坐标关联读取研究历史。"""
    route_id = _record_route(composition, "西安", "华阴")
    calls = []
    store = composition.persistence.research_store
    original = store.list_for_thread

    def counting(**kwargs):
        calls.append(kwargs)
        return original(**kwargs)

    store.list_for_thread = counting
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [transport("西安", "华阴", route_record_id=route_id)]}])
    assert result.ok, result.error_message
    assert calls == []


@pytest.mark.asyncio
async def test_coordinate_evidence_reads_are_targeted_and_bounded(composition):
    """坐标关联只按地名定向读取证据页（offset 恒为 0），不逐页扫描全部历史。"""
    _record_detail(composition, "西安", "108.939645,34.343207", record_id="XA")
    _record_detail(composition, "陇县社火广场", "106.872525,34.890975", record_id="LX")
    _record_route(composition, "108.939645,34.343207", "106.872525,34.890975")
    calls = []
    store = composition.persistence.research_store
    original = store.list_for_thread

    def counting(**kwargs):
        calls.append(kwargs)
        return original(**kwargs)

    store.list_for_thread = counting
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [transport("西安", "陇县社火广场")]}])
    assert result.ok, result.error_message
    evidence_calls = [call for call in calls if call.get("tool_name") != "lookup_travel_route"]
    assert evidence_calls
    # 只查坐标证据工具、只按地名定向、只读第一页；量级与历史记录数无关。
    assert all(call.get("offset", 0) == 0 for call in evidence_calls)
    assert all(call.get("query_text") for call in evidence_calls)
    assert all(call.get("tool_name") in {"amap_maps_search_detail", "lookup_travel_location"}
               for call in evidence_calls)
    assert len(evidence_calls) <= 8


@pytest.mark.asyncio
async def test_coordinate_evidence_flows_from_research_to_saved_draft_and_report(composition):
    """贯通：POI 详情坐标 → 路线记录 → 自动绑定 → 工作稿保存 → 报告事实消费。"""
    from Agent.orchestration.report.simplified_report import build_trip_facts

    _record_detail(composition, "陇县社火广场", "106.872525,34.890975", record_id="LX")
    composition.persistence.research_store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_location", query={"place": "西安"},
        result={"result": {"location": {
            "name": "陕西省西安市", "longitude": "108.939645", "latitude": "34.343207",
            "admin_region": "陕西省西安市", "source": "provider"}}})
    route_id = _record_route(composition, "108.939645,34.343207", "106.872525,34.890975")
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [transport("西安", "陇县社火广场")]}])
    assert result.ok, result.error_message
    revision = saved(composition, result)
    assert revision.payload["days"][0]["items"][0]["route_record_id"] == route_id
    records = [dict(row, source=row["tool_name"])
               for row in composition.persistence.research_store.rows.values()]
    for row in records:
        if row["tool_name"] == "lookup_travel_route":
            row["provider_verified"] = True  # 报告侧来源核验由执行事件提供，测试直接标记
    facts = build_trip_facts(revision.payload, records)
    assert facts["route"]["status"] == "complete"
    assert facts["route"]["rows"][0]["distance_km"] == 12.3


def _set_record_time(composition, record_id, value):
    composition.persistence.research_store.rows[record_id]["queried_at"] = value


@pytest.mark.asyncio
async def test_coordinate_evidence_second_page_conflict_prevents_binding(composition):
    """首页只有一个坐标、第二页出现同名异地：不得只凭首页绑定。"""
    for index in range(20):
        record_id = _record_detail(composition, "钟楼", "108.948000,34.260000",
                                   record_id=f"XA{index}")
        _set_record_time(composition, record_id, "2026-12-18T10:00:00+00:00")
    conflict = _record_detail(composition, "钟楼", "108.710000,34.330000", record_id="LY")
    _set_record_time(composition, conflict, "2026-12-18T09:00:00+00:00")
    _record_detail(composition, "陇县社火广场", "106.872525,34.890975", record_id="LX")
    _record_route(composition, "108.948000,34.260000", "106.872525,34.890975")
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [
            {"kind": "poi", "title": "钟楼", "place": place("钟楼")},
            transport("钟楼", "陇县社火广场")]}])
    assert result.ok, result.error_message
    item = saved(composition, result).payload["days"][0]["items"][1]
    assert item["route_record_id"] is None


@pytest.mark.asyncio
async def test_coordinate_evidence_queries_cached_across_activities(composition):
    """同一地名在一次编辑里只查一次：重复活动不放大查询（无 N+1）。"""
    for index in range(25):
        _record_detail(composition, "西安", "108.939645,34.343207", record_id=f"XA{index}")
        _record_detail(composition, "陇县社火广场", "106.872525,34.890975", record_id=f"LX{index}")
    _record_route(composition, "108.939645,34.343207", "106.872525,34.890975")
    calls = []
    store = composition.persistence.research_store
    original = store.list_for_thread

    def counting(**kwargs):
        calls.append(kwargs)
        return original(**kwargs)

    store.list_for_thread = counting
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [
            transport("西安", "陇县社火广场"),
            transport("陇县社火广场", "西安"),
            transport("西安", "陇县社火广场")]}])
    assert result.ok, result.error_message
    detail_calls = [call for call in calls
                    if call.get("tool_name") == "amap_maps_search_detail"
                    and call.get("query_text") == "西安"]
    assert [call.get("offset") for call in detail_calls] == [0, 20]
    assert sum(call.get("tool_name") == "lookup_travel_route" for call in calls) == 1


@pytest.mark.asyncio
async def test_compact_city_endpoint_reaches_report_without_borrowing_return_route(composition):
    from Agent.orchestration.report.report_readiness import load_report_research_records
    from Agent.orchestration.report.simplified_report import build_trip_facts

    store = composition.persistence.research_store
    location = store.record(thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_location", query={"place": "西安市碑林区戏楼"},
        result={"result": {"location": {
            "name": "陕西省西安市碑林区戏楼", "admin_region": "陕西省西安市碑林区",
            "precision": "exact", "longitude": "108.9", "latitude": "34.3",
            "source": "provider"}, "capability": {"state": "available"}}})
    _record_detail(composition, "展览馆", "108.91,34.32")
    key = _record_route(composition, "108.9,34.3", "108.91,34.32")
    result = await submit(composition, operation="replace_days", days=[{
        "day_index": 1, "items": [transport("西安戏楼", "展览馆"), transport("展览馆", "西安戏楼")]}])
    assert result.ok, result.error_message
    payload = saved(composition, result).payload
    assert [item["route_record_id"] for item in payload["days"][0]["items"]] == [key, None]
    frozen = load_report_research_records(store, THREAD, ACTOR, payload, limit=0)
    assert location in {row["record_id"] for row in frozen}
    assert build_trip_facts(payload, frozen)["route"]["rows"][0]["distance_km"] == 12.3


@pytest.mark.asyncio
async def test_coordinate_evidence_survives_long_history_into_report(composition):
    """>200 条后续记录后：工作稿绑定有效，报告读取仍取回该证据并消费。"""
    from Agent.orchestration.report.report_readiness import (
        load_report_research_records, load_thread_research_records)
    from Agent.orchestration.report.simplified_report import build_trip_facts

    _record_detail(composition, "陇县社火广场", "106.872525,34.890975", record_id="LX")
    composition.persistence.research_store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_location", query={"place": "西安"},
        result={"result": {"location": {
            "name": "陕西省西安市", "longitude": "108.939645", "latitude": "34.343207",
            "admin_region": "陕西省西安市", "source": "provider"}}})
    route_id = _record_route(composition, "108.939645,34.343207", "106.872525,34.890975")
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [transport("西安", "陇县社火广场")]}])
    assert result.ok, result.error_message
    revision = saved(composition, result)
    assert revision.payload["days"][0]["items"][0]["route_record_id"] == route_id
    for index in range(220):
        composition.persistence.research_store.record(
            thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
            tool_name="amap_maps_text_search", query={"keywords": f"无关检索{index}"},
            result={"pois": []})
    store = composition.persistence.research_store
    newest = load_thread_research_records(store, THREAD, ACTOR)
    assert route_id not in {row["record_id"] for row in newest}
    frozen = load_report_research_records(store, THREAD, ACTOR, revision.payload)
    assert route_id in {row["record_id"] for row in frozen}
    facts = build_trip_facts(revision.payload, frozen)
    assert facts["route"]["rows"][0]["distance_km"] == 12.3


def _continuity_transport(activity_id, title, start, duration, origin, destination, mode):
    return {
        "activity_id": activity_id, "kind": "transport", "title": title,
        "start_time": start, "duration_minutes": duration,
        "origin": {"name": origin, "place_id": origin},
        "destination": {"name": destination, "place_id": destination},
        "mode": mode, "provenance": {"source": "model"},
    }


def _continuity_activity(activity_id, kind, title, start=None, duration=None, place=None):
    item = {"activity_id": activity_id, "kind": kind, "title": title,
            "provenance": {"source": "model"}}
    if start:
        item["start_time"] = start
    if duration is not None:
        item["duration_minutes"] = duration
    if place:
        item["place"] = {"name": place, "place_id": place}
    return item


def _continuity_problem_payload():
    return {
        "schema_version": 10, "requested_days": 2,
        "departure": {"name": "西安北站", "place_id": "西安北站"},
        "days": [
            {"day_index": 1, "plan_date": "2026-12-20", "items": [
                _continuity_transport("a1", "高铁：西安北站 → 延安站", "08:00", 220,
                                      "西安北站", "延安站", "rail"),
                _continuity_activity("a2", "dining", "午餐 · 车站附近", "11:50", 60),
                _continuity_transport("a3", "公交：延安站 → 金延安", "13:00", 76,
                                      "延安站", "金延安", "public_transit"),
                _continuity_activity("a4", "poi", "金延安园区", "14:30", 90,
                                     "金延安园区"),
                _continuity_activity("a5", "lodging", "入住延安民俗文化酒店", "16:30", 30,
                                     "延安民俗文化酒店"),
                _continuity_activity("a6", "rest", "自由休息", "17:30", 60),
                _continuity_activity("a7", "dining", "晚餐 · 金延安园区", "18:30", 90),
            ]},
            {"day_index": 2, "plan_date": "2026-12-21", "items": [
                _continuity_activity("b1", "dining", "早餐 · 民宿/园区", "08:00", 45),
                _continuity_transport("b2", "打车：酒店 → 安塞大舞台", "09:00", 40,
                                      "延安民俗文化酒店", "安塞腰鼓大舞台", "driving"),
                _continuity_activity("b3", "poi", "安塞腰鼓大舞台", "10:00", 90,
                                     "安塞腰鼓大舞台"),
                _continuity_activity("b4", "dining", "午餐 · 安塞城区", "12:00", 60),
                _continuity_transport("b5", "打车：安塞大舞台 → 延安曲艺馆", "13:30", 42,
                                      "安塞腰鼓大舞台", "延安曲艺馆", "driving"),
                _continuity_activity("b6", "poi", "延安曲艺馆", "14:30", 90,
                                     "延安曲艺馆"),
                _continuity_transport("b7", "公交：延安曲艺馆 → 延安站", "16:30", 63,
                                      "延安曲艺馆", "延安站", "public_transit"),
                _continuity_transport("b8", "高铁：延安站 → 西安北站", "18:00", 137,
                                      "延安站", "西安北站", "rail"),
            ]},
        ],
    }


def test_continuity_findings_flag_backtracking_meals_buffers_and_day_boundary(composition):
    payload = _continuity_problem_payload()
    plan = ActivityPlan.from_payload(payload)
    findings = plan.findings()
    codes = [finding.code for finding in findings]
    assert codes.count("meal_place_unconfirmed") == 3
    assert "lodging_return_trip" in codes
    assert "day_boundary_gap" in codes
    assert codes.count("transfer_buffer_short") >= 4
    messages = "；".join(finding.message for finding in findings)
    assert "12306" not in messages
    assert "高铁进站" in messages
    assert "入住「延安民俗文化酒店」后还安排了" in messages
    revision = SimpleNamespace(revision_id="rev-continuity", payload=payload)
    draft = composition.persistence.planning_store.draft
    status = delivery_status(draft, revision, plan)
    advisory = next(item for item in status["advisories"]
                    if item["code"] == "route_continuity")
    assert "处行程衔接需核对" in advisory["label"]
    assert "餐饮" in advisory["next_step"] and "折返" in advisory["next_step"]
    assert status["can_generate_report"] is True


def test_rest_item_with_meal_title_still_requires_place():
    payload = {
        "schema_version": 10, "requested_days": 1,
        "days": [{"day_index": 1, "plan_date": "2026-12-20", "items": [
            _continuity_activity("b1", "rest", "早餐与出发准备：酒店周边", "08:00", 40),
            _continuity_activity("b2", "rest", "自由休息", "09:00", 30),
        ]}],
    }
    findings = ActivityPlan.from_payload(payload).findings()
    assert [f.activity_id for f in findings if f.code == "meal_place_unconfirmed"] == ["b1"]


def test_continuity_findings_avoid_hotel_false_positives_and_duplicate_buffers():
    payload = {
        "schema_version": 10, "requested_days": 1,
        "days": [{"day_index": 1, "plan_date": "2026-12-20", "items": [
            _continuity_activity("m0", "dining", "午餐 · 自由用餐/区域候选", "12:00", 45),
            _continuity_activity("l1", "dining", "午餐 · 酒店", "13:00", 45,
                                 "延安民俗文化酒店"),
            _continuity_activity("l2", "dining", "晚餐 · 酒店", "18:00", 45,
                                 "延安民俗文化酒店"),
            _continuity_activity("l3", "lodging", "入住延安民俗文化酒店", "19:00", 20,
                                 "延安民俗文化酒店"),
            _continuity_activity("p1", "poi", "夜市", "20:00", 60, "延州二道街夜市"),
        ]}],
    }
    codes = [f.code for f in ActivityPlan.from_payload(payload).findings()]
    assert "meal_place_unconfirmed" not in codes
    assert "route_backtracking" not in codes
    assert "lodging_return_trip" not in codes

    tight = {
        "schema_version": 10, "requested_days": 1,
        "days": [{"day_index": 1, "plan_date": "2026-12-20", "items": [
            _continuity_transport("t1", "公交：甲 → 乙", "08:00", 10,
                                  "甲", "乙", "public_transit"),
            _continuity_transport("t2", "公交：乙 → 丙", "08:15", 10,
                                  "乙", "丙", "public_transit"),
        ]}],
    }
    findings = [f for f in ActivityPlan.from_payload(tight).findings()
                if f.code == "transfer_buffer_short"]
    assert [f.activity_id for f in findings] == ["t2"]


def test_continuity_findings_accept_placed_meals_and_adequate_buffers():
    payload = {
        "schema_version": 10, "requested_days": 2,
        "departure": {"name": "西安北站", "place_id": "西安北站"},
        "days": [
            {"day_index": 1, "plan_date": "2026-12-20", "items": [
                _continuity_transport("a1", "高铁：西安北站 → 延安站", "08:00", 220,
                                      "西安北站", "延安站", "rail"),
                _continuity_activity("a2", "dining", "午餐 · 延安站", "12:10", 60, "延安站"),
                _continuity_transport("a3", "公交：延安站 → 金延安", "13:30", 76,
                                      "延安站", "金延安", "public_transit"),
                _continuity_activity("a4", "poi", "金延安园区", "15:10", 90,
                                     "金延安园区"),
                _continuity_transport("a5", "打车：金延安园区 → 酒店", "17:00", 20,
                                      "金延安园区", "延安民俗文化酒店", "driving"),
                _continuity_activity("a6", "dining", "晚餐 · 酒店", "17:50", 60,
                                     "延安民俗文化酒店"),
                _continuity_activity("a7", "lodging", "入住延安民俗文化酒店", "19:30", 30,
                                     "延安民俗文化酒店"),
            ]},
            {"day_index": 2, "plan_date": "2026-12-21", "items": [
                _continuity_activity("b1", "dining", "早餐 · 酒店", "08:00", 45,
                                     "延安民俗文化酒店"),
                _continuity_transport("b2", "打车：酒店 → 安塞大舞台", "09:30", 40,
                                      "延安民俗文化酒店", "安塞腰鼓大舞台", "driving"),
                _continuity_activity("b3", "poi", "安塞腰鼓大舞台", "10:30", 90,
                                     "安塞腰鼓大舞台"),
                _continuity_activity("b4", "dining", "午餐 · 安塞城区", "12:00", 60,
                                     "安塞城区"),
                _continuity_transport("b5", "打车：安塞城区 → 延安曲艺馆", "13:30", 40,
                                      "安塞城区", "延安曲艺馆", "driving"),
                _continuity_activity("b6", "poi", "延安曲艺馆", "14:40", 90,
                                     "延安曲艺馆"),
                _continuity_transport("b7", "公交：延安曲艺馆 → 延安站", "16:20", 63,
                                      "延安曲艺馆", "延安站", "public_transit"),
                _continuity_transport("b8", "高铁：延安站 → 西安北站", "18:00", 137,
                                      "延安站", "西安北站", "rail"),
            ]},
        ],
    }
    plan = ActivityPlan.from_payload(payload)
    codes = {finding.code for finding in plan.findings()}
    assert not codes & {
        "meal_place_unconfirmed", "route_backtracking", "lodging_return_trip",
        "transfer_buffer_short", "day_boundary_gap", "route_continuity_mismatch",
    }


@pytest.mark.asyncio
async def test_schedule_evidence_aligns_times_clears_stale_route_and_enforces_applicability(composition):
    """结构化班次证据替代城市级公交估算，并按来源日期分级校验。"""
    store = composition.persistence.research_store
    page_key = store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN, tool_name="fetch_webpage",
        query={"url": "https://trains.example.test/xian-yulin"},
        result={"url": "https://trains.example.test/xian-yulin",
                "text": "西安-榆林单程 2026-12-21 共19车次 08:00西安4时40分D180 "
                        "12:40榆林 09:02西安4时41分C196 13:43榆林"})
    route_key = store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN, tool_name="lookup_travel_route",
        query={"origin": "西安", "destination": "榆林", "transport_mode": "public_transport"},
        result={"result": {
            "capability": {"state": "available", "provider": "amap_route"},
            "duration_minutes": 488, "distance_km": None,
            "information_status": "estimated",
            "endpoints": {"origin": {"name": "西安", "precision": "region"},
                          "destination": {"name": "榆林", "precision": "region"}}}})
    first = await submit(composition, operation="replace_days", days=[{
        "day_index": 1, "plan_date": "2026-12-26", "items": [
            dict(transport("西安", "榆林", mode="public_transit", start_time="08:00",
                           route_record_id=route_key, observation_ids=[route_key])),
            {"kind": "lodging", "title": "入住榆林市区", "place": place("榆林市区"),
             "start_time": "17:00", "duration_minutes": 30},
        ]}])
    assert first.ok, first.error_message
    revision = saved(composition, first)
    item_id = revision.payload["days"][0]["items"][0]["activity_id"]
    schedule = {"service": "D180", "origin": "西安", "destination": "榆林",
                "departure_time": "08:00", "arrival_time": "12:40",
                "basis": "reference", "service_date": "2026-12-21",
                "record_id": page_key}
    updated = await submit(composition, "update", revision=revision.revision_id,
                           day_index=1, activity_id=item_id, schedule=schedule)
    assert updated.ok, updated.error_message
    plan = ActivityPlan.from_payload(saved(composition, updated).payload)
    item = plan.days[0].items[0]
    assert item.schedule is not None and item.schedule.service == "D180"
    assert item.start_time == "08:00" and item.duration_minutes == 280
    assert item.route_record_id is None
    assert page_key in item.observation_ids and route_key not in item.observation_ids
    # 旧估算已失效，后续住宿改到 12:40 前不再按 488 分钟估算，而按班次到达时刻冲突。
    with pytest.raises(ValueError, match="活动时间重叠"):
        from Agent.domain.itinerary.activity_plan import Day
        Day.model_validate_json(json.dumps({**plan.days[0].model_dump(mode="json"),
            "items": [item.model_dump(mode="json"), {
                "activity_id": "x", "kind": "dining", "title": "午餐",
                "provenance": {"source": "model"}, "start_time": "12:10",
                "duration_minutes": 30}]}, ensure_ascii=False))
    revision2 = saved(composition, updated)
    mismatch = await submit(composition, "update", revision=revision2.revision_id,
                            day_index=1, activity_id=item_id,
                            schedule={**schedule, "basis": "target_date"})
    assert not mismatch.ok and mismatch.details["kind"] == "schedule_date_mismatch"
    hallucinated = await submit(composition, "update", revision=revision2.revision_id,
                                day_index=1, activity_id=item_id,
                                schedule={**schedule, "basis": "target_date",
                                          "service_date": "2026-12-26"})
    assert not hallucinated.ok
    assert hallucinated.details["kind"] == "schedule_date_not_in_evidence"
    unmatched = await submit(composition, "update", revision=revision2.revision_id,
                             day_index=1, activity_id=item_id,
                             schedule={**schedule, "service": "D999"})
    assert not unmatched.ok and unmatched.details["kind"] == "schedule_evidence_unmatched"
    both = await submit(composition, "update", revision=revision2.revision_id,
                        day_index=1, activity_id=item_id,
                        schedule=schedule, route_record_id=route_key)
    assert not both.ok and both.details["kind"] == "schedule_route_conflict"
    missing_endpoints = await submit(
        composition, "update", revision=revision2.revision_id,
        day_index=1, activity_id=item_id,
        schedule={key: value for key, value in schedule.items()
                  if key not in {"origin", "destination"}})
    assert not missing_endpoints.ok
    assert (missing_endpoints.details.get("kind") == "schedule_endpoint_required"
            or "schedule" in str(missing_endpoints.error_message)
            or "origin" in str(missing_endpoints.error_message)
            or "destination" in str(missing_endpoints.error_message))
    reversed_schedule = await submit(
        composition, "update", revision=revision2.revision_id,
        day_index=1, activity_id=item_id,
        schedule={**schedule, "origin": "榆林", "destination": "西安"})
    assert not reversed_schedule.ok
    assert reversed_schedule.details["kind"] == "schedule_endpoint_mismatch"
    self_confirmed = await submit(
        composition, "update", revision=revision2.revision_id,
        day_index=1, activity_id=item_id,
        schedule={**schedule, "basis": "confirmed", "service_date": "2026-12-26"})
    assert not self_confirmed.ok
    assert self_confirmed.details["kind"] == "schedule_confirmation_unverified"
    # 日期/服务未被错误修改，仍停在 reference 证据版本
    assert composition.persistence.plan_store.get_revision(
        revision2.revision_id, ACTOR).payload == revision2.payload
    # 标题变化后旧班次证据必须失效，并从 observation_ids 清出该记录。
    renamed = await submit(composition, "update", revision=revision2.revision_id,
                           day_index=1, activity_id=item_id,
                           title="西安 → 榆林（动车）")
    assert renamed.ok, renamed.error_message
    renamed_item = ActivityPlan.from_payload(saved(composition, renamed).payload).days[0].items[0]
    assert renamed_item.schedule is None
    assert page_key not in renamed_item.observation_ids
    # 换成另一条班次记录后旧班次记录不得残留在 observation_ids。
    page2_key = store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN, tool_name="fetch_webpage",
        query={"url": "https://trains.example.test/xian-yulin-2"},
        result={"url": "https://trains.example.test/xian-yulin-2",
                "text": "西安-榆林 2026-12-21 09:02西安 C196 13:43榆林"})
    swapped = await submit(
        composition, "update", revision=saved(composition, renamed).revision_id,
        day_index=1, activity_id=item_id,
        schedule={**schedule, "service": "C196", "departure_time": "09:02",
                  "arrival_time": "13:43", "record_id": page2_key})
    assert swapped.ok, swapped.error_message
    swapped_item = ActivityPlan.from_payload(saved(composition, swapped).payload).days[0].items[0]
    assert swapped_item.schedule.service == "C196"
    assert page2_key in swapped_item.observation_ids
    assert page_key not in swapped_item.observation_ids
    cleared = await submit(
        composition, "update", revision=saved(composition, swapped).revision_id,
        day_index=1, activity_id=item_id, schedule=None)
    assert cleared.ok, cleared.error_message
    cleared_item = ActivityPlan.from_payload(saved(composition, cleared).payload).days[0].items[0]
    assert cleared_item.schedule is None
    assert page2_key not in cleared_item.observation_ids
    assert cleared_item.start_time is None
    assert cleared_item.duration_minutes is None


# ── 结构化编辑回执（目标口径与错误码由领域定义） ─────────


@pytest.mark.asyncio
async def test_successful_edit_carries_structured_receipt(composition):
    """成功回执附带 edit_receipt：目标来自模型原始参数，replace 声明覆盖日。"""
    result = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [{"kind": "rest", "title": "午间休息"}]},
        {"day_index": 2, "items": [{"kind": "rest", "title": "自由活动"}]},
    ])
    assert result.ok, result.error_message
    receipt = result.content["edit_receipt"]
    assert receipt["targets"] == ["day:1", "day:2"]
    assert receipt["covers_targets"] == ["day:1", "day:2"]
    assert receipt["failure_targets"] == []
    assert receipt["error_code"] is None
    assert receipt["requirement_version"] == result.content["requirements_version"]

    updated = await submit(
        composition, "update", revision=result.content["working_revision_id"],
        day_index=1, activity_id=result.content["activity_ids"][0],
        title="调整后的午间休息")
    assert updated.ok, updated.error_message
    receipt = updated.content["edit_receipt"]
    assert receipt["targets"] == ["activity:{}".format(result.content["activity_ids"][0]), "day:1"]
    assert receipt["covers_targets"] == []


def _settle_edit(receipts, result, **arguments):
    from Agent.runtime.loop.agent_kernel.edit_ledger import reduce_round_receipts

    call = ToolCallRequest(tool_call_id=result.tool_call_id, name=result.name, arguments=arguments)
    return reduce_round_receipts(
        receipts, [call], [result], rejected_ids=set(),
        edit_tools=frozenset(EDIT_TOOL_BY_OPERATION.values()),
        planning_tools=frozenset(), read_tool="read_working_draft")


@pytest.mark.asyncio
@pytest.mark.parametrize("declared_day", [None, 2])
async def test_replace_day_resolves_only_the_located_activity_failure(composition, declared_day):
    from Agent.orchestration.report.report_delivery import ensure_no_unresolved_edits

    day = {"day_index": 1, "items": [
        {"kind": "rest", "title": "早餐", "start_time": "09:00", "duration_minutes": 60},
        {"kind": "rest", "title": "茶歇", "start_time": "10:30", "duration_minutes": 30},
    ]}
    other = {"day_index": 2, "items": [{"kind": "rest", "title": "午休"}]}
    initial = await submit(composition, "replace_days", days=[day, other])
    revision = initial.content["working_revision_id"]
    args = {"activity_id": initial.content["activity_ids"][1], "start_time": "09:30"}
    if declared_day is not None:
        args["day_index"] = declared_day
    failed = await submit(composition, "update", revision=revision, **args)
    assert not failed.ok and "活动时间重叠" in failed.error_message
    receipts = _settle_edit({}, failed, **args)
    unrelated = await submit(composition, "replace_days", revision=revision, days=[other])
    assert unrelated.ok
    receipts = _settle_edit(receipts, unrelated, days=[other])
    with pytest.raises(HarnessRuntimeError):
        ensure_no_unresolved_edits(receipts)
    repaired = await submit(composition, "replace_days",
                            revision=unrelated.content["working_revision_id"], days=[day])
    assert repaired.ok
    ensure_no_unresolved_edits(_settle_edit(receipts, repaired, days=[day]))
    assert failed.details["operation"] == "update"


@pytest.mark.asyncio
@pytest.mark.parametrize("repair", ["update", "replace_days"])
async def test_failed_update_follows_activity_to_its_new_day(composition, repair):
    from Agent.orchestration.report.report_delivery import ensure_no_unresolved_edits

    breakfast = {"kind": "rest", "title": "早餐", "start_time": "09:00", "duration_minutes": 60}
    tea = {"kind": "rest", "title": "茶歇", "start_time": "10:30", "duration_minutes": 30}
    lunch = {"kind": "rest", "title": "午休", "start_time": "12:00", "duration_minutes": 30}
    initial = await submit(composition, "replace_days", days=[
        {"day_index": 1, "items": [breakfast, tea]}, {"day_index": 2, "items": [lunch]}])
    target = initial.content["activity_ids"][1]
    revision = initial.content["working_revision_id"]
    failed = await submit(composition, "update", revision=revision, activity_id=target, start_time="09:30")
    assert not failed.ok
    receipts = _settle_edit({}, failed)
    moved = await submit(composition, "move", revision=revision, activity_id=target, target_day_index=2, position=0)
    assert moved.ok
    receipts = _settle_edit(receipts, moved)
    old_day = await submit(composition, "replace_days", revision=moved.content["working_revision_id"],
                           days=[{"day_index": 1, "items": [breakfast]}])
    assert old_day.ok
    receipts = _settle_edit(receipts, old_day)
    with pytest.raises(HarnessRuntimeError):
        ensure_no_unresolved_edits(receipts)
    args = ({"activity_id": target, "start_time": "09:30"} if repair == "update" else
            {"days": [{"day_index": 2, "items": [dict(tea, start_time="09:30"), lunch]}]})
    repaired = await submit(composition, repair, revision=old_day.content["working_revision_id"], **args)
    assert repaired.ok
    ensure_no_unresolved_edits(_settle_edit(receipts, repaired))


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["update", "remove"])
async def test_incomplete_id_needs_the_same_full_activity_to_resolve(composition, operation):
    from Agent.core.contracts import HarnessRuntimeError
    from Agent.orchestration.report.report_delivery import ensure_no_unresolved_edits

    initial = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [{"kind": "rest", "title": title}
                                   for title in ("休息", "自由活动", "午休")]}])
    target, other, _ = initial.content["activity_ids"]
    change = {"time_note": "提前"} if operation == "update" else {}
    revision = initial.content["working_revision_id"]
    failed = await submit(composition, operation, revision=revision,
                          activity_id=target[:8], day_index=1, **change)
    assert not failed.ok
    assert failed.details["edit_receipt"]["failure_targets"] == [f"activity:{target}"]
    receipts = _settle_edit({}, failed, activity_id=target[:8], day_index=1)
    unrelated = await submit(composition, operation, revision=revision, activity_id=other, **change)
    assert unrelated.ok, unrelated.error_message
    receipts = _settle_edit(receipts, unrelated, activity_id=other)
    with pytest.raises(HarnessRuntimeError):
        ensure_no_unresolved_edits(receipts)
    corrected = await submit(composition, operation, revision=unrelated.content["working_revision_id"],
                             activity_id=target, **change)
    assert corrected.ok, corrected.error_message
    ensure_no_unresolved_edits(_settle_edit(receipts, corrected, activity_id=target))


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_atomic_remove_failure_keeps_all_located_targets_until_they_are_deleted(composition, partial):
    from Agent.core.contracts import HarnessRuntimeError
    from Agent.orchestration.report.report_delivery import ensure_no_unresolved_edits

    initial = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [{"kind": "rest", "title": title}
                                   for title in ("早间休息", "下午休息", "晚间休息", "自由活动")]}])
    assert initial.ok, initial.error_message
    first, second, unrelated, _ = initial.content["activity_ids"]
    revision = initial.content["working_revision_id"]
    receipts = {}

    async def remove(ids):
        nonlocal receipts, revision
        result = await submit(composition, "remove", revision=revision, activity_ids=ids)
        receipts = _settle_edit(receipts, result, activity_ids=ids)
        if result.ok:
            revision = result.content["working_revision_id"]
        return result

    missing = second[:8] if partial else str(uuid4())
    failed = await remove([first, missing] if partial else [first, missing, second])
    assert not failed.ok
    assert failed.details["missing_activity_ids"] == [missing]
    assert failed.details["removed_activity_ids"] == []
    assert "read_working_draft" in failed.details["next_step"]
    assert (await remove([unrelated])).ok
    with pytest.raises(HarnessRuntimeError) as blocked:
        ensure_no_unresolved_edits(receipts)
    assert set(blocked.value.error.details["failed_targets"]) == {
        f"activity:{first}", f"activity:{second}"}
    assert (await remove([first])).ok
    with pytest.raises(HarnessRuntimeError) as partial:
        ensure_no_unresolved_edits(receipts)
    assert partial.value.error.details["failed_targets"] == [f"activity:{second}"]
    assert (await remove([second])).ok
    ensure_no_unresolved_edits(receipts)
    assert receipts["edit_failures"] == 1 and receipts["edit_successes"] == 3


@pytest.mark.asyncio
async def test_failed_edit_receipt_classifies_invalid_target(composition):
    """无效 activity_id 失败回执：领域错误码 + 工具级失败目标，文案保留。"""
    result = await submit(composition, operation="update",
                          revision=None, day_index=1, activity_id=str(uuid4()))
    assert not result.ok
    receipt = result.details["edit_receipt"]
    assert receipt["error_code"] == "activity_target_not_found"
    assert receipt["failure_targets"] == ["tool:update_activity"]
    assert "目标活动不存在" in result.error_message

    rejected = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [{"kind": "heritage", "title": "无来源项目",
                                    "heritage_id": " heritage-x"}]}])
    assert not rejected.ok
    receipt = rejected.details["edit_receipt"]
    assert receipt["error_code"] == "edit_rejected"
    # 非目标失效类拒绝按原始目标跟踪（day:1），不降级为工具级。
    assert receipt["failure_targets"] == ["day:1"]


@pytest.mark.asyncio
async def test_related_times_validate_final_day_and_rollback_as_one(composition):
    initial = await submit(composition, operation="replace_days", days=[{
        "day_index": 1, "items": [
            {"kind": "rest", "title": title, "start_time": clock, "duration_minutes": 60}
            for title, clock in [("早餐", "09:00"), ("散步", "10:00"), ("会合", "11:00")]]}])
    revision = initial.content["working_revision_id"]
    first, second, third = initial.content["activity_ids"]
    base = dict(operation="update", revision=revision, activity_id=first, start_time="10:00")
    assert not (await submit(composition, **base)).ok
    shifts = [{"activity_id": second, "start_time": "11:00"},
              {"activity_id": third, "start_time": "12:00"}]
    for invalid in (shifts[:1], shifts * 2, [{"activity_id": first, "start_time": "08:00"}],
                    [{"activity_id": str(uuid4()), "start_time": "12:00"}],
                    [{**shifts[0], "title": "更名"}]):
        result = await submit(composition, **base, related_times=invalid)
        assert not result.ok
    empty = await submit(composition, "update", revision=revision, activity_id=first,
                         related_times=[shifts[1]])
    assert not empty.ok
    mixed = await submit(composition, **base, related_times=[
        {"activity_id": str(uuid4()), "start_time": "12:00"}, shifts[0]])
    assert not mixed.ok
    assert set(mixed.details["edit_receipt"]["failure_targets"]) == {
        "day:1", f"activity:{first}", f"activity:{second}"}
    result = await submit(composition, **base, related_times=shifts)
    assert result.ok, result.error_message
    assert result.content["change_summary"]["rescheduled_activity_ids"] == [second, third]
    assert set(result.content["edit_receipt"]["targets"]) == {
        "day:1", f"activity:{first}", f"activity:{second}", f"activity:{third}"}
    saved = composition.persistence.plan_store.get_revision(result.content["working_revision_id"], ACTOR)
    assert saved.based_on_revision_id == revision
    assert [item["start_time"] for item in saved.payload["days"][0]["items"]] == [
        "10:00", "11:00", "12:00"]
    plan = composition.persistence.plan_store.get_plan(initial.content["plan_id"], ACTOR)
    assert plan.working_revision_id == result.content["working_revision_id"]
    assert not (await submit(composition, **base, related_times=shifts)).ok


def test_linked_time_failure_tracks_each_activity_until_repaired():
    from Agent.domain.planning_draft.edit_outcome import build_round_fact, reduce_round

    def apply(receipts, ids, ok):
        fact = build_round_fact(
            call_id="edit", tool="update_activity", ok=ok,
            arguments={"activity_ids": ids, "day_index": 2},
            content={"working_revision_id": "rev"} if ok else {})
        return reduce_round(receipts, [fact], edit_tools=frozenset({"update_activity"}),
                            planning_tools=frozenset(), read_tool="read_working_draft")

    failed = apply({}, ["a", "b"], False)
    partial = apply(failed, ["a"], True)
    assert partial["unresolved_edit_failures"][0]["targets"] == ["activity:b", "day:2"]
    assert "unresolved_edit_failures" not in apply(partial, ["b"], True)
    assert "unresolved_edit_failures" not in apply(failed, ["a", "b"], True)

@pytest.mark.asyncio
async def test_route_address_can_bind_and_explicit_clear_does_not_rebind(composition):
    composition.persistence.research_store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN, tool_name="amap_maps_search_detail",
        query={"id": "A"}, result={"id": "A", "name": "民艺展馆", "city": "西安市",
                                  "address": "文艺路25号", "location": "108.951,34.25"})
    key = _record_route(composition, "西安", "陕西省西安市碑林区文艺路25号")
    first = await submit(composition, operation="replace_days", days=[
        {"day_index": 1, "items": [transport("西安", "民艺展馆")]}])
    assert first.ok, first.error_message
    revision = saved(composition, first)
    item = revision.payload["days"][0]["items"][0]
    assert item["route_record_id"] == key and key in item["observation_ids"]
    updated = await submit(composition, operation="update", revision=revision.revision_id,
                           activity_id=item["activity_id"], route_record_id=None)
    assert updated.ok, updated.error_message
    after = saved(composition, updated).payload["days"][0]["items"][0]
    assert after["route_record_id"] is None and key not in after["observation_ids"]
