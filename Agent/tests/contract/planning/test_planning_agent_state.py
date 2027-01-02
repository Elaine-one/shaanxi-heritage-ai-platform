"""规划权威状态、复合条件与认证收藏边界的运行期反例。"""
import asyncio
from datetime import date
from types import SimpleNamespace

import pytest

from Agent.tools.agent_tools import build_start_planning_tool, build_update_draft_tool, build_favorites_tool
from Agent.api_v1.favorites import UserFavoritesSnapshot
from Agent.api_v1.planning_execution import planning_execution_context
from Agent.runtime.session.planning_model import PlanningStateModel
from Agent.bootstrap.composition import _planning_guidance_provider
from Agent.core.contracts import ErrorCode, ContextOutput
from Agent.domain.planning_draft.planning import (TravelPlanningCoordinator, UserFavoriteEntry, compute_readiness,
                                   render_planning_guidance, resolve_field_answer)
from Agent.runtime.execution.errors import HarnessRuntimeError
from Agent.runtime.models.model import ModelRequest, ModelResponse, ToolCallRequest
from Agent.runtime.tooling.tools import ToolExecutor
from Agent.runtime.execution.types import StartRunCommand
from Agent.tests.contract.runtime.test_agent_tools import FakeDraftStore
from Agent.tests.support.propositions import quote_fields


def context(actor="u1", status="available"):
    return {"planning_favorites": {"actor_user_id": actor, "status": status, "items": [{
        "heritage_id": "heritage-1", "name": "测试非遗", "category": "传统技艺",
        "region": "陕西", "image_ref": None, "is_public": True,
    }]}}


def create(store, fields=None, ctx=None):
    """标量 fields → 命题对象 + 匹配证据（命题契约迁移 helper）。

    无 ctx 时补一个空收藏快照，保持旧 ``execution_context=None`` 的
    空收藏语义（上下文一旦提供，收藏快照必须可用）。
    """
    if fields:
        fields, quotes = quote_fields(fields)
        ctx = dict(ctx) if ctx else {}
        ctx.setdefault("_user_input", quotes)
        ctx.setdefault("planning_favorites", {
            "actor_user_id": "u1", "status": "available", "items": []})
    return asyncio.run(build_start_planning_tool(lambda: store).func(
        actor_user_id="u1", thread_id="t1", fields=fields, execution_context=ctx,
    ))


def test_full_initial_conditions_and_favorites_are_recorded():
    store = FakeDraftStore()
    result = create(store, {"departure_location": "成都", "travel_days": 5,
                            "companion_count": 2, "travel_mode": "self_driving",
                            "budget_range": "暂不确定"}, context())
    assert result["ready"] and result["missing"] == []
    assert len(store._draft.favorite_preferences) == 1
    assert "自驾" in "|".join(result["summary"])
    old = store._draft
    again = create(store, {"travel_days": 8}, context())
    assert again["created"] is False and again["version"] == old.version + 1
    assert store._draft.requirements.value_of("travel_days") == 8
    assert len(store._draft.favorite_preferences) == 1  # 合并字段不清收藏
    # 相同字段重复调用保持幂等：不白增版本
    latest = store._draft
    repeat = create(store, {"travel_days": 8}, context())
    assert repeat["created"] is False and repeat["version"] == latest.version
    assert store._draft is latest


def test_invalid_initial_conditions_rejected_per_field():
    """非法初值逐字段拒绝（有意行为变更：旧契约整批失败零写入，新契约
    逐字段回执可自纠）；非 Mapping 的 fields 仍是结构性失败、零写入。"""
    store = FakeDraftStore()
    out = create(store, {"travel_days": True}, context())
    assert out["created"] is True
    assert {item["field"] for item in out["rejected"]} == {"travel_days"}
    assert store._draft.requirements.value_of("travel_days") is None
    store2 = FakeDraftStore()
    with pytest.raises(HarnessRuntimeError):
        create(store2, [])
    assert store2._draft is None


@pytest.mark.parametrize("ctx", [context("u2"), context(status="unavailable"), {}])
def test_unavailable_or_cross_actor_favorites_cannot_create(ctx):
    store = FakeDraftStore()
    with pytest.raises(HarnessRuntimeError):
        create(store, ctx=ctx)
    assert store._draft is None


def test_compound_answer_is_one_atomic_update_and_selection_is_controlled():
    store = FakeDraftStore()
    created = create(store, ctx=context())
    update = build_update_draft_tool(lambda: store)
    fields, evidence = quote_fields(
        {"companion_count": 2, "travel_mode": "self_driving"})
    result = asyncio.run(update.func(created["draft_id"], fields,
        actor_user_id="u1", execution_context={"_user_input": evidence}))
    assert result["version"] == created["version"] + 1
    assert "自驾" in "|".join(result["summary"])
    # 有意行为变更：未知字段按新契约逐字段拒绝（回执可自纠），
    # 同批合法字段照常落库；不再整批失败。
    before = store._draft
    bad_fields, bad_evidence = quote_fields({"travel_days": 3})
    bad_fields["bogus"] = {"value": 1, "quote": "bogus"}
    bad = asyncio.run(update.func(created["draft_id"], bad_fields,
        actor_user_id="u1", execution_context={"_user_input": bad_evidence}))
    assert {item["field"] for item in bad["rejected"]} == {"bogus"}
    assert store._draft.requirements.value_of("travel_days") == 3
    assert store._draft is not before
    # 非法勾选（收藏外的 ID）在勾选验证即失败：草稿不被改动（零副作用）。
    unchanged = store._draft
    with pytest.raises(HarnessRuntimeError):
        asyncio.run(update.func(created["draft_id"], {}, actor_user_id="u1",
            selected_heritage_ids=["heritage-999"], execution_context=context()))
    assert store._draft is unchanged
    asyncio.run(update.func(created["draft_id"], {}, actor_user_id="u1",
        selected_heritage_ids=["heritage-1"], execution_context=context()))
    assert len(store._draft.manual_preferences) == 1


def test_no_preference_never_announces_ready():
    store = FakeDraftStore()
    result = create(store, {"departure_location": "成都", "travel_days": 5})
    assert not result["ready"] and "出行偏好" in result["missing"]
    text = render_planning_guidance(store._draft, compute_readiness(store._draft))
    assert "建议补充（不阻塞）" in text
    assert "必需条件已齐备。" not in text
    assert "出行偏好" in text
    assert resolve_field_answer("companion_count", "两个人自驾") == (False, None)
    # 工作流 SOP 已移交技能；domain 只留状态事实
    # 注意："复合"出现在 _GUIDANCE_HEADER（"结合当前对话"），"update_draft"
    # 出现在 draft_id 说明里——这些是状态事实，不是 SOP
    assert "复合回答完整提取" not in text
    assert "update_draft 一次记录" not in text


def test_authoritative_working_view_keeps_favorite_identity_after_tool_history_expires():
    from Agent.domain.itinerary.working_plan import working_view
    store = FakeDraftStore()
    create(store, {"departure_location": "西安", "travel_days": 3}, ctx=context())
    view = working_view(store._draft, None, None, None)
    assert view["favorite_preferences"] == [{"heritage_id": "heritage-1", "name": "测试非遗",
        "category": "传统技艺", "region": "陕西"}]
    assert view["user_selected_heritage_ids"] == []  # 收藏仍是偏好，不冒充用户手选。


def test_latest_owner_scoped_state_replaces_old_guide_each_step():
    """每步投影从 Run 初装配重建：guidance 随权威状态刷新，旧注入不复存。

    装配器不产出引导段，步骤投影按 typed ``prompt_kind`` 区分引导段与初装配
    段，初装配段原样保留（这里以无标记的初装配段替身验证"不被步骤投影改写"）。
    """
    store = FakeDraftStore()
    store.get_by_thread = lambda thread, actor: store._draft if actor == "u1" else None
    seen = []
    class Model:
        async def step(self, request):
            seen.append(request)
            return ModelResponse(content="ok", done=True)
    wrapped = PlanningStateModel(Model(), _planning_guidance_provider(store))
    ctx = ContextOutput(thread_id="t1", total_tokens=3, sections=[
        {"source": "system_instruction", "text": "old", "provenance": {"kind": "core"}},
    ])
    req = ModelRequest(thread_id="t1", run_id="r1", context=ctx, actor_user_id="u1")
    asyncio.run(wrapped.step(req))
    assert "还没有" in _system_text(seen[-1])
    create(store, {"departure_location": "成都", "travel_days": 5,
                   "companion_count": 2, "travel_mode": "self_driving", "budget_range": "暂不确定"})
    asyncio.run(wrapped.step(req))
    assert "出行偏好" in _system_text(seen[-1])
    interest_fields, interest_evidence = quote_fields({"interests": ["crafts"]})
    asyncio.run(build_update_draft_tool(lambda: store).func(store._draft.draft_id,
        interest_fields, actor_user_id="u1",
        execution_context={"_user_input": f"我对{interest_evidence}感兴趣"}))
    asyncio.run(wrapped.step(req))
    assert compute_readiness(store._draft).ready
    assert "已记录：" in _system_text(seen[-1])
    assert "关键条件未确认" not in _system_text(seen[-1])
    asyncio.run(build_update_draft_tool(lambda: store).func(store._draft.draft_id,
        {}, actor_user_id="u1", selected_heritage_ids=["heritage-1"],
        execution_context=context()))
    asyncio.run(wrapped.step(req))
    assert "手选 1 项" in _system_text(seen[-1])
    # 分段形态：静态核 + 日期 reminder + guidance reminder + 初装配段（保留在尾）
    assert len(seen[-1].context.sections) == 4
    assert seen[-1].context.sections[0]["provenance"]["prompt_kind"] == "system_core"
    assert seen[-1].context.sections[1]["provenance"]["prompt_kind"] == "dynamic_reminder"
    assert seen[-1].context.sections[2]["provenance"]["prompt_kind"] == "dynamic_reminder"
    assert seen[-1].context.sections[3]["text"] == "old"  # 初装配段原样保留
    assert not any("planning_draft" in section.get("provenance", {})
                   for section in seen[-1].context.sections)
    assert req.context.sections[0]["text"] == "old"


def test_forged_identity_arguments_are_rejected_and_tool_never_runs():
    """执行边界显式拒绝伪造可信参数（不再静默覆盖）。

    必须同时证明：① 伪造参数被拒绝且工具未执行（无部分副作用）；
    ② 合法可信上下文正常执行，且调用方事后修改快照不影响结果。
    """
    supplied = context()
    command = StartRunCommand("t1", "hello", "u1", execution_context=supplied)
    executor = ToolExecutor([build_favorites_tool()], default_timeout_seconds=10)
    forged = asyncio.run(executor.execute_one(ToolCallRequest("c1", "get_favorites", {
        "actor_user_id": "u2", "execution_context": context("u2"),
    }), actor_user_id="u1", execution_context=command.execution_context))
    assert forged.ok is False
    assert forged.error_code is ErrorCode.VALIDATION_ERROR
    assert forged.content is None  # 工具实现从未执行
    # ② 合法路径：服务端注入的执行上下文生效；
    # 命令创建后调用方修改快照字典不能改变本次执行所见（调用方无权改写）。
    result = asyncio.run(executor.execute_one(ToolCallRequest("c2", "get_favorites", {}),
        actor_user_id="u1", execution_context=command.execution_context))
    assert result.ok and result.content["favorites"][0]["heritage_id"] == "heritage-1"
    assert "actor_user_id" not in result.content
    supplied["planning_favorites"]["items"].clear()
    after = asyncio.run(executor.execute_one(ToolCallRequest("c3", "get_favorites", {}),
        actor_user_id="u1", execution_context=command.execution_context))
    assert after.ok and after.content["favorites"][0]["heritage_id"] == "heritage-1"


def test_authenticated_snapshot_filters_private_entries_and_failure_is_explicit():
    public = UserFavoriteEntry(heritage_id="heritage-1", name="公开", category=None, region=None, image_ref=None, is_public=True)
    private = UserFavoriteEntry(heritage_id="heritage-2", name="私有", category=None, region=None, image_ref=None, is_public=False)
    class Provider:
        async def get_user_favorites(self, request):
            return UserFavoritesSnapshot("u1", (public, private))
    deps = SimpleNamespace(favorites_provider=Provider())
    result = asyncio.run(planning_execution_context(deps, object(), "u1"))
    assert len(result["planning_favorites"]["items"]) == 1
    other = asyncio.run(planning_execution_context(deps, object(), "u2"))
    assert other["planning_favorites"]["status"] == "unavailable"
    assert other["planning_favorites"]["items"] == ()


def test_guidance_builds_working_plan_before_report_declaration():
    """每步 guidance 只承载状态；工作流指令归核心指令/技能（单一来源）。

    guidance 不得写死"先用 edit_working_draft 形成工作稿"——在报告任务里
    与阶段工具面直接矛盾。工作流规则由核心指令与 export-preview 技能
    承担；guidance 只保留状态与交付边界。
    """
    store = FakeDraftStore()
    create(store, {"departure_location": "西安", "travel_days": 7})
    store.get_by_thread = lambda thread, actor: store._draft if actor == "u1" else None
    text = _planning_guidance_provider(store)("t1", "u1")
    assert "当前规划状态" in text and "草稿 " in text and "需求版本" in text
    assert "建议补充（不阻塞）" in text
    # guidance 只给状态，不给出与阶段相关的工具步骤。
    assert "replace_itinerary_days" not in text
    assert "read_working_draft" not in text
    from Agent.prompts.travel_assistant_v1 import travel_assistant_core_instruction
    assert "报告只渲染工作稿" in travel_assistant_core_instruction()


def test_working_view_uses_verified_place_scope_for_return_day():
    from Agent.domain.itinerary.activity_plan import ActivityPlan
    from Agent.domain.itinerary.return_facts import PlaceRegion, PlaceScope
    from Agent.domain.itinerary.working_plan import working_view

    store = FakeDraftStore()
    create(store, {"departure_location": "西安市", "travel_days": 2})
    itinerary = ActivityPlan.from_payload({
        "schema_version": 10, "requested_days": 2, "round_trip_required": True,
        "departure": {"place_id": "西安市", "name": "西安市"},
        "days": [
            {"day_index": 1, "items": [
                {"activity_id": "a0", "kind": "transport", "title": "西安市 → 宝鸡市",
                 "provenance": {"source": "model"},
                 "origin": {"place_id": "西安市", "name": "西安市"},
                 "destination": {"place_id": "宝鸡市", "name": "宝鸡市"},
                 "mode": "driving"},
                {"activity_id": "a1", "kind": "poi", "title": "宝鸡青铜器博物院",
                 "provenance": {"source": "model"},
                 "place": {"place_id": "宝鸡市", "name": "宝鸡市"}}]},
            {"day_index": 2, "items": [{
                "activity_id": "a2", "kind": "transport", "title": "宝鸡市 → 大雁塔",
                "provenance": {"source": "model"},
                "origin": {"place_id": "宝鸡市", "name": "宝鸡市"},
                "destination": {"place_id": "大雁塔", "name": "大雁塔"},
                "mode": "driving"}]},
        ],
    })
    structural = working_view(store._draft, None, None, itinerary)
    assert structural["return_day"] is None
    assert any(item["code"] == "return_missing"
               for item in structural["findings"])

    regions = {
        "西安市": PlaceRegion(city="西安市", province="陕西省",
                             source="provider_location", confidence="verified"),
        "宝鸡市": PlaceRegion(city="宝鸡市", province="陕西省",
                             source="provider_location", confidence="verified"),
        # 大雁塔是西安市内的 POI；结构性字符串身份会把它当成异地。
        "大雁塔": PlaceRegion(city="西安市", province="陕西省",
                             source="provider_location", confidence="verified"),
    }
    verified = working_view(
        store._draft, None, None, itinerary,
        place_scope=PlaceScope(
            regions=regions, departure_city="西安市", departure_province="陕西省"))
    assert verified["return_day"] == 2
    assert not any(item["code"] == "return_missing"
                   for item in verified["findings"])


def test_delivery_gate_is_the_only_report_eligibility_owner():
    from Agent.domain.itinerary.activity_plan import ActivityPlan
    from Agent.domain.itinerary.working_plan import working_view

    store = FakeDraftStore()
    create(store, {"departure_location": "西安市", "travel_days": 2})
    empty = working_view(store._draft, None, None, None)
    assert empty["delivery"]["can_generate_report"] is False
    assert "phase" not in empty["delivery"]
    assert empty["delivery"]["blockers"][0]["code"] == "working_revision_missing"
    # 缺预算只是 advisory：不阻止“具备工作稿后”的生成。
    assert any(item["label"] == "全程总预算范围"
               for item in empty["delivery"]["advisories"])

    itinerary = ActivityPlan.from_payload({
        "schema_version": 10, "requested_days": 1,
        "departure": {"place_id": "西安市", "name": "西安市"},
        "days": [{"day_index": 1, "items": [{
            "activity_id": "a1", "kind": "rest", "title": "自由休息",
            "provenance": {"source": "model"}}]}],
    })
    revision = SimpleNamespace(revision_id="rev-1")
    plan = SimpleNamespace(plan_id="plan-1", latest_report_id=None)
    ready = working_view(store._draft, plan, revision, itinerary)
    assert ready["delivery"]["can_generate_report"] is True
    assert "phase" not in ready["delivery"]
    assert ready["delivery"]["revision_id"] == "rev-1"
    assert ready["delivery"]["activity_count"] == 1
    assert any(item["label"] == "全程总预算范围"
               for item in ready["delivery"]["advisories"])


def test_report_action_preflight_rejects_empty_working_plan():
    """HTTP typed action 在创建 Run 之前就用同一 gate 拒绝空工作稿。"""
    from Agent.api_v1.routes import _report_action_context
    from Agent.api_v1.schemas import ReportActionRequest
    from Agent.domain.plan_artifacts.plan import InMemoryPlanRepository

    store = FakeDraftStore()
    create(store, {"departure_location": "西安市", "travel_days": 2})
    store.get_by_thread = lambda thread, actor: (
        store._draft if actor == "u1" else None)
    deps = SimpleNamespace(report_service=object(), planning_repo=store,
                           plan_repo=InMemoryPlanRepository())
    with pytest.raises(HarnessRuntimeError) as error:
        _report_action_context(deps, "t1", "u1", ReportActionRequest(purpose="draft"))
    assert error.value.code is ErrorCode.VALIDATION_ERROR
    assert error.value.error.details["reason"] == "report_source_empty"
    assert error.value.error.details["current_revision_id"] is None


def test_report_action_binds_viewed_working_revision_and_requirements_version():
    from uuid import uuid4

    from pydantic import ValidationError

    from Agent.api_v1.routes import _report_action_context
    from Agent.api_v1.schemas import ReportActionRequest
    from Agent.domain.plan_artifacts.plan import InMemoryPlanRepository, PlanRevision, RevisionStatus

    store = FakeDraftStore()
    create(store, {"departure_location": "西安市", "travel_days": 1})
    store.get_by_thread = lambda _thread, actor: store._draft if actor == "u1" else None
    plans = InMemoryPlanRepository()
    thread_id = str(uuid4())
    plan = plans.create_plan(str(uuid4()), thread_id, "u1")
    revision = PlanRevision(
        revision_id=str(uuid4()), plan_id=plan.plan_id, thread_id=thread_id,
        created_by_user_id="u1", status=RevisionStatus.WORKING, payload={
            "schema_version": 10, "requested_days": 1,
            "requirements_version": store._draft.version,
            "departure": {"place_id": "西安市", "name": "西安市"},
            "days": [{"day_index": 1, "items": [{
                "activity_id": "break-1", "kind": "rest", "title": "自由休息",
                "provenance": {"source": "model"},
            }]}],
        },
    )
    plans.append_working_revision(revision, "u1", expected_revision_id=None)
    deps = SimpleNamespace(report_service=object(), planning_repo=store, plan_repo=plans)
    version = store._draft.version
    revision_id = revision.revision_id
    for expected_id, expected_version in [(str(uuid4()), version), (revision_id, version + 1)]:
        with pytest.raises(HarnessRuntimeError) as error:
            _report_action_context(deps, thread_id, "u1", ReportActionRequest(
                purpose="draft", expected_revision_id=expected_id, expected_draft_version=expected_version))
        assert error.value.code is ErrorCode.PLAN_REVISION_CONFLICT
    for action in [ReportActionRequest(purpose="draft"), ReportActionRequest(
        purpose="draft", expected_revision_id=revision_id, expected_draft_version=version,
    )]:
        result = _report_action_context(deps, thread_id, "u1", action)
        assert result["report_action"]["expected_revision_id"] == revision_id
        assert result["report_action"]["expected_draft_version"] == version
    with pytest.raises(ValidationError):
        ReportActionRequest(purpose="draft", expected_revision_id=revision_id)


def _system_text(request) -> str:
    """system 提示分段（静态核 / reminder / 其余）：断言取全量连接。

    分段是 provider 前缀缓存的计费形态（静态核逐字节稳定），不改变语义
    可见性——测试按"整段 system 正文"断言，与分段形态解耦。
    """
    def _source_value(section):
        source = section.get("source")
        return str(getattr(source, "value", source))

    return "\n".join(str(section.get("text") or "")
                     for section in request.context.sections
                     if _source_value(section) == "system_instruction")


def test_planning_projection_injects_guidance_and_date_without_claim_flag():
    """规划引导包装注入静态核/日期/guidance；已无终答声明协议开关。"""
    seen = []

    class Model:
        async def step(self, request):
            seen.append(request)
            return ModelResponse(content="ok", done=True)

    wrapped = PlanningStateModel(Model(), lambda thread_id, actor_user_id: "当前工作稿状态：x")
    ctx = ContextOutput(thread_id="t1", total_tokens=3, sections=[
        {"source": "system_instruction", "text": "old",
         "provenance": {"planning_draft": True}},
    ])
    request = ModelRequest(thread_id="t1", run_id="r1", context=ctx,
                           actor_user_id="u1")
    asyncio.run(wrapped.step(request))
    assert not hasattr(seen[-1], "turn_claim_enabled")
    assert seen[-1].context is not ctx  # 经过组装投影，不是原对象
    texts = [str(section.get("text") or "") for section in seen[-1].context.sections]
    assert any("当前工作稿状态" in text for text in texts)


def test_report_task_skips_planning_guidance_but_keeps_core_and_date():
    seen = []

    class Model:
        async def step(self, request):
            seen.append(request)
            return ModelResponse(content="ok", done=True)

    def forbidden_provider(thread_id, actor_user_id):
        raise AssertionError("报告任务不应注入规划 guidance")

    wrapped = PlanningStateModel(Model(), forbidden_provider)
    ctx = ContextOutput(thread_id="t1", total_tokens=3, sections=[])
    request = ModelRequest(thread_id="t1", run_id="r1", context=ctx,
                           actor_user_id="u1", task_key="report",
                           guidance_mode="none")
    asyncio.run(wrapped.step(request))
    text = _system_text(seen[-1])
    assert "旅行顾问" in text and "今天是" in text
    assert "当前草稿编号" not in text


def test_guidance_injection_follows_declared_mode():
    """引导注入由任务声明驱动（TaskContract.guidance_mode → ModelRequest）。

    缺省与 "planning" 注入规划 guidance；"none"（报告任务声明）与未来
    新抑制值一律不注入——planning_model 按"非 planning 即抑制"消费，
    新任务取值无需改判本层。
    """
    seen = []

    class Model:
        async def step(self, request):
            seen.append(request)
            return ModelResponse(content="ok", done=True)

    wrapped = PlanningStateModel(Model(), lambda thread_id, actor: "〔规划引导〕marker")
    ctx = ContextOutput(thread_id="t1", total_tokens=3, sections=[])
    cases = ({}, {"guidance_mode": "planning"}, {"guidance_mode": "none"},
             {"guidance_mode": "suppress"},
             # task_key 只是审计标识：单独出现（未声明抑制）不再触发隔离。
             {"task_key": "report"})
    for extra in cases:
        request = ModelRequest(thread_id="t1", run_id="r1", context=ctx,
                               actor_user_id="u1", **extra)
        asyncio.run(wrapped.step(request))
        injected = "〔规划引导〕marker" in _system_text(seen[-1])
        expect = extra.get("guidance_mode", "planning") == "planning"
        assert injected is expect, extra
