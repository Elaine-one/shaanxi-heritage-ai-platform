"""创作者中心草稿与发布契约；仅使用 test_settings 的隔离 SQLite。"""
from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIClient

from heritage_api.creation_models import (
    CreationComment, CreationFavorite, CreationLike, UserCreation,
)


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

    def test_owner_private_draft_visibility_edit_publish_unpublish(self):
        other = User.objects.create_user(username="creator-other", password="test-only")
        anonymous = APIClient()
        other_client = APIClient()
        other_client.force_authenticate(other)
        work = self.create_work(
            title="私密草稿", status="draft", is_public=False)
        endpoint = f"/api/creations/{work.pk}/"

        def ids(client):
            response = client.get("/api/creations/?page_size=100")
            self.assertEqual(response.status_code, 200, response.content)
            return {row["id"] for row in response.json()["results"]}

        self.assertIn(work.pk, ids(self.client))
        self.assertNotIn(work.pk, ids(anonymous))
        self.assertNotIn(work.pk, ids(other_client))
        self.assertEqual(anonymous.get(endpoint).status_code, 404)
        self.assertEqual(other_client.get(endpoint).status_code, 404)

        edited = self.client.patch(
            endpoint, {"title": "作者修订的私密草稿", "is_public": True}, format="json")
        self.assertEqual(edited.status_code, 200, edited.content)
        work.refresh_from_db()
        self.assertEqual(work.title, "作者修订的私密草稿")
        self.assertEqual(work.status, "draft")
        self.assertTrue(work.is_public)
        self.assertEqual(anonymous.get(endpoint).status_code, 404)

        self.assertEqual(
            self.client.post(f"{endpoint}publish/").status_code, 200)
        work.refresh_from_db()
        self.assertEqual(work.status, "published")
        self.assertIn(work.pk, ids(anonymous))
        self.assertEqual(anonymous.get(endpoint).status_code, 200)
        self.assertEqual(other_client.post(f"{endpoint}unpublish/").status_code, 403)

        self.assertEqual(
            self.client.post(f"{endpoint}unpublish/").status_code, 200)
        work.refresh_from_db()
        self.assertEqual(work.status, "draft")
        self.assertNotIn(work.pk, ids(anonymous))
        self.assertIn(work.pk, ids(self.client))

    def test_normal_user_can_interact_with_public_work(self):
        owner = User.objects.create_user(username="public-author", password="test-only")
        user = User.objects.create_user(username="public-viewer", password="test-only")
        work = UserCreation.objects.create(
            author=owner, title="公开互动作品", description="说明", type="article",
            status="published", is_public=True,
        )
        client = APIClient()
        client.force_authenticate(user)

        liked = client.post("/api/creation-likes/toggle/", {"creation_id": work.pk}, format="json")
        self.assertEqual(liked.status_code, 200, liked.content)
        self.assertTrue(liked.json()["liked"])
        self.assertEqual(CreationLike.objects.filter(user=user, creation=work).count(), 1)

        favorited = client.post(
            "/api/creation-favorites/toggle/", {"creation_id": work.pk}, format="json")
        self.assertEqual(favorited.status_code, 200, favorited.content)
        self.assertTrue(favorited.json()["favorited"])
        self.assertEqual(
            CreationFavorite.objects.filter(user=user, creation=work).count(), 1)

        commented = client.post(
            "/api/creation-comments/",
            {"creation_id": work.pk, "content": "正常用户评论"},
            format="json")
        self.assertEqual(commented.status_code, 201, commented.content)
        self.assertTrue(CreationComment.objects.filter(
            user=user, creation=work, content="正常用户评论", is_active=True).exists())

        viewed = client.post(
            "/api/creation-history/record_view/", {"creation_id": work.pk}, format="json")
        self.assertEqual(viewed.status_code, 200, viewed.content)
        self.assertEqual(client.get(f"/api/creations/{work.pk}/").status_code, 200)
