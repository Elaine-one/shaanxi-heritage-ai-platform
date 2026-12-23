# -*- coding: utf-8 -*-
"""认证账户流测试：注册/登录/登出/用户信息/安全状态/验证码/密码重置。

Redis 行为全部以 mock 替代（测试环境不依赖真实 Redis）；
限流相关检查通过 DISABLE_LOGIN_RATE_LIMIT 跳过，Redis 失败关闭
（503）语义另由 test_security_boundaries 覆盖。
"""
import base64
from io import BytesIO
from unittest import mock

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from heritage_api.api.auth import account as auth_account
from heritage_api.api.auth import captcha as auth_captcha
from heritage_api.api.auth import password_reset as auth_password_reset

VALID_PASSWORD = "StrongPass1!"


def _captcha_patched(correct="AB12"):
    return (
        mock.patch.object(auth_account.redis_client, "get_captcha", return_value=correct),
        mock.patch.object(auth_account.redis_client, "delete_captcha"),
    )


@override_settings(DISABLE_LOGIN_RATE_LIMIT=True)
class RegisterFlowTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.payload = {
            "email": "new-user@example.com",
            "password": VALID_PASSWORD,
            "captcha_key": "captcha-key",
            "captcha_value": "ab12",
        }

    def test_register_success_creates_user_with_generated_username(self):
        get_p, del_p = _captcha_patched()
        with get_p, del_p as delete_captcha:
            response = self.client.post("/api/auth/register/", self.payload, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertEqual(body["message"], "注册成功")
        user = User.objects.get(email="new-user@example.com")
        self.assertEqual(user.username, "new-user")
        delete_captcha.assert_called_once_with("captcha-key")

    def test_register_rejects_duplicate_email_case_insensitive(self):
        User.objects.create_user(
            username="existing", email="NEW-USER@example.com", password="Existing1!")
        get_p, del_p = _captcha_patched()
        with get_p, del_p:
            response = self.client.post("/api/auth/register/", self.payload, format="json")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["message"], "邮箱已被注册")

    def test_register_rejects_wrong_captcha(self):
        get_p, del_p = _captcha_patched(correct="ZZ99")
        with get_p, del_p:
            response = self.client.post("/api/auth/register/", self.payload, format="json")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["message"], "验证码错误")

    def test_register_rejects_missing_fields(self):
        response = self.client.post("/api/auth/register/", {}, format="json")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["message"], "请提供邮箱、密码和验证码")

    def test_register_rejects_invalid_email_format(self):
        get_p, del_p = _captcha_patched()
        payload = dict(self.payload, email="not-an-email")
        with get_p, del_p:
            response = self.client.post("/api/auth/register/", payload, format="json")
        self.assertEqual(response.status_code, 400, response.content)

    def test_register_rejects_short_numeric_email_local_part(self):
        get_p, del_p = _captcha_patched()
        payload = dict(self.payload, email="123@example.com")
        with get_p, del_p:
            response = self.client.post("/api/auth/register/", payload, format="json")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("纯数字", response.json()["message"])

    def test_register_rejects_weak_password(self):
        get_p, del_p = _captcha_patched()
        payload = dict(self.payload, password="weakpassword")
        with get_p, del_p:
            response = self.client.post("/api/auth/register/", payload, format="json")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("密码必须", response.json()["message"])


@override_settings(DISABLE_LOGIN_RATE_LIMIT=True)
class LoginFlowTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="login-user", email="login-user@example.com",
            password=VALID_PASSWORD)
        self.client = APIClient()
        self.payload = {
            "email": "login-user@example.com",
            "password": VALID_PASSWORD,
            "captcha_key": "captcha-key",
            "captcha_value": "ab12",
        }

    def _login(self, payload=None, locked=False):
        with mock.patch.object(auth_account.redis_client, "get_captcha", return_value="AB12"), \
             mock.patch.object(auth_account.redis_client, "delete_captcha"), \
             mock.patch.object(auth_account.redis_client, "is_login_locked",
                               return_value={"locked": locked, "remaining_minutes": 5}), \
             mock.patch.object(auth_account.redis_client, "reset_login_attempts") as reset, \
             mock.patch.object(auth_account.redis_client, "incr_login_attempts",
                               return_value=1) as incr:
            response = self.client.post(
                "/api/auth/login/", payload or self.payload, format="json")
        return response, reset, incr

    def test_login_success(self):
        response, reset, incr = self._login()
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["message"], "登录成功")
        self.assertEqual(body["id"], self.user.pk)
        reset.assert_called_once_with("login-user@example.com", "127.0.0.1")
        incr.assert_not_called()

    def test_login_wrong_password_counts_attempt(self):
        response, reset, incr = self._login(payload=dict(self.payload, password="WrongPass1!"))
        self.assertEqual(response.status_code, 401, response.content)
        self.assertEqual(response.json()["message"], "邮箱或密码错误")
        incr.assert_called_once_with("login-user@example.com", "127.0.0.1")
        reset.assert_not_called()

    def test_login_unknown_email_counts_attempt_without_user_enumeration(self):
        response, _, incr = self._login(payload=dict(self.payload, email="ghost@example.com"))
        self.assertEqual(response.status_code, 401, response.content)
        self.assertEqual(response.json()["message"], "邮箱或密码错误")
        incr.assert_called_once()

    def test_login_rejects_wrong_captcha(self):
        with mock.patch.object(auth_account.redis_client, "get_captcha",
                               return_value="ZZ99"), \
             mock.patch.object(auth_account.redis_client, "delete_captcha"):
            response = self.client.post("/api/auth/login/", self.payload, format="json")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["message"], "验证码错误")

    def test_login_locked_returns_429(self):
        response, _, _ = self._login(locked=True)
        self.assertEqual(response.status_code, 429, response.content)
        self.assertIn("登录失败次数过多", response.json()["message"])

    def test_login_disabled_account_is_rejected_by_authentication(self):
        # ModelBackend 拒绝非活跃用户，authenticate 返回 None → 401；
        # 代码中的 403 分支为自定义后端放行时的防御路径。
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        response, _, _ = self._login()
        self.assertEqual(response.status_code, 401, response.content)
        self.assertEqual(response.json()["message"], "邮箱或密码错误")


class AuthenticatedUserTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="session-user", email="session@example.com",
            password=VALID_PASSWORD, is_staff=False)
        self.client = APIClient()

    def test_logout_clears_authentication(self):
        self.client.force_authenticate(self.user)
        response = self.client.post("/api/auth/logout/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["message"], "已成功登出")

    def test_get_user_info_returns_minimal_fields(self):
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/auth/user/")
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["id"], self.user.pk)
        self.assertEqual(body["username"], "session-user")
        self.assertEqual(body["email"], "session@example.com")
        self.assertFalse(body["is_staff"])
        self.assertFalse(body["is_superuser"])

    def test_get_security_status_returns_account_overview(self):
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/auth/security-status/")
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["username"], "session-user")
        self.assertTrue(body["is_active"])
        self.assertEqual(body["recent_logins"], [])

    def test_user_endpoints_require_authentication(self):
        for path in ("/api/auth/logout/", "/api/auth/user/", "/api/auth/security-status/"):
            with self.subTest(path=path):
                method = "post" if path.endswith("logout/") else "get"
                response = getattr(self.client, method)(path)
                self.assertIn(response.status_code, (401, 403))


@override_settings(DISABLE_LOGIN_RATE_LIMIT=True)
class CaptchaFlowTests(TestCase):
    def setUp(self):
        self.client = APIClient()

    def test_generate_captcha_returns_key_and_image(self):
        buffer = BytesIO(b"fake-png-bytes")
        with mock.patch.object(auth_captcha, "generate_captcha",
                               return_value=("AB12", buffer)), \
             mock.patch.object(auth_captcha.redis_client, "set_captcha",
                               return_value=True) as set_captcha:
            response = self.client.get("/api/auth/captcha/generate/")
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["message"], "验证码生成成功")
        self.assertTrue(body["captcha_key"])
        self.assertEqual(
            base64.b64decode(body["captcha_image"]), b"fake-png-bytes")
        set_captcha.assert_called_once_with(body["captcha_key"], "AB12")

    def test_generate_captcha_fails_closed_when_store_unavailable(self):
        buffer = BytesIO(b"fake-png-bytes")
        with mock.patch.object(auth_captcha, "generate_captcha",
                               return_value=("AB12", buffer)), \
             mock.patch.object(auth_captcha.redis_client, "set_captcha",
                               return_value=False):
            response = self.client.get("/api/auth/captcha/generate/")
        self.assertEqual(response.status_code, 503, response.content)

    def test_generate_captcha_reports_failure_when_renderer_unavailable(self):
        with mock.patch.object(auth_captcha, "generate_captcha",
                               return_value=(None, None)):
            response = self.client.get("/api/auth/captcha/generate/")
        self.assertEqual(response.status_code, 500, response.content)

    def test_verify_captcha_accepts_correct_value(self):
        with mock.patch.object(auth_captcha.redis_client, "get_captcha",
                               return_value="AB12"), \
             mock.patch.object(auth_captcha.redis_client, "delete_captcha") as delete:
            response = self.client.post(
                "/api/auth/captcha/verify/",
                {"captcha_key": "k", "captcha_value": "ab12"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["valid"])
        delete.assert_called_once_with("k")

    def test_verify_captcha_rejects_wrong_value_and_consumes_code(self):
        with mock.patch.object(auth_captcha.redis_client, "get_captcha",
                               return_value="AB12"), \
             mock.patch.object(auth_captcha.redis_client, "delete_captcha") as delete:
            response = self.client.post(
                "/api/auth/captcha/verify/",
                {"captcha_key": "k", "captcha_value": "zz99"}, format="json")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(response.json()["valid"])
        delete.assert_called_once_with("k")

    def test_verify_captcha_reports_expired_code(self):
        with mock.patch.object(auth_captcha.redis_client, "get_captcha",
                               return_value=None), \
             mock.patch.object(auth_captcha.redis_client, "delete_captcha"):
            response = self.client.post(
                "/api/auth/captcha/verify/",
                {"captcha_key": "k", "captcha_value": "ab12"}, format="json")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(response.json()["valid"])
        self.assertEqual(response.json()["message"], "验证码已过期或无效")


@override_settings(DISABLE_LOGIN_RATE_LIMIT=True)
class PasswordResetFlowTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            username="reset-flow-user", email="reset-flow@example.com",
            password="OldPass1!")
        self.client = APIClient()

    def test_request_reset_unknown_email_returns_generic_message(self):
        response = self.client.post(
            "/api/auth/request-password-reset/", {"email": "ghost@example.com"},
            format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            response.json()["message"], "如果邮箱存在，重置链接将发送到您的邮箱")

    def test_request_reset_stores_token_and_sends_mail(self):
        with mock.patch.object(auth_password_reset, "send_mail") as send:
            response = self.client.post(
                "/api/auth/request-password-reset/",
                {"email": "reset-flow@example.com"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(send.called)
        body = send.call_args[0][1]
        self.assertIn("/pages/reset-password.html?token=", body)
        token = body.split("token=", 1)[1].split()[0]
        self.assertIsNotNone(cache.get(f"password_reset:{token}"))

    def test_request_reset_returns_500_when_mail_delivery_fails(self):
        with mock.patch.object(auth_password_reset, "send_mail",
                               side_effect=RuntimeError("smtp down")):
            response = self.client.post(
                "/api/auth/request-password-reset/",
                {"email": "reset-flow@example.com"}, format="json")
        self.assertEqual(response.status_code, 500, response.content)
        self.assertEqual(response.json()["message"], "邮件发送失败，请稍后重试")

    def test_request_reset_fails_closed_when_token_store_write_fails(self):
        with mock.patch.object(auth_password_reset.cache, "set",
                               side_effect=RuntimeError("cache down")):
            response = self.client.post(
                "/api/auth/request-password-reset/",
                {"email": "reset-flow@example.com"}, format="json")
        self.assertEqual(response.status_code, 503, response.content)

    def test_reset_rejects_invalid_token(self):
        response = self.client.post("/api/auth/reset-password/", {
            "token": "missing-token", "new_password": "NewStrongPass1!",
        }, format="json")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["message"], "重置令牌无效或已过期")

    def test_reset_rejects_weak_password_without_consuming_token(self):
        with mock.patch.object(auth_password_reset, "send_mail") as send:
            self.client.post("/api/auth/request-password-reset/",
                             {"email": "reset-flow@example.com"}, format="json")
        token = send.call_args[0][1].split("token=", 1)[1].split()[0]
        key = f"password_reset:{token}"

        response = self.client.post("/api/auth/reset-password/", {
            "token": token, "new_password": "weakpassword",
        }, format="json")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIsNotNone(cache.get(key))
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("OldPass1!"))

    def test_reset_changes_password_and_consumes_token_once(self):
        with mock.patch.object(auth_password_reset, "send_mail") as send:
            self.client.post("/api/auth/request-password-reset/",
                             {"email": "reset-flow@example.com"}, format="json")
        token = send.call_args[0][1].split("token=", 1)[1].split()[0]
        key = f"password_reset:{token}"

        response = self.client.post("/api/auth/reset-password/", {
            "token": token, "new_password": "NewStrongPass1!",
        }, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("NewStrongPass1!"))
        self.assertIsNone(cache.get(key))

        replay = self.client.post("/api/auth/reset-password/", {
            "token": token, "new_password": "AnotherStrong1!",
        }, format="json")
        self.assertEqual(replay.status_code, 400, replay.content)

    def test_reset_fails_closed_when_token_store_read_fails(self):
        with mock.patch.object(auth_password_reset.cache, "get",
                               side_effect=RuntimeError("cache down")):
            response = self.client.post("/api/auth/reset-password/", {
                "token": "any-token", "new_password": "NewStrongPass1!",
            }, format="json")
        self.assertEqual(response.status_code, 503, response.content)
