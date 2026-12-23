# -*- coding: utf-8 -*-
"""Agent → Django 内部身份验证 endpoint 测试。

覆盖（请求来源的三种状态）：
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

from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings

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

    def test_get_authenticated_returns_user_id_and_own_username(self):
        """200 载荷 = user_id + 自身 username（信息量等价 /profile/me；
        username 仅供 Agent 侧审计归档键的可读段，不参与身份判定）。"""
        user = self._make_user()
        self.client.force_login(user)
        response = self.client.get(VERIFY_URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"user_id": str(user.pk),
                                           "username": user.get_username()})

    def test_get_response_does_not_leak_user_data(self):
        """不泄露敏感资料：email/密码/会话信息不出现；username 是调用者
        自身信息（等价 /profile/me），不属敏感泄露。"""
        user = self._make_user()
        self.client.force_login(user)
        response = self.client.get(VERIFY_URL)
        text = response.content.decode()
        self.assertNotIn(user.email, text)
        self.assertNotIn("email", text)
        self.assertNotIn("password", text)
        self.assertEqual(response.json().get("username"), user.get_username())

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
        """合法 session + 合法 CSRF + 同源 Origin → 200 返回 user_id 与
        自身 username。

        （安全修正后 POST 需携带可验证浏览器来源；Agent 转发白名单保证
        浏览器 Origin 被透传，真实浏览器对 unsafe 请求总会携带 Origin。）"""
        user = self._make_user()
        client = self._csrf_client(user)
        token = self._fetch_csrf_token(client)
        response = client.post(VERIFY_URL, HTTP_X_CSRFTOKEN=token,
                               HTTP_ORIGIN=SAME_ORIGIN)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"user_id": str(user.pk),
                                           "username": user.get_username()})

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
        self.assertEqual(response.json(), {"user_id": str(user.pk),
                                           "username": user.get_username()})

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
        self.assertEqual(response.json(), {"user_id": str(user.pk),
                                           "username": user.get_username()})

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
        self.assertEqual(response.json(), {"user_id": str(user.pk),
                                           "username": user.get_username()})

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
        self.assertEqual(response.json(), {"user_id": str(user.pk),
                                           "username": user.get_username()})
