# -*- coding: utf-8 -*-
"""隔离 MySQL 上的创作点赞/收藏/评论并发与计数一致性验证。

默认跳过；仅当显式设置 ``HERITAGE_MYSQL_CONCURRENCY_TEST=1`` 且当前数据库为
MySQL、实例 UUID/marker 与隔离测试实例一致时运行。禁止指向业务库。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
import threading
from unittest import skipUnless

from django.contrib.auth.models import User
from django.db import connection, connections
from django.test import TransactionTestCase
from rest_framework.test import APIClient

from heritage_api.models.creation import (
    CreationComment, CreationFavorite, CreationLike, UserCreation,
)


@skipUnless(
    os.environ.get("HERITAGE_MYSQL_CONCURRENCY_TEST") == "1",
    "需要显式设置 HERITAGE_MYSQL_CONCURRENCY_TEST=1 并连接隔离 MySQL",
)
class CreationConcurrencyMySQLTests(TransactionTestCase):
    """真实 HTTP/DRF 调用并发写入；断言响应、唯一行与计数字段一致。"""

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
        self.author = User.objects.create(username="mysql-concurrency-author", password="!")
        self.work = UserCreation.objects.create(
            author=self.author, title="并发验证作品", description="隔离 MySQL 并发计数验证",
            type="article", status="published",
        )

    def _users(self, count: int) -> list[User]:
        return [
            User.objects.create(username=f"mysql-concurrency-user-{index}", password="!")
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

    def _toggle_call(self, user: User, endpoint: str, creation_id: int):
        def call():
            client = APIClient()
            client.force_authenticate(user=user)
            response = client.post(f"/api/{endpoint}/toggle/", {"creation_id": creation_id}, format="json")
            body = response.json() if response.get("Content-Type", "").startswith("application/json") else response.content[:200]
            return response.status_code, body
        return call

    def _comment_call(self, user: User, creation_id: int, text: str):
        def call():
            client = APIClient()
            client.force_authenticate(user=user)
            response = client.post(
                "/api/creation-comments/", {"creation_id": creation_id, "content": text}, format="json")
            body = response.json() if response.get("Content-Type", "").startswith("application/json") else response.content[:200]
            return response.status_code, body
        return call

    def test_distinct_user_concurrent_like_favorite_comment_counts(self):
        users = self._users(8)
        like_results = self._concurrently([
            self._toggle_call(user, "creation-likes", self.work.pk) for user in users
        ])
        self.assertTrue(all(status == 200 for status, _ in like_results), like_results)
        self.work.refresh_from_db()
        self.assertEqual(CreationLike.objects.filter(creation=self.work).count(), 8)
        self.assertEqual(self.work.like_count, 8)

        favorite_results = self._concurrently([
            self._toggle_call(user, "creation-favorites", self.work.pk) for user in users
        ])
        self.assertTrue(all(status == 200 for status, _ in favorite_results), favorite_results)
        self.assertTrue(all(body.get("favorited") is True for _, body in favorite_results), favorite_results)
        self.assertEqual(CreationFavorite.objects.filter(creation=self.work).count(), 8)

        comment_users = users[:6]
        comment_results = self._concurrently([
            self._comment_call(user, self.work.pk, f"并发评论-{index}")
            for index, user in enumerate(comment_users)
        ])
        self.assertTrue(all(status == 201 for status, _ in comment_results), comment_results)
        self.work.refresh_from_db()
        self.assertEqual(CreationComment.objects.filter(creation=self.work, is_active=True).count(), 6)
        self.assertEqual(self.work.comment_count, 6)

    def test_same_user_concurrent_toggle_keeps_counts_consistent(self):
        user = self._users(1)[0]
        like_results = self._concurrently([
            self._toggle_call(user, "creation-likes", self.work.pk) for _ in range(8)
        ])
        self.assertTrue(all(status == 200 for status, _ in like_results), like_results)
        self.work.refresh_from_db()
        like_rows = CreationLike.objects.filter(creation=self.work).count()
        self.assertIn(like_rows, (0, 1))
        self.assertEqual(self.work.like_count, like_rows)
        self.assertGreaterEqual(self.work.like_count, 0)

        favorite_results = self._concurrently([
            self._toggle_call(user, "creation-favorites", self.work.pk) for _ in range(8)
        ])
        self.assertTrue(all(status == 200 for status, _ in favorite_results), favorite_results)
        self.assertIn(CreationFavorite.objects.filter(creation=self.work).count(), (0, 1))
