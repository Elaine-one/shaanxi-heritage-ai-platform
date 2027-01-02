# -*- coding: utf-8 -*-
"""规划草稿 API 全链路契约测试（canonical ``/api/v1/planning``）。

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
 项/生成能力未装配 503 fail-closed）、能力缺席 503、
``X-Actor-User-Id`` 无后门。
"""

import asyncio
import threading
import time
import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from Agent.api_v1 import CanonicalDeps, create_app
from Agent.api_v1.favorites import UserFavoritesSnapshot
from Agent.core.contracts import (
    ErrorCode,
    HarnessDependencies,
    InMemoryRuntimeEventStore,
    for_testing,
    utc_now,
)
# 默认 plan_date 的唯一口径是北京日历日（core.contracts.clock）：断言不得用
# 本地 date.today()——CI 为 UTC，UTC 16-24 点期间二者相差一天会假红。
from Agent.core.contracts.clock import beijing_today
from Agent.domain import InMemoryArtifactService, InMemoryPlanRepository
from Agent.domain.planning_draft.planning import (
    PlanningDraft,
    TravelPlanningCoordinator,
    UserFavoriteEntry,
    validate_status_transition,
)
from Agent.runtime import (
    HarnessRuntimeError,
    InMemoryHeritageHarness,
    ModelResponse,
    PersistedRun,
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
 ）；``lock`` 是联合锁前提。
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
        """CAS 状态推进（镜像 ``MySqlPlanningDraftStore``；状态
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
               plan_repo=None,
               interaction_answer_sink=None,
               interaction_answer_validator=None):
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
        interaction_answer_sink=interaction_answer_sink,
        interaction_answer_validator=interaction_answer_validator,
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

    def test_storage_data_error_maps_500_not_422(self):
        """仓储存量数据反序列化错误是服务器内部错误通道：500 ``TOOL_ERROR``
        固定安全文案，不得伪装成请求校验 422（errors.py 收窄后的边界）。"""
        from Agent.infrastructure.persistence.planning_store import StorageDataError

        class CorruptStorageRepoStub:
            """模拟仓储层抛出的存储数据错误（坏行整读失败通道）。"""

            def list_by_actor(self, actor_user_id):
                raise StorageDataError.from_error(
                    code=ErrorCode.TOOL_ERROR, message="服务器内部错误",
                    retryable=True,
                )

        app, _model, _provider = _build_app(
            planning_repo=CorruptStorageRepoStub())
        with TestClient(app) as client:
            r = client.get("/api/v1/planning/bootstrap",
                           headers=SessionIdentityProviderStub.cookie("u1"))
        assert r.status_code == 500, r.text
        body = r.json()
        assert body["code"] == ErrorCode.TOOL_ERROR.value
        assert body["message"] == "服务器内部错误"
        assert body["retryable"] is True
        assert body["details"] is None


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
        tomorrow = (beijing_today() + timedelta(days=1)).isoformat()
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
    def test_deferred_fields_do_not_change_requirements_shape(self):
        repo = InMemoryPlanningDraftStore()
        app, _, _ = _build_app(planning_repo=repo)
        with TestClient(app) as client:
            created = _create_draft(client, _create_thread(client))
            assert created["deferred_fields"] == []
            draft = repo.get(created["draft_id"], "u1")
            deferred = TravelPlanningCoordinator.apply_updates(draft, [
                {"field": "departure_location", "action": "defer"}])
            repo.update(deferred, expected_version=draft.version)
            path = f"/api/v1/planning/drafts/{draft.draft_id}"
            headers = SessionIdentityProviderStub.headers("u1")
            response = client.get(path, headers=headers)
            assert response.status_code == 200, response.text
            payload = response.json()
            assert payload["requirements"] == {"plan_date": created["requirements"]["plan_date"]}
            assert payload["deferred_fields"] == ["departure_location"]
            assert payload["readiness"]["ready"] is False
            assert "departure_location" not in payload["readiness"]["missing_fields"]
            assert "出发地" not in payload["readiness"]["missing_labels"]
            assert "travel_days" in payload["readiness"]["missing_fields"]
            assert "card_departure_location" not in [c["card_id"] for c in payload["choice_cards"]]
            released = client.patch(path, headers=headers, json={"set_fields": [
                {"field": "departure_location", "value": "西安", "source": "user_input"}]})
            assert released.status_code == 200, released.text
            assert released.json()["deferred_fields"] == []
            assert released.json()["requirements"]["departure_location"]["value"] == "西安"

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

    def test_destination_is_retained_separately_from_departure(self, env):
        client, _ = env
        created = _create_draft(client, _create_thread(client))
        response = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"set_fields": [
                {"field": "destination", "value": "渭南", "source": "user_input"},
                {"field": "departure_location", "value": "铜川", "source": "user_input"},
            ]},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["requirements"]["destination"] == {"value": "渭南", "source": "user_input"}
        assert data["requirements"]["departure_location"]["value"] == "铜川"
        assert "目的地：渭南" in data["readiness"]["summary_lines"]

    def test_unknown_field_422(self, env):
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"set_fields": [
                {"field": "unknown_location", "value": "西安", "source": "user_input"},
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
        """``default`` 来源只能由服务端写入；客户端提交均拒绝。"""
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

    def test_inferred_source_rejected_422(self, env):
        """``inferred`` 只能由服务端/工具内部产生；客户端提交均拒绝。"""
        client, _ = env
        thread_id = _create_thread(client)
        created = _create_draft(client, thread_id)
        r = client.patch(
            f"/api/v1/planning/drafts/{created['draft_id']}",
            headers=SessionIdentityProviderStub.headers("u1"),
            json={"set_fields": [
                {"field": "travel_days", "value": 2, "source": "inferred"},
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
    """取消全部手动勾选（空数组全量替换）端到端。

 ``selected_heritage_ids: []`` 表示显式清空手动勾选：领域层按业务语义
 处理空数组而非按序列真假值忽略，清空后同一项目不得同时落入
 手动与其余收藏两层。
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
        """仅更新字段而未传勾选时，不得误清手动勾选。"""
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


# ── 活动 Run 发现 + 候选裁决审计 ────────────────────────────────

class _SlowModel:
    """慢模型替身：延迟完成以制造可观察的活动 Run 窗口。"""

    def __init__(self, delay: float = 0.4):
        self._delay = delay

    async def step(self, request):
        await asyncio.sleep(self._delay)
        return ModelResponse(done=True, token_usage=1)


class TestActiveRunEndpoint:
    """GET /threads/{thread_id}/runs/active（前端刷新恢复基础）。"""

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




def test_report_row_reads_frozen_artifact_issue_counts():
    """Artifact metadata 是冻结 Mapping；数量投影不能被 isinstance(dict) 误判回退。"""
    from types import MappingProxyType, SimpleNamespace
    from Agent.api_v1.routes import _report_row

    payload = {
        "schema_version": 10, "requested_days": 1,
        "departure": {"name": "西安", "place_id": "西安"},
        "days": [{"day_index": 1, "items": [{
            "activity_id": "a1", "kind": "rest", "title": "休息",
            "provenance": {"source": "model"},
        }]}],
    }
    deps = SimpleNamespace(
        plan_repo=SimpleNamespace(
            get_revision=lambda revision_id, actor: SimpleNamespace(payload=payload)),
        research_store=None,
    )
    metadata = MappingProxyType({
        "purpose": "draft",
        "issue_counts": MappingProxyType({
            "pending_count": 1,
            "route_unmeasured_count": 2,
            "verification_count": 3,
        }),
    })
    row = _report_row(deps, "u1", {
        "plan_id": "p1", "thread_id": "t1", "artifact_id": "a1",
        "source_revision_id": "r1", "report_version": 1,
        "assessment": "partial", "metadata": metadata,
        "report_outdated": False, "created_at": "2026-12-19T00:00:00+00:00",
    })
    assert row.pending_count == 1
    assert row.route_unmeasured_count == 2
    assert row.verification_count == 3
