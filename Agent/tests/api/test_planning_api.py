# -*- coding: utf-8 -*-
"""规划草稿 API 全链路契约测试（B07-C10；canonical ``/api/v1/planning``）。

以显式注入构建 app（与既有 API 测试同一身份替身/harness 替身），追加：

- ``InMemoryPlanningDraftStore``：镜像 MySQL owner store 的错误语义
  （404/403/409）的内存替身；
- ``FakeFavoritesProvider``：按请求 session cookie 返回该用户收藏
  allow-list 投影（与身份替身同构），可注入失败/串号场景。

覆盖：bootstrap（认证/空收藏/失败 fail-closed/不创建草稿）、create-or-get
幂等（201/200）、手动勾选逐项验证（伪造 ID/不属于本人）、owner 隔离
（跨用户 403/404）、受控字段更新（未知字段/非法枚举/int 范围/default
来源拒绝/空请求）、乐观并发 409、勾选全量替换与快照重建、set_fields-only
不触发收藏读取（provider 失败仍可用）、start gate（未就绪 422 稳定缺失
项/生成能力未装配 503 fail-closed）、生成全链路（start→GENERATING→候选
读取→confirm/discard→幂等/THREAD_BUSY/失败重试）、能力缺席 503、
``X-Actor-User-Id`` 无后门。
"""

import asyncio
import dataclasses
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from Agent.api_v1 import CanonicalDeps, create_app
from Agent.api_v1.favorites import UserFavoritesSnapshot
from Agent.orchestration.travel_candidate_actions import InMemoryCandidateTransitions
from Agent.orchestration.travel_generation import TravelGenerationRunner
from Agent.core.contracts import (
    ErrorCode,
    HarnessDependencies,
    InMemoryRuntimeEventStore,
    RunStatus,
    for_testing,
    new_run_id,
    utc_now,
)
from Agent.domain import InMemoryArtifactService, InMemoryPlanRepository
from Agent.domain.candidates.candidate_audit import InMemoryCandidateAuditStore
from Agent.domain.planning_draft.planning import (
    PlanningDraft,
    PlanningDraftStatus,
    PlanningRequirements,
    UserFavoriteEntry,
    validate_status_transition,
)
from Agent.domain.itinerary.travel_planning import (
    CapabilityState,
    CapabilityStatus,
    CandidateItinerary,
    InformationStatus,
    ItineraryDay,
    ItineraryLeg,
    ItineraryPendingItem,
    ItineraryStop,
    LocationPrecision,
    LocationRef,
    LocationResolution,
    LocationSource,
    TransitOption,
    WeatherWindow,
    items_from_stops_and_blocks,
)
from Agent.runtime import (
    RUN_KIND_GENERATION,
    HarnessRuntimeError,
    InMemoryHeritageHarness,
    ModelResponse,
    PersistedRun,
    RunHandle,
    RunSnapshot,
    StaticToolCatalog,
    ToolExecutor,
    default_context_assembler,
    default_transcript_resolver,
)
from Agent.threads import (
    InMemoryThreadRepository,
    InMemoryTranscriptRepository,
    MemoryRecoveryStore,
)
from _identity_stub import SessionIdentityProviderStub


# ── 替身 ─────────────────────────────────────────────────────────────────

class InMemoryPlanningDraftStore:
    """镜像 ``MySqlPlanningDraftStore`` 错误语义的内存替身（测试专用）。

    ``transition_status`` 在锁内变更（与候选协调器的联合锁原子域配合，
    B07-C12.1）；``lock`` 是联合锁前提。
    """

    def __init__(self):
        # RLock：协调器联合锁域内（同线程）重入 transition_status 的锁安全。
        self._lock = threading.RLock()
        self._by_id = {}
        self._by_thread = {}

    @property
    def lock(self):
        return self._lock

    def create_or_get(self, draft, actor_user_id):
        existing = self._by_thread.get(draft.thread_id)
        if existing is not None:
            if existing.actor_user_id != actor_user_id:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.THREAD_FORBIDDEN, message="无权访问该规划草稿",
                )
            return existing, False
        self._by_id[draft.draft_id] = draft
        self._by_thread[draft.thread_id] = draft
        return draft, True

    def get(self, draft_id, actor_user_id):
        draft = self._by_id.get(draft_id)
        if draft is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.PLANNING_DRAFT_NOT_FOUND,
                message=f"规划草稿不存在: {draft_id}",
            )
        if draft.actor_user_id != actor_user_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN, message="无权访问该规划草稿",
            )
        return draft

    def get_by_thread(self, thread_id, actor_user_id):
        draft = self._by_thread.get(thread_id)
        if draft is None:
            return None
        if draft.actor_user_id != actor_user_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN, message="无权访问该规划草稿",
            )
        return draft

    def list_by_actor(self, actor_user_id):
        drafts = [d for d in self._by_id.values()
                  if d.actor_user_id == actor_user_id]
        return sorted(drafts, key=lambda d: d.updated_at, reverse=True)

    def update(self, draft, *, expected_version):
        current = self._by_id.get(draft.draft_id)
        if current is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.PLANNING_DRAFT_NOT_FOUND,
                message=f"规划草稿不存在: {draft.draft_id}",
            )
        if current.actor_user_id != draft.actor_user_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN, message="无权访问该规划草稿",
            )
        if current.version != expected_version:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.PLANNING_DRAFT_CONFLICT,
                message="规划草稿已被更新，请刷新后重试",
            )
        self._by_id[draft.draft_id] = draft
        self._by_thread[draft.thread_id] = draft
        return draft

    def transition_status(self, draft_id, actor_user_id, *,
                          expected_status, target_status):
        """CAS 状态推进（镜像 ``MySqlPlanningDraftStore``；B07-C13：状态
        推进递增 version——字段更新与状态推进共用乐观并发凭据）。"""
        with self._lock:
            current = self._by_id.get(draft_id)
            if current is None:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLANNING_DRAFT_NOT_FOUND,
                    message=f"规划草稿不存在: {draft_id}",
                )
            if current.actor_user_id != actor_user_id:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.THREAD_FORBIDDEN, message="无权访问该规划草稿",
                )
            if current.status is not expected_status:
                return None
            validate_status_transition(expected_status, target_status)
            advanced = PlanningDraft(
                draft_id=current.draft_id, thread_id=current.thread_id,
                actor_user_id=current.actor_user_id, status=target_status,
                requirements=current.requirements,
                manual_preferences=current.manual_preferences,
                favorite_preferences=current.favorite_preferences,
                version=current.version + 1, created_at=current.created_at,
                updated_at=utc_now().isoformat(),
            )
            self._by_id[draft_id] = advanced
            self._by_thread[advanced.thread_id] = advanced
            return advanced


class FakeFavoritesProvider:
    """按请求 session cookie 返回该用户收藏（与身份替身 sid-<user> 同构）。

    ``fail=True`` 一律抛上游不可用；``fail_on_call=N`` 从第 N 次调用起失败
    （用于验证 set_fields-only 路径完全不触发收藏读取）；``mismatch_user``
    使 bridge ``user_id`` 与 actor 不符（交叉断言场景）。
    """

    def __init__(self, favorites_by_user=None, *, fail=False,
                 fail_on_call=None, mismatch_user=None):
        self._favorites = favorites_by_user or {}
        self._fail = fail
        self._fail_on_call = fail_on_call
        self._mismatch_user = mismatch_user
        self.calls = 0

    async def get_user_favorites(self, request):
        self.calls += 1
        if self._fail or (
            self._fail_on_call is not None and self.calls >= self._fail_on_call
        ):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.AUTH_PROVIDER_UNAVAILABLE,
                message="收藏读取失败，请稍后重试", retryable=True,
            )
        cookie = request.headers.get("cookie", "")
        user_id = None
        for part in cookie.split(";"):
            part = part.strip()
            if part.startswith("sessionid=sid-"):
                user_id = part[len("sessionid=sid-"):]
                break
        entries = tuple(self._favorites.get(user_id, []))
        return UserFavoritesSnapshot(
            user_id=self._mismatch_user if self._mismatch_user else user_id,
            entries=entries,
        )


def _entry(heritage_id, name):
    return UserFavoriteEntry(
        heritage_id=heritage_id, name=name, category="传统戏剧",
        region="陕西", image_ref=f"/media/{heritage_id}.jpg", is_public=True,
    )


_DEFAULT_FAVORITES = {
    "u1": [_entry("heritage-1", "陕西皮影戏"), _entry("heritage-2", "凤翔泥塑")],
    "u2": [_entry("heritage-7", "华县皮影")],
    "owner": [],
    "u_new": [],
}


class _GenerationHarnessStub:
    """harness seam 生成能力替身（API 接线测试专用）。

    以真实 ``TravelGenerationRunner`` 驱动生成（草稿 CAS/Plan/Revision 写入
    全部走注入的真实 store），Run 侧仅保留最小记录与后台执行——Run 生命
    周期契约（Thread 守卫/租约/取消/事件/Transcript）由 contract 测试锁定，
    本替身不重复。其余 harness 能力委托内层 ``InMemoryHeritageHarness``。
    """

    def __init__(self, inner, *, runner, busy_thread=None, defer_event=None):
        self._inner = inner
        self._runner = runner
        self._busy_thread = busy_thread
        # B07-C13 T8 构造：受理 Run 但延迟执行——在 start 校验与 runner
        # 入口之间留出确定性竞态窗口（并发用户动作抢先）。
        self._defer_event = defer_event
        self.runs = {}

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def _drive_deferred(self, run_id, record, command, loop):
        self._defer_event.wait()
        loop.call_soon_threadsafe(self._spawn_drive, run_id, record, command)

    def _spawn_drive(self, run_id, record, command):
        async def _drive():
            try:
                await self._runner(
                    run_id=run_id, thread_id=record.thread_id,
                    actor_user_id=record.user_id,
                    emit=lambda message, payload=None: None,
                    is_cancelled=lambda: False,
                    # B07-C13：start 校验时刻的草稿状态快照透传 runner
                    # （入口快照 CAS 语义与生产一致）。
                    expected_entry_status=command.expected_entry_status,
                )
            except asyncio.CancelledError:
                self.runs[run_id] = _settled(record, RunStatus.CANCELLED)
                raise
            except Exception:
                self.runs[run_id] = _settled(record, RunStatus.FAILED)
            else:
                self.runs[run_id] = _settled(record, RunStatus.COMPLETED)

        asyncio.create_task(_drive())

    async def find_active_run(self, thread_id):
        # 活动 Run 发现（B07-C16）：替身的 runs 不在内层 harness 里，
        # 覆写而非委托（与 find_generation_run 同理）。
        latest = None
        for record in self.runs.values():
            if record.thread_id != thread_id:
                continue
            if record.status in (RunStatus.QUEUED, RunStatus.RUNNING,
                                 RunStatus.WAITING_FOR_USER):
                if latest is None or record.created_at >= latest.created_at:
                    latest = record
        if latest is None:
            return None
        return RunSnapshot(
            run_id=latest.run_id, thread_id=latest.thread_id,
            status=latest.status, created_at=latest.created_at,
            updated_at=latest.updated_at, run_kind=latest.run_kind,
        )


def _settled(record, status):
    return PersistedRun(
        run_id=record.run_id, thread_id=record.thread_id,
        user_id=record.user_id, status=status,
        created_at=record.created_at, updated_at=utc_now().isoformat(),
        run_kind=record.run_kind,
    )


def _build_app(*, favorites_by_user=None, fail_provider=False,
               fail_on_call=None, mismatch_user=None, with_planning_repo=True,
               with_favorites_provider=True, model=None, planning_repo=None,
               plan_repo=None, generation_runner=None, busy_thread=None,
               defer_event=None):
    trepo = InMemoryThreadRepository()
    tr = InMemoryTranscriptRepository()
    rs = MemoryRecoveryStore()
    deps_h = HarnessDependencies(
        limits=for_testing(), event_store=InMemoryRuntimeEventStore(),
        tool_catalog=StaticToolCatalog(),
        context_assembler=default_context_assembler(
            transcript_resolver=default_transcript_resolver(
                thread_repo=trepo, transcript_repo=tr,
            )
        ),
        model_factory=None,
        checkpoint_provider=rs._provider,
    )
    model = model or _CountingModel()
    harness = InMemoryHeritageHarness(
        deps=deps_h, thread_repo=trepo, transcript_repo=tr,
        recovery_store=rs, model=model,
        executor=ToolExecutor([], default_timeout_seconds=10),
    )
    if generation_runner is not None:
        harness = _GenerationHarnessStub(
            harness, runner=generation_runner, busy_thread=busy_thread,
            defer_event=defer_event,
        )
    plan_repo = plan_repo if plan_repo is not None else InMemoryPlanRepository()
    stub = SessionIdentityProviderStub()
    for user_id in ("u1", "u2", "owner", "intruder", "u_new"):
        stub.add_user(user_id)
    provider = None
    if with_favorites_provider:
        provider = FakeFavoritesProvider(
            favorites_by_user if favorites_by_user is not None
            else _DEFAULT_FAVORITES,
            fail=fail_provider, fail_on_call=fail_on_call,
            mismatch_user=mismatch_user,
        )
    if not with_planning_repo:
        planning_repo = None
    elif planning_repo is None:
        planning_repo = InMemoryPlanningDraftStore()
    deps = CanonicalDeps(
        harness=harness, thread_repo=trepo, transcript_repo=tr,
        plan_repo=plan_repo, artifact_service=InMemoryArtifactService(plan_repo),
        identity_provider=stub,
        planning_repo=planning_repo,
        favorites_provider=provider,
        candidate_audit=InMemoryCandidateAuditStore(),
    )
    return create_app(deps), model, provider


class _CountingModel:
    """计数模型替身：start gate 绝不触发任何模型调用。"""

    def __init__(self):
        self.step_calls = 0

    async def step(self, request):
        self.step_calls += 1
        return ModelResponse(done=True, token_usage=1)


@pytest.fixture
def env():
    app, model, _provider = _build_app()
    with TestClient(app) as client:
        yield client, model


def _create_thread(client, user_id="u1"):
    r = client.post("/api/v1/threads",
                    headers=SessionIdentityProviderStub.headers(user_id))
    assert r.status_code == 201, r.text
    return r.json()["thread_id"]


def _create_draft(client, thread_id, user_id="u1", selected=None):
    r = client.post(
        "/api/v1/planning/drafts",
        headers=SessionIdentityProviderStub.headers(user_id),
        json={"thread_id": thread_id,
              "selected_heritage_ids": selected or []},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _fill_required(client, draft_id, user_id="u1", version=None):
    """把当前 readiness gate 要求填齐（返回最终响应）。"""
    fields = [
        {"field": "departure_location", "value": "西安市区", "source": "user_input"},
        {"field": "travel_days", "value": 3, "source": "user_input"},
        {"field": "travel_mode", "value": "self_driving", "source": "choice_card"},
        {"field": "companion_group", "value": "family", "source": "choice_card"},
        {"field": "budget_tier", "value": "standard", "source": "choice_card"},
        {"field": "companion_count", "value": 2, "source": "user_input"},
        {"field": "budget_range", "value": "10000-20000元", "source": "user_input"},
    ]
    response = None
    for index, item in enumerate(fields):
        r = client.patch(
            f"/api/v1/planning/drafts/{draft_id}",
            headers=SessionIdentityProviderStub.headers(user_id),
            json={"set_fields": [item]},
        )
        assert r.status_code == 200, r.text
        response = r.json()
        assert response["version"] == (version or 1) + index + 1
    return response


# ── bootstrap ────────────────────────────────────────────────────────────

class TestPlanningBootstrap:
    def test_requires_auth(self, env):
        client, _ = env
        r = client.get("/api/v1/planning/bootstrap")
        assert r.status_code == 401

    def test_returns_favorites_and_empty_drafts(self, env):
        client, _ = env
        r = client.get("/api/v1/planning/bootstrap",
                       headers=SessionIdentityProviderStub.cookie("u1"))
        assert r.status_code == 200, r.text
        payload = r.json()
        assert [f["heritage_id"] for f in payload["favorites"]] == [
            "heritage-1", "heritage-2"
        ]
        assert payload["favorites"][0].keys() >= {
            "heritage_id", "name", "category", "region", "image_ref",
        }
        assert payload["drafts"] == []

    def test_empty_favorites_is_normal(self, env):
        client, _ = env
        r = client.get("/api/v1/planning/bootstrap",
                       headers=SessionIdentityProviderStub.cookie("owner"))
        assert r.status_code == 200
        assert r.json()["favorites"] == []

    def test_lists_existing_drafts_most_recent_first(self, env):
        client, _ = env
        thread_a = _create_thread(client)
        _create_draft(client, thread_a)
        thread_b = _create_thread(client)
        _create_draft(client, thread_b)
        r = client.get("/api/v1/planning/bootstrap",
                       headers=SessionIdentityProviderStub.cookie("u1"))
        drafts = r.json()["drafts"]
        assert len(drafts) == 2
        assert {d["thread_id"] for d in drafts} == {thread_a, thread_b}

    def test_provider_failure_fail_closed_503(self):
        app, _, _provider = _build_app(fail_provider=True)
        with TestClient(app) as client:
            r = client.get("/api/v1/planning/bootstrap",
                           headers=SessionIdentityProviderStub.cookie("u1"))
            assert r.status_code == 503
            assert r.json()["code"] == "AUTH_PROVIDER_UNAVAILABLE"

    def test_user_id_mismatch_fail_closed_503(self):
        """bridge user_id 与 actor 交叉断言失败 → 503（不伪造收藏）。"""
        app, _, _provider = _build_app(mismatch_user="999")
        with TestClient(app) as client:
            r = client.get("/api/v1/planning/bootstrap",
                           headers=SessionIdentityProviderStub.cookie("u1"))
            assert r.status_code == 503

    def test_bootstrap_creates_nothing(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        before = client.get(
            "/api/v1/threads",
            headers=SessionIdentityProviderStub.cookie("u1"),
        ).json()
        client.get("/api/v1/planning/bootstrap",
                   headers=SessionIdentityProviderStub.cookie("u1"))
        after = client.get(
            "/api/v1/threads",
            headers=SessionIdentityProviderStub.cookie("u1"),
        ).json()
        assert before == after  # 不创建 Thread/Run/草稿


# ── 创建草稿（幂等 create-or-get） ───────────────────────────────────────

class TestCreateDraft:
    def test_create_201_collecting_v1_with_default_date(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        payload = _create_draft(client, thread_id)
        assert payload["status"] == "collecting"
        assert payload["version"] == 1
        plan_date = payload["requirements"]["plan_date"]
        assert plan_date["source"] == "default"
        tomorrow = (date.today() + timedelta(days=1)).isoformat()
        assert plan_date["value"] == tomorrow
        assert payload["readiness"]["ready"] is False

    def test_manual_and_rest_snapshot(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        payload = _create_draft(
            client, thread_id, selected=["heritage-2", "heritage-1"]
        )
        manual = payload["manual_preferences"]
        rest = payload["favorite_preferences"]
        # manual = 提交序；favorites = 其余收藏 heritage_id 升序。
        assert [(p["heritage_id"], p["priority"], p["position"])
                for p in manual] == [
            ("heritage-2", "manual", 0), ("heritage-1", "manual", 1),
        ]
        assert rest == []
        assert payload["readiness"]["has_preference_source"] is True

    def test_unselected_favorites_enter_favorites_priority(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        payload = _create_draft(client, thread_id, selected=["heritage-2"])
        assert [p["heritage_id"] for p in payload["favorite_preferences"]] == [
            "heritage-1"
        ]
        assert payload["favorite_preferences"][0]["priority"] == "favorites"

    def test_idempotent_same_thread_returns_200_same_draft(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        first = _create_draft(client, thread_id)
        r = client.post(
            "/api/v1/planning/drafts",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"thread_id": thread_id, "selected_heritage_ids": []},
        )
        assert r.status_code == 200, r.text  # 幂等恢复，不再是 201
        assert r.json()["draft_id"] == first["draft_id"]
        assert r.json()["version"] == first["version"]

    def test_forged_selection_rejected_422(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        r = client.post(
            "/api/v1/planning/drafts",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"thread_id": thread_id,
                  "selected_heritage_ids": ["heritage-999"]},
        )
        assert r.status_code == 422
        assert "所选项目不在当前用户收藏中" in r.json()["message"]

    def test_bad_heritage_id_format_rejected_422(self, env):
        """格式非法在 schema 层即拒绝（domain 层同一词表文案由 contract
        测试锁定；API 层验证 fail-closed 422）。"""
        client, _ = env
        thread_id = _create_thread(client)
        r = client.post(
            "/api/v1/planning/drafts",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"thread_id": thread_id,
                  "selected_heritage_ids": ["heritage-0"]},
        )
        assert r.status_code == 422
        assert r.json()["code"] == "VALIDATION_ERROR"

    def test_selection_from_other_user_rejected_422(self, env):
        """勾选必须是当前用户自己的收藏（不信任客户端任意 heritage ID）。"""
        client, _ = env
        thread_id = _create_thread(client, "u2")
        r = client.post(
            "/api/v1/planning/drafts",
            headers=SessionIdentityProviderStub.headers("u2"),
            json={"thread_id": thread_id,
                  "selected_heritage_ids": ["heritage-1"]},  # u1 的收藏
        )
        assert r.status_code == 422

    def test_other_users_thread_rejected_403(self, env):
        client, _ = env
        thread_id = _create_thread(client, "u1")
        r = client.post(
            "/api/v1/planning/drafts",
            headers=SessionIdentityProviderStub.headers("u2"),
            json={"thread_id": thread_id, "selected_heritage_ids": []},
        )
        assert r.status_code == 403

    def test_unknown_thread_rejected(self, env):
        client, _ = env
        r = client.post(
            "/api/v1/planning/drafts",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"thread_id": str(uuid.uuid4()), "selected_heritage_ids": []},
        )
        assert r.status_code in (403, 404)

    def test_bad_thread_id_format_422(self, env):
        client, _ = env
        r = client.post(
            "/api/v1/planning/drafts",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"thread_id": "not-a-uuid", "selected_heritage_ids": []},
        )
        assert r.status_code == 422

    def test_provider_failure_fail_closed_503(self):
        app, _, _provider = _build_app(fail_provider=True)
        with TestClient(app) as client:
            thread_id = _create_thread(client)
            r = client.post(
                "/api/v1/planning/drafts",
                headers=SessionIdentityProviderStub.headers("u1"),
                json={"thread_id": thread_id, "selected_heritage_ids": []},
            )
            assert r.status_code == 503


# ── 读取草稿 ─────────────────────────────────────────────────────────────

class TestGetDraft:
    def test_owner_read_returns_snapshot_and_cards(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id, selected=["heritage-1"])
        r = client.get(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.cookie("u1"),
        )
        assert r.status_code == 200, r.text
        payload = r.json()
        assert [p["heritage_id"] for p in payload["manual_preferences"]] == [
            "heritage-1"
        ]
        assert [p["heritage_id"] for p in payload["favorite_preferences"]] == [
            "heritage-2"
        ]
        card_ids = [c["card_id"] for c in payload["choice_cards"]]
        # The current UI asks one focused question at a time; the first
        # missing requirement is departure location, not a full form.
        assert "card_departure_location" in card_ids
        assert "card_favorites" in card_ids

    def test_other_user_forbidden_403(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.get(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.cookie("u2"),
        )
        assert r.status_code == 403
        assert r.json()["code"] == "THREAD_FORBIDDEN"

    def test_unknown_draft_404(self, env):
        client, _ = env
        r = client.get(
            f"/api/v1/planning/drafts/{uuid.uuid4()}",
            headers=SessionIdentityProviderStub.cookie("u1"),
        )
        assert r.status_code == 404
        assert r.json()["code"] == "PLANNING_DRAFT_NOT_FOUND"

    def test_invalid_draft_id_422(self, env):
        client, _ = env
        r = client.get(
            "/api/v1/planning/drafts/not-a-uuid",
            headers=SessionIdentityProviderStub.cookie("u1"),
        )
        assert r.status_code == 422


# ── 受控条件更新 ─────────────────────────────────────────────────────────

class TestPatchDraft:
    def test_enum_update_returns_fresh_readiness(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"set_fields": [
                {"field": "travel_mode", "value": "charter",
                 "source": "choice_card"},
            ]},
        )
        assert r.status_code == 200, r.text
        payload = r.json()
        assert payload["version"] == 2
        assert payload["requirements"]["travel_mode"] == {
            "value": "charter", "source": "choice_card",
        }
        assert "出行方式" in "".join(payload["readiness"]["summary_lines"])
        assert "card_travel_mode" not in [
            c["card_id"] for c in payload["choice_cards"]
        ]

    def test_unknown_field_422(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"set_fields": [
                {"field": "destination", "value": "西安", "source": "user_input"},
            ]},
        )
        assert r.status_code == 422

    def test_invalid_enum_422(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"set_fields": [
                {"field": "budget_tier", "value": "luxury",
                 "source": "choice_card"},
            ]},
        )
        assert r.status_code == 422

    def test_travel_days_out_of_range_422(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"set_fields": [
                {"field": "travel_days", "value": 16, "source": "user_input"},
            ]},
        )
        assert r.status_code == 422

    def test_travel_days_string_rejected_422(self, env):
        """前端须提交整数（服务端 int spec 不接受字符串）。"""
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"set_fields": [
                {"field": "travel_days", "value": "3", "source": "user_input"},
            ]},
        )
        assert r.status_code == 422

    def test_default_source_rejected_422(self, env):
        """``default`` 来源只能由服务端写入；客户端提交一律拒绝。"""
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"set_fields": [
                {"field": "plan_date", "value": "2026-10-01",
                 "source": "default"},
            ]},
        )
        assert r.status_code == 422

    def test_user_input_plan_date_allowed(self, env):
        """日期可被用户修改（覆盖默认值；来源如实记录 user_input）。"""
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"set_fields": [
                {"field": "plan_date", "value": "2026-10-01",
                 "source": "user_input"},
            ]},
        )
        assert r.status_code == 200
        assert r.json()["requirements"]["plan_date"] == {
            "value": "2026-10-01", "source": "user_input",
        }

    def test_empty_request_422(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={},
        )
        assert r.status_code == 422
        assert "请求未包含任何更新内容" in r.json()["message"]

    def test_expected_version_conflict_409(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"expected_version": 99, "set_fields": [
                {"field": "travel_mode", "value": "charter",
                 "source": "choice_card"},
            ]},
        )
        assert r.status_code == 409
        assert r.json()["code"] == "PLANNING_DRAFT_CONFLICT"

    def test_selection_full_replace_rebuilds_snapshot(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id, selected=["heritage-1"])
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"selected_heritage_ids": ["heritage-2"]},
        )
        assert r.status_code == 200, r.text
        payload = r.json()
        assert [p["heritage_id"] for p in payload["manual_preferences"]] == [
            "heritage-2"
        ]
        assert [p["heritage_id"] for p in payload["favorite_preferences"]] == [
            "heritage-1"
        ]

    def test_selection_with_forged_id_422(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"selected_heritage_ids": ["heritage-999"]},
        )
        assert r.status_code == 422

    def test_selection_from_other_user_422(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"selected_heritage_ids": ["heritage-7"]},  # u2 的收藏
        )
        assert r.status_code == 422

    def test_set_fields_only_skips_favorites_provider(self):
        """provider 从第 2 次调用起故障：纯字段更新不触发收藏读取仍成功。"""
        app, _, provider = _build_app(fail_on_call=2)
        with TestClient(app) as client:
            thread_id = _create_thread(client)
            created = _create_draft(client, thread_id)  # 第 1 次调用成功
            assert provider.calls == 1
            r = client.patch(
                f"/api/v1/planning/drafts/{created['draft_id']}",
                headers=SessionIdentityProviderStub.headers("u1"),
                json={"set_fields": [
                    {"field": "travel_mode", "value": "charter",
                     "source": "choice_card"},
                ]},
            )
            assert r.status_code == 200, r.text
            assert provider.calls == 1  # set_fields-only 未触发收藏读取

    def test_selection_update_with_provider_down_503(self):
        """勾选更新依赖实时收藏读取：provider 故障 → fail-closed 503。"""
        app, _, provider = _build_app(fail_on_call=2)
        with TestClient(app) as client:
            thread_id = _create_thread(client)
            created = _create_draft(client, thread_id)
            r = client.patch(
                f"/api/v1/planning/drafts/{created['draft_id']}",
                headers=SessionIdentityProviderStub.headers("u1"),
                json={"selected_heritage_ids": ["heritage-1"]},
            )
            assert r.status_code == 503
            assert provider.calls == 2

    def test_other_user_patch_403(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u2"),
            json={"set_fields": [
                {"field": "travel_mode", "value": "charter",
                 "source": "choice_card"},
            ]},
        )
        assert r.status_code == 403

    def test_unauthenticated_patch_401(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            json={"set_fields": [
                {"field": "travel_mode", "value": "charter",
                 "source": "choice_card"},
            ]},
        )
        assert r.status_code == 401


class TestSelectionClearingEndToEnd:
    """取消全部手动勾选（空数组全量替换）端到端（B07-C10.1 P0 修正）。

    缺陷回归背景：旧实现领域层以空序列真假值代替业务语义，提交
    ``selected_heritage_ids: []`` 后旧手动勾选被保留，且同一项目同时
    落入手动与其余收藏两层。
    """

    def _setup(self, client):
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id, selected=["heritage-1", "heritage-2"])
        return created

    def test_ready_selection_clear_refresh_allows_favorites_mode(self, env):
        client, _ = env
        created = self._setup(client)
        path = f"/api/v1/planning/drafts/{created['draft_id']}"
        headers = SessionIdentityProviderStub.headers("u1")
        fields = _fill_required(client, created["draft_id"])
        assert fields["readiness"]["ready"] is True
        cleared = client.patch(path, headers=headers, json={"selected_heritage_ids": []})
        assert cleared.status_code == 200
        refreshed = client.get(path, headers=headers).json()
        assert refreshed["readiness"] == cleared.json()["readiness"]
        assert refreshed["readiness"]["ready"] is True
        assert refreshed["readiness"]["missing_fields"] == []
        chosen = client.patch(path, headers=headers, json={"selected_heritage_ids": ["heritage-2"]})
        assert chosen.status_code == 200
        assert chosen.json()["readiness"]["ready"] is True

    def test_empty_list_clears_manual_and_restores_favorites_layer(self, env):
        client, _ = env
        created = self._setup(client)
        assert [p["heritage_id"] for p in created["manual_preferences"]] == [
            "heritage-1", "heritage-2",
        ]
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"expected_version": created["version"],
                  "selected_heritage_ids": []},
        )
        assert r.status_code == 200, r.text
        payload = r.json()
        assert payload["manual_preferences"] == []
        assert [p["heritage_id"] for p in payload["favorite_preferences"]] == [
            "heritage-1", "heritage-2",
        ]
        assert payload["version"] == created["version"] + 1

    def test_cleared_item_appears_in_exactly_one_layer(self, env):
        client, _ = env
        created = self._setup(client)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"selected_heritage_ids": []},
        )
        payload = r.json()
        manual_ids = [p["heritage_id"] for p in payload["manual_preferences"]]
        favorite_ids = [p["heritage_id"] for p in payload["favorite_preferences"]]
        assert not set(manual_ids) & set(favorite_ids)
        assert sorted(favorite_ids) == ["heritage-1", "heritage-2"]

    def test_reselect_after_clearing_restores_manual_priority(self, env):
        client, _ = env
        created = self._setup(client)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"selected_heritage_ids": []},
        )
        assert r.status_code == 200
        cleared = r.json()
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"expected_version": cleared["version"],
                  "selected_heritage_ids": ["heritage-2"]},
        )
        assert r.status_code == 200, r.text
        payload = r.json()
        assert [p["heritage_id"] for p in payload["manual_preferences"]] == ["heritage-2"]
        assert [p["heritage_id"] for p in payload["favorite_preferences"]] == ["heritage-1"]

    def test_get_after_clearing_reads_persisted_snapshot(self, env):
        """清空后刷新（GET）读到同一份快照（持久化一致性）。"""
        client, _ = env
        created = self._setup(client)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"selected_heritage_ids": []},
        )
        assert r.status_code == 200
        version = r.json()["version"]
        r = client.get(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
        )
        payload = r.json()
        assert payload["manual_preferences"] == []
        assert payload["version"] == version

    def test_set_fields_only_does_not_clear_selection(self, env):
        """API 默认值缺陷回归：仅更新字段时不得误清手动勾选。"""
        client, _ = env
        created = self._setup(client)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"set_fields": [
                {"field": "departure_location", "value": "西安",
                 "source": "user_input"},
            ]},
        )
        assert r.status_code == 200, r.text
        payload = r.json()
        assert [p["heritage_id"] for p in payload["manual_preferences"]] == [
            "heritage-1", "heritage-2",
        ]

    def test_forbidden_id_on_clear_path_422(self, env):
        client, _ = env
        created = self._setup(client)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"selected_heritage_ids": ["heritage-7"]},  # u2 的收藏
        )
        assert r.status_code == 422
# ── 生成全链路（真实 runner + 真实 store；Run seam 用替身） ──────────────

class _FixedPlanner:
    """确定性规划替身：返回固定单日行程；``fail``/``gate`` 控制失败与挂起；
    ``open_items`` 注入 requires_confirmation 待确认项（T9/T10 acknowledge 门）；
    ``with_transit`` 注入出发段交通可达性选项（B07-C15 响应透出反例）。"""

    def __init__(self, *, fail=False, gate=None, open_items=False,
                 with_transit=False, empty=False):
        self.fail = fail
        self.gate = gate  # threading.Event：未 set 时挂起（模拟进行中）
        self.open_items = open_items
        self.with_transit = with_transit
        self.empty = empty  # B07-C21：blocked 候选（无行程日）场景
        self.calls = []

    async def plan_itinerary(self, draft, *, origin, transport_mode,
                             itinerary_id, cancel_check, origin_pending,
                             origin_note=""):
        self.calls.append({"transport_mode": transport_mode,
                           "origin": origin.name})
        if self.gate is not None:
            while not self.gate.is_set():
                await asyncio.sleep(0.01)
        if self.fail:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.TOOL_ERROR, message="路线规划失败",
            )
        itinerary = _candidate_itinerary(draft, origin)
        if self.empty:
            # blocked 候选（B07-C21 空行程守卫场景）：无行程日 + 歧义待确认
            itinerary = dataclasses.replace(itinerary, days=(), pending_items=(
                ItineraryPendingItem(
                    kind="ambiguous_location",
                    reason="出发地存在多个候选位置，请进一步说明",
                    heritage_id="heritage-1", requires_confirmation=True,
                ),
            ))
            return itinerary
        if self.open_items:
            # CandidateItinerary 为冻结 dataclass：以 replace 注入待确认项
            itinerary = dataclasses.replace(itinerary, pending_items=(
                ItineraryPendingItem(
                    kind="ambiguous_location",
                    reason="出发地存在多个候选位置，请进一步说明",
                    heritage_id="heritage-1", requires_confirmation=True,
                ),
            ))
        if self.with_transit:
            itinerary = dataclasses.replace(itinerary, transit_options=(
                TransitOption(
                    transport_mode="high_speed_rail", reachable=True,
                    estimated_minutes=60,
                    information_status=InformationStatus.ESTIMATED,
                ),
                TransitOption(
                    transport_mode="public_transport", reachable=False,
                    information_status=InformationStatus.UNAVAILABLE,
                    note="暂无可达公共交通方案",
                ),
            ))
        return itinerary


class _ApiGeocoding:
    """出发地解析替身：AVAILABLE + 精确坐标（provider 来源）。"""

    def __init__(self):
        self.calls = []

    async def resolve_location(self, raw_text, *, admin_hint=None):
        self.calls.append(raw_text)
        return LocationResolution(
            capability=CapabilityStatus(
                state=CapabilityState.AVAILABLE, provider="fake_geocoding",
            ),
            location=LocationRef(
                raw_text=raw_text, name="西安市", longitude="108.94",
                latitude="34.34", precision=LocationPrecision.EXACT,
                source=LocationSource.PROVIDER,
            ),
        )


def _candidate_itinerary(draft, origin):
    stop_location = LocationRef(
        raw_text="安塞腰鼓", name="安塞腰鼓", longitude="109.32",
        latitude="36.86", precision=LocationPrecision.EXACT,
        source=LocationSource.HERITAGE_DB,
    )
    return CandidateItinerary(
        itinerary_id="itin-fixed", draft_id=draft.draft_id, origin=origin,
        days=(ItineraryDay(day_index=1, items=items_from_stops_and_blocks((ItineraryStop(
            heritage_id="heritage-1", location=stop_location,
            preference_priority="manual", visit_note="勾选项目优先安排",
        ),), (), id_seed="planning-api-day")),),
        legs=(ItineraryLeg(
            from_location=origin, to_location=stop_location,
            transport_mode="self_driving", distance_km=45.2,
            duration_minutes=60,
            information_status=InformationStatus.ESTIMATED,
            source="fake_route",
        ),),
        weather=(WeatherWindow(
            date_start="2026-09-21", date_end="2026-09-21",
            summary="以出行当日实际预报为准",
            information_status=InformationStatus.NEEDS_CONFIRMATION,
            location_name="安塞腰鼓", admin_region="陕西省延安市",
        ),),
        assumptions=("出行方式按草稿受控字段取值",),
    )


class _GenerationEnv:
    """生成链路环境：client + 真实 store 引用 + planner/stub 句柄。"""

    def __init__(self, client, model, planner, planning_repo, plan_repo,
                 harness, runner):
        self.client = client
        self.model = model
        self.planner = planner
        self.planning_repo = planning_repo
        self.plan_repo = plan_repo
        self.harness = harness
        self.runner = runner

    def start(self, draft_id, user_id="u1"):
        """R1：``POST /start`` 端点退役——候选产出经 runner 直调（与生产
        对话工具同一触发面、同一流水线）；保留方法名以最小化用例改动。"""
        draft = self.planning_repo.get(draft_id, user_id)
        asyncio.run(self.runner(
            run_id="test-run-" + draft_id[:8],
            thread_id=draft.thread_id, actor_user_id=user_id,
            emit=lambda *_args: None, is_cancelled=lambda: False,
            expected_entry_status=draft.status.value,
        ))

    def candidate(self, draft_id, user_id="u1"):
        return self.client.get(
            f"/api/v1/planning/drafts/{draft_id}/candidate",
            headers=SessionIdentityProviderStub.cookie(user_id),
        )

    def draft(self, draft_id, user_id="u1"):
        return self.client.get(
            f"/api/v1/planning/drafts/{draft_id}",
            headers=SessionIdentityProviderStub.cookie(user_id),
        )

    def wait_status(self, draft_id, statuses, timeout=5.0):
        deadline = time.monotonic() + timeout
        body = None
        while time.monotonic() < deadline:
            body = self.draft(draft_id).json()
            if body["status"] in statuses:
                return body
            time.sleep(0.02)
        raise AssertionError(
            f"草稿未在 {timeout}s 内进入 {statuses}，"
            f"当前 {body['status'] if body else '未知'}"
        )


@contextmanager
def _generation_env(*, planner=None, busy_thread=None, defer_event=None):
    planning_repo = InMemoryPlanningDraftStore()
    plan_repo = InMemoryPlanRepository()
    planner = planner if planner is not None else _FixedPlanner()
    runner = TravelGenerationRunner(
        planning_store=planning_repo, plan_store=plan_repo,
        planner=planner, geocoding=_ApiGeocoding(),
    )
    app, model, _provider = _build_app(
        planning_repo=planning_repo, plan_repo=plan_repo,
        generation_runner=runner, busy_thread=busy_thread,
        defer_event=defer_event,
    )
    with TestClient(app) as client:
        yield _GenerationEnv(
            client, model, planner, planning_repo, plan_repo,
            client.app.state.deps.harness, runner,
        )


class TestGenerationEndToEnd:
    """start→GENERATING→候选读取→confirm/discard（API + runner + 域全真实，
    仅 Run 生命周期 seam 用替身；Run 契约由 contract 测试锁定）。"""

    def _ready_draft(self, env):
        thread_id = _create_thread(env.client)
        created = _create_draft(env.client, thread_id, selected=["heritage-1"])
        final = _fill_required(env.client, created["draft_id"])
        return created["draft_id"], thread_id, final

    def test_candidate_before_generation_404(self):
        with _generation_env() as env:
            draft_id, _, _ = self._ready_draft(env)
            r = env.candidate(draft_id)
            assert r.status_code == 404
            body = r.json()
            assert body["code"] == "PLANNING_DRAFT_NOT_FOUND"
            assert "候选行程尚未生成" in body["message"]

    def test_discard_candidate_returns_ready(self):
        with _generation_env() as env:
            draft_id, thread_id, _ = self._ready_draft(env)
            env.start(draft_id)
            env.wait_status(draft_id, {"candidate_ready"})
            r = env.client.post(
                f"/api/v1/planning/drafts/{draft_id}/candidate/discard",
                headers=SessionIdentityProviderStub.headers("u1"),
            )
            assert r.status_code == 200, r.text
            assert r.json()["status"] == "ready"
            # 候选指针清除（revision 行保留）；候选不可再读
            plan = env.plan_repo.list_plans_by_thread(thread_id, "u1")[0]
            assert plan.candidate_revision_id is None
            assert env.candidate(draft_id).status_code == 404
            # 重复废弃：无可废弃候选 → 409
            r = env.client.post(
                f"/api/v1/planning/drafts/{draft_id}/candidate/discard",
                headers=SessionIdentityProviderStub.headers("u1"),
            )
            assert r.status_code == 409

    # ── 候选确认/废弃原子性（B07-C12.1 故障注入） ────────────────────────

    def _generate_candidate(self, env):
        """生成候选并返回 (draft_id, thread_id)。"""
        draft_id, thread_id, _ = self._ready_draft(env)
        env.start(draft_id)
        env.wait_status(draft_id, {"candidate_ready"})
        return draft_id, thread_id

    def _inject_draft_transition(self, env, behavior):
        """把草稿 CAS 替换为注入点：'conflict' 返回 None，'failure' 抛异常。

        返回原绑定方法（finally 中恢复撤销注入）。
        """
        original = env.planning_repo.transition_status

        def _injected(draft_id, actor_user_id, *, expected_status, target_status):
            if behavior == "conflict":
                return None  # 模拟草稿已被并发修改（CAS 未命中）
            raise RuntimeError("injected draft store failure")

        env.planning_repo.transition_status = _injected
        return original

    def _assert_candidate_intact(self, env, draft_id, thread_id):
        """断言候选零半成功残留：revision/指针/草稿全部停留在原态。"""
        plan = env.plan_repo.list_plans_by_thread(thread_id, "u1")[0]
        revision_id = plan.candidate_revision_id
        assert revision_id is not None
        assert env.plan_repo.get_revision(revision_id, "u1").status.value \
            == "candidate"
        assert env.planning_repo.get(draft_id, "u1").status.value \
            == "candidate_ready"
        return revision_id

    def test_candidate_response_carries_weather_attribution_and_source(self):
        """候选响应反例（B07-C12.1）：事实源坐标 source 与天气窗口归属
        经 API 透出，不丢失（前端与调用方可追溯地点/来源）。"""
        with _generation_env() as env:
            draft_id, _ = self._generate_candidate(env)
            r = env.candidate(draft_id)
            assert r.status_code == 200, r.text
            candidate = r.json()
            stop_location = candidate["days"][0]["items"][0]["location_ref"]
            assert stop_location["source"] == "heritage_db"
            assert candidate["weather"] == [{
                "date_start": "2026-09-21", "date_end": "2026-09-21",
                "summary": "以出行当日实际预报为准",
                "information_status": "needs_confirmation",
                "location_name": "安塞腰鼓", "admin_region": "陕西省延安市",
            }]

    def test_candidate_response_carries_transit_options(self):
        """候选响应反例（B07-C15）：出发段交通可达性（含不可达项）结构化
        透出，字段齐全；不可达项如实呈现（无时长 + 固定说明）。"""
        with _generation_env(planner=_FixedPlanner(with_transit=True)) as env:
            draft_id, _ = self._generate_candidate(env)
            r = env.candidate(draft_id)
            assert r.status_code == 200, r.text
            options = r.json()["transit_options"]
            assert options == [
                {
                    "transport_mode": "high_speed_rail", "reachable": True,
                    "estimated_minutes": 60,
                    "information_status": "estimated", "note": "",
                },
                {
                    "transport_mode": "public_transport", "reachable": False,
                    "estimated_minutes": None,
                    "information_status": "unavailable",
                    "note": "暂无可达公共交通方案",
                },
            ]

    def test_candidate_response_transit_options_absent_is_empty(self):
        """无交通维度候选（B07-C15 前形状）：响应空列表（向后兼容）。"""
        with _generation_env() as env:
            draft_id, _ = self._generate_candidate(env)
            r = env.candidate(draft_id)
            assert r.status_code == 200, r.text
            assert r.json()["transit_options"] == []

    def test_discard_draft_cas_conflict_leaves_no_half_state(self):
        """discard 第二阶段 CAS 未命中 → 409，revision/指针不得已变更，
        撤销注入后可重试成功（B07-C12.1 原子性）。"""
        with _generation_env() as env:
            draft_id, thread_id = self._generate_candidate(env)
            original = self._inject_draft_transition(env, "conflict")
            try:
                r = env.client.post(
                    f"/api/v1/planning/drafts/{draft_id}/candidate/discard",
                    headers=SessionIdentityProviderStub.headers("u1"),
                )
            finally:
                env.planning_repo.transition_status = original
            assert r.status_code == 409, r.text
            assert r.json()["code"] == "PLANNING_DRAFT_CONFLICT"
            revision_id = self._assert_candidate_intact(env, draft_id, thread_id)
            # 撤销注入后重试：整体成功
            r = env.client.post(
                f"/api/v1/planning/drafts/{draft_id}/candidate/discard",
                headers=SessionIdentityProviderStub.headers("u1"),
            )
            assert r.status_code == 200, r.text
            assert env.plan_repo.get_revision(revision_id, "u1").status.value \
                == "discarded"
            assert env.plan_repo.list_plans_by_thread(thread_id, "u1")[0] \
                .candidate_revision_id is None
            assert env.planning_repo.get(draft_id, "u1").status.value == "ready"

    def test_discard_draft_store_failure_leaves_no_half_state(self):
        """discard 第二阶段存储故障 → 请求失败（异常穿透至兜底 500，
        TestClient 下如实 re-raise），revision/指针不得已变更，
        撤销注入后可重试成功（B07-C12.1 原子性）。"""
        with _generation_env() as env:
            draft_id, thread_id = self._generate_candidate(env)
            original = self._inject_draft_transition(env, "failure")
            try:
                with pytest.raises(RuntimeError):
                    env.client.post(
                        f"/api/v1/planning/drafts/{draft_id}/candidate/discard",
                        headers=SessionIdentityProviderStub.headers("u1"),
                    )
            finally:
                env.planning_repo.transition_status = original
            revision_id = self._assert_candidate_intact(env, draft_id, thread_id)
            r = env.client.post(
                f"/api/v1/planning/drafts/{draft_id}/candidate/discard",
                headers=SessionIdentityProviderStub.headers("u1"),
            )
            assert r.status_code == 200, r.text
            assert env.plan_repo.get_revision(revision_id, "u1").status.value \
                == "discarded"
            assert env.plan_repo.list_plans_by_thread(thread_id, "u1")[0] \
                .candidate_revision_id is None

    def test_other_user_candidate_403(self):
        with _generation_env() as env:
            draft_id, _, _ = self._ready_draft(env)
            assert env.candidate(draft_id, user_id="u2").status_code == 403

    def test_failure_marks_failed_then_retry(self):
        """R1：start 端点退役——runner 直调的失败同步抛出（Run 受理语义
        由对话 Run 生命周期承载）；草稿仍如实落 failed 且可显式重试。"""
        with _generation_env(planner=_FixedPlanner(fail=True)) as env:
            draft_id, _, _ = self._ready_draft(env)
            with pytest.raises(Exception):
                env.start(draft_id)
            env.wait_status(draft_id, {"failed"})
            assert env.candidate(draft_id).status_code == 404
            # 失败后重试（FAILED 显式入口）：解除失败注入再 start
            env.planner.fail = False
            env.start(draft_id)
            env.wait_status(draft_id, {"candidate_ready"})

# ── B07-C13 候选动作反例（T5-T14 验收门） ────────────────────────────────

def _ready_draft_in(env):
    thread_id = _create_thread(env.client)
    created = _create_draft(env.client, thread_id, selected=["heritage-1"])
    final = _fill_required(env.client, created["draft_id"])
    return created["draft_id"], thread_id, final


def _generate_candidate_in(env, *, expect_status="candidate_ready"):
    """生成候选并返回 (draft_id, thread_id)。

    正式规格 §90：未通过路线质量门的生成**不会**进入 ``candidate_ready``
    （草稿停在可恢复的 ``ready``）。需要等待该态的用例显式传
    ``expect_status="ready"``。
    """
    draft_id, thread_id, _ = _ready_draft_in(env)
    env.start(draft_id)
    env.wait_status(draft_id, {expect_status})
    return draft_id, thread_id


def _candidate_action(env, draft_id, action, *, user_id="u1", json_body=None):
    return env.client.post(
        f"/api/v1/planning/drafts/{draft_id}/candidate/{action}",
        headers=SessionIdentityProviderStub.headers(user_id),
        json=json_body,
    )


def _patch_travel_mode(env, draft_id, expected_version):
    return env.client.patch(
        f"/api/v1/planning/drafts/{draft_id}",
        headers=SessionIdentityProviderStub.headers("u1"),
        json={"expected_version": expected_version, "set_fields": [
            {"field": "travel_mode", "value": "charter",
             "source": "choice_card"},
        ]},
    )


def _run_barrier(actions):
    """两动作线程同时起跑（barrier），返回动作结果列表。"""
    barrier = threading.Barrier(len(actions))
    outcomes = [None] * len(actions)

    def _run(index, action):
        barrier.wait()
        try:
            action()
            outcomes[index] = "ok"
        except HarnessRuntimeError as error:
            outcomes[index] = error.code

    threads = [
        threading.Thread(target=_run, args=(i, action))
        for i, action in enumerate(actions)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return outcomes


class TestC13CandidateActionCounterexamples:
    """反例清单 T5-T14（API 层；批次文档 §4 主反例验收门）。"""

# ── 能力缺席 / 身份后门 ──────────────────────────────────────────────────

class TestCapabilityAndIdentityBoundaries:
    def test_missing_planning_repo_503(self):
        app, _, _provider = _build_app(with_planning_repo=False)
        with TestClient(app) as client:
            r = client.get("/api/v1/planning/bootstrap",
                           headers=SessionIdentityProviderStub.cookie("u1"))
            assert r.status_code == 503
            assert r.json()["code"] == "PLANNING_CAPABILITY_UNAVAILABLE"

    def test_missing_favorites_provider_503(self):
        app, _, _provider = _build_app(with_favorites_provider=False)
        with TestClient(app) as client:
            r = client.get("/api/v1/planning/bootstrap",
                           headers=SessionIdentityProviderStub.cookie("u1"))
            assert r.status_code == 503
            assert r.json()["code"] == "PLANNING_CAPABILITY_UNAVAILABLE"

    def test_actor_header_backdoor_rejected_422(self, env):
        """``X-Actor-User-Id`` 在规划端点同样被拒绝（无 header 身份后门）。"""
        client, _ = env
        r = client.get(
            "/api/v1/planning/bootstrap",
            headers={**SessionIdentityProviderStub.cookie("u1"),
                     "X-Actor-User-Id": "u2"},
        )
        assert r.status_code == 422


# ── B07-C16：活动 Run 发现 + 候选裁决审计 ────────────────────────────────

class _SlowModel:
    """慢模型替身：延迟完成以制造可观察的活动 Run 窗口。"""

    def __init__(self, delay: float = 0.4):
        self._delay = delay

    async def step(self, request):
        await asyncio.sleep(self._delay)
        return ModelResponse(done=True, token_usage=1)


class TestActiveRunEndpoint:
    """GET /threads/{thread_id}/runs/active（B07-C16 D-3 刷新恢复基础）。"""

    def _start_run(self, client, thread_id, user_id="u1"):
        r = client.post(
            f"/api/v1/threads/{thread_id}/runs",
            headers=SessionIdentityProviderStub.headers(user_id),
            json={"user_input": "帮我规划行程"},
        )
        assert r.status_code in (200, 201), r.text
        return r.json()

    def test_reports_active_run_then_none_after_terminal(self):
        app, model, _ = _build_app(model=_SlowModel(0.4))
        with TestClient(app) as client:
            thread_id = _create_thread(client)
            payload = self._start_run(client, thread_id)
            run_id = payload["run_id"]
            r = client.get(
                f"/api/v1/threads/{thread_id}/runs/active",
                headers=SessionIdentityProviderStub.headers("u1"),
            )
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["run"] is not None
            assert body["run"]["run_id"] == run_id
            assert body["run"]["status"] in ("queued", "running")
            # 等 Run 终结后：无活动 Run
            deadline = time.time() + 3
            while time.time() < deadline:
                snap = client.get(
                    f"/api/v1/runs/{run_id}",
                    headers=SessionIdentityProviderStub.headers("u1"),
                ).json()
                if snap["status"] in ("completed", "failed", "cancelled"):
                    break
                time.sleep(0.05)
            r = client.get(
                f"/api/v1/threads/{thread_id}/runs/active",
                headers=SessionIdentityProviderStub.headers("u1"),
            )
            assert r.status_code == 200, r.text
            assert r.json()["run"] is None

    def test_unknown_thread_is_404(self):
        app, _, _ = _build_app()
        with TestClient(app) as client:
            r = client.get(
                f"/api/v1/threads/{uuid.uuid4()}/runs/active",
                headers=SessionIdentityProviderStub.headers("u1"),
            )
            assert r.status_code == 404, r.text

    def test_other_user_is_403(self):
        app, _, _ = _build_app()
        with TestClient(app) as client:
            thread_id = _create_thread(client, user_id="u1")
            r = client.get(
                f"/api/v1/threads/{thread_id}/runs/active",
                headers=SessionIdentityProviderStub.headers("u2"),
            )
            assert r.status_code == 403, r.text


class TestCandidateAuditTrail:
    """accept/finalize/discard 裁决审计（B07-C16 D-5：C13 D-3 承接）。

    审计记录 append-only；仅成功动作产生记录（失败动作零记录，不伪造
    审计事实）；字段含动作、actor、draft、revision、plan、version 与结果。
    """

    def _audit(self, env):
        return env.client.app.state.deps.candidate_audit.records()

        def test_discard_leaves_one_record(self):
            """R1：accept/finalize 端点退役——审计覆盖收敛到 discard 动作。"""
            with _generation_env() as env:
                draft_id, thread_id = _generate_candidate_in(env)
                r = _candidate_action(env, draft_id, "discard")
                assert r.status_code == 200, r.text
                records = self._audit(env)
                assert len(records) == 1
                assert records[0]["action"] == "discard"
                assert records[0]["actor_user_id"] == "u1"
                assert records[0]["draft_id"] == draft_id
                assert records[0]["result"] == "ok"
                # 已废弃再 discard：409 且零新增
                before = len(self._audit(env))
                r = _candidate_action(env, draft_id, "discard")
                assert r.status_code == 409, r.text
                assert len(self._audit(env)) == before

    def test_failed_action_leaves_no_record(self):
        with _generation_env() as env:
            draft_id, thread_id = _generate_candidate_in(env)
            # 候选期 reject 场景：对不存在的 draft 走 discard → 404
            r = _candidate_action(env, str(uuid.uuid4()), "discard")
            assert r.status_code == 404, r.text
            assert self._audit(env) == []
            # R1：accept/finalize 端点退役 → 404 且零记录
            r2 = _candidate_action(env, draft_id, "finalize")
            assert r2.status_code == 404, r2.text
            assert self._audit(env) == []

# -*- coding: utf-8 -*-
"""规划草稿 API 全链路契约测试（B07-C10；canonical ``/api/v1/planning``）。

以显式注入构建 app（与既有 API 测试同一身份替身/harness 替身），追加：

- ``InMemoryPlanningDraftStore``：镜像 MySQL owner store 的错误语义
  （404/403/409）的内存替身；
- ``FakeFavoritesProvider``：按请求 session cookie 返回该用户收藏
  allow-list 投影（与身份替身同构），可注入失败/串号场景。

覆盖：bootstrap（认证/空收藏/失败 fail-closed/不创建草稿）、create-or-get
幂等（201/200）、手动勾选逐项验证（伪造 ID/不属于本人）、owner 隔离
（跨用户 403/404）、受控字段更新（未知字段/非法枚举/int 范围/default
来源拒绝/空请求）、乐观并发 409、勾选全量替换与快照重建、set_fields-only
不触发收藏读取（provider 失败仍可用）、start gate（未就绪 422 稳定缺失
项/生成能力未装配 503 fail-closed）、生成全链路（start→GENERATING→候选
读取→confirm/discard→幂等/THREAD_BUSY/失败重试）、能力缺席 503、
``X-Actor-User-Id`` 无后门。
"""

import asyncio
import dataclasses
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from Agent.api_v1 import CanonicalDeps, create_app
from Agent.api_v1.favorites import UserFavoritesSnapshot
from Agent.orchestration.travel_candidate_actions import InMemoryCandidateTransitions
from Agent.orchestration.travel_generation import TravelGenerationRunner
from Agent.core.contracts import (
    ErrorCode,
    HarnessDependencies,
    InMemoryRuntimeEventStore,
    RunStatus,
    for_testing,
    new_run_id,
    utc_now,
)
from Agent.domain import InMemoryArtifactService, InMemoryPlanRepository
from Agent.domain.candidates.candidate_audit import InMemoryCandidateAuditStore
from Agent.domain.planning_draft.planning import (
    PlanningDraft,
    PlanningDraftStatus,
    PlanningRequirements,
    UserFavoriteEntry,
    validate_status_transition,
)
from Agent.domain.itinerary.travel_planning import (
    CapabilityState,
    CapabilityStatus,
    CandidateItinerary,
    InformationStatus,
    ItineraryDay,
    ItineraryLeg,
    ItineraryPendingItem,
    ItineraryStop,
    LocationPrecision,
    LocationRef,
    LocationResolution,
    LocationSource,
    TransitOption,
    WeatherWindow,
    items_from_stops_and_blocks,
)
from Agent.runtime import (
    RUN_KIND_GENERATION,
    HarnessRuntimeError,
    InMemoryHeritageHarness,
    ModelResponse,
    PersistedRun,
    RunHandle,
    RunSnapshot,
    StaticToolCatalog,
    ToolExecutor,
    default_context_assembler,
    default_transcript_resolver,
)
from Agent.threads import (
    InMemoryThreadRepository,
    InMemoryTranscriptRepository,
    MemoryRecoveryStore,
)
from _identity_stub import SessionIdentityProviderStub


# ── 替身 ─────────────────────────────────────────────────────────────────

class InMemoryPlanningDraftStore:
    """镜像 ``MySqlPlanningDraftStore`` 错误语义的内存替身（测试专用）。

    ``transition_status`` 在锁内变更（与候选协调器的联合锁原子域配合，
    B07-C12.1）；``lock`` 是联合锁前提。
    """

    def __init__(self):
        # RLock：协调器联合锁域内（同线程）重入 transition_status 的锁安全。
        self._lock = threading.RLock()
        self._by_id = {}
        self._by_thread = {}

    @property
    def lock(self):
        return self._lock

    def create_or_get(self, draft, actor_user_id):
        existing = self._by_thread.get(draft.thread_id)
        if existing is not None:
            if existing.actor_user_id != actor_user_id:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.THREAD_FORBIDDEN, message="无权访问该规划草稿",
                )
            return existing, False
        self._by_id[draft.draft_id] = draft
        self._by_thread[draft.thread_id] = draft
        return draft, True

    def get(self, draft_id, actor_user_id):
        draft = self._by_id.get(draft_id)
        if draft is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.PLANNING_DRAFT_NOT_FOUND,
                message=f"规划草稿不存在: {draft_id}",
            )
        if draft.actor_user_id != actor_user_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN, message="无权访问该规划草稿",
            )
        return draft

    def get_by_thread(self, thread_id, actor_user_id):
        draft = self._by_thread.get(thread_id)
        if draft is None:
            return None
        if draft.actor_user_id != actor_user_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN, message="无权访问该规划草稿",
            )
        return draft

    def list_by_actor(self, actor_user_id):
        drafts = [d for d in self._by_id.values()
                  if d.actor_user_id == actor_user_id]
        return sorted(drafts, key=lambda d: d.updated_at, reverse=True)

    def update(self, draft, *, expected_version):
        current = self._by_id.get(draft.draft_id)
        if current is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.PLANNING_DRAFT_NOT_FOUND,
                message=f"规划草稿不存在: {draft.draft_id}",
            )
        if current.actor_user_id != draft.actor_user_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN, message="无权访问该规划草稿",
            )
        if current.version != expected_version:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.PLANNING_DRAFT_CONFLICT,
                message="规划草稿已被更新，请刷新后重试",
            )
        self._by_id[draft.draft_id] = draft
        self._by_thread[draft.thread_id] = draft
        return draft

    def transition_status(self, draft_id, actor_user_id, *,
                          expected_status, target_status):
        """CAS 状态推进（镜像 ``MySqlPlanningDraftStore``；B07-C13：状态
        推进递增 version——字段更新与状态推进共用乐观并发凭据）。"""
        with self._lock:
            current = self._by_id.get(draft_id)
            if current is None:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLANNING_DRAFT_NOT_FOUND,
                    message=f"规划草稿不存在: {draft_id}",
                )
            if current.actor_user_id != actor_user_id:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.THREAD_FORBIDDEN, message="无权访问该规划草稿",
                )
            if current.status is not expected_status:
                return None
            validate_status_transition(expected_status, target_status)
            advanced = PlanningDraft(
                draft_id=current.draft_id, thread_id=current.thread_id,
                actor_user_id=current.actor_user_id, status=target_status,
                requirements=current.requirements,
                manual_preferences=current.manual_preferences,
                favorite_preferences=current.favorite_preferences,
                version=current.version + 1, created_at=current.created_at,
                updated_at=utc_now().isoformat(),
            )
            self._by_id[draft_id] = advanced
            self._by_thread[advanced.thread_id] = advanced
            return advanced


class FakeFavoritesProvider:
    """按请求 session cookie 返回该用户收藏（与身份替身 sid-<user> 同构）。

    ``fail=True`` 一律抛上游不可用；``fail_on_call=N`` 从第 N 次调用起失败
    （用于验证 set_fields-only 路径完全不触发收藏读取）；``mismatch_user``
    使 bridge ``user_id`` 与 actor 不符（交叉断言场景）。
    """

    def __init__(self, favorites_by_user=None, *, fail=False,
                 fail_on_call=None, mismatch_user=None):
        self._favorites = favorites_by_user or {}
        self._fail = fail
        self._fail_on_call = fail_on_call
        self._mismatch_user = mismatch_user
        self.calls = 0

    async def get_user_favorites(self, request):
        self.calls += 1
        if self._fail or (
            self._fail_on_call is not None and self.calls >= self._fail_on_call
        ):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.AUTH_PROVIDER_UNAVAILABLE,
                message="收藏读取失败，请稍后重试", retryable=True,
            )
        cookie = request.headers.get("cookie", "")
        user_id = None
        for part in cookie.split(";"):
            part = part.strip()
            if part.startswith("sessionid=sid-"):
                user_id = part[len("sessionid=sid-"):]
                break
        entries = tuple(self._favorites.get(user_id, []))
        return UserFavoritesSnapshot(
            user_id=self._mismatch_user if self._mismatch_user else user_id,
            entries=entries,
        )


def _entry(heritage_id, name):
    return UserFavoriteEntry(
        heritage_id=heritage_id, name=name, category="传统戏剧",
        region="陕西", image_ref=f"/media/{heritage_id}.jpg", is_public=True,
    )


_DEFAULT_FAVORITES = {
    "u1": [_entry("heritage-1", "陕西皮影戏"), _entry("heritage-2", "凤翔泥塑")],
    "u2": [_entry("heritage-7", "华县皮影")],
    "owner": [],
    "u_new": [],
}


class _GenerationHarnessStub:
    """harness seam 生成能力替身（API 接线测试专用）。

    以真实 ``TravelGenerationRunner`` 驱动生成（草稿 CAS/Plan/Revision 写入
    全部走注入的真实 store），Run 侧仅保留最小记录与后台执行——Run 生命
    周期契约（Thread 守卫/租约/取消/事件/Transcript）由 contract 测试锁定，
    本替身不重复。其余 harness 能力委托内层 ``InMemoryHeritageHarness``。
    """

    def __init__(self, inner, *, runner, busy_thread=None, defer_event=None):
        self._inner = inner
        self._runner = runner
        self._busy_thread = busy_thread
        # B07-C13 T8 构造：受理 Run 但延迟执行——在 start 校验与 runner
        # 入口之间留出确定性竞态窗口（并发用户动作抢先）。
        self._defer_event = defer_event
        self.runs = {}

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def _drive_deferred(self, run_id, record, command, loop):
        self._defer_event.wait()
        loop.call_soon_threadsafe(self._spawn_drive, run_id, record, command)

    def _spawn_drive(self, run_id, record, command):
        async def _drive():
            try:
                await self._runner(
                    run_id=run_id, thread_id=record.thread_id,
                    actor_user_id=record.user_id,
                    emit=lambda message, payload=None: None,
                    is_cancelled=lambda: False,
                    # B07-C13：start 校验时刻的草稿状态快照透传 runner
                    # （入口快照 CAS 语义与生产一致）。
                    expected_entry_status=command.expected_entry_status,
                )
            except asyncio.CancelledError:
                self.runs[run_id] = _settled(record, RunStatus.CANCELLED)
                raise
            except Exception:
                self.runs[run_id] = _settled(record, RunStatus.FAILED)
            else:
                self.runs[run_id] = _settled(record, RunStatus.COMPLETED)

        asyncio.create_task(_drive())

    async def find_active_run(self, thread_id):
        # 活动 Run 发现（B07-C16）：替身的 runs 不在内层 harness 里，
        # 覆写而非委托（与 find_generation_run 同理）。
        latest = None
        for record in self.runs.values():
            if record.thread_id != thread_id:
                continue
            if record.status in (RunStatus.QUEUED, RunStatus.RUNNING,
                                 RunStatus.WAITING_FOR_USER):
                if latest is None or record.created_at >= latest.created_at:
                    latest = record
        if latest is None:
            return None
        return RunSnapshot(
            run_id=latest.run_id, thread_id=latest.thread_id,
            status=latest.status, created_at=latest.created_at,
            updated_at=latest.updated_at, run_kind=latest.run_kind,
        )


def _settled(record, status):
    return PersistedRun(
        run_id=record.run_id, thread_id=record.thread_id,
        user_id=record.user_id, status=status,
        created_at=record.created_at, updated_at=utc_now().isoformat(),
        run_kind=record.run_kind,
    )


def _build_app(*, favorites_by_user=None, fail_provider=False,
               fail_on_call=None, mismatch_user=None, with_planning_repo=True,
               with_favorites_provider=True, model=None, planning_repo=None,
               plan_repo=None, generation_runner=None, busy_thread=None,
               defer_event=None):
    trepo = InMemoryThreadRepository()
    tr = InMemoryTranscriptRepository()
    rs = MemoryRecoveryStore()
    deps_h = HarnessDependencies(
        limits=for_testing(), event_store=InMemoryRuntimeEventStore(),
        tool_catalog=StaticToolCatalog(),
        context_assembler=default_context_assembler(
            transcript_resolver=default_transcript_resolver(
                thread_repo=trepo, transcript_repo=tr,
            )
        ),
        model_factory=None,
        checkpoint_provider=rs._provider,
    )
    model = model or _CountingModel()
    harness = InMemoryHeritageHarness(
        deps=deps_h, thread_repo=trepo, transcript_repo=tr,
        recovery_store=rs, model=model,
        executor=ToolExecutor([], default_timeout_seconds=10),
    )
    if generation_runner is not None:
        harness = _GenerationHarnessStub(
            harness, runner=generation_runner, busy_thread=busy_thread,
            defer_event=defer_event,
        )
    plan_repo = plan_repo if plan_repo is not None else InMemoryPlanRepository()
    stub = SessionIdentityProviderStub()
    for user_id in ("u1", "u2", "owner", "intruder", "u_new"):
        stub.add_user(user_id)
    provider = None
    if with_favorites_provider:
        provider = FakeFavoritesProvider(
            favorites_by_user if favorites_by_user is not None
            else _DEFAULT_FAVORITES,
            fail=fail_provider, fail_on_call=fail_on_call,
            mismatch_user=mismatch_user,
        )
    if not with_planning_repo:
        planning_repo = None
    elif planning_repo is None:
        planning_repo = InMemoryPlanningDraftStore()
    deps = CanonicalDeps(
        harness=harness, thread_repo=trepo, transcript_repo=tr,
        plan_repo=plan_repo, artifact_service=InMemoryArtifactService(plan_repo),
        identity_provider=stub,
        planning_repo=planning_repo,
        favorites_provider=provider,
        candidate_audit=InMemoryCandidateAuditStore(),
    )
    return create_app(deps), model, provider


class _CountingModel:
    """计数模型替身：start gate 绝不触发任何模型调用。"""

    def __init__(self):
        self.step_calls = 0

    async def step(self, request):
        self.step_calls += 1
        return ModelResponse(done=True, token_usage=1)


@pytest.fixture
def env():
    app, model, _provider = _build_app()
    with TestClient(app) as client:
        yield client, model


def _create_thread(client, user_id="u1"):
    r = client.post("/api/v1/threads",
                    headers=SessionIdentityProviderStub.headers(user_id))
    assert r.status_code == 201, r.text
    return r.json()["thread_id"]


def _create_draft(client, thread_id, user_id="u1", selected=None):
    r = client.post(
        "/api/v1/planning/drafts",
        headers=SessionIdentityProviderStub.headers(user_id),
        json={"thread_id": thread_id,
              "selected_heritage_ids": selected or []},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _fill_required(client, draft_id, user_id="u1", version=None):
    """把当前 readiness gate 要求填齐（返回最终响应）。"""
    fields = [
        {"field": "departure_location", "value": "西安市区", "source": "user_input"},
        {"field": "travel_days", "value": 3, "source": "user_input"},
        {"field": "travel_mode", "value": "self_driving", "source": "choice_card"},
        {"field": "companion_group", "value": "family", "source": "choice_card"},
        {"field": "budget_tier", "value": "standard", "source": "choice_card"},
        {"field": "companion_count", "value": 2, "source": "user_input"},
        {"field": "budget_range", "value": "10000-20000元", "source": "user_input"},
    ]
    response = None
    for index, item in enumerate(fields):
        r = client.patch(
            f"/api/v1/planning/drafts/{draft_id}",
            headers=SessionIdentityProviderStub.headers(user_id),
            json={"set_fields": [item]},
        )
        assert r.status_code == 200, r.text
        response = r.json()
        assert response["version"] == (version or 1) + index + 1
    return response


# ── bootstrap ────────────────────────────────────────────────────────────

class TestPlanningBootstrap:
    def test_requires_auth(self, env):
        client, _ = env
        r = client.get("/api/v1/planning/bootstrap")
        assert r.status_code == 401

    def test_returns_favorites_and_empty_drafts(self, env):
        client, _ = env
        r = client.get("/api/v1/planning/bootstrap",
                       headers=SessionIdentityProviderStub.cookie("u1"))
        assert r.status_code == 200, r.text
        payload = r.json()
        assert [f["heritage_id"] for f in payload["favorites"]] == [
            "heritage-1", "heritage-2"
        ]
        assert payload["favorites"][0].keys() >= {
            "heritage_id", "name", "category", "region", "image_ref",
        }
        assert payload["drafts"] == []

    def test_empty_favorites_is_normal(self, env):
        client, _ = env
        r = client.get("/api/v1/planning/bootstrap",
                       headers=SessionIdentityProviderStub.cookie("owner"))
        assert r.status_code == 200
        assert r.json()["favorites"] == []

    def test_lists_existing_drafts_most_recent_first(self, env):
        client, _ = env
        thread_a = _create_thread(client)
        _create_draft(client, thread_a)
        thread_b = _create_thread(client)
        _create_draft(client, thread_b)
        r = client.get("/api/v1/planning/bootstrap",
                       headers=SessionIdentityProviderStub.cookie("u1"))
        drafts = r.json()["drafts"]
        assert len(drafts) == 2
        assert {d["thread_id"] for d in drafts} == {thread_a, thread_b}

    def test_provider_failure_fail_closed_503(self):
        app, _, _provider = _build_app(fail_provider=True)
        with TestClient(app) as client:
            r = client.get("/api/v1/planning/bootstrap",
                           headers=SessionIdentityProviderStub.cookie("u1"))
            assert r.status_code == 503
            assert r.json()["code"] == "AUTH_PROVIDER_UNAVAILABLE"

    def test_user_id_mismatch_fail_closed_503(self):
        """bridge user_id 与 actor 交叉断言失败 → 503（不伪造收藏）。"""
        app, _, _provider = _build_app(mismatch_user="999")
        with TestClient(app) as client:
            r = client.get("/api/v1/planning/bootstrap",
                           headers=SessionIdentityProviderStub.cookie("u1"))
            assert r.status_code == 503

    def test_bootstrap_creates_nothing(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        before = client.get(
            "/api/v1/threads",
            headers=SessionIdentityProviderStub.cookie("u1"),
        ).json()
        client.get("/api/v1/planning/bootstrap",
                   headers=SessionIdentityProviderStub.cookie("u1"))
        after = client.get(
            "/api/v1/threads",
            headers=SessionIdentityProviderStub.cookie("u1"),
        ).json()
        assert before == after  # 不创建 Thread/Run/草稿


# ── 创建草稿（幂等 create-or-get） ───────────────────────────────────────

class TestCreateDraft:
    def test_create_201_collecting_v1_with_default_date(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        payload = _create_draft(client, thread_id)
        assert payload["status"] == "collecting"
        assert payload["version"] == 1
        plan_date = payload["requirements"]["plan_date"]
        assert plan_date["source"] == "default"
        tomorrow = (date.today() + timedelta(days=1)).isoformat()
        assert plan_date["value"] == tomorrow
        assert payload["readiness"]["ready"] is False

    def test_manual_and_rest_snapshot(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        payload = _create_draft(
            client, thread_id, selected=["heritage-2", "heritage-1"]
        )
        manual = payload["manual_preferences"]
        rest = payload["favorite_preferences"]
        # manual = 提交序；favorites = 其余收藏 heritage_id 升序。
        assert [(p["heritage_id"], p["priority"], p["position"])
                for p in manual] == [
            ("heritage-2", "manual", 0), ("heritage-1", "manual", 1),
        ]
        assert rest == []
        assert payload["readiness"]["has_preference_source"] is True

    def test_unselected_favorites_enter_favorites_priority(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        payload = _create_draft(client, thread_id, selected=["heritage-2"])
        assert [p["heritage_id"] for p in payload["favorite_preferences"]] == [
            "heritage-1"
        ]
        assert payload["favorite_preferences"][0]["priority"] == "favorites"

    def test_idempotent_same_thread_returns_200_same_draft(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        first = _create_draft(client, thread_id)
        r = client.post(
            "/api/v1/planning/drafts",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"thread_id": thread_id, "selected_heritage_ids": []},
        )
        assert r.status_code == 200, r.text  # 幂等恢复，不再是 201
        assert r.json()["draft_id"] == first["draft_id"]
        assert r.json()["version"] == first["version"]

    def test_forged_selection_rejected_422(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        r = client.post(
            "/api/v1/planning/drafts",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"thread_id": thread_id,
                  "selected_heritage_ids": ["heritage-999"]},
        )
        assert r.status_code == 422
        assert "所选项目不在当前用户收藏中" in r.json()["message"]

    def test_bad_heritage_id_format_rejected_422(self, env):
        """格式非法在 schema 层即拒绝（domain 层同一词表文案由 contract
        测试锁定；API 层验证 fail-closed 422）。"""
        client, _ = env
        thread_id = _create_thread(client)
        r = client.post(
            "/api/v1/planning/drafts",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"thread_id": thread_id,
                  "selected_heritage_ids": ["heritage-0"]},
        )
        assert r.status_code == 422
        assert r.json()["code"] == "VALIDATION_ERROR"

    def test_selection_from_other_user_rejected_422(self, env):
        """勾选必须是当前用户自己的收藏（不信任客户端任意 heritage ID）。"""
        client, _ = env
        thread_id = _create_thread(client, "u2")
        r = client.post(
            "/api/v1/planning/drafts",
            headers=SessionIdentityProviderStub.headers("u2"),
            json={"thread_id": thread_id,
                  "selected_heritage_ids": ["heritage-1"]},  # u1 的收藏
        )
        assert r.status_code == 422

    def test_other_users_thread_rejected_403(self, env):
        client, _ = env
        thread_id = _create_thread(client, "u1")
        r = client.post(
            "/api/v1/planning/drafts",
            headers=SessionIdentityProviderStub.headers("u2"),
            json={"thread_id": thread_id, "selected_heritage_ids": []},
        )
        assert r.status_code == 403

    def test_unknown_thread_rejected(self, env):
        client, _ = env
        r = client.post(
            "/api/v1/planning/drafts",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"thread_id": str(uuid.uuid4()), "selected_heritage_ids": []},
        )
        assert r.status_code in (403, 404)

    def test_bad_thread_id_format_422(self, env):
        client, _ = env
        r = client.post(
            "/api/v1/planning/drafts",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"thread_id": "not-a-uuid", "selected_heritage_ids": []},
        )
        assert r.status_code == 422

    def test_provider_failure_fail_closed_503(self):
        app, _, _provider = _build_app(fail_provider=True)
        with TestClient(app) as client:
            thread_id = _create_thread(client)
            r = client.post(
                "/api/v1/planning/drafts",
                headers=SessionIdentityProviderStub.headers("u1"),
                json={"thread_id": thread_id, "selected_heritage_ids": []},
            )
            assert r.status_code == 503


# ── 读取草稿 ─────────────────────────────────────────────────────────────

class TestGetDraft:
    def test_owner_read_returns_snapshot_and_cards(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id, selected=["heritage-1"])
        r = client.get(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.cookie("u1"),
        )
        assert r.status_code == 200, r.text
        payload = r.json()
        assert [p["heritage_id"] for p in payload["manual_preferences"]] == [
            "heritage-1"
        ]
        assert [p["heritage_id"] for p in payload["favorite_preferences"]] == [
            "heritage-2"
        ]
        card_ids = [c["card_id"] for c in payload["choice_cards"]]
        # The current UI asks one focused question at a time; the first
        # missing requirement is departure location, not a full form.
        assert "card_departure_location" in card_ids
        assert "card_favorites" in card_ids

    def test_other_user_forbidden_403(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.get(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.cookie("u2"),
        )
        assert r.status_code == 403
        assert r.json()["code"] == "THREAD_FORBIDDEN"

    def test_unknown_draft_404(self, env):
        client, _ = env
        r = client.get(
            f"/api/v1/planning/drafts/{uuid.uuid4()}",
            headers=SessionIdentityProviderStub.cookie("u1"),
        )
        assert r.status_code == 404
        assert r.json()["code"] == "PLANNING_DRAFT_NOT_FOUND"

    def test_invalid_draft_id_422(self, env):
        client, _ = env
        r = client.get(
            "/api/v1/planning/drafts/not-a-uuid",
            headers=SessionIdentityProviderStub.cookie("u1"),
        )
        assert r.status_code == 422


# ── 受控条件更新 ─────────────────────────────────────────────────────────

class TestPatchDraft:
    def test_enum_update_returns_fresh_readiness(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"set_fields": [
                {"field": "travel_mode", "value": "charter",
                 "source": "choice_card"},
            ]},
        )
        assert r.status_code == 200, r.text
        payload = r.json()
        assert payload["version"] == 2
        assert payload["requirements"]["travel_mode"] == {
            "value": "charter", "source": "choice_card",
        }
        assert "出行方式" in "".join(payload["readiness"]["summary_lines"])
        assert "card_travel_mode" not in [
            c["card_id"] for c in payload["choice_cards"]
        ]

    def test_unknown_field_422(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"set_fields": [
                {"field": "destination", "value": "西安", "source": "user_input"},
            ]},
        )
        assert r.status_code == 422

    def test_invalid_enum_422(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"set_fields": [
                {"field": "budget_tier", "value": "luxury",
                 "source": "choice_card"},
            ]},
        )
        assert r.status_code == 422

    def test_travel_days_out_of_range_422(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"set_fields": [
                {"field": "travel_days", "value": 16, "source": "user_input"},
            ]},
        )
        assert r.status_code == 422

    def test_travel_days_string_rejected_422(self, env):
        """前端须提交整数（服务端 int spec 不接受字符串）。"""
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"set_fields": [
                {"field": "travel_days", "value": "3", "source": "user_input"},
            ]},
        )
        assert r.status_code == 422

    def test_default_source_rejected_422(self, env):
        """``default`` 来源只能由服务端写入；客户端提交一律拒绝。"""
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"set_fields": [
                {"field": "plan_date", "value": "2026-10-01",
                 "source": "default"},
            ]},
        )
        assert r.status_code == 422

    def test_user_input_plan_date_allowed(self, env):
        """日期可被用户修改（覆盖默认值；来源如实记录 user_input）。"""
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"set_fields": [
                {"field": "plan_date", "value": "2026-10-01",
                 "source": "user_input"},
            ]},
        )
        assert r.status_code == 200
        assert r.json()["requirements"]["plan_date"] == {
            "value": "2026-10-01", "source": "user_input",
        }

    def test_empty_request_422(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={},
        )
        assert r.status_code == 422
        assert "请求未包含任何更新内容" in r.json()["message"]

    def test_expected_version_conflict_409(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"expected_version": 99, "set_fields": [
                {"field": "travel_mode", "value": "charter",
                 "source": "choice_card"},
            ]},
        )
        assert r.status_code == 409
        assert r.json()["code"] == "PLANNING_DRAFT_CONFLICT"

    def test_selection_full_replace_rebuilds_snapshot(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id, selected=["heritage-1"])
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"selected_heritage_ids": ["heritage-2"]},
        )
        assert r.status_code == 200, r.text
        payload = r.json()
        assert [p["heritage_id"] for p in payload["manual_preferences"]] == [
            "heritage-2"
        ]
        assert [p["heritage_id"] for p in payload["favorite_preferences"]] == [
            "heritage-1"
        ]

    def test_selection_with_forged_id_422(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"selected_heritage_ids": ["heritage-999"]},
        )
        assert r.status_code == 422

    def test_selection_from_other_user_422(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"selected_heritage_ids": ["heritage-7"]},  # u2 的收藏
        )
        assert r.status_code == 422

    def test_set_fields_only_skips_favorites_provider(self):
        """provider 从第 2 次调用起故障：纯字段更新不触发收藏读取仍成功。"""
        app, _, provider = _build_app(fail_on_call=2)
        with TestClient(app) as client:
            thread_id = _create_thread(client)
            created = _create_draft(client, thread_id)  # 第 1 次调用成功
            assert provider.calls == 1
            r = client.patch(
                f"/api/v1/planning/drafts/{created['draft_id']}",
                headers=SessionIdentityProviderStub.headers("u1"),
                json={"set_fields": [
                    {"field": "travel_mode", "value": "charter",
                     "source": "choice_card"},
                ]},
            )
            assert r.status_code == 200, r.text
            assert provider.calls == 1  # set_fields-only 未触发收藏读取

    def test_selection_update_with_provider_down_503(self):
        """勾选更新依赖实时收藏读取：provider 故障 → fail-closed 503。"""
        app, _, provider = _build_app(fail_on_call=2)
        with TestClient(app) as client:
            thread_id = _create_thread(client)
            created = _create_draft(client, thread_id)
            r = client.patch(
                f"/api/v1/planning/drafts/{created['draft_id']}",
                headers=SessionIdentityProviderStub.headers("u1"),
                json={"selected_heritage_ids": ["heritage-1"]},
            )
            assert r.status_code == 503
            assert provider.calls == 2

    def test_other_user_patch_403(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u2"),
            json={"set_fields": [
                {"field": "travel_mode", "value": "charter",
                 "source": "choice_card"},
            ]},
        )
        assert r.status_code == 403

    def test_unauthenticated_patch_401(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            json={"set_fields": [
                {"field": "travel_mode", "value": "charter",
                 "source": "choice_card"},
            ]},
        )
        assert r.status_code == 401


class TestSelectionClearingEndToEnd:
    """取消全部手动勾选（空数组全量替换）端到端（B07-C10.1 P0 修正）。

    缺陷回归背景：旧实现领域层以空序列真假值代替业务语义，提交
    ``selected_heritage_ids: []`` 后旧手动勾选被保留，且同一项目同时
    落入手动与其余收藏两层。
    """

    def _setup(self, client):
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id, selected=["heritage-1", "heritage-2"])
        return created

    def test_ready_selection_clear_refresh_allows_favorites_mode(self, env):
        client, _ = env
        created = self._setup(client)
        path = f"/api/v1/planning/drafts/{created['draft_id']}"
        headers = SessionIdentityProviderStub.headers("u1")
        fields = _fill_required(client, created["draft_id"])
        assert fields["readiness"]["ready"] is True
        cleared = client.patch(path, headers=headers, json={"selected_heritage_ids": []})
        assert cleared.status_code == 200
        refreshed = client.get(path, headers=headers).json()
        assert refreshed["readiness"] == cleared.json()["readiness"]
        assert refreshed["readiness"]["ready"] is True
        assert refreshed["readiness"]["missing_fields"] == []
        chosen = client.patch(path, headers=headers, json={"selected_heritage_ids": ["heritage-2"]})
        assert chosen.status_code == 200
        assert chosen.json()["readiness"]["ready"] is True

    def test_empty_list_clears_manual_and_restores_favorites_layer(self, env):
        client, _ = env
        created = self._setup(client)
        assert [p["heritage_id"] for p in created["manual_preferences"]] == [
            "heritage-1", "heritage-2",
        ]
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"expected_version": created["version"],
                  "selected_heritage_ids": []},
        )
        assert r.status_code == 200, r.text
        payload = r.json()
        assert payload["manual_preferences"] == []
        assert [p["heritage_id"] for p in payload["favorite_preferences"]] == [
            "heritage-1", "heritage-2",
        ]
        assert payload["version"] == created["version"] + 1

    def test_cleared_item_appears_in_exactly_one_layer(self, env):
        client, _ = env
        created = self._setup(client)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"selected_heritage_ids": []},
        )
        payload = r.json()
        manual_ids = [p["heritage_id"] for p in payload["manual_preferences"]]
        favorite_ids = [p["heritage_id"] for p in payload["favorite_preferences"]]
        assert not set(manual_ids) & set(favorite_ids)
        assert sorted(favorite_ids) == ["heritage-1", "heritage-2"]

    def test_reselect_after_clearing_restores_manual_priority(self, env):
        client, _ = env
        created = self._setup(client)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"selected_heritage_ids": []},
        )
        assert r.status_code == 200
        cleared = r.json()
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"expected_version": cleared["version"],
                  "selected_heritage_ids": ["heritage-2"]},
        )
        assert r.status_code == 200, r.text
        payload = r.json()
        assert [p["heritage_id"] for p in payload["manual_preferences"]] == ["heritage-2"]
        assert [p["heritage_id"] for p in payload["favorite_preferences"]] == ["heritage-1"]

    def test_get_after_clearing_reads_persisted_snapshot(self, env):
        """清空后刷新（GET）读到同一份快照（持久化一致性）。"""
        client, _ = env
        created = self._setup(client)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"selected_heritage_ids": []},
        )
        assert r.status_code == 200
        version = r.json()["version"]
        r = client.get(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
        )
        payload = r.json()
        assert payload["manual_preferences"] == []
        assert payload["version"] == version

    def test_set_fields_only_does_not_clear_selection(self, env):
        """API 默认值缺陷回归：仅更新字段时不得误清手动勾选。"""
        client, _ = env
        created = self._setup(client)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"set_fields": [
                {"field": "departure_location", "value": "西安",
                 "source": "user_input"},
            ]},
        )
        assert r.status_code == 200, r.text
        payload = r.json()
        assert [p["heritage_id"] for p in payload["manual_preferences"]] == [
            "heritage-1", "heritage-2",
        ]

    def test_forbidden_id_on_clear_path_422(self, env):
        client, _ = env
        created = self._setup(client)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"selected_heritage_ids": ["heritage-7"]},  # u2 的收藏
        )
        assert r.status_code == 422
# ── 生成全链路（真实 runner + 真实 store；Run seam 用替身） ──────────────

class _FixedPlanner:
    """确定性规划替身：返回固定单日行程；``fail``/``gate`` 控制失败与挂起；
    ``open_items`` 注入 requires_confirmation 待确认项（T9/T10 acknowledge 门）；
    ``with_transit`` 注入出发段交通可达性选项（B07-C15 响应透出反例）。"""

    def __init__(self, *, fail=False, gate=None, open_items=False,
                 with_transit=False, empty=False):
        self.fail = fail
        self.gate = gate  # threading.Event：未 set 时挂起（模拟进行中）
        self.open_items = open_items
        self.with_transit = with_transit
        self.empty = empty  # B07-C21：blocked 候选（无行程日）场景
        self.calls = []

    async def plan_itinerary(self, draft, *, origin, transport_mode,
                             itinerary_id, cancel_check, origin_pending,
                             origin_note=""):
        self.calls.append({"transport_mode": transport_mode,
                           "origin": origin.name})
        if self.gate is not None:
            while not self.gate.is_set():
                await asyncio.sleep(0.01)
        if self.fail:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.TOOL_ERROR, message="路线规划失败",
            )
        itinerary = _candidate_itinerary(draft, origin)
        if self.empty:
            # blocked 候选（B07-C21 空行程守卫场景）：无行程日 + 歧义待确认
            itinerary = dataclasses.replace(itinerary, days=(), pending_items=(
                ItineraryPendingItem(
                    kind="ambiguous_location",
                    reason="出发地存在多个候选位置，请进一步说明",
                    heritage_id="heritage-1", requires_confirmation=True,
                ),
            ))
            return itinerary
        if self.open_items:
            # CandidateItinerary 为冻结 dataclass：以 replace 注入待确认项
            itinerary = dataclasses.replace(itinerary, pending_items=(
                ItineraryPendingItem(
                    kind="ambiguous_location",
                    reason="出发地存在多个候选位置，请进一步说明",
                    heritage_id="heritage-1", requires_confirmation=True,
                ),
            ))
        if self.with_transit:
            itinerary = dataclasses.replace(itinerary, transit_options=(
                TransitOption(
                    transport_mode="high_speed_rail", reachable=True,
                    estimated_minutes=60,
                    information_status=InformationStatus.ESTIMATED,
                ),
                TransitOption(
                    transport_mode="public_transport", reachable=False,
                    information_status=InformationStatus.UNAVAILABLE,
                    note="暂无可达公共交通方案",
                ),
            ))
        return itinerary


class _ApiGeocoding:
    """出发地解析替身：AVAILABLE + 精确坐标（provider 来源）。"""

    def __init__(self):
        self.calls = []

    async def resolve_location(self, raw_text, *, admin_hint=None):
        self.calls.append(raw_text)
        return LocationResolution(
            capability=CapabilityStatus(
                state=CapabilityState.AVAILABLE, provider="fake_geocoding",
            ),
            location=LocationRef(
                raw_text=raw_text, name="西安市", longitude="108.94",
                latitude="34.34", precision=LocationPrecision.EXACT,
                source=LocationSource.PROVIDER,
            ),
        )


def _candidate_itinerary(draft, origin):
    stop_location = LocationRef(
        raw_text="安塞腰鼓", name="安塞腰鼓", longitude="109.32",
        latitude="36.86", precision=LocationPrecision.EXACT,
        source=LocationSource.HERITAGE_DB,
    )
    return CandidateItinerary(
        itinerary_id="itin-fixed", draft_id=draft.draft_id, origin=origin,
        days=(ItineraryDay(day_index=1, items=items_from_stops_and_blocks((ItineraryStop(
            heritage_id="heritage-1", location=stop_location,
            preference_priority="manual", visit_note="勾选项目优先安排",
        ),), (), id_seed="planning-api-day")),),
        legs=(ItineraryLeg(
            from_location=origin, to_location=stop_location,
            transport_mode="self_driving", distance_km=45.2,
            duration_minutes=60,
            information_status=InformationStatus.ESTIMATED,
            source="fake_route",
        ),),
        weather=(WeatherWindow(
            date_start="2026-09-21", date_end="2026-09-21",
            summary="以出行当日实际预报为准",
            information_status=InformationStatus.NEEDS_CONFIRMATION,
            location_name="安塞腰鼓", admin_region="陕西省延安市",
        ),),
        assumptions=("出行方式按草稿受控字段取值",),
    )


class _GenerationEnv:
    """生成链路环境：client + 真实 store 引用 + planner/stub 句柄。"""

    def __init__(self, client, model, planner, planning_repo, plan_repo,
                 harness, runner):
        self.client = client
        self.model = model
        self.planner = planner
        self.planning_repo = planning_repo
        self.plan_repo = plan_repo
        self.harness = harness
        self.runner = runner

    def start(self, draft_id, user_id="u1"):
        """R1：``POST /start`` 端点退役——候选产出经 runner 直调（与生产
        对话工具同一触发面、同一流水线）；保留方法名以最小化用例改动。"""
        draft = self.planning_repo.get(draft_id, user_id)
        asyncio.run(self.runner(
            run_id="test-run-" + draft_id[:8],
            thread_id=draft.thread_id, actor_user_id=user_id,
            emit=lambda *_args: None, is_cancelled=lambda: False,
            expected_entry_status=draft.status.value,
        ))

    def candidate(self, draft_id, user_id="u1"):
        return self.client.get(
            f"/api/v1/planning/drafts/{draft_id}/candidate",
            headers=SessionIdentityProviderStub.cookie(user_id),
        )

    def draft(self, draft_id, user_id="u1"):
        return self.client.get(
            f"/api/v1/planning/drafts/{draft_id}",
            headers=SessionIdentityProviderStub.cookie(user_id),
        )

    def wait_status(self, draft_id, statuses, timeout=5.0):
        deadline = time.monotonic() + timeout
        body = None
        while time.monotonic() < deadline:
            body = self.draft(draft_id).json()
            if body["status"] in statuses:
                return body
            time.sleep(0.02)
        raise AssertionError(
            f"草稿未在 {timeout}s 内进入 {statuses}，"
            f"当前 {body['status'] if body else '未知'}"
        )


@contextmanager
def _generation_env(*, planner=None, busy_thread=None, defer_event=None):
    planning_repo = InMemoryPlanningDraftStore()
    plan_repo = InMemoryPlanRepository()
    planner = planner if planner is not None else _FixedPlanner()
    runner = TravelGenerationRunner(
        planning_store=planning_repo, plan_store=plan_repo,
        planner=planner, geocoding=_ApiGeocoding(),
    )
    app, model, _provider = _build_app(
        planning_repo=planning_repo, plan_repo=plan_repo,
        generation_runner=runner, busy_thread=busy_thread,
        defer_event=defer_event,
    )
    with TestClient(app) as client:
        yield _GenerationEnv(
            client, model, planner, planning_repo, plan_repo,
            client.app.state.deps.harness, runner,
        )


class TestGenerationEndToEnd:
    """start→GENERATING→候选读取→confirm/discard（API + runner + 域全真实，
    仅 Run 生命周期 seam 用替身；Run 契约由 contract 测试锁定）。"""

    def _ready_draft(self, env):
        thread_id = _create_thread(env.client)
        created = _create_draft(env.client, thread_id, selected=["heritage-1"])
        final = _fill_required(env.client, created["draft_id"])
        return created["draft_id"], thread_id, final

    def test_candidate_before_generation_404(self):
        with _generation_env() as env:
            draft_id, _, _ = self._ready_draft(env)
            r = env.candidate(draft_id)
            assert r.status_code == 404
            body = r.json()
            assert body["code"] == "PLANNING_DRAFT_NOT_FOUND"
            assert "候选行程尚未生成" in body["message"]

    def test_discard_candidate_returns_ready(self):
        with _generation_env() as env:
            draft_id, thread_id, _ = self._ready_draft(env)
            env.start(draft_id)
            env.wait_status(draft_id, {"candidate_ready"})
            r = env.client.post(
                f"/api/v1/planning/drafts/{draft_id}/candidate/discard",
                headers=SessionIdentityProviderStub.headers("u1"),
            )
            assert r.status_code == 200, r.text
            assert r.json()["status"] == "ready"
            # 候选指针清除（revision 行保留）；候选不可再读
            plan = env.plan_repo.list_plans_by_thread(thread_id, "u1")[0]
            assert plan.candidate_revision_id is None
            assert env.candidate(draft_id).status_code == 404
            # 重复废弃：无可废弃候选 → 409
            r = env.client.post(
                f"/api/v1/planning/drafts/{draft_id}/candidate/discard",
                headers=SessionIdentityProviderStub.headers("u1"),
            )
            assert r.status_code == 409

    # ── 候选确认/废弃原子性（B07-C12.1 故障注入） ────────────────────────

    def _generate_candidate(self, env):
        """生成候选并返回 (draft_id, thread_id)。"""
        draft_id, thread_id, _ = self._ready_draft(env)
        env.start(draft_id)
        env.wait_status(draft_id, {"candidate_ready"})
        return draft_id, thread_id

    def _inject_draft_transition(self, env, behavior):
        """把草稿 CAS 替换为注入点：'conflict' 返回 None，'failure' 抛异常。

        返回原绑定方法（finally 中恢复撤销注入）。
        """
        original = env.planning_repo.transition_status

        def _injected(draft_id, actor_user_id, *, expected_status, target_status):
            if behavior == "conflict":
                return None  # 模拟草稿已被并发修改（CAS 未命中）
            raise RuntimeError("injected draft store failure")

        env.planning_repo.transition_status = _injected
        return original

    def _assert_candidate_intact(self, env, draft_id, thread_id):
        """断言候选零半成功残留：revision/指针/草稿全部停留在原态。"""
        plan = env.plan_repo.list_plans_by_thread(thread_id, "u1")[0]
        revision_id = plan.candidate_revision_id
        assert revision_id is not None
        assert env.plan_repo.get_revision(revision_id, "u1").status.value \
            == "candidate"
        assert env.planning_repo.get(draft_id, "u1").status.value \
            == "candidate_ready"
        return revision_id

    def test_candidate_response_carries_weather_attribution_and_source(self):
        """候选响应反例（B07-C12.1）：事实源坐标 source 与天气窗口归属
        经 API 透出，不丢失（前端与调用方可追溯地点/来源）。"""
        with _generation_env() as env:
            draft_id, _ = self._generate_candidate(env)
            r = env.candidate(draft_id)
            assert r.status_code == 200, r.text
            candidate = r.json()
            stop_location = candidate["days"][0]["items"][0]["location_ref"]
            assert stop_location["source"] == "heritage_db"
            assert candidate["weather"] == [{
                "date_start": "2026-09-21", "date_end": "2026-09-21",
                "summary": "以出行当日实际预报为准",
                "information_status": "needs_confirmation",
                "location_name": "安塞腰鼓", "admin_region": "陕西省延安市",
            }]

    def test_candidate_response_carries_transit_options(self):
        """候选响应反例（B07-C15）：出发段交通可达性（含不可达项）结构化
        透出，字段齐全；不可达项如实呈现（无时长 + 固定说明）。"""
        with _generation_env(planner=_FixedPlanner(with_transit=True)) as env:
            draft_id, _ = self._generate_candidate(env)
            r = env.candidate(draft_id)
            assert r.status_code == 200, r.text
            options = r.json()["transit_options"]
            assert options == [
                {
                    "transport_mode": "high_speed_rail", "reachable": True,
                    "estimated_minutes": 60,
                    "information_status": "estimated", "note": "",
                },
                {
                    "transport_mode": "public_transport", "reachable": False,
                    "estimated_minutes": None,
                    "information_status": "unavailable",
                    "note": "暂无可达公共交通方案",
                },
            ]

    def test_candidate_response_transit_options_absent_is_empty(self):
        """无交通维度候选（B07-C15 前形状）：响应空列表（向后兼容）。"""
        with _generation_env() as env:
            draft_id, _ = self._generate_candidate(env)
            r = env.candidate(draft_id)
            assert r.status_code == 200, r.text
            assert r.json()["transit_options"] == []

    def test_discard_draft_cas_conflict_leaves_no_half_state(self):
        """discard 第二阶段 CAS 未命中 → 409，revision/指针不得已变更，
        撤销注入后可重试成功（B07-C12.1 原子性）。"""
        with _generation_env() as env:
            draft_id, thread_id = self._generate_candidate(env)
            original = self._inject_draft_transition(env, "conflict")
            try:
                r = env.client.post(
                    f"/api/v1/planning/drafts/{draft_id}/candidate/discard",
                    headers=SessionIdentityProviderStub.headers("u1"),
                )
            finally:
                env.planning_repo.transition_status = original
            assert r.status_code == 409, r.text
            assert r.json()["code"] == "PLANNING_DRAFT_CONFLICT"
            revision_id = self._assert_candidate_intact(env, draft_id, thread_id)
            # 撤销注入后重试：整体成功
            r = env.client.post(
                f"/api/v1/planning/drafts/{draft_id}/candidate/discard",
                headers=SessionIdentityProviderStub.headers("u1"),
            )
            assert r.status_code == 200, r.text
            assert env.plan_repo.get_revision(revision_id, "u1").status.value \
                == "discarded"
            assert env.plan_repo.list_plans_by_thread(thread_id, "u1")[0] \
                .candidate_revision_id is None
            assert env.planning_repo.get(draft_id, "u1").status.value == "ready"

    def test_discard_draft_store_failure_leaves_no_half_state(self):
        """discard 第二阶段存储故障 → 请求失败（异常穿透至兜底 500，
        TestClient 下如实 re-raise），revision/指针不得已变更，
        撤销注入后可重试成功（B07-C12.1 原子性）。"""
        with _generation_env() as env:
            draft_id, thread_id = self._generate_candidate(env)
            original = self._inject_draft_transition(env, "failure")
            try:
                with pytest.raises(RuntimeError):
                    env.client.post(
                        f"/api/v1/planning/drafts/{draft_id}/candidate/discard",
                        headers=SessionIdentityProviderStub.headers("u1"),
                    )
            finally:
                env.planning_repo.transition_status = original
            revision_id = self._assert_candidate_intact(env, draft_id, thread_id)
            r = env.client.post(
                f"/api/v1/planning/drafts/{draft_id}/candidate/discard",
                headers=SessionIdentityProviderStub.headers("u1"),
            )
            assert r.status_code == 200, r.text
            assert env.plan_repo.get_revision(revision_id, "u1").status.value \
                == "discarded"
            assert env.plan_repo.list_plans_by_thread(thread_id, "u1")[0] \
                .candidate_revision_id is None

    def test_other_user_candidate_403(self):
        with _generation_env() as env:
            draft_id, _, _ = self._ready_draft(env)
            assert env.candidate(draft_id, user_id="u2").status_code == 403

    def test_failure_marks_failed_then_retry(self):
        """R1：start 端点退役——runner 直调的失败同步抛出（Run 受理语义
        由对话 Run 生命周期承载）；草稿仍如实落 failed 且可显式重试。"""
        with _generation_env(planner=_FixedPlanner(fail=True)) as env:
            draft_id, _, _ = self._ready_draft(env)
            with pytest.raises(Exception):
                env.start(draft_id)
            env.wait_status(draft_id, {"failed"})
            assert env.candidate(draft_id).status_code == 404
            # 失败后重试（FAILED 显式入口）：解除失败注入再 start
            env.planner.fail = False
            env.start(draft_id)
            env.wait_status(draft_id, {"candidate_ready"})

# ── B07-C13 候选动作反例（T5-T14 验收门） ────────────────────────────────

def _ready_draft_in(env):
    thread_id = _create_thread(env.client)
    created = _create_draft(env.client, thread_id, selected=["heritage-1"])
    final = _fill_required(env.client, created["draft_id"])
    return created["draft_id"], thread_id, final


def _generate_candidate_in(env, *, expect_status="candidate_ready"):
    """生成候选并返回 (draft_id, thread_id)。

    正式规格 §90：未通过路线质量门的生成**不会**进入 ``candidate_ready``
    （草稿停在可恢复的 ``ready``）。需要等待该态的用例显式传
    ``expect_status="ready"``。
    """
    draft_id, thread_id, _ = _ready_draft_in(env)
    env.start(draft_id)
    env.wait_status(draft_id, {expect_status})
    return draft_id, thread_id


def _candidate_action(env, draft_id, action, *, user_id="u1", json_body=None):
    return env.client.post(
        f"/api/v1/planning/drafts/{draft_id}/candidate/{action}",
        headers=SessionIdentityProviderStub.headers(user_id),
        json=json_body,
    )


def _patch_travel_mode(env, draft_id, expected_version):
    return env.client.patch(
        f"/api/v1/planning/drafts/{draft_id}",
        headers=SessionIdentityProviderStub.headers("u1"),
        json={"expected_version": expected_version, "set_fields": [
            {"field": "travel_mode", "value": "charter",
             "source": "choice_card"},
        ]},
    )


def _run_barrier(actions):
    """两动作线程同时起跑（barrier），返回动作结果列表。"""
    barrier = threading.Barrier(len(actions))
    outcomes = [None] * len(actions)

    def _run(index, action):
        barrier.wait()
        try:
            action()
            outcomes[index] = "ok"
        except HarnessRuntimeError as error:
            outcomes[index] = error.code

    threads = [
        threading.Thread(target=_run, args=(i, action))
        for i, action in enumerate(actions)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return outcomes


class TestC13CandidateActionCounterexamples:
    """反例清单 T5-T14（API 层；批次文档 §4 主反例验收门）。"""

# ── 能力缺席 / 身份后门 ──────────────────────────────────────────────────

class TestCapabilityAndIdentityBoundaries:
    def test_missing_planning_repo_503(self):
        app, _, _provider = _build_app(with_planning_repo=False)
        with TestClient(app) as client:
            r = client.get("/api/v1/planning/bootstrap",
                           headers=SessionIdentityProviderStub.cookie("u1"))
            assert r.status_code == 503
            assert r.json()["code"] == "PLANNING_CAPABILITY_UNAVAILABLE"

    def test_missing_favorites_provider_503(self):
        app, _, _provider = _build_app(with_favorites_provider=False)
        with TestClient(app) as client:
            r = client.get("/api/v1/planning/bootstrap",
                           headers=SessionIdentityProviderStub.cookie("u1"))
            assert r.status_code == 503
            assert r.json()["code"] == "PLANNING_CAPABILITY_UNAVAILABLE"

    def test_actor_header_backdoor_rejected_422(self, env):
        """``X-Actor-User-Id`` 在规划端点同样被拒绝（无 header 身份后门）。"""
        client, _ = env
        r = client.get(
            "/api/v1/planning/bootstrap",
            headers={**SessionIdentityProviderStub.cookie("u1"),
                     "X-Actor-User-Id": "u2"},
        )
        assert r.status_code == 422


# ── B07-C16：活动 Run 发现 + 候选裁决审计 ────────────────────────────────

class _SlowModel:
    """慢模型替身：延迟完成以制造可观察的活动 Run 窗口。"""

    def __init__(self, delay: float = 0.4):
        self._delay = delay

    async def step(self, request):
        await asyncio.sleep(self._delay)
        return ModelResponse(done=True, token_usage=1)


class TestActiveRunEndpoint:
    """GET /threads/{thread_id}/runs/active（B07-C16 D-3 刷新恢复基础）。"""

    def _start_run(self, client, thread_id, user_id="u1"):
        r = client.post(
            f"/api/v1/threads/{thread_id}/runs",
            headers=SessionIdentityProviderStub.headers(user_id),
            json={"user_input": "帮我规划行程"},
        )
        assert r.status_code in (200, 201), r.text
        return r.json()

    def test_reports_active_run_then_none_after_terminal(self):
        app, model, _ = _build_app(model=_SlowModel(0.4))
        with TestClient(app) as client:
            thread_id = _create_thread(client)
            payload = self._start_run(client, thread_id)
            run_id = payload["run_id"]
            r = client.get(
                f"/api/v1/threads/{thread_id}/runs/active",
                headers=SessionIdentityProviderStub.headers("u1"),
            )
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["run"] is not None
            assert body["run"]["run_id"] == run_id
            assert body["run"]["status"] in ("queued", "running")
            # 等 Run 终结后：无活动 Run
            deadline = time.time() + 3
            while time.time() < deadline:
                snap = client.get(
                    f"/api/v1/runs/{run_id}",
                    headers=SessionIdentityProviderStub.headers("u1"),
                ).json()
                if snap["status"] in ("completed", "failed", "cancelled"):
                    break
                time.sleep(0.05)
            r = client.get(
                f"/api/v1/threads/{thread_id}/runs/active",
                headers=SessionIdentityProviderStub.headers("u1"),
            )
            assert r.status_code == 200, r.text
            assert r.json()["run"] is None

    def test_unknown_thread_is_404(self):
        app, _, _ = _build_app()
        with TestClient(app) as client:
            r = client.get(
                f"/api/v1/threads/{uuid.uuid4()}/runs/active",
                headers=SessionIdentityProviderStub.headers("u1"),
            )
            assert r.status_code == 404, r.text

    def test_other_user_is_403(self):
        app, _, _ = _build_app()
        with TestClient(app) as client:
            thread_id = _create_thread(client, user_id="u1")
            r = client.get(
                f"/api/v1/threads/{thread_id}/runs/active",
                headers=SessionIdentityProviderStub.headers("u2"),
            )
            assert r.status_code == 403, r.text


class TestCandidateAuditTrail:
    """accept/finalize/discard 裁决审计（B07-C16 D-5：C13 D-3 承接）。

    审计记录 append-only；仅成功动作产生记录（失败动作零记录，不伪造
    审计事实）；字段含动作、actor、draft、revision、plan、version 与结果。
    """

    def _audit(self, env):
        return env.client.app.state.deps.candidate_audit.records()

        def test_discard_leaves_one_record(self):
            """R1：accept/finalize 端点退役——审计覆盖收敛到 discard 动作。"""
            with _generation_env() as env:
                draft_id, thread_id = _generate_candidate_in(env)
                r = _candidate_action(env, draft_id, "discard")
                assert r.status_code == 200, r.text
                records = self._audit(env)
                assert len(records) == 1
                assert records[0]["action"] == "discard"
                assert records[0]["actor_user_id"] == "u1"
                assert records[0]["draft_id"] == draft_id
                assert records[0]["result"] == "ok"
                # 已废弃再 discard：409 且零新增
                before = len(self._audit(env))
                r = _candidate_action(env, draft_id, "discard")
                assert r.status_code == 409, r.text
                assert len(self._audit(env)) == before

    def test_failed_action_leaves_no_record(self):
        with _generation_env() as env:
            draft_id, thread_id = _generate_candidate_in(env)
            # 候选期 reject 场景：对不存在的 draft 走 discard → 404
            r = _candidate_action(env, str(uuid.uuid4()), "discard")
            assert r.status_code == 404, r.text
            assert self._audit(env) == []
            # R1：accept/finalize 端点退役 → 404 且零记录
            r2 = _candidate_action(env, draft_id, "finalize")
            assert r2.status_code == 404, r2.text
            assert self._audit(env) == []



