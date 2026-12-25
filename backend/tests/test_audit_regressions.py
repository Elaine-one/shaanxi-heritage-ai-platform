"""内容净化回归测试（隔离 SQLite；覆盖创作/收藏/论坛净化契约）。"""
import io
import zipfile

from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIClient

from heritage_api.models.creation import UserCreation
from heritage_api.models.forum import ForumPost
from heritage_api.models import Heritage, UserFavorite, UserHistory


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

    def test_creation_detail_is_pure_read_and_view_endpoint_counts(self):
        # GET 详情为纯读；浏览计数由匿名可用的 POST view/ 显式记录
        # （测试环境无 Redis，走数据库降级更新）。news/policy 的完整
        # view_count 覆盖见 tests/test_news_policy_view_counts.py。
        response = self.client.get(f"/api/creations/{self.work.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["title"], "回归作品")
        self.assertEqual(response.json()["view_count"], 0)
        self.work.refresh_from_db()
        self.assertEqual(self.work.view_count, 0)
        counted = self.client.post(f"/api/creations/{self.work.pk}/view/")
        self.assertEqual(counted.status_code, 200)
        self.assertEqual(counted.json()["view_count"], 1)
        self.work.refresh_from_db()
        self.assertEqual(self.work.view_count, 1)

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
        # 后创建的作品在默认 -created_at 排序下必排第一，可用来区分
        # hot/featured 排序是否真正生效（而非碰巧与默认顺序一致）。
        newer = UserCreation.objects.create(
            author=self.user, title="较新作品", description="说明", type="article",
            status="published", tags=["剪纸"],
        )

        # hot 排序语义：like_count 降序优先
        UserCreation.objects.filter(pk=self.work.pk).update(like_count=5)
        hot = self.client.get("/api/creations/?sort=hot&status=published")
        self.assertEqual(hot.status_code, 200)
        self.assertEqual(hot.json()["results"][0]["id"], self.work.pk)

        # featured 排序语义：is_featured 置顶优先，不受发布时间影响
        UserCreation.objects.filter(pk=self.work.pk).update(is_featured=True)
        featured = self.client.get("/api/creations/?sort=featured&status=published")
        self.assertEqual(featured.status_code, 200)
        self.assertEqual(featured.json()["results"][0]["id"], self.work.pk)
        self.assertIn(newer.pk, [item["id"] for item in featured.json()["results"]])

        tagged = self.client.get("/api/creations/?tag=皮影")
        self.assertEqual(tagged.status_code, 200)
        ids = [item["id"] for item in tagged.json()["results"]]
        # 仅"回归作品"带"皮影"标签，按标签过滤后应精确命中
        self.assertEqual(ids, [self.work.pk])

    def test_my_favorites_returns_favorited_creations(self):
        from heritage_api.models.creation import CreationFavorite
        CreationFavorite.objects.create(user=self.user, creation=self.work)
        response = self.client.get("/api/creations/my_favorites/")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        rows = data.get("results", data) if isinstance(data, dict) else data
        self.assertEqual([row["id"] for row in rows], [self.work.pk])

    def test_analytics_export_and_user_stats(self):
        from heritage_api.models.creation import CreationLike
        CreationLike.objects.create(user=self.user, creation=self.work)
        analytics = self.client.get("/api/analytics/?range=7")
        self.assertEqual(analytics.status_code, 200)
        # 关键数值断言：该用户仅有这一条点赞互动，无评论、无分享
        self.assertEqual(analytics.json()["interactions"], {"likes": 1, "comments": 0, "shares": 0})

        export = self.client.post("/api/export-data/")
        self.assertEqual(export.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(export.content)) as archive:
            self.assertIn("user_data.json", archive.namelist())

        stats = self.client.get("/api/user/stats/")
        self.assertEqual(stats.status_code, 200)
        stats_data = stats.json()
        self.assertEqual(stats_data["favorites_count"], 0)
        self.assertEqual(stats_data["comments_count"], 0)
        self.assertEqual(stats_data["following_count"], 0)
        self.assertEqual(stats_data["followers_count"], 0)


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


class HistoryRemoveContractTests(TestCase):
    """浏览历史删除契约：格式非法 400，合法但不存在 404，命中 200，不抛 500。"""

    def setUp(self):
        self.user = User.objects.create_user(username="history-user", password="test-only")
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.heritage = Heritage.objects.create(
            name="测试项目", category="传统技艺", level="国家级", region="西安市",
            description="说明", history="历史",
        )
        self.other_heritage = Heritage.objects.create(
            name="另一项目", category="传统戏剧", level="省级", region="咸阳市",
            description="说明", history="历史",
        )
        UserHistory.objects.create(user=self.user, heritage=self.heritage)

    def test_remove_with_non_numeric_id_returns_400_and_keeps_record(self):
        response = self.client.delete(
            "/api/history/remove/", {"heritage_id": "abc"}, format="json"
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("error", response.json())
        # 非法参数不得误删既有记录
        self.assertTrue(
            UserHistory.objects.filter(user=self.user, heritage=self.heritage).exists()
        )

    def test_remove_with_unknown_id_returns_404_and_keeps_existing_record(self):
        response = self.client.delete(
            "/api/history/remove/", {"heritage_id": self.other_heritage.pk}, format="json"
        )
        self.assertEqual(response.status_code, 404, response.content)
        # 未命中的删除不得误删既有记录
        self.assertTrue(
            UserHistory.objects.filter(user=self.user, heritage=self.heritage).exists()
        )

    def test_remove_existing_record_returns_200_and_deletes(self):
        response = self.client.delete(
            "/api/history/remove/", {"heritage_id": self.heritage.pk}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(
            UserHistory.objects.filter(user=self.user, heritage=self.heritage).exists()
        )
