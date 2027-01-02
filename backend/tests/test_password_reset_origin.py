# -*- coding: utf-8 -*-
"""Password reset link origin validation and register error redaction."""
from unittest import mock

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from heritage_api.api.auth import account as auth_account
from heritage_api.api.auth import password_reset as auth_password_reset

RESET_URL = "/api/auth/request-password-reset/"
REGISTER_URL = "/api/auth/register/"


@override_settings(
    DISABLE_LOGIN_RATE_LIMIT=True,
    FRONTEND_URL="http://frontend.example",
    CSRF_TRUSTED_ORIGINS=["http://localhost:3000", "http://192.168.183.232"],
    ALLOWED_HOSTS=["testserver"],
)
class PasswordResetOriginTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            username="reset-user", email="reset-user@example.com", password="test-only-pass")
        self.client = APIClient()

    def _reset_mail(self, **extra):
        with mock.patch.object(auth_password_reset, "send_mail") as send:
            response = self.client.post(RESET_URL, {"email": self.user.email}, format="json", **extra)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(send.called)
        return send.call_args[0][1]

    def test_untrusted_origin_and_referer_fall_back_to_configured_frontend(self):
        for headers in (
            {"HTTP_ORIGIN": "https://evil.example"},
            {"HTTP_REFERER": "https://evil.example/pages/login.html"},
            {"HTTP_ORIGIN": "null"},
            {"HTTP_ORIGIN": "https://evil.example@frontend.example"},
        ):
            body = self._reset_mail(**headers)
            self.assertNotIn("evil.example", body)
            self.assertIn("http://frontend.example/pages/reset-password.html?token=", body)

    def test_trusted_origin_is_preserved(self):
        body = self._reset_mail(HTTP_ORIGIN="http://localhost:3000")
        self.assertIn("http://localhost:3000/pages/reset-password.html?token=", body)
        body = self._reset_mail(HTTP_REFERER="http://192.168.183.232/pages/login.html")
        self.assertIn("http://192.168.183.232/pages/reset-password.html?token=", body)

    def test_register_failure_does_not_echo_exception_text(self):
        with mock.patch.object(auth_account.redis_client, "get_captcha", return_value="AB12"), \
             mock.patch.object(auth_account.redis_client, "delete_captcha"), \
             mock.patch.object(User.objects, "create_user", side_effect=RuntimeError("secret-db-detail")):
            response = self.client.post(REGISTER_URL, {
                "email": "new-user@example.com",
                "password": "StrongPass1!",
                "captcha_key": "captcha-key",
                "captcha_value": "ab12",
            }, format="json")
        self.assertEqual(response.status_code, 500)
        self.assertIn("注册失败", response.json()["message"])
        self.assertNotIn("secret-db-detail", response.content.decode())
