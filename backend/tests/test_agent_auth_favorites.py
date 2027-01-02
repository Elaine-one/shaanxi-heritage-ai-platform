# -*- coding: utf-8 -*-
"""Agent → Django 收藏 allow-list bridge endpoint 测试。

覆盖 ``/api/agent-auth/favorites/``（``agent_favorites_allowlist``）：
- 未认证 GET → 401 最小 payload（不区分"未登录"与"session 过期"）；
- POST 无 CSRF → 403（真实 ``CsrfViewMiddleware`` 拒绝）；合法 CSRF +
  session 的 POST/PUT/DELETE → 405（无写路径）；
- 认证 GET → 200 且仅返回 allow-list 字段：``user_id``（session 用户）+
  ``favorites``（``heritage-<pk>`` 稳定 ID、名称、类别、地域、缩略图引用、
  ``is_public=True``）；排序 ``-created_at, pk``；
- 绝不泄露：用户名/邮箱/密码、经纬度、gallery、description、SQL 细节；
- 两用户收藏隔离；空收藏为正常 ``[]``；
- ``main_image_url`` 为 None → ``""``（``or ""`` 归一化）；
- 收藏查询异常 → 503 ``favorites_unavailable``（fail-closed，不泄露异常
  细节）。

不连接真实 MySQL/Redis：数据库为 sqlite 内存库
（``heritage_project.test_settings``）。
"""

from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.utils import timezone

from heritage_api.models import Heritage, UserFavorite

FAVORITES_URL = "/api/agent-auth/favorites/"
CSRF_URL = "/api/auth/csrf/"
SAME_ORIGIN = "http://testserver"


class AgentFavoritesAllowlistTests(TestCase):
    def _make_user(self, username="favorites-bridge-user"):
        return User.objects.create_user(
            username=username,
            email=f"{username}@example.com",
            password="test-only-password-1",
        )

    def _heritage(self, name, category="传统戏剧", region="陕西", image=None):
        item = Heritage.objects.create(
            name=name, category=category, region=region,
            description=f"{name}的测试描述文本",
        )
        if image:
            from heritage_api.models import Asset, Source, ProjectImage
            asset = Asset.objects.create(sha256="a" * 64, path=image, size=10)
            source = Source.objects.create(id="test", title="测试图源", url="")
            ProjectImage.objects.create(id="cover", project=item, asset=asset, source=source, position=0)
        return item

    def _favorite(self, user, heritage, *, created_at=None):
        favorite = UserFavorite.objects.create(user=user, heritage=heritage)
        if created_at is not None:
            favorite.created_at = created_at
            favorite.save(update_fields=["created_at"])
        return favorite

    def _logged_in_client_with_token(self, user):
        client = Client(enforce_csrf_checks=True)
        client.force_login(user)
        response = client.get(CSRF_URL)
        self.assertEqual(response.status_code, 200, response.content)
        return client, response.json()["csrfToken"]

    # ── 认证与写路径拒绝 ────────────────────────────────────────────────

    def test_get_unauthenticated_401_minimal_payload(self):
        response = self.client.get(FAVORITES_URL)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"error": "unauthenticated"})

    def test_get_invalid_session_401(self):
        response = self.client.get(
            FAVORITES_URL, HTTP_COOKIE="sessionid=invalid-session-id",
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"error": "unauthenticated"})

    def test_post_without_csrf_rejected_403(self):
        """unsafe 请求先过真实 CsrfViewMiddleware（无 token → 403）。"""
        user = self._make_user()
        client = Client(enforce_csrf_checks=True)
        client.force_login(user)
        response = client.post(FAVORITES_URL, HTTP_ORIGIN=SAME_ORIGIN)
        self.assertEqual(response.status_code, 403)

    def test_post_with_valid_csrf_reaches_view_then_405(self):
        user = self._make_user()
        client, token = self._logged_in_client_with_token(user)
        response = client.post(FAVORITES_URL, HTTP_X_CSRFTOKEN=token,
                               HTTP_ORIGIN=SAME_ORIGIN)
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response.json(), {"error": "method_not_allowed"})

    def test_put_and_delete_with_valid_csrf_405(self):
        user = self._make_user()
        client, token = self._logged_in_client_with_token(user)
        for method in ("put", "delete"):
            response = getattr(client, method)(
                FAVORITES_URL, HTTP_X_CSRFTOKEN=token,
                HTTP_ORIGIN=SAME_ORIGIN,
            )
            self.assertEqual(response.status_code, 405, method)

    # ── allow-list 投影 ─────────────────────────────────────────────────

    def test_get_returns_allowlist_projection_only(self):
        user = self._make_user()
        heritage_a = self._heritage("西安鼓乐", category="传统音乐",
                                    region="西安",
                                    image="heritage_images/test/a.jpg")
        heritage_b = self._heritage("凤翔泥塑", category="传统美术",
                                    region="宝鸡")
        self._favorite(user, heritage_b)
        self._favorite(user, heritage_a,
                       created_at=timezone.now() - timedelta(hours=3))
        self.client.force_login(user)
        response = self.client.get(FAVORITES_URL)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(set(payload), {"user_id", "favorites"})
        self.assertEqual(payload["user_id"], str(user.pk))
        self.assertEqual(payload["favorites"], [
            {
                "heritage_id": f"heritage-{heritage_b.pk}",
                "name": "凤翔泥塑",
                "category": "传统美术",
                "region": "宝鸡",
                "image": "",
                "is_public": True,
            },
            {
                "heritage_id": f"heritage-{heritage_a.pk}",
                "name": "西安鼓乐",
                "category": "传统音乐",
                "region": "西安",
                "image": "/media/heritage_images/test/a.jpg",
                "is_public": True,
            },
        ])

    def test_get_ordering_newest_first(self):
        user = self._make_user()
        older = self._heritage("皮影戏旧藏")
        newer = self._heritage("皮影戏新藏")
        self._favorite(user, older,
                       created_at=timezone.now() - timedelta(hours=5))
        self._favorite(user, newer,
                       created_at=timezone.now() - timedelta(hours=1))
        self.client.force_login(user)
        response = self.client.get(FAVORITES_URL)
        rows = response.json()["favorites"]
        self.assertEqual(
            [row["heritage_id"] for row in rows],
            [f"heritage-{newer.pk}", f"heritage-{older.pk}"],
        )

    def test_empty_favorites_returns_empty_list(self):
        user = self._make_user()
        self.client.force_login(user)
        response = self.client.get(FAVORITES_URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(), {"user_id": str(user.pk), "favorites": []},
        )

    def test_two_users_favorites_isolated(self):
        user_a = self._make_user("favorites-user-a")
        user_b = self._make_user("favorites-user-b")
        heritage_a = self._heritage("用户甲收藏")
        heritage_b = self._heritage("用户乙收藏")
        self._favorite(user_a, heritage_a)
        self._favorite(user_b, heritage_b)
        self.client.force_login(user_a)
        rows = self.client.get(FAVORITES_URL).json()["favorites"]
        self.assertEqual([row["heritage_id"] for row in rows],
                         [f"heritage-{heritage_a.pk}"])

    # ── 不泄露边界 ──────────────────────────────────────────────────────

    def test_response_does_not_leak_account_or_business_fields(self):
        user = self._make_user()
        heritage = self._heritage("泄露探针项目")
        self._favorite(user, heritage)
        self.client.force_login(user)
        text = self.client.get(FAVORITES_URL).content.decode()
        self.assertNotIn(user.username, text)
        self.assertNotIn(user.email, text)
        self.assertNotIn("password", text)
        self.assertNotIn("latitude", text)
        self.assertNotIn("longitude", text)
        self.assertNotIn("gallery", text)
        self.assertNotIn("description", text)
        self.assertNotIn(heritage.description, text)
        self.assertNotIn("SELECT", text)

    # ── fail-closed ─────────────────────────────────────────────────────

    def test_query_failure_returns_503_without_details(self):
        user = self._make_user()
        self._favorite(user, self._heritage("异常场景项目"))
        self.client.force_login(user)
        with mock.patch(
            "heritage_api.models.UserFavorite.objects",
        ) as fake_manager:
            fake_manager.filter.side_effect = RuntimeError(
                "boom-secret-db-detail",
            )
            response = self.client.get(FAVORITES_URL)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"error": "favorites_unavailable"})
        self.assertNotIn("boom-secret-db-detail", response.content.decode())
