# -*- coding: utf-8 -*-
"""公开内容权限、创作可见性、认证限流与共享重置缓存回退测试。"""
from unittest import mock

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from heritage_api.api.auth import account as auth_account
from heritage_api.api.auth import password_reset as auth_password_reset
from heritage_api.models import Heritage, News, Policy
from heritage_api.creation_models import UserCreation
from heritage_api.redis_utils import RedisClient


class PublicContentPermissionTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            username="content-admin", password="test-only-pass", is_staff=True,
        )
        self.heritage = Heritage.objects.create(
            name="权限测试项目", category="传统技艺", level="国家级",
            region="西安市", description="说明",
        )
        self.news = News.objects.create(
            title="权限测试资讯", content="正文", publish_date=timezone.now(),
        )
        self.policy = Policy.objects.create(
            title="权限测试政策", content="正文", issuing_authority="测试机构",
            publish_date=timezone.localdate(),
        )
        self.client = APIClient()

    def test_public_endpoints_are_readable_anonymously(self):
        for endpoint in ("items", "news", "policies"):
            with self.subTest(endpoint=endpoint):
                response = self.client.get(f"/api/{endpoint}/")
                self.assertEqual(response.status_code, 200, response.content)

    def test_anonymous_writes_are_rejected_on_public_content(self):
        for endpoint in ("items", "news", "policies"):
            with self.subTest(endpoint=endpoint):
                response = self.client.post(f"/api/{endpoint}/", {}, format="json")
                self.assertEqual(response.status_code, 403, response.content)
        for endpoint, pk in (
            ("items", self.heritage.pk),
            ("news", self.news.pk),
            ("policies", self.policy.pk),
        ):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(
                    self.client.delete(f"/api/{endpoint}/{pk}/").status_code, 403)

    def test_public_write_endpoints_are_closed_for_staff_too(self):
        self.client.force_authenticate(self.staff)
        for endpoint, pk in (
            ("items", self.heritage.pk),
            ("news", self.news.pk),
            ("policies", self.policy.pk),
        ):
            with self.subTest(endpoint=endpoint):
                response = self.client.patch(
                    f"/api/{endpoint}/{pk}/", {}, format="json")
                self.assertEqual(response.status_code, 403, response.content)

    def test_admin_content_endpoints_remain_available_for_staff(self):
        self.client.force_authenticate(self.staff)
        response = self.client.patch(
            f"/api/admin/items/{self.heritage.pk}/",
            {"description": "管理员更新说明"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.heritage.refresh_from_db()
        self.assertEqual(self.heritage.description, "管理员更新说明")
        self.assertEqual(self.client.patch(
            f"/api/admin/news/{self.news.pk}/", {"title": "管理员更新资讯"}, format="json"
        ).status_code, 200)
        self.assertEqual(self.client.patch(
            f"/api/admin/policies/{self.policy.pk}/", {"title": "管理员更新政策"}, format="json"
        ).status_code, 200)


class CreationVisibilityTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="visibility-owner", password="test-only")
        self.other = User.objects.create_user(username="visibility-other", password="test-only")
        self.staff = User.objects.create_user(
            username="visibility-staff", password="test-only", is_staff=True,
        )
        self.public = UserCreation.objects.create(
            author=self.owner, title="公开作品", description="说明", type="article",
            status="published", is_public=True,
        )
        self.private_published = UserCreation.objects.create(
            author=self.owner, title="私密已发布", description="说明", type="article",
            status="published", is_public=False,
        )
        self.draft = UserCreation.objects.create(
            author=self.owner, title="草稿", description="说明", type="article",
            status="draft", is_public=False,
        )
        self.anonymous = APIClient()

    def _ids(self, client):
        response = client.get("/api/creations/?page_size=100")
        self.assertEqual(response.status_code, 200, response.content)
        return {row["id"] for row in response.json()["results"]}

    def test_anonymous_and_other_user_only_see_public_published_works(self):
        expected = {self.public.pk}
        self.assertEqual(self._ids(self.anonymous), expected)
        other = APIClient()
        other.force_authenticate(self.other)
        self.assertEqual(self._ids(other), expected)
        for hidden in (self.private_published, self.draft):
            self.assertEqual(self.anonymous.get(f"/api/creations/{hidden.pk}/").status_code, 404)
            self.assertEqual(other.get(f"/api/creations/{hidden.pk}/").status_code, 404)
        self.assertEqual(self.anonymous.get(f"/api/creations/{self.public.pk}/").status_code, 200)

    def test_owner_and_staff_see_private_works(self):
        owner = APIClient()
        owner.force_authenticate(self.owner)
        self.assertEqual(self._ids(owner), {self.public.pk, self.private_published.pk, self.draft.pk})
        for work in (self.private_published, self.draft):
            self.assertEqual(owner.get(f"/api/creations/{work.pk}/").status_code, 200)
        staff = APIClient()
        staff.force_authenticate(self.staff)
        self.assertEqual(self._ids(staff), {self.public.pk, self.private_published.pk, self.draft.pk})

    def test_other_user_cannot_update_or_delete_public_work(self):
        other = APIClient()
        other.force_authenticate(self.other)
        response = other.patch(
            f"/api/creations/{self.public.pk}/", {"title": "越权修改"}, format="json")
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(
            other.delete(f"/api/creations/{self.public.pk}/").status_code, 403)
        self.public.refresh_from_db()
        self.assertEqual(self.public.title, "公开作品")
        owner = APIClient()
        owner.force_authenticate(self.owner)
        self.assertEqual(
            owner.patch(f"/api/creations/{self.public.pk}/", {"title": "作者修改"}, format="json").status_code,
            200)
        staff = APIClient()
        staff.force_authenticate(self.staff)
        self.assertEqual(
            staff.patch(f"/api/creations/{self.public.pk}/", {"title": "管理员修改"}, format="json").status_code,
            200)

    def test_private_work_id_cannot_be_used_for_interactions(self):
        other = APIClient()
        other.force_authenticate(self.other)
        self.assertEqual(
            other.post("/api/creation-likes/toggle/", {"creation_id": self.draft.pk}, format="json").status_code,
            404,
        )
        self.assertEqual(
            other.post("/api/creation-favorites/toggle/", {"creation_id": self.draft.pk}, format="json").status_code,
            404,
        )
        self.assertEqual(
            other.post(
                "/api/creation-comments/",
                {"creation_id": self.draft.pk, "content": "不应可见的评论"},
                format="json",
            ).status_code,
            404,
        )


class AuthFailClosedTests(TestCase):
    def test_redis_unavailable_fails_closed(self):
        client = RedisClient()
        with mock.patch.object(client, "is_available", return_value=False):
            status = client.check_rate_limit("login", "127.0.0.1", 10, 60)
        self.assertFalse(status["allowed"])
        self.assertTrue(status["unavailable"])

    def test_redis_exception_fails_closed(self):
        client = RedisClient()
        client.redis_client = mock.Mock()
        client.redis_client.get.side_effect = RuntimeError("down")
        with mock.patch.object(client, "is_available", return_value=True):
            status = client.check_rate_limit("login", "127.0.0.1", 10, 60)
        self.assertFalse(status["allowed"])
        self.assertTrue(status["unavailable"])

    @override_settings(DISABLE_LOGIN_RATE_LIMIT=False)
    def test_rate_limited_endpoints_return_503_when_redis_unavailable(self):
        api = APIClient()
        with mock.patch.object(auth_account.redis_client, "is_available", return_value=False):
            for path, payload in (
                ("/api/auth/login/", {"email": "user@example.com", "password": "x"}),
                ("/api/auth/register/", {"email": "user@example.com", "password": "x"}),
                ("/api/auth/request-password-reset/", {"email": "user@example.com"}),
                ("/api/auth/captcha/generate/", {}),
            ):
                with self.subTest(path=path):
                    if path.endswith("captcha/generate/"):
                        response = api.get(path)
                    else:
                        response = api.post(path, payload, format="json")
                    self.assertEqual(response.status_code, 503, response.content)


@override_settings(
    DISABLE_LOGIN_RATE_LIMIT=True,
    FRONTEND_URL="http://frontend.example",
    CSRF_TRUSTED_ORIGINS=["http://frontend.example"],
    ALLOWED_HOSTS=["testserver"],
)
class PasswordResetConsumeTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            username="reset-consume", email="reset-consume@example.com",
            password="OldPass1!",
        )
        self.client = APIClient()

    def test_reset_token_is_stored_in_cache_and_consumed_once(self):
        with mock.patch.object(auth_password_reset, "send_mail") as send:
            response = self.client.post(
                "/api/auth/request-password-reset/", {"email": self.user.email}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        body = send.call_args[0][1]
        self.assertIn("/pages/reset-password.html?token=", body)
        token = body.split("token=", 1)[1].split()[0]
        key = f"password_reset:{token}"
        self.assertIsNotNone(cache.get(key))
        response = self.client.post(
            "/api/auth/reset-password/",
            {"token": token, "new_password": "NewStrongPass1!"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIsNone(cache.get(key))
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("NewStrongPass1!"))
        replay = self.client.post(
            "/api/auth/reset-password/",
            {"token": token, "new_password": "AnotherPass1!"},
            format="json",
        )
        self.assertEqual(replay.status_code, 400)
