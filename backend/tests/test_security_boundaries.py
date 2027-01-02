# -*- coding: utf-8 -*-
"""公开内容权限、创作可见性、认证限流与共享重置缓存回退测试。"""
import threading
from unittest import mock

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from heritage_api.api.admin import auth_stats as admin_auth_stats
from heritage_api.api.auth import account as auth_account
from heritage_api.api.auth import captcha as auth_captcha
from heritage_api.api.auth import password_reset as auth_password_reset
from heritage_api.models import Heritage, News, Policy
from heritage_api.models.creation import UserCreation
from heritage_api.redis_utils import RedisClient


class _MemoryRedis:
    """进程内 Redis 替身：覆盖限流/验证码实际用到的命令与 TTL 语义。"""

    def __init__(self):
        self.store = {}
        self.ttl = {}

    def ping(self):
        return True

    def get(self, key):
        return self.store.get(key)

    def setex(self, key, ttl, value):
        self.store[key] = str(value)
        self.ttl[key] = ttl
        return True

    def incr(self, key):
        value = int(self.store.get(key, 0)) + 1
        self.store[key] = str(value)
        return value

    def expire(self, key, ttl):
        self.ttl[key] = ttl
        return key in self.store

    def delete(self, *keys):
        for key in keys:
            self.store.pop(key, None)
            self.ttl.pop(key, None)
        return len(keys)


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
        for endpoint, pk in (
            ("items", self.heritage.pk),
            ("news", self.news.pk),
            ("policies", self.policy.pk),
        ):
            with self.subTest(endpoint=endpoint, detail=True):
                response = self.client.get(f"/api/{endpoint}/{pk}/")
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
            {"description": "管理员更新说明", "revision": self.heritage.revision}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.heritage.refresh_from_db()
        self.assertEqual(self.heritage.description, "管理员更新说明")
        self.assertEqual(self.client.patch(
            f"/api/admin/news/{self.news.pk}/", {"title": "管理员更新资讯", "revision": self.news.revision}, format="json"
        ).status_code, 200)
        self.assertEqual(self.client.patch(
            f"/api/admin/policies/{self.policy.pk}/", {"title": "管理员更新政策", "revision": self.policy.revision}, format="json"
        ).status_code, 200)

    def test_admin_content_full_crud_lifecycle(self):
        self.client.force_authenticate(self.staff)
        cases = (
            ("items", Heritage, "/api/admin/items/",
             {"name": "管理端新建项目", "category": "传统技艺", "level": "国家级",
              "region": "西安市", "description": "新建说明"},
             {"description": "管理员修订说明"}),
            ("news", News, "/api/admin/news/",
             {"title": "管理端新建资讯", "content": "资讯正文",
              "publish_date": timezone.localdate().isoformat()},
             {"title": "管理员修订资讯"}),
            ("policies", Policy, "/api/admin/policies/",
             {"title": "管理端新建政策", "content": "政策正文",
              "issuing_authority": "测试机构",
              "publish_date": timezone.localdate().isoformat()},
             {"title": "管理员修订政策"}),
        )
        for label, model, endpoint, create_payload, patch_payload in cases:
            with self.subTest(endpoint=label):
                created = self.client.post(endpoint, create_payload, format="json")
                self.assertEqual(created.status_code, 201, created.content)
                pk = created.json()["id"]
                self.assertTrue(model.objects.filter(pk=pk).exists())
                detail = self.client.get(f"{endpoint}{pk}/")
                self.assertEqual(detail.status_code, 200, detail.content)
                updated = self.client.patch(
                    f"{endpoint}{pk}/", {**patch_payload, "revision": detail.json()["revision"]}, format="json")
                self.assertEqual(updated.status_code, 200, updated.content)
                self.assertEqual(
                    self.client.delete(f"{endpoint}{pk}/", {"revision": updated.json()["revision"]},
                                       format="json").status_code, 204)
                self.assertFalse(model.objects.get(pk=pk).is_active)
                public = endpoint.replace('/admin/', '/')
                self.assertEqual(self.client.get(f"{public}{pk}/").status_code, 404)

    def test_admin_content_crud_requires_staff(self):
        user = User.objects.create_user(
            username="content-normal", password="test-only-pass")
        self.client.force_authenticate(user)
        self.assertEqual(
            self.client.post("/api/admin/items/", {
                "name": "越权项目", "category": "传统技艺", "level": "国家级",
                "region": "西安市", "description": "说明",
            }, format="json").status_code,
            403,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/admin/news/{self.news.pk}/", {"title": "越权修改"}, format="json"
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete(f"/api/admin/policies/{self.policy.pk}/").status_code, 403)
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.title, "权限测试政策")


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

    @override_settings(DISABLE_LOGIN_RATE_LIMIT=False)
    def test_redis_runtime_exception_returns_503(self):
        redis = RedisClient()
        redis.redis_client = mock.Mock()
        redis.redis_client.ping.return_value = True
        redis.redis_client.get.side_effect = RuntimeError("redis down")
        api = APIClient()
        with mock.patch.object(auth_account, "redis_client", redis):
            response = api.post(
                "/api/auth/login/", {"email": "user@example.com"}, format="json")
        self.assertEqual(response.status_code, 503, response.content)

    @override_settings(DISABLE_LOGIN_RATE_LIMIT=False)
    def test_redis_normal_rate_limit_allows_then_returns_429(self):
        redis = RedisClient()
        redis.redis_client = _MemoryRedis()
        api = APIClient()
        cases = (
            ("post", "/api/auth/login/", {"email": "user@example.com"}, 10),
            ("post", "/api/auth/register/", {"email": "user@example.com"}, 10),
            ("post", "/api/auth/request-password-reset/",
             {"email": "user@example.com"}, 5),
            ("get", "/api/auth/captcha/generate/", {}, 20),
        )
        with mock.patch.object(auth_account, "redis_client", redis), \
             mock.patch.object(auth_password_reset, "redis_client", redis), \
             mock.patch.object(auth_captcha, "redis_client", redis), \
             mock.patch.object(auth_captcha, "generate_captcha",
                               return_value=("AB12", mock.Mock(getvalue=lambda: b"png"))):
            for method, path, payload, limit in cases:
                with self.subTest(path=path):
                    for _ in range(limit):
                        response = (getattr(api, method)(path)
                                    if method == "get"
                                    else getattr(api, method)(path, payload, format="json"))
                        self.assertNotIn(response.status_code, (429, 503), response.content)
                    blocked = (api.get(path) if method == "get"
                               else api.post(path, payload, format="json"))
                    self.assertEqual(blocked.status_code, 429, blocked.content)

    @override_settings(DISABLE_LOGIN_RATE_LIMIT=False)
    def test_admin_login_uses_working_redis_rate_limit(self):
        redis = RedisClient()
        redis.redis_client = _MemoryRedis()
        api = APIClient()
        with mock.patch.object(admin_auth_stats, "redis_client", redis):
            for _ in range(5):
                response = api.post(
                    "/api/admin/login/",
                    {"username": "missing-admin", "password": "wrong"}, format="json")
                self.assertEqual(response.status_code, 401, response.content)
            blocked = api.post(
                "/api/admin/login/",
                {"username": "missing-admin", "password": "wrong"}, format="json")
            self.assertEqual(blocked.status_code, 429, blocked.content)

    @override_settings(DISABLE_LOGIN_RATE_LIMIT=False)
    def test_login_success_with_working_redis_and_captcha(self):
        user = User.objects.create_user(
            username="redis-login", email="redis-login@example.com",
            password="StrongPass1!",
        )
        redis = RedisClient()
        redis.redis_client = _MemoryRedis()
        redis.redis_client.setex("captcha:ck-ok", 300, "AB12")
        api = APIClient()
        with mock.patch.object(auth_account, "redis_client", redis):
            response = api.post("/api/auth/login/", {
                "email": user.email, "password": "StrongPass1!",
                "captcha_key": "ck-ok", "captcha_value": "ab12",
            }, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIsNone(redis.redis_client.store.get("captcha:ck-ok"))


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

    def _request_reset_token(self):
        """签发一枚真实重置令牌（走请求流程，mock 邮件投递）。"""
        with mock.patch.object(auth_password_reset, "send_mail") as send:
            response = self.client.post(
                "/api/auth/request-password-reset/",
                {"email": self.user.email}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        token = send.call_args[0][1].split("token=", 1)[1].split()[0]
        return token, f"password_reset:{token}"

    def test_reset_replay_rejected_by_consume_gate_when_delete_fails(self):
        """删除失败时原令牌负载残留，TTL 内重放被消费门拒绝。"""
        sentinel = auth_password_reset.CONSUMED_TOKEN_SENTINEL
        token, key = self._request_reset_token()
        with mock.patch.object(cache, "delete", side_effect=RuntimeError("redis down")):
            response = self.client.post(
                "/api/auth/reset-password/",
                {"token": token, "new_password": "NewStrongPass1!"},
                format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotIn(sentinel, response.content.decode())
        # 删除失败 → 原令牌负载仍在；消费门键已占，重放走门拒绝。
        self.assertIsInstance(cache.get(key), dict)
        self.assertEqual(cache.get(f"{key}:consumed"), sentinel)
        replay = self.client.post(
            "/api/auth/reset-password/",
            {"token": token, "new_password": "AnotherPass1!"},
            format="json")
        self.assertEqual(replay.status_code, 400, replay.content)
        self.assertNotIn(sentinel, replay.content.decode())
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("NewStrongPass1!"))

    def test_concurrent_consumption_succeeds_exactly_once(self):
        """并发抢占同一令牌消费权恰一次成功（cache.add 原子语义）。"""
        results = []
        barrier = threading.Barrier(4)

        def consume():
            barrier.wait()
            results.append(auth_password_reset._consume_reset_token(
                "password_reset:concurrent-token"))

        threads = [threading.Thread(target=consume) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(results), 4)
        self.assertEqual(sum(1 for ok in results if ok), 1,
                         "并发竞争下必须恰有一个请求抢占成功")

    def test_gate_already_taken_rejects_second_request_without_password_change(self):
        """消费门已被并发请求占用：第二个请求 400 且密码未被改动。"""
        token, key = self._request_reset_token()
        cache.add(f"{key}:consumed", auth_password_reset.CONSUMED_TOKEN_SENTINEL, 900)
        response = self.client.post(
            "/api/auth/reset-password/",
            {"token": token, "new_password": "NewStrongPass1!"},
            format="json")
        self.assertEqual(response.status_code, 400, response.content)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("OldPass1!"))
        # 原令牌负载未被第二个请求删除。
        self.assertIsInstance(cache.get(key), dict)

    def test_consume_cache_failure_is_fail_closed(self):
        """消费门写入异常时 503，密码未被改动（不出现已改密未消费状态）。"""
        token, key = self._request_reset_token()
        with mock.patch.object(cache, "add", side_effect=RuntimeError("redis down")):
            response = self.client.post(
                "/api/auth/reset-password/",
                {"token": token, "new_password": "NewStrongPass1!"},
                format="json")
        self.assertEqual(response.status_code, 503, response.content)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("OldPass1!"))

    def test_weak_password_rejection_does_not_consume_token(self):
        """密码强度校验失败不消费令牌：修正密码后同一令牌仍可用。"""
        token, key = self._request_reset_token()
        weak = self.client.post(
            "/api/auth/reset-password/",
            {"token": token, "new_password": "123"},
            format="json")
        self.assertEqual(weak.status_code, 400, weak.content)
        self.assertIsInstance(cache.get(key), dict)
        self.assertIsNone(cache.get(f"{key}:consumed"))
        retry = self.client.post(
            "/api/auth/reset-password/",
            {"token": token, "new_password": "NewStrongPass1!"},
            format="json")
        self.assertEqual(retry.status_code, 200, retry.content)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("NewStrongPass1!"))

    def test_reset_rejects_unknown_and_expired_tokens(self):
        """错误/过期令牌一律 400，响应不回显缓存内容或哨兵。"""
        sentinel = auth_password_reset.CONSUMED_TOKEN_SENTINEL
        _, key = self._request_reset_token()
        # 过期：令牌条目按 TTL 消失（get 为 None）。
        cache.set(key, {"user_id": self.user.id}, -1)
        self.assertIsNone(cache.get(key))
        for token in ("totally-wrong-token", "a" * 32):
            response = self.client.post(
                "/api/auth/reset-password/",
                {"token": token, "new_password": "NewStrongPass1!"},
                format="json")
            self.assertEqual(response.status_code, 400, response.content)
            self.assertNotIn(sentinel, response.content.decode())
        # 已消费（条目消失）的令牌同样拒绝。
        token, key = self._request_reset_token()
        cache.delete(key)
        response = self.client.post(
            "/api/auth/reset-password/",
            {"token": token, "new_password": "NewStrongPass1!"},
            format="json")
        self.assertEqual(response.status_code, 400, response.content)
