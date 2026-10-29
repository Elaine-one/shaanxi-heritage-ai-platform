"""模型主线建议、范围校验与真实生成 runner 接线；全部离线。"""
import asyncio
import json

import pytest

from Agent.orchestration.route_focus_selector import RouteFocusSelector
from Agent.orchestration.travel_generation import TravelGenerationRunner
from Agent.domain.itinerary.route_focus import focus_from_payload, validate_focus_ids
from Agent.domain.planning_draft.planning import PlanningDraft, PlanningDraftStatus, FavoritePreference
from Agent.domain.itinerary.travel_planning import candidate_from_payload
from Agent.runtime import ModelResponse
from test_guide_builder import limits
from test_travel_generation import (
    _make_draft, _resolved_origin, _resolved_resolution, _full_itinerary,
    FakePlanningStore, FakePlanStore, FakeGeocoding,
)


def draft_with_favorites():
    seed = _make_draft()
    requirements = seed.requirements.with_update("interests", ["food"], "user_input")
    return PlanningDraft(
        draft_id=seed.draft_id, thread_id=seed.thread_id, actor_user_id=seed.actor_user_id,
        status=seed.status, requirements=requirements, manual_preferences=(),
        favorite_preferences=tuple(FavoritePreference(
            heritage_id=f"heritage-{i}", name=f"候选{i}", category="传统技艺",
            region="西安市" if i == 1 else "延安市", image_ref=None,
            priority="favorites", position=i - 1,
        ) for i in (1, 2, 3)),
        version=seed.version, created_at=seed.created_at, updated_at=seed.updated_at,
    )


def payload():
    return {"selected_ids": ["heritage-1"], "summary": "以西安体验为主，留出顺路美食探索时间",
            "omitted": [{"heritage_id": "heritage-2", "reason": "本次先集中一条主线"},
                        {"heritage_id": "heritage-3", "reason": "作为以后陕北游的偏好参考"}]}


def test_focus_is_a_subset_not_a_write_or_mandatory_approval():
    draft = draft_with_favorites()
    result = focus_from_payload(draft, payload())
    assert result.selected_ids == ("heritage-1",)
    assert len(draft.favorite_preferences) == 3 and draft.manual_preferences == () and draft.version == 1
    assert {note.heritage_id for note in result.omissions} == {"heritage-2", "heritage-3"}
    assert all(not note.requires_confirmation for note in result.omissions)


@pytest.mark.parametrize("case", ["unknown", "duplicate", "empty", "missing_reason", "duplicate_reason",
                                  "reason_for_selected", "extra_key", "long_reason"])
def test_invalid_selection_is_rejected_as_a_whole(case):
    data = payload()
    if case == "unknown":
        data["selected_ids"] = ["heritage-999"]
    elif case == "duplicate":
        data["selected_ids"] *= 2
    elif case == "empty":
        data["selected_ids"] = []
    elif case == "missing_reason":
        data["omitted"].pop()
    elif case == "duplicate_reason":
        data["omitted"][1] = data["omitted"][0]
    elif case == "reason_for_selected":
        data["omitted"][0]["heritage_id"] = "heritage-1"
    elif case == "extra_key":
        data["coordinates"] = [0, 0]
    elif case == "long_reason":
        data["omitted"][0]["reason"] = "x" * 201
    with pytest.raises(ValueError):
        focus_from_payload(draft_with_favorites(), data)


def test_manual_projects_cannot_be_removed_even_by_direct_engine_input():
    draft = _make_draft()
    assert validate_focus_ids(draft, ["heritage-1"]) == ("heritage-1",)
    with pytest.raises(ValueError):
        validate_focus_ids(draft, ["heritage-2"])


def test_model_selection_uses_parent_scope_and_receives_preferences_without_write_tools():
    draft, requests = draft_with_favorites(), []
    class Model:
        async def step(self, request):
            requests.append(request)
            assert request.allowed_tools == ()
            text = request.user_input
            data = json.loads(text)
            assert data["requirements"]["interests"]["value"] == ["food"]
            assert len(data["candidates"]) == 3 and "actor_user_id" not in text
            return ModelResponse(content=json.dumps(payload(), ensure_ascii=False),
                                 done=True, token_usage=1)
    result = asyncio.run(RouteFocusSelector(model=Model(), limits=limits()).select(
        draft, origin=_resolved_origin(), run_id="run-focus", thread_id=draft.thread_id,
        actor_user_id="u1", is_cancelled=lambda: False,
    ))
    assert result.selected_ids == ("heritage-1",)
    assert len(requests) == 1 and requests[0].run_id == "run-focus" and requests[0].thread_id == draft.thread_id


def test_cancel_before_selection_never_calls_model():
    class Model:
        async def step(self, request):
            raise AssertionError("取消后不调用模型")
    draft = draft_with_favorites()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(RouteFocusSelector(model=Model(), limits=limits()).select(
            draft, origin=_resolved_origin(), run_id="r", thread_id=draft.thread_id,
            actor_user_id="u1", is_cancelled=lambda: True,
        ))


def test_declared_runtime_model_step_is_supported_without_provider_methods():
    from Agent.runtime.model import ModelResponse
    class Model:
        async def step(self, request):
            return ModelResponse(content=json.dumps(payload()), done=True, token_usage=1)
    draft = draft_with_favorites()
    result = asyncio.run(RouteFocusSelector(model=Model(), limits=limits()).select(
        draft, origin=_resolved_origin(), run_id="r", thread_id=draft.thread_id,
        actor_user_id="u1", is_cancelled=lambda: False,
    ))
    assert result.selected_ids == ("heritage-1",)


def test_model_json_cannot_select_projects_outside_authorized_favorites():
    class Model:
        async def step(self, request):
            data = payload()
            data["selected_ids"] = ["heritage-999"]
            return ModelResponse(content=json.dumps(data), done=True, token_usage=1)
    draft = draft_with_favorites()
    with pytest.raises(ValueError):
        asyncio.run(RouteFocusSelector(model=Model(), limits=limits()).select(
            draft, origin=_resolved_origin(), run_id="r", thread_id=draft.thread_id,
            actor_user_id="u1", is_cancelled=lambda: False,
        ))


def test_model_deadline_applies_to_selection_stage():
    from Agent.runtime.model_provider import ModelStreamTextDelta, ModelStreamDone, ProviderRuntimeModel
    class Model:
        async def stream(self, request):
            await asyncio.sleep(2)
            yield ModelStreamTextDelta(json.dumps(payload()))
            yield ModelStreamDone()
    draft = draft_with_favorites()
    bounded = limits().model_copy(update={"wall_clock_deadline_seconds": 1})
    # 墙钟由 provider 适配层包住完整请求/流聚合（生产路径）；裸 fake 不经过
    # 该边界，故此处显式用 ProviderRuntimeModel 流式包装复现同一 deadline 语义。
    from Agent.runtime import HarnessRuntimeError
    with pytest.raises(HarnessRuntimeError):
        asyncio.run(RouteFocusSelector(model=ProviderRuntimeModel(
            Model(), use_streaming=True, context_window_tokens=131072), limits=bounded).select(
            draft, origin=_resolved_origin(), run_id="r", thread_id=draft.thread_id,
            actor_user_id="u1", is_cancelled=lambda: False,
        ))


class Planner:
    def __init__(self):
        self.calls = []

    async def plan_itinerary(self, draft, **kwargs):
        self.calls.append(kwargs)
        return _full_itinerary(draft, kwargs["origin"])


class Selector:
    def __init__(self, *, fail=False, cancelled=False):
        self.calls = []
        self.fail, self.cancelled = fail, cancelled

    async def select(self, draft, **kwargs):
        self.calls.append(kwargs)
        if self.cancelled:
            raise asyncio.CancelledError()
        if self.fail:
            raise RuntimeError("secret upstream detail")
        return focus_from_payload(draft, payload())


def runner_for(draft, selector):
    planning_store, plan_store, planner = FakePlanningStore(draft), FakePlanStore(), Planner()
    runner = TravelGenerationRunner(planning_store=planning_store, plan_store=plan_store,
                                    planner=planner, geocoding=FakeGeocoding(_resolved_resolution()),
                                    focus_selector=selector)
    return runner, planning_store, plan_store, planner


def invoke(runner, draft):
    return asyncio.run(runner(run_id="run-focus", thread_id=draft.thread_id, actor_user_id="u1",
                              emit=lambda *args: None, is_cancelled=lambda: False))


def test_runner_passes_selection_to_planner_and_persists_visible_omissions():
    draft, selector = draft_with_favorites(), Selector()
    runner, planning_store, plan_store, planner = runner_for(draft, selector)
    invoke(runner, draft)
    assert planner.calls[0]["focus_ids"] == ("heritage-1",)
    saved = candidate_from_payload(plan_store.added[-1].payload)
    assert len(saved.tradeoffs) == 2 and "主线偏好建议" in saved.assumptions[-1]
    assert planning_store._draft.favorite_preferences == draft.favorite_preferences
    assert selector.calls[0]["run_id"] == "run-focus"


def test_selector_failure_blocks_instead_of_silently_including_all_favorites():
    draft = draft_with_favorites()
    runner, _, plan_store, planner = runner_for(draft, Selector(fail=True))
    invoke(runner, draft)
    saved = candidate_from_payload(plan_store.added[-1].payload)
    assert saved.days == () and planner.calls == []
    assert "未自动纳入全部收藏" in saved.pending_items[0].reason
    assert "secret" not in str(plan_store.added[-1].payload)


def test_manual_selection_skips_model_focus_stage():
    draft, selector = _make_draft(), Selector(fail=True)
    runner, _, _, planner = runner_for(draft, selector)
    invoke(runner, draft)
    assert selector.calls == [] and "focus_ids" not in planner.calls[0]


def test_cancel_during_selection_does_not_save_candidate():
    draft = draft_with_favorites()
    runner, planning_store, plan_store, planner = runner_for(draft, Selector(cancelled=True))
    with pytest.raises(asyncio.CancelledError):
        invoke(runner, draft)
    assert not plan_store.added and not planner.calls
    assert planning_store._draft.status is PlanningDraftStatus.CANCELLED


def test_real_engine_reads_only_selected_favorite_locations():
    from Agent.domain.itinerary.travel_planner_engine import DeterministicItineraryPlanner
    from Agent.domain.itinerary.travel_planning import HeritageProjectLocation, LocationPrecision
    draft, reads = draft_with_favorites(), []
    class Reader:
        async def read_locations(self, ids):
            reads.append(ids)
            return {"heritage-1": HeritageProjectLocation(
                heritage_id="heritage-1", name="候选1", region="西安市",
                longitude="108.95", latitude="34.34",
                precision=LocationPrecision.EXACT,
            )}
    result = asyncio.run(DeterministicItineraryPlanner(heritage_location_reader=Reader()).plan_itinerary(
        draft, origin=_resolved_origin(), transport_mode="self_driving", focus_ids=("heritage-1",),
    ))
    assert reads == [["heritage-1"]]
    assert [stop.heritage_id for day in result.days for stop in day.stops] == ["heritage-1"]
