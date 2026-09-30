# -*- coding: utf-8 -*-
"""TravelGenerationRunner 契约测试（B07-C11-E）。

用 fake planning/plan store + fake planner + fake geocoding 驱动真实
runner 路径，固化"开始生成路线"应用服务的契约：

- fail-closed：草稿不存在 / COLLECTING·GENERATING / CAS 冲突 / 入口快照
  不一致一律拒绝，不生成；READY/CANDIDATE_READY/EDIT_REQUESTED/APPROVED/
  FAILED/CANCELLED/CONFIRMED 均为显式生成入口（重试与确认后修订，入口
  推进 CAS ``expected=当前态``；B07-C13 附入口快照 CAS 与废弃守卫）；
- 状态推进：READY→GENERATING 先于生成、GENERATING→CANDIDATE_READY
  在 revision 落库之后；技术失败/取消按 GENERATING→FAILED/CANCELLED 如实
  落态（不伪造成功）；
- 出发地解析：geocoding 缺席/异常/歧义/失败 → blocked 候选 + 待确认项
  （固定文案，不任选候选、不编造坐标，保留工作稿供讨论）；意外
  异常 → 归一化能力错误并落 FAILED；
- Plan/Revision 复用既有契约：无 Plan 则以 canonical ``plan_id`` 创建、
  旧 active candidate 显式 discarded、revision payload 以
  ``candidate_to_payload``/``candidate_from_payload`` 无损往返；
- emit 只投递 allow-list 摘要（无 provider 正文/用户敏感字段）。

不连 MySQL；不触网。
"""

import asyncio
import json
import uuid
from collections.abc import Mapping

import pytest

from Agent.api_v1 import planning_routes
from Agent.orchestration import travel_generation
from Agent.orchestration.travel_generation import TravelGenerationRunner
from Agent.core.contracts import ErrorCode, new_plan_id, new_thread_id, utc_now
from Agent.domain.plan_artifacts.plan import Plan, PlanRevision, RevisionStatus
from Agent.domain.planning_draft.planning import (
    FavoritePreference,
    PlanningDraft,
    PlanningDraftStatus,
    PlanningRequirements,
)
from Agent.domain.itinerary.travel_planning import (
    CapabilityState,
    CapabilityStatus,
    CandidateItinerary,
    ItineraryActivity,
    ItineraryDay,
    ItineraryLeg,
    ItineraryNarration,
    ItineraryStop,
    ItineraryPendingItem,
    LocationPrecision,
    LocationRef,
    LocationResolution,
    LocationSource,
    NarrationDayNote,
    NarrationStopNote,
    candidate_from_payload,
    candidate_to_payload,
)
from Agent.domain.candidates.candidate_gates import (
    adjudicate_accept,
    adjudicate_finalize,
)
from Agent.runtime import HarnessRuntimeError


_WORKING_DRAFT_WITH_ROUTE_GAP = (
    "行程工作稿已形成；以下路线信息仍可继续核对或修订："
    "关键交通段缺少可靠的距离或时长。这不表示行程已实地核验。"
)


# ── 构造辅助（真实领域值对象；不绕过任何校验） ───────────────────────────

def _make_requirements(travel_mode="self_driving"):
    entries = {
        "departure_location": {"value": "西安", "source": "user_input"},
        "travel_days": {"value": 2, "source": "user_input"},
    }
    if travel_mode is not None:
        entries["travel_mode"] = {
            "value": travel_mode, "source": "user_input",
        }
    return PlanningRequirements(entries)


def _advance(draft, status):
    """派生推进后的草稿（B07-C13：状态推进递增 version——乐观并发凭据）。"""
    return PlanningDraft(
        draft_id=draft.draft_id, thread_id=draft.thread_id,
        actor_user_id=draft.actor_user_id, status=status,
        requirements=draft.requirements,
        manual_preferences=draft.manual_preferences,
        favorite_preferences=draft.favorite_preferences,
        version=draft.version + 1, created_at=draft.created_at,
        updated_at=utc_now().isoformat(),
    )


def _make_draft(status=PlanningDraftStatus.READY, travel_mode="self_driving"):
    return PlanningDraft(
        draft_id="draft-1", thread_id=new_thread_id(), actor_user_id="u1",
        status=status, requirements=_make_requirements(travel_mode=travel_mode),
        manual_preferences=(FavoritePreference(
            heritage_id="heritage-1", name="安塞腰鼓", category="传统舞蹈",
            region="陕西省延安市", image_ref=None, priority="manual",
            position=0,
        ),),
        favorite_preferences=(), version=1,
        created_at=utc_now().isoformat(), updated_at=utc_now().isoformat(),
    )


def _resolved_origin():
    return LocationRef(
        raw_text="陕西省西安市", name="西安市", longitude="108.94",
        latitude="34.34", precision=LocationPrecision.EXACT,
        source=LocationSource.PROVIDER,
    )


def _resolved_resolution():
    return LocationResolution(
        capability=CapabilityStatus(
            state=CapabilityState.AVAILABLE, provider="fake_geocoding",
        ),
        location=_resolved_origin(),
    )


def _full_itinerary(draft, origin):
    """带一日行程的候选（days 非空 → origin 必须已解析坐标）。"""
    stop = ItineraryStop(
        heritage_id="heritage-1",
        location=LocationRef(
            raw_text="安塞腰鼓", name="安塞腰鼓", longitude="109.32",
            latitude="36.86", precision=LocationPrecision.EXACT,
            source=LocationSource.KNOWLEDGE_BASE,
        ),
        preference_priority="manual", visit_note="首日体验",
    )
    return CandidateItinerary(
        itinerary_id="itin-fixed", draft_id=draft.draft_id, origin=origin,
        days=(ItineraryDay(day_index=1, items=(ItineraryActivity(
            activity_id="activity-heritage-1", kind="heritage", title="安塞腰鼓",
            heritage_id=stop.heritage_id, location_ref=stop.location,
            preference_priority=stop.preference_priority, visit_note=stop.visit_note,
        ),)),),
        assumptions=("出行方式未确定，暂按自驾估算",),
    )


# ── Fake 组件（语义镜像真实 store 协议位） ───────────────────────────────

class FakePlanningStore:
    def __init__(self, draft=None, *, conflict=False):
        self._draft = draft
        self._conflict = conflict
        self.get_calls: list[tuple] = []
        self.transitions: list[tuple] = []

    def get_by_thread(self, thread_id, actor_user_id):
        self.get_calls.append((thread_id, actor_user_id))
        if self._draft is None:
            return None
        if (self._draft.thread_id != thread_id
                or self._draft.actor_user_id != actor_user_id):
            return None  # 镜像真实语义：非 owner 视为不存在
        return self._draft

    def transition_status(self, draft_id, actor_user_id, *,
                          expected_status, target_status):
        self.transitions.append((expected_status, target_status))
        if self._conflict:
            return None
        if self._draft is None or self._draft.draft_id != draft_id:
            return None
        if self._draft.status is not expected_status:
            return None
        self._draft = _advance(self._draft, target_status)
        return self._draft


class FakePlanStore:
    def __init__(self, plans=(), revisions=()):
        self.plans = list(plans)
        # 预置历史 revision 行（真实不变式：candidate 指针指向的行存在）
        self.revisions: dict[str, PlanRevision] = {
            r.revision_id: r for r in revisions
        }
        self.discards: list[tuple] = []
        self.added: list[PlanRevision] = []

    def list_plans_by_thread(self, thread_id, actor_user_id):
        return [p for p in self.plans if p.thread_id == thread_id
                and p.owner_user_id == actor_user_id]

    def create_plan(self, plan_id, thread_id, owner_user_id):
        plan = Plan(plan_id=plan_id, thread_id=thread_id,
                    owner_user_id=owner_user_id)  # canonical 校验在模型层
        self.plans.append(plan)
        return plan

    def add_revision(self, revision, actor_user_id):
        plan = next(p for p in self.plans if p.plan_id == revision.plan_id)
        assert plan.owner_user_id == actor_user_id
        assert revision.created_by_user_id == actor_user_id
        assert plan.thread_id == revision.thread_id
        # 模拟真实持久化边界：payload 经 JSON 往返落库（冻结结构 →
        # JSON 安全值；真实 store 读回的即是该形态）
        restored = json.loads(json.dumps(
            revision.payload,
            default=lambda o: dict(o) if isinstance(o, Mapping) else list(o),
        ))
        revision = revision.model_copy(update={"payload": restored})
        self.revisions[revision.revision_id] = revision
        self.added.append(revision)
        self.plans[self.plans.index(plan)] = plan.model_copy(
            update={"candidate_revision_id": revision.revision_id})
        return revision

    def get_revision(self, revision_id, actor_user_id):
        revision = self.revisions.get(revision_id)
        if revision is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.PLAN_REVISION_NOT_FOUND,
                message=f"Revision 不存在: {revision_id}",
            )
        return revision

    def transition_status(self, plan_id, revision_id, target, actor_user_id):
        self.discards.append((plan_id, revision_id, target, actor_user_id))
        revision = self.revisions[revision_id].with_status(target)
        self.revisions[revision_id] = revision
        return revision


class FakePlanner:
    def __init__(self, itinerary):
        self._itinerary = itinerary
        self.calls: list[dict] = []

    async def plan_itinerary(self, draft, *, origin, transport_mode,
                             itinerary_id, cancel_check, origin_pending=(),
                             origin_note=""):
        self.calls.append({
            "origin": origin, "transport_mode": transport_mode,
            "itinerary_id": itinerary_id, "origin_pending": origin_pending,
            "origin_note": origin_note,
        })
        cancel_check()  # 契约：runner 传入的取消检查点必须可调用
        return self._itinerary


class CancelAtCheckpointPlanner:
    """在检查点感知取消：经 runner 传入的 cancel_check 抛出。"""

    def __init__(self):
        self.calls: list[dict] = []

    async def plan_itinerary(self, draft, *, origin, transport_mode,
                             itinerary_id, cancel_check, origin_pending=(),
                             origin_note=""):
        self.calls.append({"origin": origin})
        cancel_check()
        raise AssertionError("取消检查点必须先行抛出")  # pragma: no cover


class FailingPlanner:
    def __init__(self, error):
        self._error = error

    async def plan_itinerary(self, draft, **kwargs):
        raise self._error


class FakeGeocoding:
    def __init__(self, resolution=None, *, error=None):
        self._resolution = resolution
        self._error = error
        self.calls: list[tuple] = []

    async def resolve_location(self, raw_text, *, admin_hint=None):
        # B07-C21：记录 admin_hint（省份提示），供消歧契约断言。
        self.calls.append((raw_text, admin_hint))
        if self._error is not None:
            raise self._error
        return self._resolution


async def _invoke(runner, *, thread_id=None, cancelled=False,
                  entry_status=None):
    """驱动 runner 一次；返回 (完成摘要, emit 调用记录)。

    ``entry_status``：B07-C13 入口快照（start 校验时刻的草稿状态）；
    缺省 None 跳过快照 CAS（仅测试替身兼容）。
    """
    calls: list[tuple] = []

    def emit(message, payload=None):
        calls.append((message, payload))

    summary = await runner(
        run_id="run-1", thread_id=thread_id or "thread-1",
        actor_user_id="u1", emit=emit, is_cancelled=lambda: cancelled,
        expected_entry_status=entry_status,
    )
    return summary, calls


def _invoke_sync(runner, *, thread_id=None, cancelled=False,
                 entry_status=None):
    return asyncio.run(_invoke(
        runner, thread_id=thread_id, cancelled=cancelled,
        entry_status=entry_status))


# ── fail-closed 与状态推进 ────────────────────────────────────────────────

class TestGenerationFailClosed:
    def test_missing_draft_fails_closed(self):
        runner, planning_store, plan_store = _make_runner_for(None)
        with pytest.raises(HarnessRuntimeError) as excinfo:
            _invoke_sync(runner)
        assert excinfo.value.code is ErrorCode.PLANNING_DRAFT_NOT_FOUND
        assert excinfo.value.error.message == "规划草稿不存在"
        assert planning_store.transitions == []  # 未尝试任何状态推进
        assert plan_store.plans == [] and plan_store.added == []

    @pytest.mark.parametrize("blocked", [
        PlanningDraftStatus.COLLECTING, PlanningDraftStatus.GENERATING,
    ])
    def test_draft_not_ready_rejected(self, blocked):
        draft = _make_draft(status=blocked)
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        runner, planning_store, plan_store = _make_runner_for(
            draft, planner=planner)
        with pytest.raises(HarnessRuntimeError) as excinfo:
            _invoke_sync(runner, thread_id=draft.thread_id)
        assert excinfo.value.code is ErrorCode.VALIDATION_ERROR
        assert excinfo.value.error.message == "规划草稿未就绪，不能开始生成路线"
        assert planning_store.transitions == []
        assert planner.calls == [] and plan_store.added == []

    def test_regeneration_from_candidate_ready(self):
        """CANDIDATE_READY 重新生成：CAS 从 CANDIDATE_READY 推进。"""
        draft = _make_draft(status=PlanningDraftStatus.CANDIDATE_READY)
        plan = Plan(plan_id=new_plan_id(), thread_id=draft.thread_id,
                    owner_user_id="u1")
        stale_candidate_id = str(uuid.uuid4())
        plan = plan.model_copy(
            update={"candidate_revision_id": stale_candidate_id})
        stale_revision = PlanRevision(
            revision_id=stale_candidate_id, plan_id=plan.plan_id,
            thread_id=draft.thread_id, payload={"kind": "stub"},
            status=RevisionStatus.CANDIDATE, created_by_user_id="u1",
        )
        plan_store = FakePlanStore(plans=[plan], revisions=[stale_revision])
        itinerary = _full_itinerary(draft, _resolved_origin())
        planner = FakePlanner(itinerary)
        geocoding = FakeGeocoding(_resolved_resolution())
        runner, planning_store, _ = _make_runner_for(
            draft, planner=planner, geocoding=geocoding,
            plan_store=plan_store)
        summary, _ = _invoke_sync(runner, thread_id=draft.thread_id)

        assert summary == _WORKING_DRAFT_WITH_ROUTE_GAP
        assert planning_store.transitions == [
            (PlanningDraftStatus.CANDIDATE_READY,
             PlanningDraftStatus.GENERATING),
            (PlanningDraftStatus.GENERATING,
             PlanningDraftStatus.CANDIDATE_READY),
        ]
        # 重新生成：旧 candidate 显式 discarded，新 revision 保留历史
        assert plan_store.discards == [(
            plan.plan_id, stale_candidate_id, RevisionStatus.DISCARDED,
            "u1")]
        assert len(plan_store.added) == 1

    @pytest.mark.parametrize("entry", [
        PlanningDraftStatus.FAILED, PlanningDraftStatus.CANCELLED,
        PlanningDraftStatus.CONFIRMED,
    ])
    def test_retry_from_settled_status(self, entry):
        """FAILED/CANCELLED=失败后重试、CONFIRMED=确认后修订：同为显式
        生成入口，CAS 从当前态推进（域状态机均已允许 → GENERATING）。"""
        draft = _make_draft(status=entry)
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(_resolved_resolution())
        runner, planning_store, plan_store = _make_runner_for(
            draft, planner=planner, geocoding=geocoding)
        summary, _ = _invoke_sync(runner, thread_id=draft.thread_id)

        assert summary == _WORKING_DRAFT_WITH_ROUTE_GAP
        assert planning_store.transitions == [
            (entry, PlanningDraftStatus.GENERATING),
            (PlanningDraftStatus.GENERATING,
             PlanningDraftStatus.CANDIDATE_READY),
        ]
        assert planning_store._draft.status is (
            PlanningDraftStatus.CANDIDATE_READY)
        assert len(plan_store.added) == 1

    def test_cas_conflict_rejected(self):
        draft = _make_draft()
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        runner, planning_store, plan_store = _make_runner_for(
            draft, planner=planner, conflict=True)
        with pytest.raises(HarnessRuntimeError) as excinfo:
            _invoke_sync(runner, thread_id=draft.thread_id)
        assert excinfo.value.code is ErrorCode.PLANNING_DRAFT_CONFLICT
        assert excinfo.value.error.message == "草稿状态已变化，请刷新后重试"
        # READY→GENERATING 已尝试但未推进：不得进入生成
        assert planning_store.transitions == [
            (PlanningDraftStatus.READY, PlanningDraftStatus.GENERATING)]
        assert planner.calls == [] and plan_store.added == []

    def test_get_by_thread_uses_actor_identity(self):
        runner, planning_store, _ = _make_runner_for(None)
        with pytest.raises(HarnessRuntimeError):
            _invoke_sync(runner)
        # 草稿读取必须以认证 actor 身份执行（owner 校验在 store 层）
        assert planning_store.get_calls == [("thread-1", "u1")]


# ── B07-C13：候选期修改/接受后重新生成入口 ────────────────────────────────

class TestC13EntryStatuses:
    @pytest.mark.parametrize("entry", [
        PlanningDraftStatus.EDIT_REQUESTED, PlanningDraftStatus.APPROVED,
    ])
    def test_candidate_phase_entries_accepted(self, entry):
        """EDIT_REQUESTED=修改已记录待重新生成、APPROVED=接受后重新生成：
        同为显式生成入口（与 start 端点白名单共享 domain 常量）。"""
        draft = _make_draft(status=entry)
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(_resolved_resolution())
        runner, planning_store, plan_store = _make_runner_for(
            draft, planner=planner, geocoding=geocoding)
        summary, _ = _invoke_sync(runner, thread_id=draft.thread_id,
                                  entry_status=entry.value)
        assert summary == _WORKING_DRAFT_WITH_ROUTE_GAP
        assert planning_store.transitions == [
            (entry, PlanningDraftStatus.GENERATING),
            (PlanningDraftStatus.GENERATING,
             PlanningDraftStatus.CANDIDATE_READY),
        ]
        assert len(plan_store.added) == 1


# ── 成功路径：CAS 序列 / planner 契约 / revision 落库 ────────────────────

class TestGenerationSuccessPath:
    def test_generates_revision_and_advances_status(self):
        draft = _make_draft()
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(_resolved_resolution())
        runner, planning_store, plan_store = _make_runner_for(
            draft, planner=planner, geocoding=geocoding)
        summary, emits = _invoke_sync(runner, thread_id=draft.thread_id)

        assert summary == _WORKING_DRAFT_WITH_ROUTE_GAP
        # CAS 序列：READY→GENERATING 先于生成；CANDIDATE_READY 在落库之后
        assert planning_store.transitions == [
            (PlanningDraftStatus.READY, PlanningDraftStatus.GENERATING),
            (PlanningDraftStatus.GENERATING,
             PlanningDraftStatus.CANDIDATE_READY),
        ]
        assert planning_store._draft.status is (
            PlanningDraftStatus.CANDIDATE_READY)
        # planner 契约：已解析出发地（provider 坐标）、草稿出行方式、
        # 无预置待确认项、itinerary_id 非空、取消检查点可调用
        assert len(planner.calls) == 1
        call = planner.calls[0]
        assert call["origin"] == _resolved_origin()
        assert call["transport_mode"] == "self_driving"
        assert call["origin_pending"] == ()
        assert isinstance(call["itinerary_id"], str) and call["itinerary_id"]
        # geocoding 以草稿原文调用（不清洗不猜测），并带省份提示
        # （admin_hint：帮 provider 收敛候选；B07-C21 消歧辅信号同源）。
        assert geocoding.calls == [("西安", None)]

    def test_plan_created_with_canonical_id_and_revision_roundtrip(self):
        draft = _make_draft()
        itinerary = _full_itinerary(draft, _resolved_origin())
        planner = FakePlanner(itinerary)
        geocoding = FakeGeocoding(_resolved_resolution())
        runner, _, plan_store = _make_runner_for(
            draft, planner=planner, geocoding=geocoding)
        _invoke_sync(runner, thread_id=draft.thread_id)

        assert len(plan_store.plans) == 1
        plan = plan_store.plans[0]
        # canonical 形态（小写 UUID；非自造格式）
        assert str(uuid.UUID(plan.plan_id)) == plan.plan_id
        assert plan.thread_id == draft.thread_id
        assert plan.owner_user_id == "u1"
        assert plan.candidate_revision_id is not None
        # revision 契约：CANDIDATE 态、payload 无损往返
        revision = plan_store.revisions[plan.candidate_revision_id]
        assert revision.status is RevisionStatus.CANDIDATE
        assert revision.thread_id == draft.thread_id
        assert revision.created_by_user_id == "u1"
        assert candidate_from_payload(revision.payload) == itinerary
        assert candidate_to_payload(  # 再入幂等（往返稳定）
            candidate_from_payload(revision.payload)) == revision.payload

    def test_emit_payload_is_allow_list_summary(self):
        draft = _make_draft()
        itinerary = _full_itinerary(draft, _resolved_origin())
        planner = FakePlanner(itinerary)
        geocoding = FakeGeocoding(_resolved_resolution())
        runner, _, _ = _make_runner_for(draft, planner=planner,
                                        geocoding=geocoding)
        _, emits = _invoke_sync(runner, thread_id=draft.thread_id)

        # B07-C16 D-2：阶段级真实进度插入消息序列（无百分比；精确词表
        # 由 TestStageProgressEmissions 锁定）。
        assert [m for m, _ in emits] == [
            "开始生成候选行程",
            "正在规划每日行程并核对开放、天气与交通信息",
            "正在组装候选行程",
            "行程工作稿已生成，部分路线信息待继续核对",
        ]
        start_payload = emits[0][1]
        assert set(start_payload) == {"draft_id"}
        assert start_payload["draft_id"] == draft.draft_id
        done_payload = emits[-1][1]
        assert set(done_payload) == {"revision_id", "pending_count"}
        assert done_payload["pending_count"] == len(itinerary.pending_items)

    def test_existing_plan_reused_and_stale_candidate_discarded(self):
        draft = _make_draft()
        stale_candidate_id = str(uuid.uuid4())
        plan = Plan(plan_id=new_plan_id(), thread_id=draft.thread_id,
                    owner_user_id="u1",
                    candidate_revision_id=stale_candidate_id)
        # 预置旧 candidate 的历史 revision 行（candidate 指针不变式）
        stale_revision = PlanRevision(
            revision_id=stale_candidate_id, plan_id=plan.plan_id,
            thread_id=draft.thread_id, payload={"kind": "stub"},
            status=RevisionStatus.CANDIDATE, created_by_user_id="u1",
        )
        plan_store = FakePlanStore(plans=[plan], revisions=[stale_revision])
        itinerary = _full_itinerary(draft, _resolved_origin())
        planner = FakePlanner(itinerary)
        geocoding = FakeGeocoding(_resolved_resolution())
        runner, _, _ = _make_runner_for(
            draft, planner=planner, geocoding=geocoding,
            plan_store=plan_store)
        _invoke_sync(runner, thread_id=draft.thread_id)

        # 复用既有 Plan（不新建）
        assert [p.plan_id for p in plan_store.plans] == [plan.plan_id]
        # 旧 active candidate 显式 discarded（行保留，历史可追溯）
        assert plan_store.discards == [(
            plan.plan_id, stale_candidate_id, RevisionStatus.DISCARDED,
            "u1")]
        # 新 candidate 正常登记
        assert len(plan_store.added) == 1
        assert plan_store.added[0].plan_id == plan.plan_id

    def test_undecided_travel_mode_passed_through(self):
        draft = _make_draft(travel_mode="undecided")
        itinerary = _full_itinerary(draft, _resolved_origin())
        planner = FakePlanner(itinerary)
        geocoding = FakeGeocoding(_resolved_resolution())
        runner, _, _ = _make_runner_for(draft, planner=planner,
                                        geocoding=geocoding)
        _invoke_sync(runner, thread_id=draft.thread_id)
        # 未决策的出行方式原样传给引擎（自驾估算假设由引擎显式声明）
        assert planner.calls[0]["transport_mode"] == "undecided"

    def test_missing_travel_mode_defaults_to_undecided(self):
        draft = _make_draft(travel_mode=None)
        itinerary = _full_itinerary(draft, _resolved_origin())
        planner = FakePlanner(itinerary)
        geocoding = FakeGeocoding(_resolved_resolution())
        runner, _, _ = _make_runner_for(draft, planner=planner,
                                        geocoding=geocoding)
        _invoke_sync(runner, thread_id=draft.thread_id)
        assert planner.calls[0]["transport_mode"] == "undecided"


# ── 出发地解析缺口：blocked 候选 + 待确认项（不伪造、不失败） ────────────

class TestOriginResolutionGaps:
    def test_geocoding_absent_yields_provider_unavailable_pending(self):
        draft = _make_draft()
        itinerary = _full_itinerary(draft, _resolved_origin())
        planner = FakePlanner(itinerary)
        runner, planning_store, plan_store = _make_runner_for(
            draft, planner=planner, geocoding=None)
        summary, _ = _invoke_sync(runner, thread_id=draft.thread_id)

        # 能力缺席不失败整次生成：blocked 候选 + 待确认项如实呈现
        assert summary == _WORKING_DRAFT_WITH_ROUTE_GAP
        assert planning_store._draft.status is (
            PlanningDraftStatus.CANDIDATE_READY)
        assert len(plan_store.added) == 1
        pending = planner.calls[0]["origin_pending"]
        assert len(pending) == 1
        assert pending[0].kind == "provider_unavailable"
        assert pending[0].reason == (
            "地点解析能力暂不可用，出发地暂未能解析为确切位置")

    def test_geocoding_ambiguous_yields_pending_confirmation(self):
        draft = _make_draft()
        candidates = (
            LocationRef(raw_text="西安", name="西安市",
                        precision=LocationPrecision.REGION,
                        source=LocationSource.PROVIDER),
            LocationRef(raw_text="西安", name="西安咸阳",
                        precision=LocationPrecision.REGION,
                        source=LocationSource.PROVIDER),
        )
        ambiguous = LocationResolution(
            capability=CapabilityStatus(
                state=CapabilityState.PENDING_CONFIRMATION,
                provider="fake_geocoding",
            ),
            candidates=candidates,
        )
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(ambiguous)
        runner, _, _ = _make_runner_for(draft, planner=planner,
                                        geocoding=geocoding)
        _invoke_sync(runner, thread_id=draft.thread_id)

        # 歧义不任选：text-only 出发地 + 可行动的歧义说明（B07-C21 文案：
        # 指出缺口并给出补救方式，不再提示界面上不存在的「对话中说明」）
        origin = planner.calls[0]["origin"]
        assert origin.precision is LocationPrecision.TEXT_ONLY
        assert origin.longitude is None and origin.latitude is None
        pending = planner.calls[0]["origin_pending"]
        assert pending[0].kind == "ambiguous_location"
        assert pending[0].reason == (
            "出发地「西安」存在 2 个同名候选位置，无法确定具体是哪一个："
            "请把出发地改得更具体（如「西安市」「碑林区」）后重新生成")

    def test_geocoding_failed_yields_unresolvable_pending(self):
        draft = _make_draft()
        failed = LocationResolution(
            capability=CapabilityStatus(
                state=CapabilityState.FAILED, provider="fake_geocoding",
            ),
        )
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(failed)
        runner, _, _ = _make_runner_for(draft, planner=planner,
                                        geocoding=geocoding)
        _invoke_sync(runner, thread_id=draft.thread_id)

        pending = planner.calls[0]["origin_pending"]
        assert pending[0].kind == "unresolvable_location"
        assert pending[0].reason == (
            "出发地「西安」暂未能解析为确切位置，请检查后重新生成")

    def test_geocoding_harness_error_yields_provider_unavailable(self):
        draft = _make_draft()
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(error=HarnessRuntimeError.from_error(
            code=ErrorCode.TOOL_ERROR, message="上游不可达"))
        runner, planning_store, plan_store = _make_runner_for(
            draft, planner=planner, geocoding=geocoding)
        summary, _ = _invoke_sync(runner, thread_id=draft.thread_id)

        # 统一能力失败：blocked 降级，不把上游异常正文带给用户
        assert summary == _WORKING_DRAFT_WITH_ROUTE_GAP
        pending = planner.calls[0]["origin_pending"]
        assert pending[0].kind == "provider_unavailable"
        assert pending[0].reason == (
            "地点解析能力暂不可用，出发地暂未能解析为确切位置")
        assert planning_store._draft.status is (
            PlanningDraftStatus.CANDIDATE_READY)
        assert len(plan_store.added) == 1

    def test_geocoding_unexpected_error_fails_run(self):
        draft = _make_draft()
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(error=RuntimeError("boom"))
        runner, planning_store, _ = _make_runner_for(
            draft, planner=planner, geocoding=geocoding)
        with pytest.raises(HarnessRuntimeError) as excinfo:
            _invoke_sync(runner, thread_id=draft.thread_id)
        assert excinfo.value.code is ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE
        assert excinfo.value.error.message == "地点解析能力暂不可用"
        # 意外异常如实落 FAILED（不伪造成功）
        assert planning_store.transitions[-1] == (
            PlanningDraftStatus.GENERATING, PlanningDraftStatus.FAILED)


# ── 失败与取消：如实落态，不伪造成功 ─────────────────────────────────────

class TestGenerationFailureAndCancel:
    def test_planner_harness_error_settles_failed(self):
        draft = _make_draft()
        geocoding = FakeGeocoding(_resolved_resolution())
        planner = FailingPlanner(HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message="无可用项目"))
        runner, planning_store, plan_store = _make_runner_for(
            draft, planner=planner, geocoding=geocoding)
        with pytest.raises(HarnessRuntimeError) as excinfo:
            _invoke_sync(runner, thread_id=draft.thread_id)
        assert excinfo.value.code is ErrorCode.VALIDATION_ERROR
        assert plan_store.added == []  # 未落任何 revision
        assert planning_store.transitions == [
            (PlanningDraftStatus.READY, PlanningDraftStatus.GENERATING),
            (PlanningDraftStatus.GENERATING, PlanningDraftStatus.FAILED),
        ]

    def test_planner_unexpected_error_normalized(self):
        draft = _make_draft()
        geocoding = FakeGeocoding(_resolved_resolution())
        planner = FailingPlanner(ValueError("boom"))
        runner, planning_store, _ = _make_runner_for(
            draft, planner=planner, geocoding=geocoding)
        with pytest.raises(HarnessRuntimeError) as excinfo:
            _invoke_sync(runner, thread_id=draft.thread_id)
        # 兜底归一化：不泄内部异常正文（"boom" 不得出现在错误信息中）
        assert excinfo.value.code is ErrorCode.TOOL_ERROR
        assert excinfo.value.error.message == "候选行程生成失败（已安全终止）"
        assert planning_store.transitions[-1] == (
            PlanningDraftStatus.GENERATING, PlanningDraftStatus.FAILED)

    def test_cancelled_at_checkpoint_settles_cancelled(self):
        draft = _make_draft()
        geocoding = FakeGeocoding(_resolved_resolution())
        planner = CancelAtCheckpointPlanner()
        runner, planning_store, plan_store = _make_runner_for(
            draft, planner=planner, geocoding=geocoding)
        with pytest.raises(asyncio.CancelledError):
            _invoke_sync(runner, thread_id=draft.thread_id, cancelled=True)
        assert plan_store.added == []
        assert planning_store.transitions == [
            (PlanningDraftStatus.READY, PlanningDraftStatus.GENERATING),
            (PlanningDraftStatus.GENERATING, PlanningDraftStatus.CANCELLED),
        ]


# ── B07-C13：入口快照 CAS / 废弃守卫 / based_on ──────────────────────────

def _plan_with_candidate(draft, *, revision_status):
    """带活跃候选 revision 的 Plan（candidate 指针不变式）。"""
    plan = Plan(plan_id=new_plan_id(), thread_id=draft.thread_id,
                owner_user_id="u1")
    revision_id = str(uuid.uuid4())
    plan = plan.model_copy(update={"candidate_revision_id": revision_id})
    revision = PlanRevision(
        revision_id=revision_id, plan_id=plan.plan_id,
        thread_id=draft.thread_id, payload={"kind": "stub"},
        status=revision_status, created_by_user_id="u1",
    )
    return plan, [revision]


class TestC13EntrySnapshotAndDiscardGuard:
    def test_stale_snapshot_fails_closed(self):
        """入口快照 ≠ 当前态（start 校验后被并发动作抢先）→ Run 失败且
        不推进草稿（单胜者归用户动作）。"""
        draft = _make_draft(status=PlanningDraftStatus.READY)
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        runner, planning_store, plan_store = _make_runner_for(
            draft, planner=planner)
        with pytest.raises(HarnessRuntimeError) as excinfo:
            _invoke_sync(runner, thread_id=draft.thread_id,
                         entry_status=PlanningDraftStatus.CANDIDATE_READY.value)
        assert excinfo.value.code is ErrorCode.PLANNING_DRAFT_CONFLICT
        assert excinfo.value.error.message == "草稿状态已变化，请刷新后重试"
        assert planning_store.transitions == []  # 未尝试任何状态推进
        assert planner.calls == [] and plan_store.added == []

    def test_matching_snapshot_proceeds(self):
        draft = _make_draft(status=PlanningDraftStatus.READY)
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(_resolved_resolution())
        runner, planning_store, _ = _make_runner_for(
            draft, planner=planner, geocoding=geocoding)
        _invoke_sync(runner, thread_id=draft.thread_id,
                     entry_status=PlanningDraftStatus.READY.value)
        assert planning_store.transitions == [
            (PlanningDraftStatus.READY, PlanningDraftStatus.GENERATING),
            (PlanningDraftStatus.GENERATING,
             PlanningDraftStatus.CANDIDATE_READY),
        ]

    def test_discard_guard_blocks_accepted_candidate_on_candidate_ready_entry(
            self):
        """废弃守卫（防御纵深）：入口快照为 CANDIDATE_READY 而活跃候选已
        APPROVED 在 C13 不变量下不可达（不变量破坏）→ fail-closed 拒绝，
        已接受候选不被静默废弃。"""
        draft = _make_draft(status=PlanningDraftStatus.CANDIDATE_READY)
        plan, revisions = _plan_with_candidate(
            draft, revision_status=RevisionStatus.APPROVED)
        plan_store = FakePlanStore(plans=[plan], revisions=revisions)
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        runner, planning_store, _ = _make_runner_for(
            draft, planner=planner, plan_store=plan_store)
        with pytest.raises(HarnessRuntimeError) as excinfo:
            _invoke_sync(runner, thread_id=draft.thread_id,
                         entry_status=PlanningDraftStatus.CANDIDATE_READY.value)
        assert excinfo.value.code is ErrorCode.PLANNING_DRAFT_CONFLICT
        assert excinfo.value.error.message == "草稿状态已变化，请刷新后重试"
        # 已接受候选原样保留（未被废弃、无新 revision 覆盖）
        assert plan_store.discards == [] and plan_store.added == []
        # 诚实落态：不变量破坏以 FAILED 终结（不伪造成功）
        assert planning_store.transitions[-1] == (
            PlanningDraftStatus.GENERATING, PlanningDraftStatus.FAILED)

    def test_discard_guard_allows_supersede_on_approved_entry(self):
        """入口快照为 APPROVED（用户接受后显式重新生成）：替换已接受候选
        是用户动作的直接后果（APPROVED→DISCARDED 合法转移）——放行，
        否则已接受候选将令一切后续生成永久失败（死锁）。"""
        draft = _make_draft(status=PlanningDraftStatus.APPROVED)
        plan, revisions = _plan_with_candidate(
            draft, revision_status=RevisionStatus.APPROVED)
        plan_store = FakePlanStore(plans=[plan], revisions=revisions)
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(_resolved_resolution())
        runner, planning_store, _ = _make_runner_for(
            draft, planner=planner, geocoding=geocoding,
            plan_store=plan_store)
        _invoke_sync(runner, thread_id=draft.thread_id,
                     entry_status=PlanningDraftStatus.APPROVED.value)
        # 旧候选显式废弃（历史行保留），新候选登记，草稿落 CANDIDATE_READY
        assert plan_store.discards == [(
            plan.plan_id, revisions[0].revision_id,
            RevisionStatus.DISCARDED, "u1")]
        assert len(plan_store.added) == 1
        assert planning_store._draft.status is (
            PlanningDraftStatus.CANDIDATE_READY)

    def test_based_on_revision_id_carries_committed(self):
        """生成 revision 携带 based_on = 当前 committed（无 committed 为
        空），支撑最终确认乐观并发 base 三方一致。"""
        draft = _make_draft()
        committed = PlanRevision(
            revision_id=str(uuid.uuid4()), plan_id=new_plan_id(),
            thread_id=draft.thread_id, payload={"kind": "stub"},
            status=RevisionStatus.COMMITTED, created_by_user_id="u1",
        )
        plan = Plan(plan_id=committed.plan_id, thread_id=draft.thread_id,
                    owner_user_id="u1",
                    committed_revision_id=committed.revision_id)
        plan_store = FakePlanStore(plans=[plan], revisions=[committed])
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(_resolved_resolution())
        runner, _, _ = _make_runner_for(
            draft, planner=planner, geocoding=geocoding,
            plan_store=plan_store)
        _invoke_sync(runner, thread_id=draft.thread_id)
        added = plan_store.added[0]
        assert added.based_on_revision_id == committed.revision_id


# ── B07-C13：start 白名单与 runner 入口词表同源锁定 ──────────────────────

class TestC13StartWhitelistIdentity:
    def test_start_allowed_statuses_is_runner_entry_vocabulary(self):
        """start 端点白名单与 runner 入口词表是同一 frozenset 对象
        （domain ``START_ENTRY_STATUSES`` 单源共享；契约锁死相等，防两端
        各自维护词表后漂移）。"""
        assert planning_routes._START_ALLOWED_STATUSES is (
            travel_generation._START_ENTRY_STATUSES)


# ── runner 构造辅助（放在类定义之后仅供上述测试使用） ─────────────────────

def _make_runner_for(draft, *, planner=None, geocoding=None,
                     plan_store=None, conflict=False, narrator=None,
                     arbiter=None):
    planning_store = FakePlanningStore(draft, conflict=conflict)
    plan_store = plan_store or FakePlanStore()
    runner = TravelGenerationRunner(
        planning_store=planning_store, plan_store=plan_store,
        planner=planner, geocoding=geocoding,
        origin_arbiter=arbiter, narrator=narrator,
    )
    return runner, planning_store, plan_store


# ── 阶段级受控进度（B07-C16 D-2：真实步骤摘要，无百分比） ────────────────


class TestStageProgressEmissions:
    """生成 Run 的 PROGRESS 阶段序列（payload 维持 allow-list 摘要）。"""

    def test_success_emits_stage_sequence_in_order(self):
        draft = _make_draft()
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(_resolved_resolution())
        runner, planning_store, plan_store = _make_runner_for(
            draft, planner=planner, geocoding=geocoding)
        _, emits = _invoke_sync(runner, thread_id=draft.thread_id)

        messages = [m for m, _ in emits]
        assert messages == [
            "开始生成候选行程",
            "正在规划每日行程并核对开放、天气与交通信息",
            "正在组装候选行程",
            "行程工作稿已生成，部分路线信息待继续核对",
        ]
        # payload 仅 allow-list 字段：message 之外的键逐条白名单校验
        for message, payload in emits:
            assert set(payload) <= {"draft_id", "revision_id", "pending_count"}
            assert "percent" not in payload and "progress" not in payload

    def test_failure_has_no_success_stages(self):
        draft = _make_draft()
        planner = FailingPlanner(HarnessRuntimeError.from_error(
            code=ErrorCode.TOOL_ERROR, message="生成失败"))
        geocoding = FakeGeocoding(_resolved_resolution())
        runner, _, _ = _make_runner_for(
            draft, planner=planner, geocoding=geocoding)
        calls: list[tuple] = []

        def capture(message, payload=None):
            calls.append((message, payload))

        async def _drive():
            await runner(
                run_id="run-f", thread_id=draft.thread_id,
                actor_user_id="u1", emit=capture,
                is_cancelled=lambda: False, expected_entry_status=None,
            )

        with pytest.raises(HarnessRuntimeError):
            asyncio.run(_drive())
        # 失败路径不得出现成功语义阶段（如实呈现，不伪造进度）
        messages = [m for m, _ in calls]
        assert "正在组装候选行程" not in messages
        assert "候选行程已生成" not in messages

    def test_stage_payloads_carry_only_safe_ids(self):
        draft = _make_draft()
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(_resolved_resolution())
        runner, _, plan_store = _make_runner_for(
            draft, planner=planner, geocoding=geocoding)
        _, emits = _invoke_sync(runner, thread_id=draft.thread_id)
        by_message = dict(emits)
        assert set(by_message["开始生成候选行程"]) == {"draft_id"}
        assert set(by_message["正在规划每日行程并核对开放、天气与交通信息"]) == {
            "draft_id"}
        assert set(by_message["正在组装候选行程"]) == {"draft_id"}
        assert set(by_message["行程工作稿已生成，部分路线信息待继续核对"]) == {
            "revision_id", "pending_count"}


# ── 出发地消歧与叙述层（B07-C21） ─────────────────────────────────────────

class _FakeArbiter:
    """仲裁测试替身：预置下标或 None；记录调用。"""

    def __init__(self, index):
        self._index = index
        self.calls: list[tuple] = []

    async def choose_candidate(self, candidates, *, context):
        self.calls.append((tuple(c.name for c in candidates), dict(context)))
        return self._index


class _FakeNarrator:
    """叙述测试替身：预置叙述对象；记录输入行程。"""

    def __init__(self, narration):
        self._narration = narration
        self.itineraries: list[CandidateItinerary] = []

    async def narrate(self, itinerary, *, requirements=None):
        self.itineraries.append(itinerary)
        return self._narration


def _xian_ambiguous_resolution():
    """高德对「西安」的真实候选形态：地级市 + 两个同名下级区县。"""
    def _ref(name, admin_region, lon, lat):
        return LocationRef(
            raw_text="西安", name=name, longitude=lon, latitude=lat,
            admin_region=admin_region, precision=LocationPrecision.EXACT,
            source=LocationSource.PROVIDER,
        )
    return LocationResolution(
        capability=CapabilityStatus(
            state=CapabilityState.PENDING_CONFIRMATION,
            provider="fake_geocoding",
        ),
        candidates=(
            _ref("陕西省西安市", "陕西省西安市", "108.94", "34.34"),
            _ref("黑龙江省牡丹江市西安区", "黑龙江省牡丹江市",
                 "129.63", "44.55"),
            _ref("吉林省辽源市西安区", "吉林省辽源市", "125.14", "42.90"),
        ),
    )


class TestOriginDisambiguation:
    def test_regional_origin_can_plan_without_destination_hint(self):
        draft = _make_draft()
        draft = PlanningDraft(
            draft_id=draft.draft_id, thread_id=draft.thread_id,
            actor_user_id=draft.actor_user_id, status=draft.status,
            requirements=PlanningRequirements({
                "departure_location": {"value": "武汉东西湖", "source": "user_input"},
                "travel_days": {"value": 5, "source": "user_input"},
            }), manual_preferences=draft.manual_preferences, favorite_preferences=(),
            version=draft.version, created_at=draft.created_at, updated_at=draft.updated_at,
        )
        location = LocationRef(
            raw_text="武汉东西湖", name="湖北省武汉市东西湖区",
            longitude="114.14", latitude="30.62", admin_region="湖北省武汉市东西湖区",
            precision=LocationPrecision.REGION, source=LocationSource.PROVIDER,
        )
        geocoding = FakeGeocoding(LocationResolution(
            capability=CapabilityStatus(state=CapabilityState.AVAILABLE, provider="fake"),
            location=location,
        ))
        runner, _, _ = _make_runner_for(draft, geocoding=geocoding)
        origin, pending, note = asyncio.run(runner._resolve_origin(draft, lambda: None))
        assert geocoding.calls == [("武汉东西湖", None)]
        assert origin is location and pending == ()
        assert "行政区代表点" in note and "不是精确" in note

    """三层消歧（确定性打分 → 模型仲裁 → 如实呈现歧义）的 runner 集成。"""

    def test_city_level_candidate_auto_resolved(self):
        """「西安」歧义：市级候选经确定性打分自动选定（不推回用户）。"""
        draft = _make_draft()
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(_xian_ambiguous_resolution())
        runner, _, plan_store = _make_runner_for(
            draft, planner=planner, geocoding=geocoding)
        summary, _ = _invoke_sync(runner, thread_id=draft.thread_id)
        assert summary  # 生成成功（空行程投诉的直接修复路径）
        call = planner.calls[0]
        # 选定市级候选（携带坐标），无待确认项；判定依据写入 origin_note
        assert call["origin"].longitude == "108.94"
        assert call["origin_pending"] == ()
        assert "地级市级别" in call["origin_note"]
        # admin_hint 取自已选项目省份（陕西省）
        assert geocoding.calls == [("西安", None)]
        # revision 落库正常
        assert len(plan_store.added) == 1

    def test_bare_city_regions_do_not_vote_province_hint(self):
        """主库 region 可能是裸市名（``宝鸡市``）：不得当作省份提示。

        真实缺陷（冒烟复现）：``province_of("宝鸡市")`` 与直辖市同形
        返回整串，被投票成 hint → ``city=宝鸡市`` 查「西安」→ 高德
        status=0（ENGINE_RESPONSE_DATA_ERROR）。修复：只有真正的省级名
        才投票；裸市名不投票 → 回退平台默认省份（陕西省）。
        """
        base = _make_draft()
        draft = PlanningDraft(
            draft_id=base.draft_id, thread_id=base.thread_id,
            actor_user_id=base.actor_user_id, status=base.status,
            requirements=base.requirements, favorite_preferences=(),
            manual_preferences=(
                FavoritePreference(
                    heritage_id="heritage-9", name="宝鸡社火脸谱",
                    category="民俗", region="宝鸡市", image_ref=None,
                    priority="manual", position=0,
                ),
                FavoritePreference(
                    heritage_id="heritage-10", name="安塞腰鼓",
                    category="传统舞蹈", region="延安市", image_ref=None,
                    priority="manual", position=1,
                ),
            ),
            version=base.version, created_at=base.created_at,
            updated_at=base.updated_at,
        )
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(_xian_ambiguous_resolution())
        runner, _, _ = _make_runner_for(
            draft, planner=planner, geocoding=geocoding)
        _invoke_sync(runner, thread_id=draft.thread_id)
        # 裸市名不投票 → hint 为平台默认省份；消歧辅信号同源恢复
        assert geocoding.calls == [("西安", None)]

    def test_arbiter_breaks_score_tie(self):
        """打分并列：模型仲裁兜底选定（限给定候选内）。"""
        draft = _make_draft()
        candidates = (
            LocationRef(raw_text="西安", name="西安候选一", longitude="108.9",
                        latitude="34.3", admin_region="陕西省",
                        precision=LocationPrecision.EXACT,
                        source=LocationSource.PROVIDER),
            LocationRef(raw_text="西安", name="西安候选二", longitude="108.8",
                        latitude="34.2", admin_region="陕西省",
                        precision=LocationPrecision.EXACT,
                        source=LocationSource.PROVIDER),
        )
        tie = LocationResolution(
            capability=CapabilityStatus(
                state=CapabilityState.PENDING_CONFIRMATION,
                provider="fake_geocoding",
            ),
            candidates=candidates,
        )
        arbiter = _FakeArbiter(1)
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(tie)
        planning_store = FakePlanningStore(draft)
        runner = TravelGenerationRunner(
            planning_store=planning_store, plan_store=FakePlanStore(),
            planner=planner, geocoding=geocoding, origin_arbiter=arbiter,
        )
        _invoke_sync(runner, thread_id=draft.thread_id)
        # 仲裁被调用且看到候选与省份提示；选定下标 1
        assert len(arbiter.calls) == 1
        assert arbiter.calls[0][0] == ("西安候选一", "西安候选二")
        assert arbiter.calls[0][1]["province_hint"] == ""
        assert planner.calls[0]["origin"] is candidates[1]
        assert planner.calls[0]["origin_pending"] == ()

    def test_arbiter_unable_yields_ambiguous_pending(self):
        """打分与仲裁都定不了：text-only 出发地 + 可行动歧义说明。"""
        draft = _make_draft()
        candidates = (
            LocationRef(raw_text="西安", name="西安候选一", longitude="108.9",
                        latitude="34.3", admin_region="陕西省",
                        precision=LocationPrecision.EXACT,
                        source=LocationSource.PROVIDER),
            LocationRef(raw_text="西安", name="西安候选二", longitude="108.8",
                        latitude="34.2", admin_region="陕西省",
                        precision=LocationPrecision.EXACT,
                        source=LocationSource.PROVIDER),
        )
        tie = LocationResolution(
            capability=CapabilityStatus(
                state=CapabilityState.PENDING_CONFIRMATION,
                provider="fake_geocoding",
            ),
            candidates=candidates,
        )
        arbiter = _FakeArbiter(None)  # 模型拿不准
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(tie)
        planning_store = FakePlanningStore(draft)
        runner = TravelGenerationRunner(
            planning_store=planning_store, plan_store=FakePlanStore(),
            planner=planner, geocoding=geocoding, origin_arbiter=arbiter,
        )
        _invoke_sync(runner, thread_id=draft.thread_id)
        pending = planner.calls[0]["origin_pending"]
        assert pending[0].kind == "ambiguous_location"
        assert "请把出发地改得更具体" in pending[0].reason


class TestNarrationAttachment:
    """叙述层接线：narrator 注入后叙述进入 revision payload。"""

    def test_narration_lands_in_revision_payload(self):
        draft = _make_draft()
        narration = ItineraryNarration(
            overview="本线路以安塞腰鼓为主线。",
            unverified=("餐饮建议为模型推测，请自行核实。",),
        )
        narrator = _FakeNarrator(narration)
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(_resolved_resolution())
        planning_store = FakePlanningStore(draft)
        plan_store = FakePlanStore()
        runner = TravelGenerationRunner(
            planning_store=planning_store, plan_store=plan_store,
            planner=planner, geocoding=geocoding, narrator=narrator,
        )
        _invoke_sync(runner, thread_id=draft.thread_id)
        assert len(narrator.itineraries) == 1  # 撰写发生在组装之前
        restored = candidate_from_payload(plan_store.added[0].payload)
        assert restored.narration == narration

    def test_narrator_absent_keeps_payload_without_narration(self):
        draft = _make_draft()
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(_resolved_resolution())
        runner, _, plan_store = _make_runner_for(
            draft, planner=planner, geocoding=geocoding)
        _invoke_sync(runner, thread_id=draft.thread_id)
        restored = candidate_from_payload(plan_store.added[0].payload)
        assert restored.narration is None

    def test_narration_stage_emitted(self):
        draft = _make_draft()
        narration = ItineraryNarration(overview="总述。")
        narrator = _FakeNarrator(narration)
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(_resolved_resolution())
        planning_store = FakePlanningStore(draft)
        runner = TravelGenerationRunner(
            planning_store=planning_store, plan_store=FakePlanStore(),
            planner=planner, geocoding=geocoding, narrator=narrator,
        )
        _, emits = _invoke_sync(runner, thread_id=draft.thread_id)
        messages = [m for m, _ in emits]
        assert "正在撰写行程说明" in messages
        assert messages.index("正在撰写行程说明") < messages.index(
            "正在组装候选行程")


class TestEmptyItineraryGate:
    def test_blocked_generation_does_not_claim_usable_itinerary(self):
        draft = _make_draft()
        blocked = CandidateItinerary(
            itinerary_id="blocked", draft_id=draft.draft_id,
            origin=LocationRef(raw_text="待确认地点", name="待确认地点"),
            pending_items=(ItineraryPendingItem(kind="unresolvable_location", reason="需确认"),),
        )
        runner, _, _ = _make_runner_for(draft, planner=FakePlanner(blocked))
        summary, emits = _invoke_sync(runner, thread_id=draft.thread_id)
        assert "尚未生成可用行程" in summary
        assert emits[-1][0] == "行程尚无可用日程，保留工作稿供继续讨论"

    """空行程禁接受/最终确认（B07-C21：防一路确认成空报告）。"""

    def _blocked_revision(self, status):
        blocked = CandidateItinerary(
            itinerary_id="itin-blocked", draft_id="draft-1",
            origin=LocationRef(raw_text="西安", name="西安"),
            pending_items=(ItineraryPendingItem(
                kind="ambiguous_location",
                reason="出发地「西安」存在 3 个同名候选位置，无法确定",
            ),),
        )
        return PlanRevision(
            revision_id=str(uuid.uuid4()), plan_id=new_plan_id(),
            thread_id=new_thread_id(),
            payload=candidate_to_payload(blocked), status=status,
            created_by_user_id="u1",
        )

    def test_accept_rejects_empty_itinerary_even_with_acknowledge(self):
        revision = self._blocked_revision(RevisionStatus.CANDIDATE)
        with pytest.raises(HarnessRuntimeError) as excinfo:
            adjudicate_accept(
                draft_status=PlanningDraftStatus.CANDIDATE_READY,
                revision=revision, acknowledge_open_items=True,
            )
        assert excinfo.value.code is ErrorCode.VALIDATION_ERROR
        assert "没有任何行程日" in excinfo.value.error.message

    def test_finalize_rejects_empty_itinerary(self):
        revision = self._blocked_revision(RevisionStatus.APPROVED)
        with pytest.raises(HarnessRuntimeError) as excinfo:
            adjudicate_finalize(
                draft_status=PlanningDraftStatus.APPROVED,
                revision=revision,
            )
        assert excinfo.value.code is ErrorCode.VALIDATION_ERROR
        assert "没有任何行程日" in excinfo.value.error.message

    def test_full_itinerary_still_passes_gates(self):
        """包含真实停靠与完整交通的候选通过；只有空日不再冒充完整行程。"""
        origin = _resolved_origin()
        stop = ItineraryStop(heritage_id="heritage-1", location=origin,
                             preference_priority="manual")
        full = CandidateItinerary(
            itinerary_id="itin-full", draft_id="draft-1",
            origin=origin,
            days=(ItineraryDay(day_index=1, items=(ItineraryActivity(
                activity_id="activity-full-heritage", kind="heritage", title="安塞腰鼓",
                heritage_id=stop.heritage_id, location_ref=stop.location,
                preference_priority=stop.preference_priority,
            ),)),),
            legs=(ItineraryLeg(from_location=origin, to_location=origin,
                               transport_mode="self_driving", distance_km=0,
                               duration_minutes=0),),
        )
        revision = PlanRevision(
            revision_id=str(uuid.uuid4()), plan_id=new_plan_id(),
            thread_id=new_thread_id(),
            payload=candidate_to_payload(full),
            status=RevisionStatus.CANDIDATE, created_by_user_id="u1",
        )
        items = adjudicate_accept(
            draft_status=PlanningDraftStatus.CANDIDATE_READY,
            revision=revision, acknowledge_open_items=False,
        )
        assert items == ()


# ── B07-C21：叙述撰写层与出发地仲裁（runner 接线契约） ───────────────────


class FakeNarrator:
    def __init__(self, narration=None, *, error=False):
        self._narration = narration
        self._error = error
        self.calls: list[CandidateItinerary] = []
        self.requirements = []

    async def narrate(self, itinerary, *, requirements=None):
        self.calls.append(itinerary)
        self.requirements.append(requirements)
        if self._error:
            raise RuntimeError("narration boom")
        return self._narration


class FakeArbiter:
    def __init__(self, index=None, *, error=False):
        self._index = index
        self._error = error
        self.calls: list[tuple] = []

    async def choose_candidate(self, candidates, *, context):
        self.calls.append((tuple(candidates), dict(context)))
        if self._error:
            raise RuntimeError("arbiter boom")
        return self._index


def _narration():
    return ItineraryNarration(
        overview="总述文本",
        days=(NarrationDayNote(day_index=1, title="主题", note="导读"),),
        stops=(NarrationStopNote(
            heritage_id="heritage-1", highlight="看点", tip="提示",
        ),),
        unverified=("未核实建议",),
    )


def _blocked_itinerary(draft):
    """无行程日的 blocked 候选（歧义出发地场景；days=()）。"""
    return CandidateItinerary(
        itinerary_id="itin-blocked", draft_id=draft.draft_id,
        origin=LocationRef(raw_text="西安", name="西安"),
        days=(),
        pending_items=(ItineraryPendingItem(
            kind="ambiguous_location",
            reason="出发地「西安」存在 2 个同名候选位置，无法确定具体是哪一个",
        ),),
    )


def _ambiguous_resolution():
    candidates = (
        LocationRef(raw_text="西安", name="西安市",
                    precision=LocationPrecision.REGION,
                    source=LocationSource.PROVIDER),
        LocationRef(raw_text="西安", name="西安咸阳",
                    precision=LocationPrecision.REGION,
                    source=LocationSource.PROVIDER),
    )
    return LocationResolution(
        capability=CapabilityStatus(
            state=CapabilityState.PENDING_CONFIRMATION,
            provider="fake_geocoding",
        ),
        candidates=candidates,
    )


class TestC21NarrationLayer:
    """叙述撰写层：模型只写文字；失败/缺席候选照常完整落库。"""

    def test_narration_attached_to_persisted_candidate(self):
        draft = _make_draft()
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(_resolved_resolution())
        narration = _narration()
        narrator = FakeNarrator(narration)
        runner, planning_store, plan_store = _make_runner_for(
            draft, planner=planner, geocoding=geocoding, narrator=narrator)
        _, emits = _invoke_sync(runner, thread_id=draft.thread_id)

        assert "正在撰写行程说明" in [m for m, _ in emits]
        payload = dict(emits)["正在撰写行程说明"]
        assert set(payload) == {"draft_id"}
        # 叙述经 payload 往返随候选持久化（事实骨架不受影响）
        restored = candidate_from_payload(plan_store.added[0].payload)
        assert restored.narration == narration
        assert narrator.requirements == [draft.requirements]
        assert restored.days == planner._itinerary.days
        assert planning_store._draft.status is (
            PlanningDraftStatus.CANDIDATE_READY)

    def test_narrator_error_keeps_candidate_complete(self):
        """narrator 违约抛异常：候选照常落库（无叙述），Run 不失败。"""
        draft = _make_draft()
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(_resolved_resolution())
        narrator = FakeNarrator(error=True)
        runner, planning_store, plan_store = _make_runner_for(
            draft, planner=planner, geocoding=geocoding, narrator=narrator)
        summary, emits = _invoke_sync(runner, thread_id=draft.thread_id)

        assert summary == _WORKING_DRAFT_WITH_ROUTE_GAP
        restored = candidate_from_payload(plan_store.added[0].payload)
        assert restored.narration is None
        assert planning_store._draft.status is (
            PlanningDraftStatus.CANDIDATE_READY)
        assert narrator.calls  # 确实尝试过撰写

    def test_narrator_not_called_for_blocked_candidate(self):
        """blocked 候选（days=()）：不叙述——不在"什么都没有"上编内容。"""
        draft = _make_draft()
        planner = FakePlanner(_blocked_itinerary(draft))
        narrator = FakeNarrator(_narration())
        runner, planning_store, plan_store = _make_runner_for(
            draft, planner=planner, geocoding=None, narrator=narrator)
        _, emits = _invoke_sync(runner, thread_id=draft.thread_id)

        assert narrator.calls == []
        assert "正在撰写行程说明" not in [m for m, _ in emits]
        restored = candidate_from_payload(plan_store.added[0].payload)
        assert restored.days == () and restored.narration is None
        assert restored.pending_items[0].kind == "ambiguous_location"


class TestC21OriginArbitration:
    """出发地消解三层：确定性打分 → 模型仲裁 → 如实呈现歧义。"""

    def test_arbiter_resolves_ambiguous_origin(self):
        draft = _make_draft()
        candidates = _ambiguous_resolution().candidates
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(_ambiguous_resolution())
        arbiter = FakeArbiter(1)
        runner, _, _ = _make_runner_for(
            draft, planner=planner, geocoding=geocoding, arbiter=arbiter)
        _invoke_sync(runner, thread_id=draft.thread_id)

        # 仲裁只在候选下标内选：选定候选原样作为出发地（不产生新地点）
        origin = planner.calls[0]["origin"]
        assert origin == candidates[1]
        assert origin.name == "西安咸阳"
        assert planner.calls[0]["origin_pending"] == ()
        note = planner.calls[0]["origin_note"]
        assert "已由模型按行程上下文判定为「西安咸阳」" in note
        assert "如非本意请修改出发地后重新生成" in note
        # 仲裁上下文：原文本 + 省份提示（与 admin_hint 同源）
        _, context = arbiter.calls[0]
        assert context == {"raw_text": "西安", "province_hint": ""}

    def test_arbiter_none_falls_back_to_ambiguous_pending(self):
        draft = _make_draft()
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(_ambiguous_resolution())
        arbiter = FakeArbiter(None)
        runner, _, _ = _make_runner_for(
            draft, planner=planner, geocoding=geocoding, arbiter=arbiter)
        _invoke_sync(runner, thread_id=draft.thread_id)

        origin = planner.calls[0]["origin"]
        assert origin.precision is LocationPrecision.TEXT_ONLY
        pending = planner.calls[0]["origin_pending"]
        assert pending[0].kind == "ambiguous_location"
        assert planner.calls[0]["origin_note"] == ""

    def test_arbiter_error_or_out_of_range_falls_back(self):
        """仲裁实现违约（抛异常/越界下标）：与 None 同语义——不猜不崩。"""
        draft = _make_draft()
        for broken_arbiter in (FakeArbiter(error=True), FakeArbiter(9)):
            planner = FakePlanner(
                _full_itinerary(draft, _resolved_origin()))
            geocoding = FakeGeocoding(_ambiguous_resolution())
            runner, _, _ = _make_runner_for(
                draft, planner=planner, geocoding=geocoding,
                arbiter=broken_arbiter)
            _invoke_sync(runner, thread_id=draft.thread_id)

            pending = planner.calls[0]["origin_pending"]
            assert pending[0].kind == "ambiguous_location"
            assert planner.calls[0]["origin"].precision is (
                LocationPrecision.TEXT_ONLY)

    def test_deterministic_scoring_beats_arbiter(self):
        """结构打分可判定（同名市辖区 vs 地级市）：不劳模型，仲裁不调用。"""
        draft = _make_draft()
        city = LocationRef(
            raw_text="西安", name="陕西省西安市", longitude="108.94",
            latitude="34.34", admin_region="陕西省西安市",
            precision=LocationPrecision.EXACT,
            source=LocationSource.PROVIDER,
        )
        districts = (
            LocationRef(raw_text="西安", name="西安区",
                        admin_region="黑龙江省牡丹江市",
                        precision=LocationPrecision.REGION,
                        source=LocationSource.PROVIDER),
            LocationRef(raw_text="西安", name="西安区",
                        admin_region="吉林省辽源市",
                        precision=LocationPrecision.REGION,
                        source=LocationSource.PROVIDER),
        )
        resolution = LocationResolution(
            capability=CapabilityStatus(
                state=CapabilityState.PENDING_CONFIRMATION,
                provider="fake_geocoding",
            ),
            candidates=(city, *districts),
        )
        planner = FakePlanner(_full_itinerary(draft, _resolved_origin()))
        geocoding = FakeGeocoding(resolution)
        arbiter = FakeArbiter(0)
        runner, _, _ = _make_runner_for(
            draft, planner=planner, geocoding=geocoding, arbiter=arbiter)
        _invoke_sync(runner, thread_id=draft.thread_id)

        assert arbiter.calls == []  # 确定性已定，模型兜底不触发
        origin = planner.calls[0]["origin"]
        assert origin == city
        assert planner.calls[0]["origin_pending"] == ()
        note = planner.calls[0]["origin_note"]
        assert "已按其余候选均为同名下级区县，仅此项为地级市级别" in note
        assert "与行程所在省份" not in note
