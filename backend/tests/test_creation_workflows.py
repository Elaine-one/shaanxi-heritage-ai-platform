# -*- coding: utf-8 -*-
"""创作/评论/互动 API 回归测试（隔离 SQLite）。"""
import tempfile
from datetime import timedelta

from django.contrib.auth.models import User
from django.test import override_settings
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from heritage_api.models.creation import (
    CreationComment, CreationFavorite, CreationLike, UserCreation,
)


class CreationWorkflowTests(TestCase):
    def setUp(self):
        media_dir = tempfile.mkdtemp(prefix="heritage-5d-creation-media-")
        override = override_settings(MEDIA_ROOT=media_dir)
        override.enable()
        self.addCleanup(override.disable)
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

    def test_multipart_create_keeps_model_default_visibility(self):
        """multipart 创建缺省布尔沿用模型默认，不被 DRF 静默写成 False。

        前端创建表单不提交 ``is_public``：若被 DRF 的 HTML 形态缺省
        （BooleanField → False）覆盖，用户通过 UI 发的每一件作品都会变成
        仅自己可见。回归锁定缺省公开、显式 false 仍生效。
        """
        response = self.client.post(
            "/api/creations/",
            {"title": "multipart 缺省可见性", "description": "说明",
             "type": "article", "tags": "[]"},
            format="multipart",
        )
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertTrue(body["is_public"])
        self.assertEqual(body["status"], "published")

        response = self.client.post(
            "/api/creations/",
            {"title": "multipart 显式私密", "description": "说明",
             "type": "article", "tags": "[]", "is_public": "false",
             "status": "draft"},
            format="multipart",
        )
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertFalse(body["is_public"])
        self.assertEqual(body["status"], "draft")

        # JSON 路径同样不提交时沿用模型默认
        response = self.client.post(
            "/api/creations/",
            {"title": "json 缺省可见性", "description": "说明",
             "type": "article", "tags": []},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(response.json()["is_public"])


    def test_delete_media_cleaned_after_commit_with_shared_retention(self):
        """创作删除：行删除先行提交，媒体文件在 on_commit 清理；共享名保留。

        失败模式统一为遗留孤儿文件而非悬空引用（用户原创媒体不可重建）。
        """
        from django.core.files.base import ContentFile
        work = UserCreation.objects.create(
            author=self.owner, title="带图作品", description="说明", type="photo",
            status="published")
        work.media_file.save("shared.png", ContentFile(b"shared-bytes"), save=True)
        shared_name = work.media_file.name
        # 第二行直接引用同一存储名（绕过存储层自动改名，模拟真实共享引用）
        other = UserCreation.objects.create(
            author=self.owner, title="共享同名作品", description="说明", type="photo",
            status="published", media_file=shared_name)
        # work 独占一个缩略图，删除后应被清理
        work.thumbnail.save("unique.png", ContentFile(b"unique-bytes"), save=True)
        unique_name = work.thumbnail.name
        storage = work.media_file.storage
        self.assertTrue(storage.exists(shared_name))
        self.assertTrue(storage.exists(unique_name))

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.delete(f"/api/creations/{work.pk}/")
        self.assertEqual(response.status_code, 204)
        self.assertFalse(UserCreation.objects.filter(pk=work.pk).exists())
        # 独占文件已清理；仍被 other.media_file 引用的共享名保留
        self.assertTrue(storage.exists(shared_name))
        self.assertFalse(storage.exists(unique_name))


    def test_update_media_cleanup_deferred_until_commit(self):
        """媒体替换清理走 on_commit：未提交前不删文件，避免 rollback 悬空引用。"""
        from django.core.files.base import ContentFile
        import base64
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
            "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
        work = UserCreation.objects.create(
            author=self.owner, title="带图作品", description="说明", type="photo",
            status="published")
        work.media_file.save("old.png", ContentFile(png), save=True)
        old_name = work.media_file.name
        storage = work.media_file.storage
        self.assertTrue(storage.exists(old_name))

        # 捕获 on_commit 回调但不执行：清理应被推迟，文件保留
        with self.captureOnCommitCallbacks(execute=False):
            response = self.client.patch(
                f"/api/creations/{work.pk}/",
                {"media_file": ContentFile(png, name="new.png")},
                format="multipart",
            )
        self.assertIn(response.status_code, (200, 201), response.content)
        self.assertTrue(storage.exists(old_name),
                        "提交前清理不得执行，否则 rollback 会留下悬空引用")

    def test_author_cannot_self_feature_or_set_admin_status(self):
        """is_featured 只读（精选走管理员动作）；作者 PATCH 不可设审核语义状态。"""
        response = self.client.patch(
            f"/api/creations/{self.work.pk}/",
            {"is_featured": True, "status": "rejected"},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.work.refresh_from_db()
        self.assertFalse(self.work.is_featured)
        self.assertEqual(self.work.status, "published")

        # 作者仍可自行 draft/published 迁移；staff 不受限制
        response = self.client.patch(
            f"/api/creations/{self.work.pk}/", {"status": "draft"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.work.refresh_from_db()
        self.assertEqual(self.work.status, "draft")

        # multipart 更新缺省布尔不回写（partial 语义保留原值）
        response = self.client.patch(
            f"/api/creations/{self.work.pk}/", {"title": "改标题"}, format="multipart")
        self.assertEqual(response.status_code, 200, response.content)
        self.work.refresh_from_db()
        self.assertEqual(self.work.title, "改标题")
        self.assertEqual(self.work.status, "draft")

        response = self.staff_client.patch(
            f"/api/creations/{self.work.pk}/", {"status": "rejected"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.work.refresh_from_db()
        self.assertEqual(self.work.status, "rejected")
