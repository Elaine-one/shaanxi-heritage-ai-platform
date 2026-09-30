"""模型拥有分日决策；交通查询和授权集合仍是事实边界。全部离线。"""
import asyncio
import json

import pytest

from Agent.orchestration.model_day_planner import ModelDayPlanner
from Agent.domain.itinerary.model_day_plan import parse_day_plan
from Agent.domain.itinerary.itinerary_quality import transport_quality_blockers
from Agent.domain.itinerary.travel_planning import candidate_from_payload, candidate_to_payload
from Agent.runtime import HarnessRuntimeError
from Agent.runtime.model_provider import ModelStreamTextDelta, ModelStreamDone
from test_guide_builder import limits
from test_travel_planner_engine import _planner, _fact, _pref, _draft, _BEIJING, _route_provider


def payload(groups, *, start="08:00", minutes=45):
    return {"days": [{"stop_ids": ids, "start_time": start,
                      "theme": "相邻体验集中安排，余下时间可休息或按天气探索附近美食",
                      "visit_minutes": {value: minutes for value in ids}} for ids in groups]}


def seed(count=2, days=3, routes="ok"):
    ids = [f"heritage-{i}" for i in range(1, count + 1)]
    facts = {value: _fact(value, "体验" + value, "西安") for value in ids}
    draft = _draft(manual=tuple(_pref(value, value, "manual", i) for i, value in enumerate(ids)),
                   travel_days=days)
    return _planner(facts, routes=routes), draft, ids


def execute(planner, draft, callback):
    return asyncio.run(planner.plan_itinerary(draft, origin=_BEIJING,
                      transport_mode="self_driving", day_planner=callback))


@pytest.mark.parametrize("bad", ["unknown", "omit", "duplicate", "wrong_days", "bad_time", "bad_duration", "extra"])
def test_structural_validation_not_density_policy(bad):
    data = payload([["heritage-1"], []])
    if bad == "unknown":
        data = payload([["heritage-999"], []])
    elif bad == "omit":
        data = payload([[], []])
    elif bad == "duplicate":
        data = payload([["heritage-1"], ["heritage-1"]])
    elif bad == "wrong_days":
        data = payload([["heritage-1"]])
    elif bad == "bad_time":
        data["days"][0]["start_time"] = "25:00"
    elif bad == "bad_duration":
        data["days"][0]["visit_minutes"]["heritage-1"] = True
    else:
        data["coordinates"] = [0, 0]
    with pytest.raises(ValueError):
        parse_day_plan(data, allowed_ids=["heritage-1"], day_count=2)


def test_model_can_group_five_stops_without_legacy_quota_and_keep_leave_days(monkeypatch):
    planner, draft, ids = seed(count=5, days=3, routes=_route_provider(minutes=10))
    monkeypatch.setattr(planner, "_allocate_days", lambda *a, **k: pytest.fail("旧算法不能参与模型分日"))
    async def arrange(context):
        assert context["day_count"] == 3 and len(context["stops"]) == 5
        assert all(leg["duration_minutes"] == 10 for leg in context["route_reference"])
        return parse_day_plan(payload([ids, [], []], minutes=25), allowed_ids=ids, day_count=3)
    value = execute(planner, draft, arrange)
    assert [len(day.stops) for day in value.days] == [5, 0, 0]
    assert value.days[0].blocks[0].start_time == "08:00"
    assert all(block.duration_minutes == 25 for block in value.days[0].blocks if block.kind == "visit")
    assert value.days[1].theme and not value.days[1].blocks
    assert value.days[-1].blocks[-1].start_time == "08:00"
    assert not transport_quality_blockers(value)
    restored = candidate_from_payload(candidate_to_payload(value))
    assert restored.days == value.days  # 不增加 payload 版本或迁移
    assert not any("固定出发时刻" in note for note in value.assumptions)


def test_model_reorder_requeries_real_routes_and_transit_uses_final_first_stop(monkeypatch):
    planner, draft, ids = seed()
    queries, transit_first = [], []
    original = planner._build_legs
    async def routes(origin, ordered, mode, cancel_check):
        queries.append([item.stop.heritage_id for item in ordered])
        return await original(origin, ordered, mode, cancel_check)
    async def transit(origin, ordered, mode, cancel_check):
        transit_first.append(ordered[0].stop.heritage_id)
        return (), [], []
    monkeypatch.setattr(planner, "_build_legs", routes)
    monkeypatch.setattr(planner, "_origin_transit", transit)
    async def arrange(context):
        return parse_day_plan(payload([[ids[1], ids[0]], [], []]), allowed_ids=ids, day_count=3)
    value = execute(planner, draft, arrange)
    assert queries == [ids, list(reversed(ids))]
    assert transit_first == [ids[1]]
    assert value.legs[0].to_location == value.days[0].stops[0].location
    assert not transport_quality_blockers(value)


def test_actual_overload_is_fed_back_for_model_revision_not_code_redistribution():
    planner, draft, ids = seed(routes=_route_provider(minutes=250))
    contexts = []
    async def arrange(context):
        contexts.append(context)
        groups = [ids, [], []] if len(contexts) == 1 else [[ids[0]], [ids[1]], []]
        return parse_day_plan(payload(groups), allowed_ids=ids, day_count=3)
    value = execute(planner, draft, arrange)
    assert len(contexts) == 2 and "500分钟" in contexts[1]["feedback"][0]
    assert [len(day.stops) for day in value.days] == [1, 1, 0]
    assert not transport_quality_blockers(value)


def test_missing_route_is_not_invented_or_lost():
    planner, draft, ids = seed(routes=None)
    async def arrange(context):
        return parse_day_plan(payload([ids, [], []]), allowed_ids=ids, day_count=3)
    value = execute(planner, draft, arrange)
    assert any("路线估算" in item.reason for item in value.pending_items)
    assert "关键交通段缺少可靠的距离或时长" in transport_quality_blockers(value)


def test_model_failure_never_silently_falls_back(monkeypatch):
    planner, draft, _ids = seed()
    monkeypatch.setattr(planner, "_allocate_days", lambda *a, **k: pytest.fail("不能降级旧算法"))
    async def arrange(context):
        raise RuntimeError("synthetic model failure")
    with pytest.raises(RuntimeError, match="synthetic"):
        execute(planner, draft, arrange)


def test_cancel_between_fact_query_and_model_does_not_invoke_model():
    planner, draft, _ids = seed()
    async def arrange(context):
        raise asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        execute(planner, draft, arrange)


@pytest.mark.parametrize("bad_first", [False, True])
def test_controlled_stage_shares_parent_identity_and_repairs_format_once(bad_first):
    requests = []
    class Model:
        async def stream(self, request):
            requests.append(request)
            assert not request.tools
            text = "bad JSON" if bad_first and len(requests) == 1 else json.dumps(payload([["heritage-1"], []]))
            yield ModelStreamTextDelta(text)
            yield ModelStreamDone()
    result = asyncio.run(ModelDayPlanner(model=Model(), limits=limits()).arrange(
        {"day_count": 2, "stops": [{"heritage_id": "heritage-1"}]},
        run_id="run-days", thread_id="thread-days", actor_user_id="u1", is_cancelled=lambda: False))
    assert result[0].stop_ids == ("heritage-1",)
    assert len(requests) == (2 if bad_first else 1)
    assert all(request.run_id == "run-days" and request.thread_id == "thread-days" for request in requests)


def test_repeated_invalid_model_output_is_bounded_and_safe():
    requests = []
    class Model:
        async def stream(self, request):
            requests.append(request)
            yield ModelStreamTextDelta("sensitive invalid output")
            yield ModelStreamDone()
    with pytest.raises(HarnessRuntimeError) as error:
        asyncio.run(ModelDayPlanner(model=Model(), limits=limits()).arrange(
            {"day_count": 2, "stops": [{"heritage_id": "heritage-1"}]},
            run_id="r", thread_id="t", actor_user_id="u1", is_cancelled=lambda: False))
    assert len(requests) == 2 and "sensitive" not in str(error.value)


def test_runner_injects_model_days_with_parent_scope_before_persisting():
    from Agent.orchestration.travel_generation import TravelGenerationRunner
    from test_travel_generation import _make_draft, _resolved_resolution, FakePlanningStore, FakePlanStore, FakeGeocoding
    draft, calls = _make_draft(), []
    class Days:
        async def arrange(self, context, **scope):
            calls.append(scope)
            return parse_day_plan(payload([["heritage-1"], []]), allowed_ids=["heritage-1"], day_count=2)
    planner = _planner({"heritage-1": _fact("heritage-1", "体验", "西安")})
    planning_store, plan_store = FakePlanningStore(draft), FakePlanStore()
    runner = TravelGenerationRunner(planning_store=planning_store, plan_store=plan_store,
        planner=planner, geocoding=FakeGeocoding(_resolved_resolution()), day_planner=Days())
    asyncio.run(runner(run_id="r-days", thread_id=draft.thread_id, actor_user_id="u1",
                      emit=lambda *a: None, is_cancelled=lambda: False))
    assert calls[0]["run_id"] == "r-days" and calls[0]["thread_id"] == draft.thread_id
    assert calls[0]["actor_user_id"] == "u1"
    assert len(plan_store.added) == 1
    value = candidate_from_payload(plan_store.added[0].payload)
    assert value.days[0].blocks[0].start_time == "08:00"


def test_runner_model_failure_preserves_old_candidate_revision():
    from Agent.orchestration.travel_generation import TravelGenerationRunner
    from Agent.domain.plan_artifacts.plan import Plan, PlanRevision, RevisionStatus
    from Agent.domain.planning_draft.planning import PlanningDraftStatus
    from Agent.core.contracts import new_plan_id
    from test_travel_generation import _make_draft, _resolved_resolution, FakePlanningStore, FakePlanStore, FakeGeocoding
    draft = _make_draft(status=PlanningDraftStatus.CANDIDATE_READY)
    old_id = "11111111-1111-4111-8111-111111111111"
    plan = Plan(plan_id=new_plan_id(), thread_id=draft.thread_id, owner_user_id="u1").model_copy(
        update={"candidate_revision_id": old_id})
    revision = PlanRevision(revision_id=old_id, plan_id=plan.plan_id, thread_id=draft.thread_id,
        payload={"kind": "stub"}, status=RevisionStatus.CANDIDATE, created_by_user_id="u1")
    class Days:
        async def arrange(self, context, **scope):
            raise ValueError("synthetic")
    store = FakePlanStore(plans=[plan], revisions=[revision])
    runner = TravelGenerationRunner(planning_store=FakePlanningStore(draft), plan_store=store,
        planner=_planner({"heritage-1": _fact("heritage-1", "体验", "西安")}),
        geocoding=FakeGeocoding(_resolved_resolution()), day_planner=Days())
    with pytest.raises(HarnessRuntimeError):
        asyncio.run(runner(run_id="r-days", thread_id=draft.thread_id, actor_user_id="u1",
                    emit=lambda *a: None, is_cancelled=lambda: False))
    assert store.plans[0].candidate_revision_id == old_id
    assert store.revisions[old_id].status is RevisionStatus.CANDIDATE
    assert not store.added and not store.discards
