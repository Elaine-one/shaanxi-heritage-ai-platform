# -*- coding: utf-8 -*-
"""Creation / comment / interaction API regression tests (isolated SQLite)."""
from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from heritage_api.creation_models import (
    CreationComment, CreationFavorite, CreationLike, UserCreation,
)


class CreationWorkflowTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="owner", password="test-only-pass")
        self.other = User.objects.create_user(username="other", password="test-only-pass")
        self.staff = User.objects.create_user(username="staff", password="test-only-pass", is_staff=True)
        self.client = APIClient()
        self.client.force_authenticate(self.owner)
        self.other_client = APIClient()
        self.other_client.force_authenticate(self.other)
        self.staff_client = APIClient()
        self.staff_client.force_authenticate(self.staff)
        self.work = UserCreation.objects.create(
            author=self.owner, title="回归作品", description="说明", type="article",
            status="published", tags=["皮影"],
        )
        self.other_work = UserCreation.objects.create(
            author=self.other, title="其他作品", description="说明", type="article",
            status="published", tags=["社火"],
        )

    def test_creation_user_id_filter(self):
        response = self.client.get(f"/api/creations/?user_id={self.owner.id}")
        self.assertEqual(response.status_code, 200)
        ids = [item["id"] for item in response.json()["results"]]
        self.assertIn(self.work.pk, ids)
        self.assertNotIn(self.other_work.pk, ids)

        response = self.client.get("/api/creations/?user_id=abc")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["results"], [])

    def test_comment_create_validation_and_atomic_count(self):
        response = self.client.post("/api/creation-comments/", {"content": "缺创作"}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("error", response.json())

        response = self.client.post(
            "/api/creation-comments/", {"creation_id": "abc", "content": "坏编号"}, format="json")
        self.assertEqual(response.status_code, 400)

        response = self.client.post(
            "/api/creation-comments/", {"creation_id": 999999, "content": "不存在"}, format="json")
        self.assertEqual(response.status_code, 404)

        response = self.client.post(
            "/api/creation-comments/", {"creation_id": self.work.id, "content": "第一条评论"}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        self.work.refresh_from_db()
        self.assertEqual(self.work.comment_count, 1)
        comment_id = response.json()["id"]
        self.assertEqual(response.json()["user"]["username"], "owner")
        self.assertIsNone(response.json()["parent_comment"])
        self.assertIsNone(response.json()["reply_to_user"])

        response = self.client.post("/api/creation-comments/", {
            "creation_id": self.work.id, "content": "回复", "parent_comment": comment_id,
        }, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["parent_comment"], comment_id)
        self.assertEqual(response.json()["reply_to_user"]["username"], "owner")

        response = self.client.post("/api/creation-comments/", {
            "creation_id": self.other_work.id, "content": "跨作品回复", "parent_comment": comment_id,
        }, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.other_work.comments.count(), 0)

    def test_comment_delete_permissions_and_count(self):
        comment = CreationComment.objects.create(
            user=self.owner, creation=self.work, content="待删除")
        self.work.comment_count = 1
        self.work.save(update_fields=["comment_count"])
        response = self.other_client.delete(f"/api/creation-comments/{comment.pk}/")
        self.assertEqual(response.status_code, 403)

        response = self.client.delete(f"/api/creation-comments/{comment.pk}/")
        self.assertEqual(response.status_code, 200)
        comment.refresh_from_db()
        self.work.refresh_from_db()
        self.assertFalse(comment.is_active)
        self.assertEqual(self.work.comment_count, 0)

    def test_creation_like_crud_and_toggle_counts(self):
        response = self.client.post("/api/creation-likes/", {
            "user_id": self.owner.id, "creation_id": self.work.id,
        }, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(CreationLike.objects.filter(user=self.owner, creation=self.work).count(), 1)
        self.work.refresh_from_db()
        self.assertEqual(self.work.like_count, 1)

        response = self.client.post("/api/creation-likes/toggle/", {"creation_id": self.work.id}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["liked"])
        self.work.refresh_from_db()
        self.assertEqual(self.work.like_count, 0)

        response = self.client.post("/api/creation-likes/toggle/", {"creation_id": self.work.id}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["liked"])
        self.work.refresh_from_db()
        self.assertEqual(self.work.like_count, 1)

    def test_like_create_rejects_other_user_id(self):
        """显式代他人点赞一律 400：request.user 是唯一身份权威。"""
        response = self.client.post("/api/creation-likes/", {
            "user_id": self.other.id, "creation_id": self.work.id,
        }, format="json")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("不能为其他用户点赞", response.content.decode())
        self.assertFalse(CreationLike.objects.filter(creation=self.work).exists())
        self.work.refresh_from_db()
        self.assertEqual(self.work.like_count, 0)

    def test_like_create_without_user_id_binds_request_user(self):
        """正常点赞不带 user_id：归属当前登录用户；重复提交幂等不重复计数。"""
        response = self.client.post(
            "/api/creation-likes/", {"creation_id": self.work.id}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["user"]["id"], self.owner.id)
        self.work.refresh_from_db()
        self.assertEqual(self.work.like_count, 1)

        # get_or_create 语义：重复 POST 同一（用户, 作品）不产生第二行/重复计数。
        response = self.client.post(
            "/api/creation-likes/", {"creation_id": self.work.id}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(
            CreationLike.objects.filter(user=self.owner, creation=self.work).count(), 1)
        self.work.refresh_from_db()
        self.assertEqual(self.work.like_count, 1)

    def test_favorite_toggle_and_history_record_idempotent(self):
        response = self.client.post("/api/creation-favorites/toggle/", {"creation_id": self.work.id}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["favorited"])
        self.assertEqual(CreationFavorite.objects.filter(user=self.owner, creation=self.work).count(), 1)
        response = self.client.post("/api/creation-favorites/toggle/", {"creation_id": self.work.id}, format="json")
        self.assertFalse(response.json()["favorited"])

        response = self.client.post("/api/creation-history/record_view/", {"creation_id": self.work.id}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        response = self.client.post("/api/creation-history/record_view/", {"creation_id": self.work.id}, format="json")
        self.assertEqual(response.status_code, 200, response.content)

    def test_feature_flag_persists_updated_at_on_published_work(self):
        past = timezone.now() - timedelta(seconds=60)
        UserCreation.objects.filter(pk=self.work.pk).update(updated_at=past)
        response = self.staff_client.post(f"/api/creations/{self.work.pk}/feature/")
        self.assertEqual(response.status_code, 200, response.content)
        self.work.refresh_from_db()
        self.assertTrue(self.work.is_featured)
        self.assertGreater(self.work.updated_at, past)
        self.assertIsNotNone(self.work.published_at)
