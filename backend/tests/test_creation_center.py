"""创作者中心草稿与发布契约；仅使用 test_settings 的隔离 SQLite。"""
from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIClient

from heritage_api.creation_models import UserCreation


class CreationCenterPublicationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="creator-test", password="test-only")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def create_work(self, **fields):
        response = self.client.post("/api/creations/", {
            "title": "非遗创作测试", "description": "作品说明", "type": "article", "tags": [], **fields,
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return UserCreation.objects.get(pk=response.data["id"])

    def test_explicit_draft_is_not_published(self):
        work = self.create_work(status="draft")
        self.assertEqual(work.status, "draft")
        self.assertIsNone(work.published_at)
        self.assertEqual(work.author, self.user)

    def test_existing_creation_client_without_status_still_publishes(self):
        work = self.create_work()
        self.assertEqual(work.status, "published")
        self.assertIsNotNone(work.published_at)

    def test_draft_can_be_edited_then_published(self):
        work = self.create_work(status="draft")
        endpoint = f"/api/creations/{work.pk}/"
        response = self.client.patch(endpoint, {"title": "修改后的作品", "is_public": False}, format="json")
        self.assertEqual(response.status_code, 200)
        work.refresh_from_db()
        self.assertEqual(work.status, "draft")
        self.assertFalse(work.is_public)
        response = self.client.patch(endpoint, {"status": "published"}, format="json")
        self.assertEqual(response.status_code, 200)
        work.refresh_from_db()
        self.assertIsNotNone(work.published_at)
