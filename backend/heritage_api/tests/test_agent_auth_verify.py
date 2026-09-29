# -*- coding: utf-8 -*-
"""Agent → Django 内部身份验证 endpoint 测试（B07-C1；安全修正后契约）。

覆盖（对应 B07-C1 强制场景 ⑨ 与安全修正的来源三态）：
- 未认证（无 session）→ 401，payload 最小；
- unsafe（POST）缺 CSRF / 错误 CSRF → 403（真实 ``CsrfViewMiddleware``
  拒绝；``Client(enforce_csrf_checks=True)`` 使中间件真实执行——默认
  False 才是跳过检查）；
- 合法 session + 合法 CSRF + 可验证浏览器来源 → 200 且仅返回 ``user_id``；
- 来源三态（真实中间件判定）：``Origin`` 不受信任 → 403；同源
  （``http://testserver``）或 ``CSRF_TRUSTED_ORIGINS`` 精确匹配 → 通过；
  ``Origin`` 与 ``Referer`` 均缺失 → 403（verify view 补齐 secure 同语义
  门控，防止来源检查被内部 http hop 绕过）；
- CSRF 合法但无 session → 401（view 内 session 判定先于来源门控，不泄露
  登录态）；
- 响应不得泄露用户名/邮箱/密码/session 内容/调试信息。

不连接真实 MySQL/Redis：数据库为 sqlite 内存库（``heritage_project.test_settings``），
被测视图不触达任何 Redis 路径。
"""

import asyncio
import sys
import time
from pathlib import Path

import httpx
from django.contrib.auth.models import User
from django.test import Client, LiveServerTestCase, TestCase, override_settings

# backend/manage.py 的 sys.path 默认只含 backend；C9 本地栈测试明确把仓库根
# 加入，才能以真实 HTTP 调用 Django verify endpoint，同时使用 canonical ASGI app。
_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

VERIFY_URL = "/api/agent-auth/verify/"
CSRF_URL = "/api/auth/csrf/"
SAME_ORIGIN = "http://testserver"


class VerifyAgentIdentityTests(TestCase):
    def _make_user(self):
        return User.objects.create_user(
            username="agent-auth-user",
            email="agent-auth-user@example.com",
            password="test-only-password-1",
        )

    def _csrf_client(self, user=None):
        """带真实 CSRF 强制的客户端（enforce=True → 中间件真实执行）；
        可选先登录。"""
        client = Client(enforce_csrf_checks=True)
        if user is not None:
            client.force_login(user)
        return client

    def _fetch_csrf_token(self, client):
        """经既有前端 CSRF token endpoint 获取真实 token（等价前端流程）。"""
        response = client.get(CSRF_URL)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["csrfToken"]

    # ── safe 方法（GET）：仅 session 判定 ────────────────────────────────

    def test_get_unauthenticated_401_minimal_payload(self):
        response = self.client.get(VERIFY_URL)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"error": "unauthenticated"})

    def test_get_authenticated_returns_only_user_id(self):
        user = self._make_user()
        self.client.force_login(user)
        response = self.client.get(VERIFY_URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"user_id": str(user.pk)})

    def test_get_response_does_not_leak_user_data(self):
        user = self._make_user()
        self.client.force_login(user)
        response = self.client.get(VERIFY_URL)
        text = response.content.decode()
        self.assertNotIn(user.username, text)
        self.assertNotIn(user.email, text)
        self.assertNotIn("username", text)
        self.assertNotIn("email", text)
        self.assertNotIn("password", text)

    def test_get_invalid_session_401(self):
        # 带一个伪造的 sessionid cookie（不对应任何 session）
        response = self.client.get(VERIFY_URL, HTTP_COOKIE="sessionid=invalid-session-id")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"error": "unauthenticated"})

    # ── unsafe 方法（POST）：真实 CSRF 校验 ──────────────────────────────

    def test_post_missing_csrf_rejected_403(self):
        user = self._make_user()
        client = self._csrf_client(user)
        response = client.post(VERIFY_URL, HTTP_ORIGIN=SAME_ORIGIN)
        self.assertEqual(response.status_code, 403)

    def test_post_wrong_csrf_rejected_403(self):
        user = self._make_user()
        client = self._csrf_client(user)
        response = client.post(VERIFY_URL, HTTP_X_CSRFTOKEN="wrong-csrf-token",
                               HTTP_ORIGIN=SAME_ORIGIN)
        self.assertEqual(response.status_code, 403)

    def test_post_valid_csrf_and_session_returns_user_id(self):
        """合法 session + 合法 CSRF + 同源 Origin → 200 且仅返回 user_id。

        （安全修正后 POST 需携带可验证浏览器来源；Agent 转发白名单保证
        浏览器 Origin 被透传，真实浏览器对 unsafe 请求总会携带 Origin。）"""
        user = self._make_user()
        client = self._csrf_client(user)
        token = self._fetch_csrf_token(client)
        response = client.post(VERIFY_URL, HTTP_X_CSRFTOKEN=token,
                               HTTP_ORIGIN=SAME_ORIGIN)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"user_id": str(user.pk)})

    def test_post_valid_csrf_without_session_401(self):
        """CSRF 合法但无 session → 401；view 内 session 判定先于来源门控，
        不泄露登录态。"""
        client = self._csrf_client()
        token = self._fetch_csrf_token(client)
        response = client.post(VERIFY_URL, HTTP_X_CSRFTOKEN=token,
                               HTTP_ORIGIN=SAME_ORIGIN)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"error": "unauthenticated"})

    def test_post_csrf_403_body_contains_no_user_data(self):
        user = self._make_user()
        client = self._csrf_client(user)
        response = client.post(VERIFY_URL, HTTP_X_CSRFTOKEN="wrong-csrf-token",
                               HTTP_ORIGIN=SAME_ORIGIN)
        self.assertEqual(response.status_code, 403)
        text = response.content.decode()
        self.assertNotIn(user.username, text)
        self.assertNotIn(user.email, text)
        self.assertNotIn("user_id", text)


class VerifyAgentOriginTests(TestCase):
    """来源校验三态（安全修正）：全部由真实 Django CSRF 机制判定。"""

    def _make_user(self):
        return User.objects.create_user(
            username="agent-origin-user",
            email="agent-origin-user@example.com",
            password="test-only-password-1",
        )

    def _logged_in_client_with_token(self):
        user = self._make_user()
        client = Client(enforce_csrf_checks=True)
        client.force_login(user)
        response = client.get(CSRF_URL)
        self.assertEqual(response.status_code, 200, response.content)
        return client, user, response.json()["csrfToken"]

    def test_post_bad_origin_rejected_by_middleware_403(self):
        """⑦' Origin 不受信任 → CsrfViewMiddleware trusted-origin 校验 403。

        中间件对携带 Origin 的 unsafe 请求无论 hop 是否 secure 都执行
        ``_origin_verified``（请求自身 origin 精确匹配或
        CSRF_TRUSTED_ORIGINS），内部 http hop 不构成绕过。"""
        client, user, token = self._logged_in_client_with_token()
        response = client.post(VERIFY_URL, HTTP_X_CSRFTOKEN=token,
                               HTTP_ORIGIN="https://evil.example")
        self.assertEqual(response.status_code, 403)
        text = response.content.decode()
        self.assertNotIn(user.username, text)
        self.assertNotIn(user.email, text)
        self.assertNotIn("user_id", text)

    def test_post_malformed_origin_variants_rejected_403(self):
        """畸形 Origin 变体（空白/"null"/非法值）同样被中间件拒绝——
        来源合法性完全由 Django CSRF 机制判定，非本 view 字符串匹配。"""
        user = self._make_user()
        for bad_origin in (" ", "null", "not-a-url"):
            client = Client(enforce_csrf_checks=True)
            client.force_login(user)
            response = client.get(CSRF_URL)
            self.assertEqual(response.status_code, 200, response.content)
            token = response.json()["csrfToken"]
            response = client.post(VERIFY_URL, HTTP_X_CSRFTOKEN=token,
                                   HTTP_ORIGIN=bad_origin)
            self.assertEqual(response.status_code, 403, bad_origin)

    def test_post_same_origin_succeeds_200(self):
        """⑧' 同源 Origin（请求自身 origin 精确匹配分支）→ 200。"""
        client, user, token = self._logged_in_client_with_token()
        response = client.post(VERIFY_URL, HTTP_X_CSRFTOKEN=token,
                               HTTP_ORIGIN="http://testserver")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"user_id": str(user.pk)})

    def test_post_https_origin_on_http_hop_rejected_403(self):
        """⑦' scheme 不匹配的同 host Origin（https://testserver）在内部
        http hop 下被拒——``_origin_verified`` 的 good_origin 按 Django
        实际 scheme（http）构造，scheme 参与精确匹配。"""
        client, user, token = self._logged_in_client_with_token()
        response = client.post(VERIFY_URL, HTTP_X_CSRFTOKEN=token,
                               HTTP_ORIGIN="https://testserver")
        self.assertEqual(response.status_code, 403)
        self.assertNotIn(user.username, response.content.decode())

    @override_settings(CSRF_TRUSTED_ORIGINS=["https://heritage.example"])
    def test_post_trusted_origin_succeeds_200(self):
        """⑧' Origin 命中 CSRF_TRUSTED_ORIGINS 精确匹配 → 200。"""
        client, user, token = self._logged_in_client_with_token()
        response = client.post(VERIFY_URL, HTTP_X_CSRFTOKEN=token,
                               HTTP_ORIGIN="https://heritage.example")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"user_id": str(user.pk)})

    def test_post_missing_origin_and_referer_403(self):
        """⑥' 有效 session + 有效 CSRF 但 Origin 与 Referer 均缺失 → 403。

        内部 http hop 下中间件不执行 secure 专属的 Referer 回退分支；
        verify view 补齐同语义来源存在性门控（403），使来源检查不被
        内部 hop 绕过。修正前该场景返回 200（来源检查被 hop 绕过的反例）。"""
        client, user, token = self._logged_in_client_with_token()
        response = client.post(VERIFY_URL, HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), {"error": "csrf_failure"})

    def test_post_https_referer_without_origin_succeeds_200(self):
        """Origin 缺失但 Referer 为 https 且 host 命中请求 host → 200。

        view 复用 ``CsrfViewMiddleware._check_referer`` 的 secure 分支规则
        （https + trusted origins / cookie domain / 请求 host），使内部
        http hop 的 Referer 语义与生产 secure hop 一致。"""
        client, user, token = self._logged_in_client_with_token()
        response = client.post(VERIFY_URL, HTTP_X_CSRFTOKEN=token,
                               HTTP_REFERER="https://testserver/plan")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"user_id": str(user.pk)})

    def test_post_insecure_referer_without_origin_403(self):
        """Origin 缺失 + http（非 secure）Referer → 403（REASON_INSECURE_REFERER
        同规则）。"""
        client, _, token = self._logged_in_client_with_token()
        response = client.post(VERIFY_URL, HTTP_X_CSRFTOKEN=token,
                               HTTP_REFERER="http://testserver/plan")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), {"error": "csrf_failure"})

    def test_post_evil_referer_without_origin_403(self):
        """Origin 缺失 + https 但 host 不受信任的 Referer → 403。"""
        client, _, token = self._logged_in_client_with_token()
        response = client.post(VERIFY_URL, HTTP_X_CSRFTOKEN=token,
                               HTTP_REFERER="https://evil.example/attack")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), {"error": "csrf_failure"})

    def test_get_without_origin_still_works(self):
        """safe 方法（GET）不做来源门控（来源校验只约束 unsafe 请求）。"""
        user = self._make_user()
        client = Client(enforce_csrf_checks=True)
        client.force_login(user)
        response = client.get(VERIFY_URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"user_id": str(user.pk)})


class CanonicalHttpStackTests(LiveServerTestCase):
    """C9：真实 Django Session/CSRF HTTP 边界 → canonical API/SSE。

    Django 使用测试专用 SQLite；canonical Harness 使用显式内存 owner 与 fake
    model。重点是跨 HTTP 的 Cookie/CSRF 转发和 canonical 路由，不连真实 MySQL、
    DashScope 或生产服务。
    """

    def _build_app(self):
        from Agent.api_v1 import CanonicalDeps, create_app
        from Agent.api_v1.auth import DjangoSessionIdentityProvider
        from Agent.core.contracts import (
            HarnessDependencies, InMemoryRuntimeEventStore, for_testing,
        )
        from Agent.domain import InMemoryArtifactService, InMemoryPlanRepository
        from Agent.runtime import (
            InMemoryHeritageHarness, ModelResponse, StaticToolCatalog,
            ToolExecutor, default_context_assembler, default_transcript_resolver,
        )
        from Agent.threads import (
            InMemoryThreadRepository, InMemoryTranscriptRepository,
            MemoryRecoveryStore,
        )

        class _Model:
            def __init__(self):
                self._step = 0

            async def step(self, request):
                self._step += 1
                if self._step == 1:
                    return ModelResponse(content="local-stack-ok", token_usage=1)
                return ModelResponse(done=True, token_usage=1)

        thread_repo = InMemoryThreadRepository()
        transcript_repo = InMemoryTranscriptRepository()
        recovery_store = MemoryRecoveryStore()
        harness_deps = HarnessDependencies(
            limits=for_testing(),
            event_store=InMemoryRuntimeEventStore(),
            tool_catalog=StaticToolCatalog(),
            context_assembler=default_context_assembler(
                transcript_resolver=default_transcript_resolver(
                    thread_repo=thread_repo, transcript_repo=transcript_repo,
                )
            ),
            checkpoint_provider=recovery_store._provider,
        )
        harness = InMemoryHeritageHarness(
            deps=harness_deps,
            thread_repo=thread_repo,
            transcript_repo=transcript_repo,
            recovery_store=recovery_store,
            model=_Model(),
            executor=ToolExecutor([], default_timeout_seconds=10),
        )
        # TestClient 的 ASGI loop 会在 context exit 时关闭；禁用 keep-alive，
        # 使每次真实 Django verify HTTP 调用在该 loop 内结束，不把空闲连接
        # 带到 unittest finally 的另一个 loop。
        http_client = httpx.AsyncClient(
            timeout=5.0, limits=httpx.Limits(max_keepalive_connections=0),
        )
        identity = DjangoSessionIdentityProvider(
            f"{self.live_server_url}{VERIFY_URL}", http_client,
        )
        plan_repo = InMemoryPlanRepository()
        deps = CanonicalDeps(
            harness=harness,
            thread_repo=thread_repo,
            transcript_repo=transcript_repo,
            plan_repo=plan_repo,
            artifact_service=InMemoryArtifactService(plan_repo),
            identity_provider=identity,
        )
        return create_app(deps), http_client

    def test_session_csrf_thread_run_and_sse_over_real_django_http(self):
        from fastapi.testclient import TestClient

        user = User.objects.create_user(
            username="canonical-stack-user", password="test-only-password-2",
        )
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(user)
        csrf = browser.get(CSRF_URL).json()["csrfToken"]
        cookie = "; ".join(
            f"{key}={morsel.value}" for key, morsel in browser.cookies.items()
        )
        headers = {
            "Cookie": cookie,
            "X-CSRFToken": csrf,
            "Origin": self.live_server_url,
        }
        app, provider_client = self._build_app()
        try:
            with TestClient(app) as api:
                created = api.post("/api/v1/threads", headers=headers, json={})
                self.assertEqual(created.status_code, 201, created.text)
                thread_id = created.json()["thread_id"]
                run = api.post(
                    f"/api/v1/threads/{thread_id}/runs",
                    headers=headers, json={"user_input": "测试本地链路"},
                )
                self.assertEqual(run.status_code, 201, run.text)
                run_id = run.json()["run_id"]
                for _ in range(30):
                    current = api.get(f"/api/v1/runs/{run_id}", headers={"Cookie": cookie})
                    self.assertEqual(current.status_code, 200, current.text)
                    if current.json()["status"] == "completed":
                        break
                    time.sleep(0.05)
                self.assertEqual(current.json()["status"], "completed")
                stream = api.get(
                    f"/api/v1/runs/{run_id}/events", headers={"Cookie": cookie},
                )
                self.assertEqual(stream.status_code, 200, stream.text)
                self.assertIn("event: done", stream.text)
                transcript = api.get(
                    f"/api/v1/threads/{thread_id}/transcript", headers={"Cookie": cookie},
                )
                self.assertEqual(transcript.status_code, 200, transcript.text)
                self.assertEqual(len(transcript.json()["messages"]), 2)
        finally:
            asyncio.run(provider_client.aclose())
