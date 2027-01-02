# -*- coding: utf-8 -*-
"""论坛互动与计数治理测试。

覆盖：点赞/收藏/评论点赞切换与作者统计、评论创建/删除计数、
帖子创建标签计数与经验值、帖子软删除统计扣减、浏览量会话去重与
POST /view/ 入口统一、关注切换与自关注拒绝、计数漂移修复与防下溢。
SQLite 上验证行为语义；MySQL 并发一致性验证默认跳过，需显式开启
``HERITAGE_MYSQL_CONCURRENCY_TEST=1`` 并指向隔离 MySQL 实例。
"""
from concurrent.futures import ThreadPoolExecutor
import os
import threading
from unittest import skipUnless

from django.contrib.auth.models import User
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase
from rest_framework.test import APIClient

from heritage_api.models.forum import (
    ForumComment, ForumPost, ForumPostFavorite, ForumPostLike, ForumTag,
    ForumUserFollow, ForumUserStats,
)
from heritage_api.services import counters

POST_TITLE = "青铜器纹饰初探"
POST_CONTENT = "商周青铜器纹饰的演变反映了礼制与技术的双重变迁。"
COMMENT_CONTENT = "这篇梳理很有帮助，期待后续的断代讨论。"


class ForumInteractionTestCase(TestCase):
    """论坛互动接口与计数副作用的行为验证。"""

    def setUp(self):
        self.author = User.objects.create_user(
            username="forum-author", email="author@example.com", password="test-only-pass")
        self.user = User.objects.create_user(
            username="forum-user", email="user@example.com", password="test-only-pass")
        self.post = ForumPost.objects.create(
            author=self.author, title=POST_TITLE, content=POST_CONTENT, status="published")
        self.client = APIClient()

    def _stats(self, user):
        return ForumUserStats.objects.get(user=user)


class PostLikeToggleTests(ForumInteractionTestCase):
    def test_like_toggle_updates_counts_and_author_stats(self):
        self.client.force_authenticate(self.user)

        response = self.client.post(f"/api/forum/posts/{self.post.pk}/like/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["is_liked"])
        self.assertEqual(response.json()["like_count"], 1)
        self.post.refresh_from_db()
        self.assertEqual(self.post.like_count, 1)
        self.assertEqual(ForumPostLike.objects.filter(post=self.post).count(), 1)
        self.assertEqual(self._stats(self.author).like_received, 1)

        response = self.client.post(f"/api/forum/posts/{self.post.pk}/like/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()["is_liked"])
        self.assertEqual(response.json()["like_count"], 0)
        self.post.refresh_from_db()
        self.assertEqual(self.post.like_count, 0)
        self.assertEqual(ForumPostLike.objects.filter(post=self.post).count(), 0)
        self.assertEqual(self._stats(self.author).like_received, 0)

    def test_unlike_does_not_create_stats_row(self):
        ForumPostLike.objects.create(user=self.user, post=self.post)
        self.client.force_authenticate(self.user)
        response = self.client.post(f"/api/forum/posts/{self.post.pk}/like/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()["is_liked"])
        self.assertFalse(ForumUserStats.objects.filter(user=self.author).exists())


class PostFavoriteToggleTests(ForumInteractionTestCase):
    def test_favorite_toggle_updates_count_and_relation(self):
        self.client.force_authenticate(self.user)
        response = self.client.post(f"/api/forum/posts/{self.post.pk}/favorite/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["is_favorited"])
        self.assertEqual(response.json()["favorite_count"], 1)
        self.post.refresh_from_db()
        self.assertEqual(self.post.favorite_count, 1)
        self.assertEqual(ForumPostFavorite.objects.filter(post=self.post).count(), 1)

        response = self.client.post(f"/api/forum/posts/{self.post.pk}/favorite/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()["is_favorited"])
        self.post.refresh_from_db()
        self.assertEqual(self.post.favorite_count, 0)
        self.assertEqual(ForumPostFavorite.objects.filter(post=self.post).count(), 0)


class CommentLikeToggleTests(ForumInteractionTestCase):
    def test_comment_like_toggle_updates_count_only(self):
        comment = ForumComment.objects.create(
            post=self.post, author=self.author, content=COMMENT_CONTENT)
        self.client.force_authenticate(self.user)

        response = self.client.post(f"/api/forum/comments/{comment.pk}/like/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["is_liked"])
        self.assertEqual(response.json()["like_count"], 1)
        comment.refresh_from_db()
        self.assertEqual(comment.like_count, 1)
        # 评论点赞不进入作者的 like_received（与原行为一致）
        self.assertFalse(ForumUserStats.objects.filter(user=self.author).exists())

        response = self.client.post(f"/api/forum/comments/{comment.pk}/like/")
        self.assertEqual(response.status_code, 200, response.content)
        comment.refresh_from_db()
        self.assertEqual(comment.like_count, 0)


class CommentCountTests(ForumInteractionTestCase):
    def test_comment_create_updates_post_and_author_stats(self):
        self.client.force_authenticate(self.user)
        response = self.client.post(
            f"/api/forum/posts/{self.post.pk}/comments/",
            {"content": COMMENT_CONTENT}, format="json")
        self.assertEqual(response.status_code, 201, response.content)

        self.post.refresh_from_db()
        self.assertEqual(self.post.comment_count, 1)
        self.assertIsNotNone(self.post.last_reply_at)
        stats = self._stats(self.user)
        self.assertEqual(stats.comment_count, 1)
        self.assertEqual(stats.experience, counters.COMMENT_EXPERIENCE)

    def test_comment_delete_decrements_counts(self):
        comment = ForumComment.objects.create(
            post=self.post, author=self.user, content=COMMENT_CONTENT)
        counters.on_forum_comment_created(comment)
        self.post.refresh_from_db()
        self.assertEqual(self.post.comment_count, 1)

        self.client.force_authenticate(self.user)
        response = self.client.delete(f"/api/forum/comments/{comment.pk}/delete/")
        self.assertEqual(response.status_code, 200, response.content)

        self.post.refresh_from_db()
        self.assertEqual(self.post.comment_count, 0)
        comment.refresh_from_db()
        self.assertTrue(comment.is_deleted)
        self.assertEqual(self._stats(self.user).comment_count, 0)

    def test_comment_delete_is_guarded_against_underflow(self):
        comment = ForumComment.objects.create(
            post=self.post, author=self.user, content=COMMENT_CONTENT)
        # 模拟历史漂移：评论数已被错误清零
        ForumPost.objects.filter(pk=self.post.pk).update(comment_count=0)
        ForumUserStats.objects.create(user=self.user, comment_count=0)

        self.client.force_authenticate(self.user)
        response = self.client.delete(f"/api/forum/comments/{comment.pk}/delete/")
        self.assertEqual(response.status_code, 200, response.content)

        self.post.refresh_from_db()
        self.assertEqual(self.post.comment_count, 0)
        self.assertEqual(self._stats(self.user).comment_count, 0)


class PostLifecycleTests(ForumInteractionTestCase):
    def test_post_create_updates_tags_and_author_stats(self):
        self.client.force_authenticate(self.author)
        title = "周原遗址陶文新证"
        response = self.client.post("/api/forum/posts/", {
            "title": title,
            "content": POST_CONTENT,
            "tag_names": ["青铜器", " 周原 "],
        }, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        post = ForumPost.objects.get(title=title)

        tag_names = set(post.tags.values_list("name", flat=True))
        self.assertEqual(tag_names, {"青铜器", "周原"})
        for tag in post.tags.all():
            self.assertEqual(tag.post_count, 1)
        stats = self._stats(self.author)
        self.assertEqual(stats.post_count, 1)
        self.assertEqual(stats.experience, counters.POST_EXPERIENCE)

    def test_post_create_without_tags_still_creates_stats(self):
        self.client.force_authenticate(self.author)
        title = "关中皮影技艺札记"
        response = self.client.post("/api/forum/posts/", {
            "title": title, "content": POST_CONTENT,
        }, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(ForumPost.objects.filter(title=title).exists())
        stats = self._stats(self.author)
        self.assertEqual(stats.post_count, 1)

    def test_post_soft_delete_decrements_author_stats(self):
        stats = ForumUserStats.objects.create(user=self.author, post_count=1)
        self.client.force_authenticate(self.author)
        response = self.client.delete(f"/api/forum/posts/{self.post.pk}/")
        self.assertEqual(response.status_code, 204, response.content)
        self.post.refresh_from_db()
        self.assertEqual(self.post.status, "deleted")
        stats.refresh_from_db()
        self.assertEqual(stats.post_count, 0)

    def test_post_delete_without_stats_row_creates_no_row(self):
        self.client.force_authenticate(self.author)
        response = self.client.delete(f"/api/forum/posts/{self.post.pk}/")
        self.assertEqual(response.status_code, 204, response.content)
        self.assertFalse(ForumUserStats.objects.filter(user=self.author).exists())

    def test_tag_replacement_updates_tag_post_counts(self):
        counters.on_forum_post_created(self.post, ["青铜器"], self.author)
        self.client.force_authenticate(self.author)
        response = self.client.patch(
            f"/api/forum/posts/{self.post.pk}/",
            {"title": POST_TITLE, "content": POST_CONTENT, "tag_names": ["周原"]},
            format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.post.refresh_from_db()
        self.assertEqual(
            set(self.post.tags.values_list("name", flat=True)), {"周原"})
        self.assertEqual(ForumTag.objects.get(name="青铜器").post_count, 0)
        self.assertEqual(ForumTag.objects.get(name="周原").post_count, 1)


class PostViewCountTests(ForumInteractionTestCase):
    def test_get_is_side_effect_free_and_post_view_increments(self):
        self.client.force_authenticate(self.user)
        first = self.client.get(f"/api/forum/posts/{self.post.pk}/")
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(first.json()["view_count"], 0)
        self.post.refresh_from_db()
        self.assertEqual(self.post.view_count, 0)

        response = self.client.post(f"/api/forum/posts/{self.post.pk}/view/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["success"])
        self.assertEqual(response.json()["view_count"], 1)
        self.post.refresh_from_db()
        self.assertEqual(self.post.view_count, 1)

        response = self.client.post(f"/api/forum/posts/{self.post.pk}/view/")
        self.post.refresh_from_db()
        self.assertEqual(self.post.view_count, 2)

    def test_view_endpoint_allows_anonymous(self):
        response = self.client.post(f"/api/forum/posts/{self.post.pk}/view/")
        self.assertEqual(response.status_code, 200, response.content)


class FollowToggleTests(ForumInteractionTestCase):
    def setUp(self):
        super().setUp()
        self.target = User.objects.create_user(
            username="forum-target", email="target@example.com", password="test-only-pass")

    def test_follow_toggle_updates_both_user_stats(self):
        self.client.force_authenticate(self.user)
        response = self.client.post(f"/api/forum/users/{self.target.pk}/follow/")
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertTrue(body["is_following"])
        self.assertTrue(body["is_followed"])
        self.assertEqual(body["follower_count"], 1)
        self.assertEqual(ForumUserFollow.objects.filter(
            follower=self.user, following=self.target).count(), 1)
        self.assertEqual(self._stats(self.target).follower_count, 1)
        self.assertEqual(self._stats(self.user).following_count, 1)

        # POST follow 语义为幂等建立（M1 改造）：重复 POST 不再切换取关，
        # 计数保持不变；显式切换走 /follow/toggle/。
        response = self.client.post(f"/api/forum/users/{self.target.pk}/follow/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["is_following"])
        self.assertEqual(response.json()["follower_count"], 1)
        self.assertEqual(self._stats(self.target).follower_count, 1)
        self.assertEqual(self._stats(self.user).following_count, 1)

        response = self.client.post(f"/api/forum/users/{self.target.pk}/follow/toggle/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()["is_following"])
        self.assertEqual(response.json()["follower_count"], 0)
        self.assertEqual(self._stats(self.target).follower_count, 0)
        self.assertEqual(self._stats(self.user).following_count, 0)

    def test_delete_unfollows_without_toggling(self):
        counters.toggle_user_follow(self.user, self.target)
        self.client.force_authenticate(self.user)
        response = self.client.delete(f"/api/forum/users/{self.target.pk}/follow/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()["is_following"])
        self.assertEqual(response.json()["follower_count"], 0)
        self.assertEqual(ForumUserFollow.objects.filter(
            follower=self.user, following=self.target).count(), 0)
        self.assertEqual(self._stats(self.target).follower_count, 0)
        self.assertEqual(self._stats(self.user).following_count, 0)

    def test_unfollow_without_relation_or_stats_creates_nothing(self):
        self.client.force_authenticate(self.user)
        response = self.client.delete(f"/api/forum/users/{self.target.pk}/follow/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["follower_count"], 0)
        self.assertFalse(ForumUserStats.objects.filter(user=self.user).exists())
        self.assertFalse(ForumUserStats.objects.filter(user=self.target).exists())

    def test_self_follow_is_rejected(self):
        self.client.force_authenticate(self.user)
        response = self.client.post(f"/api/forum/users/{self.user.pk}/follow/")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"], "不能关注自己")


class CounterDriftRepairTests(ForumInteractionTestCase):
    """计数与关系行漂移时，切换操作应收敛到一致状态而非下溢。"""

    def test_like_toggle_repairs_drifted_counter(self):
        # 漂移：关系行存在但计数未增加（为 0）
        ForumPostLike.objects.create(user=self.user, post=self.post)

        is_liked, like_count = counters.toggle_post_like(self.user, self.post)
        self.assertFalse(is_liked)
        self.assertEqual(like_count, 0)
        self.post.refresh_from_db()
        self.assertEqual(self.post.like_count, 0)
        self.assertEqual(ForumPostLike.objects.filter(post=self.post).count(), 0)

        # 重新点赞，回到干净的一致状态
        is_liked, like_count = counters.toggle_post_like(self.user, self.post)
        self.assertTrue(is_liked)
        self.assertEqual(like_count, 1)
        self.post.refresh_from_db()
        self.assertEqual(self.post.like_count, 1)

    def test_stats_decrement_never_goes_below_zero(self):
        stats = ForumUserStats.objects.create(user=self.author, post_count=0)
        counters.on_forum_post_deleted(self.author)
        counters.on_forum_post_deleted(self.author)
        stats.refresh_from_db()
        self.assertEqual(stats.post_count, 0)

    def test_view_increment_returns_fresh_value(self):
        ForumPost.objects.filter(pk=self.post.pk).update(view_count=41)
        self.assertEqual(counters.increment_post_view(self.post), 42)


@skipUnless(
    os.environ.get("HERITAGE_MYSQL_CONCURRENCY_TEST") == "1",
    "需要显式设置 HERITAGE_MYSQL_CONCURRENCY_TEST=1 并连接隔离 MySQL",
)
class ForumInteractionConcurrencyMySQLTests(TransactionTestCase):
    """真实 HTTP/DRF 并发写入；断言关系行与计数字段在并发下保持一致。"""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if connection.vendor != "mysql":
            raise RuntimeError("并发验证必须在隔离 MySQL 上运行，拒绝使用其他数据库后端")
        expected_uuid = os.environ.get("AGENT_TEST_MYSQL_UUID", "")
        expected_marker = os.environ.get("AGENT_TEST_MYSQL_MARKER", "")
        if not expected_uuid or not expected_marker:
            raise RuntimeError("缺少隔离 MySQL 身份变量（UUID/marker），拒绝写入")
        with connection.cursor() as cursor:
            cursor.execute("SELECT @@server_uuid")
            actual_uuid = cursor.fetchone()[0]
            cursor.execute("SELECT marker FROM harness_test_control.instance_identity")
            actual_marker = cursor.fetchone()[0]
        if actual_uuid != expected_uuid or actual_marker != expected_marker:
            raise RuntimeError("MySQL 实例身份/marker 与隔离测试实例不一致，拒绝并发验证")

    def setUp(self):
        self.author = User.objects.create(username="forum-concurrency-author", password="!")
        self.post = ForumPost.objects.create(
            author=self.author, title=POST_TITLE, content=POST_CONTENT, status="published")

    def _users(self, count: int) -> list:
        return [
            User.objects.create(username=f"forum-concurrency-user-{index}", password="!")
            for index in range(count)
        ]

    @staticmethod
    def _concurrently(callers):
        barrier = threading.Barrier(len(callers))

        def run(call):
            barrier.wait(timeout=20)
            try:
                return call()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(callers)) as pool:
            return list(pool.map(run, callers))

    def _post_call(self, user: User, path: str):
        def call():
            client = APIClient()
            client.force_authenticate(user=user)
            response = client.post(path, format="json")
            body = response.json() if response.get("Content-Type", "").startswith(
                "application/json") else response.content[:200]
            return response.status_code, body
        return call

    def _comment_call(self, user: User, post_id: int):
        def call():
            client = APIClient()
            client.force_authenticate(user=user)
            response = client.post(
                f"/api/forum/posts/{post_id}/comments/",
                {"content": f"{COMMENT_CONTENT}-{user.pk}"}, format="json")
            body = response.json() if response.get("Content-Type", "").startswith(
                "application/json") else response.content[:200]
            return response.status_code, body
        return call

    def test_distinct_user_concurrent_like_favorite_comment(self):
        users = self._users(8)
        like_results = self._concurrently([
            self._post_call(user, f"/api/forum/posts/{self.post.pk}/like/") for user in users
        ])
        self.assertTrue(all(status == 200 for status, _ in like_results), like_results)
        self.post.refresh_from_db()
        self.assertEqual(ForumPostLike.objects.filter(post=self.post).count(), 8)
        self.assertEqual(self.post.like_count, 8)
        self.assertEqual(
            ForumUserStats.objects.get(user=self.author).like_received, 8)

        favorite_results = self._concurrently([
            self._post_call(user, f"/api/forum/posts/{self.post.pk}/favorite/")
            for user in users
        ])
        self.assertTrue(all(status == 200 for status, _ in favorite_results), favorite_results)
        self.assertTrue(
            all(body.get("is_favorited") is True for _, body in favorite_results),
            favorite_results)
        self.post.refresh_from_db()
        self.assertEqual(ForumPostFavorite.objects.filter(post=self.post).count(), 8)
        self.assertEqual(self.post.favorite_count, 8)

        comment_users = users[:6]
        comment_results = self._concurrently([
            self._comment_call(user, self.post.pk) for user in comment_users
        ])
        self.assertTrue(all(status == 201 for status, _ in comment_results), comment_results)
        self.post.refresh_from_db()
        self.assertEqual(
            ForumComment.objects.filter(post=self.post, is_deleted=False).count(), 6)
        self.assertEqual(self.post.comment_count, 6)

    def test_same_user_concurrent_toggle_keeps_counts_consistent(self):
        user = self._users(1)[0]
        like_results = self._concurrently([
            self._post_call(user, f"/api/forum/posts/{self.post.pk}/like/")
            for _ in range(8)
        ])
        self.assertTrue(all(status == 200 for status, _ in like_results), like_results)
        self.post.refresh_from_db()
        like_rows = ForumPostLike.objects.filter(post=self.post).count()
        self.assertIn(like_rows, (0, 1))
        self.assertEqual(self.post.like_count, like_rows)
        self.assertGreaterEqual(self.post.like_count, 0)

        favorite_results = self._concurrently([
            self._post_call(user, f"/api/forum/posts/{self.post.pk}/favorite/")
            for _ in range(8)
        ])
        self.assertTrue(all(status == 200 for status, _ in favorite_results), favorite_results)
        self.post.refresh_from_db()
        favorite_rows = ForumPostFavorite.objects.filter(post=self.post).count()
        self.assertIn(favorite_rows, (0, 1))
        self.assertEqual(self.post.favorite_count, favorite_rows)

    def test_concurrent_follow_updates_follower_stats(self):
        users = self._users(8)
        target = self.author
        follow_results = self._concurrently([
            self._post_call(user, f"/api/forum/users/{target.pk}/follow/") for user in users
        ])
        self.assertTrue(all(status == 200 for status, _ in follow_results), follow_results)
        self.assertEqual(
            ForumUserFollow.objects.filter(following=target).count(), 8)
        self.assertEqual(
            ForumUserStats.objects.get(user=target).follower_count, 8)
