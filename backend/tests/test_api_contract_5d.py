# -*- coding: utf-8 -*-
"""5D API 契约回归：方法矩阵、Profile 收窄、创作可见性与幂等状态设置。"""
import io
import json
import zipfile
from datetime import timedelta

from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from heritage_api.models.creation import (
    CreationFavorite, CreationLike, CreationViewHistory, UserCreation,
)


class UserDataPathMatrixTests(TestCase):
    def _client_for(self, name):
        user = User.objects.create_user(username=name, password="test-only-pass")
        client = APIClient()
        client.force_authenticate(user)
        return user, client

    def test_paths_and_methods_matrix_and_retired_delete_account(self):
        expected_ok = {
            ("/api/analytics/", "get"),
            ("/api/export-data/", "post"),
        }
        for path in ("/api/analytics/", "/api/export-data/", "/api/delete-account/"):
            for method in ("get", "post", "delete", "put", "patch"):
                with self.subTest(path=path, method=method):
                    user, client = self._client_for(
                        f"m-{path.strip('/').replace('/', '-')}-{method}")
                    response = getattr(client, method)(path)
                    expected = 200 if (path, method) in expected_ok else 404 if path == "/api/delete-account/" else 405
                    self.assertEqual(response.status_code, expected, response.content[:300])
                    # 任何错误组合/已退役路径都不得删除账号或产生副作用
                    self.assertTrue(User.objects.filter(pk=user.pk).exists())
                    if method == "post" and path == "/api/export-data/" and expected != 200:
                        self.assertFalse(
                            response.get("Content-Type", "").startswith("application/zip"))

    def test_expected_success_paths_and_export_scope(self):
        user, client = self._client_for("export-user")
        creation = UserCreation.objects.create(
            author=user, title="导出作品", description="说明", type="article",
            status="published",
        )
        analytics = client.get("/api/analytics/")
        self.assertEqual(analytics.status_code, 200)
        self.assertIn("views", analytics.json())

        exported = client.post("/api/export-data/")
        self.assertEqual(exported.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
            payload = json.loads(archive.read("user_data.json").decode("utf-8"))
        self.assertEqual(payload["user_info"]["username"], "export-user")
        self.assertIn("AI 对话与转录", payload["export_scope"]["excluded"])
        self.assertIn("Agent", payload["export_scope"]["note"])
        self.assertEqual(payload["creations"][0]["id"], creation.id)
        self.assertTrue(User.objects.filter(pk=user.pk).exists())

    def test_options_and_head_semantics(self):
        user, client = self._client_for("option-user")
        for path, expected in (
            ("/api/analytics/", "GET"),
            ("/api/export-data/", "POST"),
        ):
            with self.subTest(path=path):
                options = client.options(path)
                self.assertEqual(options.status_code, 200)
                self.assertIn(expected, options.get("Allow", ""))
                head = client.head(path)
                self.assertEqual(head.status_code, 200 if expected == "GET" else 405)
        self.assertEqual(client.delete("/api/delete-account/").status_code, 404)
        self.assertEqual(client.post("/api/delete-account/").status_code, 404)
        self.assertTrue(User.objects.filter(pk=user.pk).exists())


class ProfileContractTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="profile-5d", password="test-only-pass")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_profile_generic_routes_removed_and_put_not_accepted(self):
        me = self.client.get("/api/profile/me/")
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["username"], "profile-5d")
        for method, path, expected in (
            ("post", "/api/profile/", 404),
            ("get", "/api/profile/", 404),
            ("get", f"/api/profile/{self.user.pk}/", 404),
            ("delete", f"/api/profile/{self.user.pk}/", 404),
            ("put", "/api/profile/update_profile/", 405),
        ):
            with self.subTest(method=method, path=path):
                response = getattr(self.client, method)(path)
                self.assertEqual(response.status_code, expected)
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

    def test_patch_updates_only_profile_fields_and_ignores_avatar_injection(self):
        response = self.client.patch(
            "/api/profile/update_profile/",
            {"profile": {"display_name": "新名字", "bio": "新简介", "avatar": "../evil.html"}},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.user.refresh_from_db()
        self.assertEqual(self.user.profile.display_name, "新名字")
        self.assertEqual(self.user.profile.bio, "新简介")
        self.assertFalse(self.user.profile.avatar)


class CreationVisibilityAndIdempotencyTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="vis-owner", password="test-only-pass")
        self.other = User.objects.create_user(username="vis-other", password="test-only-pass")
        self.owner_client = APIClient(); self.owner_client.force_authenticate(self.owner)
        self.other_client = APIClient(); self.other_client.force_authenticate(self.other)
        self.anon = APIClient()
        self.draft = UserCreation.objects.create(
            author=self.owner, title="私密草稿", description="内部描述",
            type="article", status="draft", is_public=False,
        )
        self.public = UserCreation.objects.create(
            author=self.owner, title="公开作品", description="公开描述",
            type="article", status="published", is_public=True,
        )

    def _snapshot(self):
        self.draft.refresh_from_db(); self.public.refresh_from_db()
        return (
            CreationLike.objects.count(), CreationFavorite.objects.count(),
            CreationViewHistory.objects.count(), self.draft.like_count,
            self.public.like_count,
        )

    def test_hidden_creation_is_invisible_and_non_interactive_for_other_and_anon(self):
        before = self._snapshot()
        self.assertEqual(self.other_client.get(f"/api/creations/{self.draft.pk}/").status_code, 404)
        self.assertEqual(self.anon.get(f"/api/creations/{self.draft.pk}/").status_code, 404)
        listed = self.other_client.get("/api/creations/").json()
        self.assertNotIn(self.draft.pk, [row["id"] for row in listed["results"]])

        interactions = [
            ("post", "/api/creation-likes/", {"creation_id": self.draft.pk}),
            ("post", "/api/creation-likes/toggle/", {"creation_id": self.draft.pk}),
            ("post", "/api/creation-likes/set/", {"creation_id": self.draft.pk, "liked": True}),
            ("post", "/api/creation-favorites/", {"creation_id": self.draft.pk, "user_id": self.other.id}),
            ("post", "/api/creation-favorites/toggle/", {"creation_id": self.draft.pk}),
            ("post", "/api/creation-favorites/set/", {"creation_id": self.draft.pk, "favorited": True}),
            ("post", "/api/creation-history/", {"creation_id": self.draft.pk, "user_id": self.other.id}),
            ("post", "/api/creation-history/record_view/", {"creation_id": self.draft.pk}),
            ("post", "/api/creation-comments/", {"creation_id": self.draft.pk, "content": "不应写入"}),
        ]
        for method, path, payload in interactions:
            with self.subTest(path=path):
                response = getattr(self.other_client, method)(path, payload, format="json")
                self.assertEqual(response.status_code, 404, response.content[:300])
                self.assertNotIn("私密草稿", response.content.decode("utf-8", "replace"))
        self.assertEqual(self._snapshot(), before)

        for path, payload in (
            ("/api/creation-likes/toggle/", {"creation_id": self.draft.pk}),
            ("/api/creation-history/record_view/", {"creation_id": self.draft.pk}),
            ("/api/creation-comments/", {"creation_id": self.draft.pk, "content": "x"}),
        ):
            self.assertIn(
                self.anon.post(path, payload, format="json").status_code, (401, 403))
        self.assertEqual(self._snapshot(), before)

    def test_owner_can_interact_and_set_state_is_idempotent(self):
        self.assertEqual(self.owner_client.get(f"/api/creations/{self.draft.pk}/").status_code, 200)
        for _ in range(2):
            r = self.owner_client.post(
                "/api/creation-likes/set/", {"creation_id": self.draft.pk, "liked": True}, format="json")
            self.assertEqual(r.status_code, 200, r.content)
            self.assertTrue(r.json()["liked"])
            self.assertEqual(r.json()["like_count"], 1)
        for _ in range(2):
            r = self.owner_client.post(
                "/api/creation-favorites/set/", {"creation_id": self.draft.pk, "favorited": True}, format="json")
            self.assertEqual(r.status_code, 200, r.content)
            self.assertTrue(r.json()["favorited"])
        self.assertEqual(CreationLike.objects.filter(creation=self.draft).count(), 1)
        self.assertEqual(CreationFavorite.objects.filter(creation=self.draft).count(), 1)
        for _ in range(2):
            r = self.owner_client.post(
                "/api/creation-likes/set/", {"creation_id": self.draft.pk, "liked": False}, format="json")
            self.assertEqual(r.status_code, 200, r.content)
            self.assertFalse(r.json()["liked"])
            self.assertEqual(r.json()["like_count"], 0)
        for _ in range(2):
            r = self.owner_client.post(
                "/api/creation-favorites/set/", {"creation_id": self.draft.pk, "favorited": False}, format="json")
            self.assertEqual(r.status_code, 200, r.content)
            self.assertFalse(r.json()["favorited"])
        self.assertEqual(CreationLike.objects.filter(creation=self.draft).count(), 0)
        self.assertEqual(CreationFavorite.objects.filter(creation=self.draft).count(), 0)

        for path, payload in (
            ("/api/creation-likes/set/", {"creation_id": self.public.pk}),
            ("/api/creation-likes/set/", {"creation_id": self.public.pk, "liked": "yes"}),
            ("/api/creation-favorites/set/", {"creation_id": self.public.pk, "favorited": 1}),
        ):
            self.assertEqual(self.owner_client.post(path, payload, format="json").status_code, 400)

    def test_public_creation_is_visible_to_anonymous(self):
        self.assertEqual(self.anon.get(f"/api/creations/{self.public.pk}/").status_code, 200)
        listed = self.anon.get("/api/creations/").json()
        self.assertIn(self.public.pk, [row["id"] for row in listed["results"]])

    def test_comment_update_requires_author_and_same_creation(self):
        from heritage_api.models.creation import CreationComment
        c1 = CreationComment.objects.create(
            user=self.owner, creation=self.public, content="作者评论")
        other_comment = CreationComment.objects.create(
            user=self.other, creation=self.draft, content="另一作品评论")
        r = self.other_client.patch(
            f"/api/creation-comments/{c1.pk}/", {"content": "篡改"}, format="json")
        self.assertEqual(r.status_code, 403)
        r = self.owner_client.patch(
            f"/api/creation-comments/{c1.pk}/",
            {"content": "回复", "parent_comment": other_comment.pk}, format="json")
        self.assertEqual(r.status_code, 400)
        r = self.owner_client.patch(
            f"/api/creation-comments/{c1.pk}/",
            {"content": "更新评论"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["content"], "更新评论")


class AnalyticsQueryCountTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="analytics-count", password="test-only-pass")
        self.client = APIClient(); self.client.force_authenticate(self.user)
        now = timezone.now()
        self.today_work = UserCreation.objects.create(
            author=self.user, title="今日作品", description="说明", type="article",
            status="published", share_count=1,
        )
        self.old_work = UserCreation.objects.create(
            author=self.user, title="旧作品", description="说明", type="article",
            status="published",
        )
        UserCreation.objects.filter(pk=self.old_work.pk).update(
            created_at=now - timedelta(days=10))
        CreationViewHistory.objects.create(user=self.user, creation=self.today_work)
        CreationViewHistory.objects.create(user=self.user, creation=self.old_work)

    def test_range_does_not_change_query_count_and_boundary_results(self):
        with CaptureQueriesContext(connection) as short_ctx:
            short = self.client.get("/api/analytics/", {"range": "1"})
        with CaptureQueriesContext(connection) as long_ctx:
            long = self.client.get("/api/analytics/", {"range": "365"})
        self.assertEqual(short.status_code, 200)
        self.assertEqual(long.status_code, 200)
        self.assertEqual(len(short.json()["views"]["labels"]), 2)
        self.assertEqual(len(long.json()["views"]["labels"]), 366)
        self.assertEqual(short.json()["views"]["data"][-1], 1)
        self.assertEqual(short.json()["views"]["data"][:-1], [0])
        self.assertEqual(len(long_ctx), len(short_ctx))
