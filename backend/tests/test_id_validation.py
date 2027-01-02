# -*- coding: utf-8 -*-
"""严格正整数 ID 校验契约：helper 边界、浏览历史及泛化副作用端点。

使用 ``test_settings`` 的内存 SQLite 隔离测试库；每个非法输入都断言
响应状态码与数据库行/计数完全不变，确保隐式转换不会命中其他记录。
"""
from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from rest_framework.test import APIClient

from heritage_api.models import Heritage, UserFavorite, UserHistory
from heritage_api.models.creation import (
    CreationComment, CreationFavorite, CreationLike, CreationViewHistory, UserCreation,
)
from heritage_api.models.forum import ForumComment, ForumPost, ForumReport
from heritage_api.utils import parse_positive_int_id

# 任务约定的完整非法输入集合（浏览历史 add/remove 与 helper 共用）
INVALID_ID_INPUTS = [
    True, False, 1.9, 1.0, None, "", "abc", -1, 0, "0", "01", [1], {"id": 1},
]
# 泛化副作用端点最小关键输入：bool、非整数浮点（旧实现会截断为 1）、
# 整数浮点/前导零（DRF 默认 IntegerField/PrimaryKeyRelatedField 仍会接受）。
KEY_INVALID_ID_INPUTS = [True, 1.9, 1.0, "01"]
VALID_ID_INPUTS = [1, "1"]


def _heritage(pk, name):
    return Heritage.objects.create(
        id=pk, name=name, category="传统技艺", level="国家级",
        region="西安市", description="说明", sections=[{"title":"沿革","text":"历史"}],
    )


class ParsePositiveIntIdTests(SimpleTestCase):
    def test_accepts_positive_int_and_plain_digit_string(self):
        for value, expected in [(1, 1), (42, 42), ("1", 1), ("42", 42)]:
            with self.subTest(value=value):
                parsed = parse_positive_int_id(value)
                self.assertEqual(parsed, expected)
                self.assertIs(type(parsed), int)

    def test_rejects_ambiguous_or_implicitly_convertible_values(self):
        cases = INVALID_ID_INPUTS + [
            "+1", " 1", "1 ", "1.9", "1.0", "1\n", " 01 ", (), b"1",
        ]
        for value in cases:
            with self.subTest(value=value):
                self.assertIsNone(parse_positive_int_id(value))

    def test_rejects_overlong_digit_string_without_raising(self):
        self.assertIsNone(parse_positive_int_id("9" * 5000))

    def test_accepts_signed_64_bit_upper_bound(self):
        upper = 2**63 - 1
        for value in (upper, str(upper)):
            with self.subTest(value=value):
                parsed = parse_positive_int_id(value)
                self.assertEqual(parsed, upper)
                self.assertIs(type(parsed), int)

    def test_rejects_ids_above_signed_64_bit_upper_bound(self):
        upper = 2**63 - 1
        for value in (
            upper + 1, str(upper + 1), 10**100, str(10**100), "9" * 100,
        ):
            with self.subTest(value=value):
                self.assertIsNone(parse_positive_int_id(value))


class HistoryIdValidationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="id-history", password="test-only")
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.heritage_one = _heritage(1, "历史项目一")
        self.heritage_two = _heritage(2, "历史项目二")
        UserHistory.objects.create(user=self.user, heritage=self.heritage_one)
        UserHistory.objects.create(user=self.user, heritage=self.heritage_two)

    def _snapshot(self):
        return list(UserHistory.objects.order_by("pk").values_list(
            "pk", "user_id", "heritage_id", "visit_time"))

    def test_collection_actions_reject_non_object_payloads(self):
        before = self._snapshot()
        for method, endpoint in (
            (self.client.post, 'favorites/add'), (self.client.post, 'favorites/remove'),
            (self.client.post, 'history/add'), (self.client.delete, 'history/remove'),
        ):
            with self.subTest(endpoint=endpoint):
                result = method(f'/api/{endpoint}/', [1], format='json')
                self.assertEqual(result.status_code, 400)
        self.assertEqual(self._snapshot(), before)
        self.assertFalse(UserFavorite.objects.exists())

    def test_add_rejects_invalid_ids_without_side_effects(self):
        before = self._snapshot()
        for value in INVALID_ID_INPUTS:
            with self.subTest(value=value):
                response = self.client.post(
                    "/api/history/add/", {"heritage_id": value}, format="json")
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn("error", response.json())
                self.assertEqual(self._snapshot(), before)
        missing = self.client.post("/api/history/add/", {}, format="json")
        self.assertEqual(missing.status_code, 400)
        self.assertEqual(self._snapshot(), before)

    def test_add_accepts_valid_int_and_numeric_string(self):
        for value in VALID_ID_INPUTS:
            with self.subTest(value=value):
                response = self.client.post(
                    "/api/history/add/", {"heritage_id": value}, format="json")
                self.assertEqual(response.status_code, 200, response.content)
                payload = response.json()
                self.assertFalse(payload["created"])
                self.assertEqual(payload["heritage_id"], 1)
                self.assertIs(type(payload["heritage_id"]), int)
                self.assertTrue(UserHistory.objects.filter(
                    user=self.user, heritage=self.heritage_one).exists())

        # 删除后以字符串 ID 重新添加，验证新增路径返回 201 且类型回显为 int
        UserHistory.objects.filter(user=self.user, heritage=self.heritage_one).delete()
        response = self.client.post(
            "/api/history/add/", {"heritage_id": "1"}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(response.json()["created"])
        self.assertEqual(response.json()["heritage_id"], 1)
        self.assertIs(type(response.json()["heritage_id"]), int)

    def test_add_valid_unknown_id_returns_404_without_side_effects(self):
        before = self._snapshot()
        response = self.client.post(
            "/api/history/add/", {"heritage_id": 999}, format="json")
        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(self._snapshot(), before)

    def test_remove_rejects_invalid_ids_without_side_effects(self):
        before = self._snapshot()
        for value in INVALID_ID_INPUTS:
            with self.subTest(value=value):
                response = self.client.delete(
                    "/api/history/remove/", {"heritage_id": value}, format="json")
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn("error", response.json())
                self.assertEqual(self._snapshot(), before)
        missing = self.client.delete("/api/history/remove/", {}, format="json")
        self.assertEqual(missing.status_code, 400)
        self.assertEqual(self._snapshot(), before)

    def test_remove_accepts_valid_int_and_numeric_string(self):
        for value in VALID_ID_INPUTS:
            with self.subTest(value=value):
                UserHistory.objects.get_or_create(
                    user=self.user, heritage=self.heritage_one)
                response = self.client.delete(
                    "/api/history/remove/", {"heritage_id": value}, format="json")
                self.assertEqual(response.status_code, 200, response.content)
                self.assertFalse(UserHistory.objects.filter(
                    user=self.user, heritage=self.heritage_one).exists())
                self.assertTrue(UserHistory.objects.filter(
                    user=self.user, heritage=self.heritage_two).exists())

    def test_remove_valid_unknown_id_returns_404_without_side_effects(self):
        before = self._snapshot()
        response = self.client.delete(
            "/api/history/remove/", {"heritage_id": 999}, format="json")
        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(self._snapshot(), before)

    def test_add_and_remove_reject_oversized_ids_without_500(self):
        before = self._snapshot()
        for value in (10**100, str(10**100), "9" * 100):
            with self.subTest(action="add", value=value):
                response = self.client.post(
                    "/api/history/add/", {"heritage_id": value}, format="json")
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn("error", response.json())
                self.assertEqual(self._snapshot(), before)
            with self.subTest(action="remove", value=value):
                response = self.client.delete(
                    "/api/history/remove/", {"heritage_id": value}, format="json")
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn("error", response.json())
                self.assertEqual(self._snapshot(), before)


class FavoriteIdValidationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="id-favorite", password="test-only")
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.heritage_one = _heritage(1, "收藏项目一")
        self.heritage_two = _heritage(2, "收藏项目二")
        self.favorite = UserFavorite.objects.create(
            user=self.user, heritage=self.heritage_one)

    def _snapshot(self):
        return list(UserFavorite.objects.order_by("pk").values_list(
            "pk", "user_id", "heritage_id"))

    def test_add_and_remove_reject_invalid_ids_without_side_effects(self):
        before = self._snapshot()
        for url in ("/api/favorites/add/", "/api/favorites/remove/"):
            for value in KEY_INVALID_ID_INPUTS:
                with self.subTest(url=url, value=value):
                    response = self.client.post(
                        url, {"heritage_id": value}, format="json")
                    self.assertEqual(response.status_code, 400, response.content)
                    self.assertEqual(self._snapshot(), before)

    def test_add_and_remove_accept_valid_ids(self):
        response = self.client.post(
            "/api/favorites/add/", {"heritage_id": 1}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            UserFavorite.objects.filter(user=self.user, heritage=self.heritage_one).count(), 1)

        response = self.client.post(
            "/api/favorites/add/", {"heritage_id": "2"}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(UserFavorite.objects.filter(
            user=self.user, heritage=self.heritage_two).exists())

        response = self.client.post(
            "/api/favorites/remove/", {"heritage_id": 1}, format="json")
        self.assertEqual(response.status_code, 204, response.content)
        self.assertFalse(UserFavorite.objects.filter(
            user=self.user, heritage=self.heritage_one).exists())

        response = self.client.post(
            "/api/favorites/remove/", {"heritage_id": "2"}, format="json")
        self.assertEqual(response.status_code, 204, response.content)
        self.assertFalse(UserFavorite.objects.filter(
            user=self.user, heritage=self.heritage_two).exists())

    def test_remove_valid_unknown_id_returns_404_without_side_effects(self):
        before = self._snapshot()
        response = self.client.post(
            "/api/favorites/remove/", {"heritage_id": 2}, format="json")
        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(self._snapshot(), before)

    def test_add_and_remove_reject_oversized_ids_without_500(self):
        before = self._snapshot()
        for value in (10**100, str(10**100), "9" * 100):
            for url in ("/api/favorites/add/", "/api/favorites/remove/"):
                with self.subTest(url=url, value=value):
                    response = self.client.post(
                        url, {"heritage_id": value}, format="json")
                    self.assertEqual(response.status_code, 400, response.content)
                    self.assertIn("error", response.json())
                    self.assertEqual(self._snapshot(), before)

    def test_check_rejects_non_strict_query_ids(self):
        before = self._snapshot()
        for value in ("abc", "0", "01", "-1", "1.0", "1.9", "True"):
            with self.subTest(value=value):
                response = self.client.get(
                    "/api/favorites/check/", {"heritage_id": value})
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(self._snapshot(), before)

        response = self.client.get("/api/favorites/check/", {"heritage_id": "1"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["is_favorited"])
        response = self.client.get("/api/favorites/check/", {"heritage_id": "2"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()["is_favorited"])

    def test_serializer_create_rejects_invalid_ids_without_side_effects(self):
        before = self._snapshot()
        for value in KEY_INVALID_ID_INPUTS:
            with self.subTest(value=value):
                response = self.client.post(
                    "/api/favorites/", {"heritage_id": value}, format="json")
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(self._snapshot(), before)
        for value in KEY_INVALID_ID_INPUTS:
            with self.subTest(user_id=value):
                response = self.client.post(
                    "/api/favorites/",
                    {"heritage_id": 2, "user_id": value}, format="json")
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(self._snapshot(), before)

    def test_serializer_create_accepts_valid_ids(self):
        for value in (2, "2"):
            with self.subTest(value=value):
                UserFavorite.objects.filter(heritage=self.heritage_two).delete()
                response = self.client.post(
                    "/api/favorites/", {"heritage_id": value}, format="json")
                self.assertEqual(response.status_code, 201, response.content)
                self.assertTrue(UserFavorite.objects.filter(
                    user=self.user, heritage=self.heritage_two).exists())


class CreationIdValidationTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="id-creation", password="test-only")
        self.client = APIClient()
        self.client.force_authenticate(self.owner)
        self.work_one = UserCreation.objects.create(
            id=1, author=self.owner, title="作品一", description="说明", type="article",
            status="published", is_public=True,
        )
        self.work_two = UserCreation.objects.create(
            id=2, author=self.owner, title="作品二", description="说明", type="article",
            status="published", is_public=True,
        )

    def _snapshot(self):
        self.work_one.refresh_from_db()
        self.work_two.refresh_from_db()
        return (
            CreationLike.objects.count(),
            CreationFavorite.objects.count(),
            CreationViewHistory.objects.count(),
            CreationComment.objects.count(),
            self.work_one.like_count,
            self.work_one.share_count,
            self.work_one.view_count,
            self.work_one.comment_count,
            self.work_two.like_count,
            self.work_two.comment_count,
        )

    def test_toggle_record_and_comment_endpoints_reject_invalid_ids(self):
        before = self._snapshot()
        calls = [
            ("/api/creation-likes/toggle/", {'content': '不应创建评论'}),
            ("/api/creation-favorites/toggle/", {'content': '不应创建评论'}),
            ("/api/creation-history/record_view/", {'content': '不应创建评论'}),
            ("/api/creation-comments/", {'content': '不应创建评论'}),
        ]
        for url, extra in calls:
            for value in KEY_INVALID_ID_INPUTS + [None, ""]:
                with self.subTest(url=url, value=value):
                    payload = {"creation_id": value, **extra}
                    response = self.client.post(url, payload, format="json")
                    self.assertEqual(response.status_code, 400, response.content)
                    self.assertEqual(self._snapshot(), before)

    def test_toggle_record_and_comment_endpoints_accept_valid_ids(self):
        response = self.client.post(
            "/api/creation-likes/toggle/", {"creation_id": 1}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["liked"])
        self.assertEqual(CreationLike.objects.filter(
            user=self.owner, creation=self.work_one).count(), 1)

        response = self.client.post(
            "/api/creation-favorites/toggle/", {"creation_id": "1"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["favorited"])
        self.assertEqual(CreationFavorite.objects.filter(
            user=self.owner, creation=self.work_one).count(), 1)

        response = self.client.post(
            "/api/creation-history/record_view/", {"creation_id": 1}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(CreationViewHistory.objects.filter(
            user=self.owner, creation=self.work_one).count(), 1)

        response = self.client.post(
            "/api/creation-comments/",
            {"creation_id": "1", "content": "合法评论"}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(CreationComment.objects.filter(
            user=self.owner, creation=self.work_one, content="合法评论").exists())
        self.work_one.refresh_from_db()
        self.assertEqual(self.work_one.comment_count, 1)

    def test_toggle_record_and_comment_endpoints_reject_oversized_ids(self):
        before = self._snapshot()
        calls = [
            ("/api/creation-likes/toggle/", {}),
            ("/api/creation-favorites/toggle/", {}),
            ("/api/creation-history/record_view/", {}),
            ("/api/creation-comments/", {"content": "不应创建评论"}),
        ]
        for url, extra in calls:
            for value in (10**100, str(10**100), "9" * 100):
                with self.subTest(url=url, value=value):
                    response = self.client.post(
                        url, {"creation_id": value, **extra}, format="json")
                    self.assertEqual(response.status_code, 400, response.content)
                    self.assertEqual(self._snapshot(), before)

    def test_check_endpoints_reject_non_strict_query_ids(self):
        before = self._snapshot()
        for url in ("/api/creation-likes/check/", "/api/creation-favorites/check/"):
            for value in ("abc", "0", "01", "-1", "1.0", "1.9"):
                with self.subTest(url=url, value=value):
                    response = self.client.get(url, {"creation_id": value})
                    self.assertEqual(response.status_code, 400, response.content)
                    self.assertEqual(self._snapshot(), before)
        response = self.client.get("/api/creation-likes/check/", {"creation_id": "1"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()["liked"])

    def test_serializer_create_endpoints_reject_invalid_ids(self):
        before = self._snapshot()
        endpoints = [
            ("/api/creation-likes/", {}),
            ("/api/creation-favorites/", {"user_id": self.owner.id}),
            ("/api/creation-history/", {"user_id": self.owner.id}),
        ]
        for url, base in endpoints:
            for value in KEY_INVALID_ID_INPUTS:
                with self.subTest(url=url, value=value):
                    response = self.client.post(
                        url, {"creation_id": value, **base}, format="json")
                    self.assertEqual(response.status_code, 400, response.content)
                    self.assertEqual(self._snapshot(), before)

        for url in ("/api/creation-likes/", "/api/creation-favorites/", "/api/creation-history/"):
            for value in KEY_INVALID_ID_INPUTS:
                with self.subTest(url=url, user_id=value):
                    response = self.client.post(
                        url, {"creation_id": 1, "user_id": value}, format="json")
                    self.assertEqual(response.status_code, 400, response.content)
                    self.assertEqual(self._snapshot(), before)

    def test_serializer_create_endpoints_accept_valid_ids(self):
        response = self.client.post(
            "/api/creation-likes/", {"creation_id": 1}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(CreationLike.objects.filter(
            user=self.owner, creation=self.work_one).exists())

        response = self.client.post(
            "/api/creation-favorites/",
            {"creation_id": "1", "user_id": self.owner.id}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(CreationFavorite.objects.filter(
            user=self.owner, creation=self.work_one).exists())

        response = self.client.post(
            "/api/creation-history/",
            {"creation_id": 1, "user_id": self.owner.id}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(CreationViewHistory.objects.filter(
            user=self.owner, creation=self.work_one).exists())

    def test_comment_parent_id_rejects_implicit_conversion(self):
        parent = CreationComment.objects.create(
            id=1, user=self.owner, creation=self.work_one, content="父评论")
        self.work_one.comment_count = 1
        self.work_one.save(update_fields=["comment_count"])
        before = self._snapshot()

        for value in KEY_INVALID_ID_INPUTS:
            with self.subTest(value=value):
                response = self.client.post(
                    "/api/creation-comments/",
                    {"creation_id": 1, "content": "回复评论", "parent_comment": value},
                    format="json")
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(self._snapshot(), before)

        for value in VALID_ID_INPUTS:
            with self.subTest(value=value):
                response = self.client.post(
                    "/api/creation-comments/",
                    {"creation_id": 1, "content": "合法回复", "parent_comment": value},
                    format="json")
                self.assertEqual(response.status_code, 201, response.content)
                self.assertEqual(response.json()["parent_comment"], 1)


class ForumIdValidationTests(TestCase):
    def setUp(self):
        self.author = User.objects.create_user(username="id-forum-author", password="test-only")
        self.user = User.objects.create_user(username="id-forum-user", password="test-only")
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.post = ForumPost.objects.create(
            id=1, author=self.author, title="论坛帖子标题", content="论坛帖子正文内容",
            status="published",
        )
        self.comment = ForumComment.objects.create(
            id=1, post=self.post, author=self.author, content="论坛评论内容")

    def _snapshot(self):
        self.post.refresh_from_db()
        return (
            ForumComment.objects.count(),
            ForumReport.objects.count(),
            self.post.comment_count,
        )

    def test_comment_parent_id_rejects_implicit_conversion(self):
        before = self._snapshot()
        for value in KEY_INVALID_ID_INPUTS:
            with self.subTest(value=value):
                response = self.client.post(
                    "/api/forum/posts/1/comments/",
                    {"content": "回复评论内容", "parent": value}, format="json")
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(self._snapshot(), before)

        for value in VALID_ID_INPUTS:
            with self.subTest(value=value):
                response = self.client.post(
                    "/api/forum/posts/1/comments/",
                    {"content": "合法回复内容", "parent": value}, format="json")
                self.assertEqual(response.status_code, 201, response.content)
                self.assertEqual(response.json()["parent"], 1)

    def test_report_target_ids_reject_implicit_conversion(self):
        before = self._snapshot()
        for value in KEY_INVALID_ID_INPUTS:
            with self.subTest(endpoint="post", value=value):
                response = self.client.post(
                    "/api/forum/posts/1/report/",
                    {"reason": "spam", "comment": value}, format="json")
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(self._snapshot(), before)
            with self.subTest(endpoint="comment", value=value):
                response = self.client.post(
                    "/api/forum/comments/1/report/",
                    {"reason": "spam", "post": value}, format="json")
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(self._snapshot(), before)

        response = self.client.post(
            "/api/forum/posts/1/report/",
            {"reason": "spam", "comment": 1}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        report = ForumReport.objects.order_by("-pk").first()
        self.assertEqual((report.post_id, report.comment_id), (1, 1))

        response = self.client.post(
            "/api/forum/comments/1/report/",
            {"reason": "spam", "post": "1"}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        report = ForumReport.objects.order_by("-pk").first()
        self.assertEqual((report.post_id, report.comment_id), (1, 1))
