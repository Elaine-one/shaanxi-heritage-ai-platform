# -*- coding: utf-8 -*-
"""canonical API 认证与 CSRF 契约测试（B07-C1 强制场景 ①–⑧、⑪；安全修正后契约）。

- ① ``/api/v1`` 是唯一 canonical 前缀（旧 ``/v1`` 404；OpenAPI 路径全部在
  ``/api/v1`` 之下）；
- ②③④⑤ session 认证：无 cookie / 无效 session → 401 且不泄露资源存在性
  （存在与不存在的 Thread 响应一致）；有效 session 的 owner 成功；
  非 owner → 统一 403；对 unsafe 请求，session 判定一律先于 CSRF/来源
  校验（修正前"无 session + 无 CSRF → 403"的反例在此锁定为 401）；
- ⑥ ``X-Actor-User-Id`` 无法伪造身份（即使携带有效 session/CSRF 也被拒绝，
  单独携带亦不得认证成功）；
- ⑦ unsafe 方法 CSRF 三态：缺 token → 403、错 token → 403、有效 token +
  session → 成功；认证先于 body 校验；
- ⑦' unsafe 方法浏览器来源三态（安全修正新增）：有效 session + 有效 token
  但缺 Origin/Referer → 403、Origin 不受信任 → 403、受信任/同源 Origin →
  成功（真实性由 backend Django 测试以真实 CsrfViewMiddleware 验证，此处
  锁定 canonical 认证链中的顺序与错误语义）；
- ⑧ SSE session 认证与 owner 隔离：失败在建立响应前完成，不泄露事件帧；
- ⑪ 依赖边界：api_v1 源码不 import 旧业务模块；identity_provider 必填
  （fail-closed）且实例隔离（无全局 session 状态）。

真实 Django Session/CSRF/Origin 机制由 backend Django 测试
（``heritage_api.tests``）验证；本文件的 stub 仅模拟认证顺序与错误语义
（见 ``_identity_stub.py``）。
"""

import re
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from Agent.api_v1 import CanonicalDeps, create_app
from Agent.api_v1.auth import DjangoSessionIdentityProvider
from Agent.core.contracts import (
    ErrorCode,
    HarnessDependencies,
    InMemoryRuntimeEventStore,
    for_testing,
)
from Agent.domain import InMemoryArtifactService, InMemoryPlanRepository
from Agent.runtime import (
    InMemoryHeritageHarness,
    ModelResponse,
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

API_V1 = "/api/v1"
USERS = ("u1", "owner", "intruder")


class FakeModel:
    def __init__(self):
        self._step = 0

    async def step(self, request):
        self._step += 1
        if self._step == 1:
            return ModelResponse(content="你好", token_usage=1)
        return ModelResponse(done=True, token_usage=1)


def _build_app(stub=None, register_users=True):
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
    harness = InMemoryHeritageHarness(
        deps=deps_h, thread_repo=trepo, transcript_repo=tr,
        recovery_store=rs, model=FakeModel(),
        executor=ToolExecutor([], default_timeout_seconds=10),
    )
    plan_repo = InMemoryPlanRepository()
    stub = stub or SessionIdentityProviderStub()
    if register_users:
        for user_id in USERS:
            stub.add_user(user_id)
    deps = CanonicalDeps(
        harness=harness, thread_repo=trepo, transcript_repo=tr,
        plan_repo=plan_repo, artifact_service=InMemoryArtifactService(plan_repo),
        identity_provider=stub,
    )
    return create_app(deps), stub


@pytest.fixture
def client():
    app, _ = _build_app()
    with TestClient(app) as c:
        yield c


def _create_thread(client, user_id="u1"):
    r = client.post(f"{API_V1}/threads",
                    headers=SessionIdentityProviderStub.headers(user_id))
    assert r.status_code == 201, r.text
    return r.json()["thread_id"]


def _create_run(client, user_id="u1"):
    tid = _create_thread(client, user_id=user_id)
    r = client.post(f"{API_V1}/threads/{tid}/runs",
                    json={"user_input": "hi"},
                    headers=SessionIdentityProviderStub.headers(user_id))
    assert r.status_code == 201, r.text
    return r.json()["run_id"]


class TestCanonicalPrefixOnly:
    """① /api/v1 唯一 canonical；旧 /v1 不可用。"""

    def test_old_v1_prefix_not_served(self, client):
        for method, path in (
            ("GET", "/v1/threads"),
            ("POST", "/v1/threads"),
            ("GET", "/v1/docs"),
            ("GET", "/v1/openapi.json"),
        ):
            r = client.request(method, path)
            assert r.status_code == 404, (method, path, r.status_code)

    def test_api_v1_routes_exist(self, client):
        # 路由存在（未认证是认证问题 401，不是 404）
        r = client.get(f"{API_V1}/threads/any-id")
        assert r.status_code == 401
        assert r.json()["code"] == ErrorCode.UNAUTHENTICATED.value

    def test_openapi_served_under_api_v1(self, client):
        r = client.get(f"{API_V1}/openapi.json")
        assert r.status_code == 200
        paths = r.json()["paths"]
        assert paths, "OpenAPI 必须包含路径"
        for path in paths:
            assert path.startswith(f"{API_V1}/"), path
        # 根下不再有 openapi.json
        assert client.get("/openapi.json").status_code == 404

    def test_docs_served_under_api_v1(self, client):
        r = client.get(f"{API_V1}/docs")
        assert r.status_code == 200


class TestSessionAuth:
    """②③④⑤ session 认证边界与存在性不泄露。"""

    def test_missing_session_401_no_existence_leak(self, client):
        """② 存在与不存在的 Thread：无 cookie 请求响应完全一致（401 同体）。"""
        tid = _create_thread(client)
        missing = client.get(f"{API_V1}/threads/{tid}")  # 存在，但未认证
        unknown = client.get(f"{API_V1}/threads/thr_nonexistent_0000000000000000000000")
        assert missing.status_code == 401
        assert unknown.status_code == 401
        assert missing.json() == unknown.json()
        assert missing.json()["code"] == ErrorCode.UNAUTHENTICATED.value
        # 存在性不得泄露：响应不含 thread id
        assert tid not in missing.text

    def test_invalid_session_401(self, client):
        """③ 无效 sessionid 与缺失 sessionid 同样 401（不区分）。"""
        tid = _create_thread(client)
        no_cookie = client.get(f"{API_V1}/threads/{tid}")
        bad_cookie = client.get(f"{API_V1}/threads/{tid}",
                                headers={"Cookie": "sessionid=bogus-session-id"})
        assert no_cookie.status_code == bad_cookie.status_code == 401
        assert no_cookie.json() == bad_cookie.json()

    def test_valid_session_owner_succeeds(self, client):
        """④ 有效 session 的 owner 可访问自己的资源。"""
        tid = _create_thread(client)
        r = client.get(f"{API_V1}/threads/{tid}",
                       headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 200
        assert r.json()["thread_id"] == tid
        assert r.json()["user_id"] == "u1"

    def test_non_owner_forbidden(self, client):
        """⑤ 已认证非 owner → 统一 403，不泄露 owner 身份。"""
        tid = _create_thread(client, user_id="owner")
        r = client.get(f"{API_V1}/threads/{tid}",
                       headers=SessionIdentityProviderStub.headers("intruder"))
        assert r.status_code == 403
        assert r.json()["code"] == ErrorCode.THREAD_FORBIDDEN.value
        assert "owner" not in r.text
        assert tid not in r.text

    def test_auth_precedes_body_validation(self, client):
        """CSRF 合法但无 session + 非法 body → 401（认证先于 body 校验，
        非 422；GET 无 body，认证先于 body 校验只能在 unsafe 方法上验证）。"""
        r = client.post(f"{API_V1}/threads", json={"bogus": 1},
                        headers={"X-CSRFToken": SessionIdentityProviderStub.CSRF_TOKEN})
        assert r.status_code == 401
        assert r.json()["code"] == ErrorCode.UNAUTHENTICATED.value

    def test_auth_precedes_path_resource_lookup(self, client):
        """未认证 + 不存在资源 → 401（认证先于 resource 查找，非 404）。"""
        r = client.get(f"{API_V1}/threads/thr_nonexistent_0000000000000000000000")
        assert r.status_code == 401

    def test_multiple_cookies_session_parsed(self, client):
        """sessionid 混在其他 cookie 中仍被正确解析（与 Django 引擎一致）。"""
        tid = _create_thread(client)
        r = client.get(f"{API_V1}/threads/{tid}",
                       headers={"Cookie": "other=x; sessionid=sid-u1"})
        assert r.status_code == 200

    def test_duplicate_sessionid_last_wins(self, client):
        """重复 sessionid 以最后出现为准（与 Django 会话引擎一致）：
        u1 在前、owner 在后 → 实际身份是 owner → 访问 u1 资源 403。"""
        tid = _create_thread(client)
        r = client.get(f"{API_V1}/threads/{tid}",
                       headers={"Cookie": "sessionid=sid-u1; sessionid=sid-owner"})
        assert r.status_code == 403


class TestUnsafeMethodCSRF:
    """⑦ unsafe 方法 CSRF 三态 + 判定顺序（session 判定一律先于 CSRF）。"""

    def _post_thread(self, client, user_id="u1",
                     csrf=SessionIdentityProviderStub.CSRF_TOKEN,
                     origin=SessionIdentityProviderStub.TRUSTED_ORIGIN):
        headers = SessionIdentityProviderStub.cookie(user_id, origin=origin)
        if csrf is not None:
            headers["X-CSRFToken"] = csrf
        return client.post(f"{API_V1}/threads",
                           json={"display_metadata": {}}, headers=headers)

    def test_missing_csrf_403(self, client):
        """有效 session + 缺 token（有合法来源）→ 403，隔离 token 缺失语义。"""
        r = self._post_thread(client, csrf=None)
        assert r.status_code == 403
        assert r.json()["code"] == ErrorCode.CSRF_FAILURE.value

    def test_wrong_csrf_403(self, client):
        r = self._post_thread(client, csrf="wrong-csrf-token")
        assert r.status_code == 403
        assert r.json()["code"] == ErrorCode.CSRF_FAILURE.value

    def test_no_session_no_csrf_401(self, client):
        """既无 session 也无 CSRF（也无来源）→ 401。

        安全修正反例：修正前该场景返回 403 CSRF_FAILURE（CSRF 判定先行，
        session 根本未被评估）；修正后 session 判定一律先行，未认证统一
        401，不再进行任何 CSRF/来源校验。"""
        r = client.post(f"{API_V1}/threads", json={"display_metadata": {}})
        assert r.status_code == 401
        assert r.json()["code"] == ErrorCode.UNAUTHENTICATED.value

    def test_invalid_session_with_missing_csrf_401(self, client):
        """③ 无效 session + 缺 token → 401（不因 CSRF 缺失变成 403）。"""
        r = client.post(f"{API_V1}/threads", json={"display_metadata": {}},
                        headers={"Cookie": "sessionid=bogus-session-id"})
        assert r.status_code == 401
        assert r.json()["code"] == ErrorCode.UNAUTHENTICATED.value

    def test_invalid_session_with_wrong_csrf_401(self, client):
        """③ 无效 session + 错误 token → 401（CSRF 判定根本未执行）。"""
        r = client.post(f"{API_V1}/threads", json={"display_metadata": {}},
                        headers={"Cookie": "sessionid=bogus-session-id",
                                 "X-CSRFToken": "wrong-csrf-token"})
        assert r.status_code == 401
        assert r.json()["code"] == ErrorCode.UNAUTHENTICATED.value

    def test_invalid_session_with_valid_csrf_401(self, client):
        """③ 无效 session + 正确 token → 401（即使 CSRF 合法也先看 session）。"""
        r = client.post(f"{API_V1}/threads", json={"display_metadata": {}},
                        headers={"Cookie": "sessionid=bogus-session-id",
                                 "X-CSRFToken": SessionIdentityProviderStub.CSRF_TOKEN})
        assert r.status_code == 401
        assert r.json()["code"] == ErrorCode.UNAUTHENTICATED.value

    def test_valid_csrf_without_session_401(self, client):
        """CSRF 合法但 session 缺失 → 401（session 判定先行）。"""
        headers = {"X-CSRFToken": SessionIdentityProviderStub.CSRF_TOKEN}
        r = client.post(f"{API_V1}/threads", json={"display_metadata": {}},
                        headers=headers)
        assert r.status_code == 401
        assert r.json()["code"] == ErrorCode.UNAUTHENTICATED.value

    def test_valid_csrf_and_session_succeeds(self, client):
        r = self._post_thread(client)
        assert r.status_code == 201
        assert r.json()["user_id"] == "u1"

    def test_safe_method_does_not_require_csrf(self, client):
        """GET 仅凭 session 即可（CSRF/来源只约束 unsafe 方法）。"""
        tid = _create_thread(client)
        r = client.get(f"{API_V1}/threads/{tid}",
                       headers=SessionIdentityProviderStub.cookie("u1"))
        assert r.status_code == 200

    def test_unsafe_run_and_revision_require_csrf(self, client):
        """Run / Revision 创建同样受 CSRF 约束（非仅 Thread 创建）。"""
        tid = _create_thread(client)
        trusted = SessionIdentityProviderStub.TRUSTED_ORIGIN
        r = client.post(f"{API_V1}/threads/{tid}/runs",
                        json={"user_input": "hi"},
                        headers=SessionIdentityProviderStub.cookie(
                            "u1", origin=trusted))
        assert r.status_code == 403
        assert r.json()["code"] == ErrorCode.CSRF_FAILURE.value

        r2 = client.post(f"{API_V1}/threads/{tid}/plan",
                         headers=SessionIdentityProviderStub.cookie(
                             "u1", origin=trusted))
        assert r2.status_code == 403
        assert r2.json()["code"] == ErrorCode.CSRF_FAILURE.value


class TestUnsafeOriginChecks:
    """⑦'（安全修正新增）unsafe 方法浏览器来源三态。

    stub 仅镜像 Django verify 的组合语义（Origin 非法 → 403；Origin 缺失
    且无 Referer → 403；同源/受信任 Origin → 通过后由 token 校验决定）；
    Origin 合法性的真实判定由 backend Django 测试以真实
    ``CsrfViewMiddleware`` 验证。"""

    def test_valid_session_csrf_missing_origin_and_referer_403(self, client):
        """⑥ 有效 session + 有效 token 但缺 Origin 且缺 Referer → 403。"""
        r = client.post(f"{API_V1}/threads", json={"display_metadata": {}},
                        headers=SessionIdentityProviderStub.headers(
                            "u1", origin=None))
        assert r.status_code == 403
        assert r.json()["code"] == ErrorCode.CSRF_FAILURE.value

    def test_valid_session_csrf_https_referer_without_origin_succeeds(self, client):
        """Origin 缺失但 Referer 为 https + 受信任 host → 通过来源门
        （镜像 Django verify view 复用 ``_check_referer`` 的 secure 分支
        规则：https + trusted origins / cookie domain / 请求 host）。"""
        headers = SessionIdentityProviderStub.headers("u1", origin=None)
        headers["Referer"] = "https://localhost:5173/plan"
        r = client.post(f"{API_V1}/threads", json={"display_metadata": {}},
                        headers=headers)
        assert r.status_code == 201

    def test_valid_session_csrf_insecure_referer_403(self, client):
        """Origin 缺失 + http（非 secure）Referer → 403（secure 分支规则）。"""
        headers = SessionIdentityProviderStub.headers("u1", origin=None)
        headers["Referer"] = "http://localhost:5173/plan"
        r = client.post(f"{API_V1}/threads", json={"display_metadata": {}},
                        headers=headers)
        assert r.status_code == 403
        assert r.json()["code"] == ErrorCode.CSRF_FAILURE.value

    def test_valid_session_csrf_evil_referer_403(self, client):
        """Origin 缺失 + https 但 host 不受信任的 Referer → 403。"""
        headers = SessionIdentityProviderStub.headers("u1", origin=None)
        headers["Referer"] = "https://evil.example/attack"
        r = client.post(f"{API_V1}/threads", json={"display_metadata": {}},
                        headers=headers)
        assert r.status_code == 403
        assert r.json()["code"] == ErrorCode.CSRF_FAILURE.value

    def test_valid_session_csrf_bad_origin_403(self, client):
        """⑦ 有效 session + 有效 token 但 Origin 不受信任 → 403。"""
        r = client.post(f"{API_V1}/threads", json={"display_metadata": {}},
                        headers=SessionIdentityProviderStub.headers(
                            "u1", origin="https://evil.example"))
        assert r.status_code == 403
        assert r.json()["code"] == ErrorCode.CSRF_FAILURE.value

    def test_valid_session_csrf_trusted_origin_succeeds(self, client):
        """⑧ 有效 session + 有效 token + 受信任 Origin → 成功。"""
        r = client.post(f"{API_V1}/threads", json={"display_metadata": {}},
                        headers=SessionIdentityProviderStub.headers(
                            "u1", origin=SessionIdentityProviderStub.TRUSTED_ORIGIN))
        assert r.status_code == 201
        assert r.json()["user_id"] == "u1"

    def test_valid_session_csrf_same_origin_succeeds(self, client):
        """⑧ 同源 Origin（Django 请求自身 origin 精确匹配分支）→ 成功。"""
        r = client.post(f"{API_V1}/threads", json={"display_metadata": {}},
                        headers=SessionIdentityProviderStub.headers(
                            "u1", origin=SessionIdentityProviderStub.SAME_ORIGIN))
        assert r.status_code == 201

    def test_bad_origin_does_not_leak_details(self, client):
        """403 响应不回显 Origin 值或内部原因（仅统一 CSRF_FAILURE 语义）。"""
        r = client.post(f"{API_V1}/threads", json={"display_metadata": {}},
                        headers=SessionIdentityProviderStub.headers(
                            "u1", origin="https://evil.example"))
        assert "evil.example" not in r.text
        assert "Origin checking failed" not in r.text


class TestActorHeaderRemoved:
    """⑥ X-Actor-User-Id 退出生产契约：无法伪造身份。"""

    def test_actor_header_rejected_despite_valid_session(self, client):
        """携带有效 session 也不得经该 header 取得他人身份。"""
        tid = _create_thread(client, user_id="owner")
        headers = {**SessionIdentityProviderStub.headers("u1"),
                   "X-Actor-User-Id": "owner"}
        r = client.get(f"{API_V1}/threads/{tid}", headers=headers)
        assert r.status_code == 422
        assert r.json()["code"] == ErrorCode.VALIDATION_ERROR.value

    def test_actor_header_alone_cannot_authenticate(self, client):
        """仅带 X-Actor-User-Id（无 cookie）→ 422，而非认证成功。"""
        r = client.get(f"{API_V1}/threads/anything",
                       headers={"X-Actor-User-Id": "u1"})
        assert r.status_code == 422
        assert r.json()["code"] == ErrorCode.VALIDATION_ERROR.value

    def test_actor_header_rejected_on_unsafe_method(self, client):
        headers = {**SessionIdentityProviderStub.headers("u1"),
                   "X-Actor-User-Id": "u1"}
        r = client.post(f"{API_V1}/threads", json={"display_metadata": {}},
                        headers=headers)
        assert r.status_code == 422
        assert r.json()["code"] == ErrorCode.VALIDATION_ERROR.value

    def test_actor_header_case_variants_rejected(self, client):
        """header 名大小写变体同样被拒绝（Starlette header 不区分大小写）。"""
        tid = _create_thread(client, user_id="owner")
        for variant in ("X-Actor-User-Id", "x-actor-user-id", "X-ACTOR-USER-ID"):
            headers = {**SessionIdentityProviderStub.headers("u1"), variant: "owner"}
            r = client.get(f"{API_V1}/threads/{tid}", headers=headers)
            assert r.status_code == 422, variant
            assert r.json()["code"] == ErrorCode.VALIDATION_ERROR.value

    def test_actor_header_claiming_other_user_grants_nothing(self, client):
        """u1 的 session + 自称 owner 的 header → 422；owner 资源不可达。"""
        tid = _create_thread(client, user_id="owner")
        headers = {**SessionIdentityProviderStub.headers("u1"),
                   "X-Actor-User-Id": "owner"}
        r = client.get(f"{API_V1}/threads/{tid}", headers=headers)
        assert r.status_code == 422
        assert tid not in r.text


class TestSSEAuthBoundary:
    """⑧ SSE 认证与 owner 隔离：失败在建立响应前，不泄露事件。"""

    def test_missing_session_sse_401_no_stream(self, client):
        run_id = _create_run(client)
        time.sleep(0.3)
        r = client.get(f"{API_V1}/runs/{run_id}/events")
        assert r.status_code == 401
        assert r.json()["code"] == ErrorCode.UNAUTHENTICATED.value
        assert "text/event-stream" not in r.headers.get("content-type", "")
        assert not re.search(r"^(event|id|data): ", r.text, re.M)
        assert run_id not in r.text

    def test_invalid_session_sse_401_no_stream(self, client):
        run_id = _create_run(client)
        time.sleep(0.3)
        r = client.get(f"{API_V1}/runs/{run_id}/events",
                       headers={"Cookie": "sessionid=bogus-session-id"})
        assert r.status_code == 401
        assert "text/event-stream" not in r.headers.get("content-type", "")
        assert not re.search(r"^(event|id|data): ", r.text, re.M)

    def test_non_owner_sse_403_no_stream(self, client):
        run_id = _create_run(client, user_id="owner")
        time.sleep(0.3)
        r = client.get(f"{API_V1}/runs/{run_id}/events",
                       headers=SessionIdentityProviderStub.headers("intruder"))
        assert r.status_code == 403
        assert r.json()["code"] == ErrorCode.THREAD_FORBIDDEN.value
        assert "text/event-stream" not in r.headers.get("content-type", "")
        assert not re.search(r"^(event|id|data): ", r.text, re.M)
        assert run_id not in r.text

    def test_owner_sse_streams(self, client):
        run_id = _create_run(client)
        time.sleep(0.3)
        r = client.get(f"{API_V1}/runs/{run_id}/events",
                       headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 200
        assert "text/event-stream" in r.headers["content-type"]
        assert "event: done" in r.text


class TestDjangoProviderEndToEnd:
    """生产 ``DjangoSessionIdentityProvider`` 在 canonical app 内的端到端
    认证链（安全修正补充）：MockTransport 按 Django verify endpoint 的真实
    对外语义模拟两段调用（GET=session 判定；POST=token+来源校验），验证
    provider 与 require_actor/路由的集成——其余测试经 stub 注入，本类补齐
    生产 provider 路径。"""

    VALID_COOKIE = "sessionid=real-session"

    @staticmethod
    def _django_like_handler():
        """模拟 Django verify endpoint 对外语义（不含真实 Django）。"""
        def handler(request: httpx.Request) -> httpx.Response:
            cookie = request.headers.get("cookie", "")
            if "sessionid=real-session" not in cookie:
                return httpx.Response(401, json={"error": "unauthenticated"})
            if request.method == "GET":
                return httpx.Response(200, json={"user_id": "u1"})
            origin = request.headers.get("origin")
            if origin != "http://localhost:5173":
                return httpx.Response(403, text="Forbidden (Origin checking failed.)")
            if request.headers.get("x-csrftoken") != "real-token":
                return httpx.Response(403, text="Forbidden (CSRF token missing.)")
            return httpx.Response(200, json={"user_id": "u1"})
        return handler

    def _build_app_with_real_provider(self):
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(self._django_like_handler()))
        provider = DjangoSessionIdentityProvider(
            verify_url="http://django.test/api/agent-auth/verify/",
            client=client,
        )
        # 生产 provider 直接作为 identity_provider 注入（CanonicalDeps 不可变）
        app, _ = _build_app(stub=provider, register_users=False)
        return app

    def _client(self):
        return TestClient(self._build_app_with_real_provider())

    def test_owner_get_via_session_cookie(self):
        with self._client() as c:
            # 合法 UUID 形态但不存在的 thread：认证经真实 provider 通过 →
            # 资源查找 404（而非认证失败）
            r = c.get(
                "/api/v1/threads/00000000-0000-4000-8000-000000000000",
                headers={"Cookie": self.VALID_COOKIE},
            )
            assert r.status_code == 404
            assert r.json()["code"] == ErrorCode.THREAD_NOT_FOUND.value

    def test_bare_post_unauthenticated_401_no_csrf_call(self):
        """无 session → 401（两段链路第一段即短路）。"""
        with self._client() as c:
            r = c.post("/api/v1/threads", json={"display_metadata": {}})
            assert r.status_code == 401
            assert r.json()["code"] == ErrorCode.UNAUTHENTICATED.value

    def test_post_with_session_csrf_origin_succeeds(self):
        with self._client() as c:
            r = c.post("/api/v1/threads", json={"display_metadata": {}},
                       headers={"Cookie": self.VALID_COOKIE,
                                "X-CSRFToken": "real-token",
                                "Origin": "http://localhost:5173"})
            assert r.status_code == 201
            assert r.json()["user_id"] == "u1"

    def test_post_with_bad_origin_403(self):
        with self._client() as c:
            r = c.post("/api/v1/threads", json={"display_metadata": {}},
                       headers={"Cookie": self.VALID_COOKIE,
                                "X-CSRFToken": "real-token",
                                "Origin": "https://evil.example"})
            assert r.status_code == 403
            assert r.json()["code"] == ErrorCode.CSRF_FAILURE.value

    def test_post_missing_origin_403(self):
        with self._client() as c:
            r = c.post("/api/v1/threads", json={"display_metadata": {}},
                       headers={"Cookie": self.VALID_COOKIE,
                                "X-CSRFToken": "real-token"})
            assert r.status_code == 403
            assert r.json()["code"] == ErrorCode.CSRF_FAILURE.value


class TestDependencyInjectionBoundary:
    """⑪ 认证能力边界：不 import 旧业务模块；provider 必填且实例隔离。"""

    def test_api_v1_does_not_import_legacy_modules(self):
        """api_v1 源码不得 import 旧 Agent 业务路由/session 依赖/业务服务。"""
        api_v1_dir = Path(__file__).resolve().parents[3] / "Agent" / "api_v1"
        sources = list(api_v1_dir.glob("*.py"))
        assert sources, "api_v1 目录必须存在"
        forbidden = re.compile(
            r"^\s*(?:from|import)\s+(?:Agent\.(?:api\b|agent\b|memory\b|services\b|context\b)"
            r"|\.session_dependencies|Agent\.api\.session_dependencies)",
            re.M,
        )
        for source in sources:
            text = source.read_text(encoding="utf-8")
            assert not forbidden.search(text), f"{source.name} 引用了旧业务模块"

    def test_canonical_deps_requires_identity_provider(self):
        """identity_provider 必填（构造期 fail-closed，无默认实现）。"""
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
        harness = InMemoryHeritageHarness(
            deps=deps_h, thread_repo=trepo, transcript_repo=tr,
            recovery_store=rs, model=FakeModel(),
            executor=ToolExecutor([], default_timeout_seconds=10),
        )
        with pytest.raises(TypeError):
            CanonicalDeps(
                harness=harness, thread_repo=trepo, transcript_repo=tr,
                plan_repo=InMemoryPlanRepository(),
                artifact_service=InMemoryArtifactService(InMemoryPlanRepository()),
            )

    def test_identity_provider_is_instance_scoped(self):
        """两个 app 各自持有 provider：session 状态不跨实例共享（无全局态）。"""
        app_a, stub_a = _build_app(register_users=False)
        app_b, stub_b = _build_app(register_users=False)
        stub_a.add_user("u1")  # 仅 A 注册 u1；B 未注册任何用户
        with TestClient(app_a) as ca, TestClient(app_b) as cb:
            r = ca.post(f"{API_V1}/threads",
                        headers=SessionIdentityProviderStub.headers("u1"))
            assert r.status_code == 201
            tid = r.json()["thread_id"]
            # 同一 cookie 在 B 上必须无效（provider 是实例状态，不是全局）
            rb = cb.get(f"{API_V1}/threads/{tid}",
                        headers=SessionIdentityProviderStub.headers("u1"))
            assert rb.status_code == 401
            assert rb.json()["code"] == ErrorCode.UNAUTHENTICATED.value
