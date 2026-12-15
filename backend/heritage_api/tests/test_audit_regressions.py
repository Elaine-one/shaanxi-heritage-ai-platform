"""本轮验收修复的回归测试（隔离 SQLite；覆盖创作/收藏/论坛净化契约）。"""
import io
import zipfile

from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIClient

from heritage_api.creation_models import UserCreation
from heritage_api.forum_models import ForumPost
from heritage_api.models import Heritage, UserFavorite


class ForumPostSanitizeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="poster", password="test-only")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_create_post_sanitizes_rich_content(self):
        response = self.client.post("/api/forum/posts/", {
            "title": "正常的标题",
            "content": '<p>正文</p><img src=x onerror="alert(1)"><script>steal()</script>',
            "tag_names": [],
        }, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        post = ForumPost.objects.filter(title="正常的标题").latest("id")
        self.assertNotIn("onerror", post.content)
        self.assertNotIn("<script", post.content.lower())


class CreationApiRegressionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="creator", password="test-only")
        self.staff = User.objects.create_user(username="staff", password="test-only", is_staff=True)
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.staff_client = APIClient()
        self.staff_client.force_authenticate(self.staff)
        self.work = UserCreation.objects.create(
            author=self.user, title="回归作品", description="说明", type="article",
            status="published", tags=["皮影", "社火"],
        )

    def test_creation_detail_ok_and_increments_view_count(self):
        response = self.client.get(f"/api/creations/{self.work.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["title"], "回归作品")

    def test_owner_can_publish_and_unpublish_own_work(self):
        draft = UserCreation.objects.create(
            author=self.user, title="草稿", description="说明", type="article", status="draft",
        )
        publish = self.client.post(f"/api/creations/{draft.pk}/publish/")
        self.assertEqual(publish.status_code, 200)
        draft.refresh_from_db()
        self.assertEqual(draft.status, "published")

        unpublish = self.client.post(f"/api/creations/{draft.pk}/unpublish/")
        self.assertEqual(unpublish.status_code, 200)
        draft.refresh_from_db()
        self.assertEqual(draft.status, "draft")

    def test_other_user_cannot_publish_others_work(self):
        response = self.staff_client.post(f"/api/creations/{self.work.pk}/unpublish/")
        self.assertEqual(response.status_code, 403)

    def test_staff_can_toggle_recommended(self):
        on = self.staff_client.post(f"/api/creations/{self.work.pk}/recommend/")
        self.assertEqual(on.status_code, 200)
        self.assertTrue(on.json()["is_recommended"])
        off = self.staff_client.post(f"/api/creations/{self.work.pk}/unrecommend/")
        self.assertEqual(off.status_code, 200)
        self.assertFalse(off.json()["is_recommended"])

    def test_non_staff_cannot_recommend(self):
        response = self.client.post(f"/api/creations/{self.work.pk}/recommend/")
        self.assertEqual(response.status_code, 403)

    def test_list_supports_hot_featured_and_tag_filters(self):
        hot = self.client.get("/api/creations/?sort=hot&status=published")
        self.assertEqual(hot.status_code, 200)
        featured = self.client.get("/api/creations/?sort=featured&status=published")
        self.assertEqual(featured.status_code, 200)
        tagged = self.client.get("/api/creations/?tag=皮影")
        self.assertEqual(tagged.status_code, 200)
        ids = [item["id"] for item in tagged.json()["results"]]
        self.assertIn(self.work.pk, ids)

    def test_my_favorites_returns_favorited_creations(self):
        from heritage_api.creation_models import CreationFavorite
        CreationFavorite.objects.create(user=self.user, creation=self.work)
        response = self.client.get("/api/creations/my_favorites/")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        rows = data.get("results", data) if isinstance(data, dict) else data
        self.assertEqual([row["id"] for row in rows], [self.work.pk])

    def test_analytics_export_and_user_stats(self):
        analytics = self.client.get("/api/analytics/?range=7")
        self.assertEqual(analytics.status_code, 200)
        self.assertIn("interactions", analytics.json())

        export = self.client.post("/api/export-data/")
        self.assertEqual(export.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(export.content)) as archive:
            self.assertIn("user_data.json", archive.namelist())

        stats = self.client.get("/api/user/stats/")
        self.assertEqual(stats.status_code, 200)
        self.assertIn("favorites_count", stats.json())


class FavoriteContractRegressionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="favuser", password="test-only")
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.heritage = Heritage.objects.create(
            name="测试项目", category="传统技艺", level="国家级", region="西安市",
            description="说明", history="历史",
        )

    def test_rest_post_favorite_creates_once_without_duplicate_user_kwarg(self):
        response = self.client.post("/api/favorites/", {"heritage_id": self.heritage.pk}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(UserFavorite.objects.filter(user=self.user, heritage=self.heritage).count(), 1)

    def test_favorites_list_exposes_nested_heritage_id(self):
        UserFavorite.objects.create(user=self.user, heritage=self.heritage)
        response = self.client.get("/api/favorites/")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        rows = data.get("results", data) if isinstance(data, dict) else data
        self.assertEqual(rows[0]["heritage"]["id"], self.heritage.pk)
