"""新闻、政策浏览量回归；使用测试 SQLite，不连接业务数据库。"""

from unittest import mock

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from heritage_api.models import News, Policy
from heritage_api.tasks import cleanup_old_view_count_cache, sync_view_counts_to_db
from heritage_api.utils import handle_view_count_increase


class NewsPolicyViewCountTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.news = News.objects.create(
            title="计数测试资讯", content="正文", publish_date=timezone.now(), view_count=10,
        )
        self.policy = Policy.objects.create(
            title="计数测试政策", content="正文", issuing_authority="测试机构",
            publish_date=timezone.localdate(), view_count=10,
        )
        self.items = ((self.news, "news"), (self.policy, "policies"))

    @mock.patch("heritage_api.redis_utils.redis_client")
    def test_detail_persists_and_returns_database_count_without_redis(self, redis):
        redis.get_view_count.side_effect = RuntimeError("Redis unavailable")
        redis.incr_view_count.side_effect = RuntimeError("Redis unavailable")
        for item, endpoint in self.items:
            with self.subTest(endpoint=endpoint):
                response = self.client.get(f"/api/{endpoint}/{item.pk}/")
                self.assertEqual(response.status_code, 200)
                item.refresh_from_db()
                self.assertEqual(item.view_count, 11)
                self.assertEqual(response.json()["view_count"], 11)
                self.assertEqual(response["Cache-Control"], "no-store")
                # 新请求重新从数据库读取，不依赖先前的 Python 实例或缓存。
                again = self.client.get(f"/api/{endpoint}/{item.pk}/")
                self.assertEqual(again.json()["view_count"], 12)
                item.refresh_from_db()
                self.assertEqual(item.view_count, 12)
        redis.get_view_count.assert_not_called()
        redis.incr_view_count.assert_not_called()

    @mock.patch("heritage_api.redis_utils.redis_client")
    def test_list_filters_and_ordering_do_not_increment_or_add_redis(self, redis):
        redis.get_view_count.return_value = 99
        for item, endpoint in self.items:
            for query in ("", "?ordering=-view_count", "?tag=none", "?ordering=-publish_date"):
                with self.subTest(endpoint=endpoint, query=query):
                    response = self.client.get(f"/api/{endpoint}/{query}")
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response["Cache-Control"], "no-store")
                    for result in response.json()["results"]:
                        if result["id"] == item.pk:
                            self.assertEqual(result["view_count"], 10)
                    item.refresh_from_db()
                    self.assertEqual(item.view_count, 10)
        redis.get_view_count.assert_not_called()
        redis.incr_view_count.assert_not_called()

    def test_stale_instances_cannot_overwrite_other_increments(self):
        # 模拟两个请求在写入前读到了相同旧值，验证使用 SQL 原子加一。
        for item, kind in ((self.news, "news"), (self.policy, "policy")):
            first = type(item).objects.get(pk=item.pk)
            second = type(item).objects.get(pk=item.pk)
            handle_view_count_increase(first, kind)
            handle_view_count_increase(second, kind)
            item.refresh_from_db()
            self.assertEqual(item.view_count, 12)
            self.assertEqual(second.view_count, 12)

    def test_missing_or_inactive_details_do_not_increment(self):
        for item, endpoint in self.items:
            item.is_active = False
            item.save(update_fields=["is_active"])
            for pk in (item.pk, item.pk + 1000):
                response = self.client.get(f"/api/{endpoint}/{pk}/")
                self.assertEqual(response.status_code, 404)
            item.refresh_from_db()
            self.assertEqual(item.view_count, 10)

    def test_head_and_options_are_not_page_views(self):
        for item, endpoint in self.items:
            for method in (self.client.head, self.client.options):
                self.assertEqual(method(f"/api/{endpoint}/{item.pk}/").status_code, 200)
                item.refresh_from_db()
                self.assertEqual(item.view_count, 10)

    @mock.patch("heritage_api.redis_utils.redis_client")
    def test_queued_legacy_tasks_do_not_transfer_or_expire_counts(self, redis):
        redis.get_all_view_counts.return_value = {self.news.pk: 100}
        self.assertEqual(sync_view_counts_to_db()["status"], "retired")
        self.assertEqual(cleanup_old_view_count_cache()["status"], "retired")
        redis.get_all_view_counts.assert_not_called()
        redis.delete_view_count.assert_not_called()
        redis.is_available.assert_not_called()
        for item, _ in self.items:
            item.refresh_from_db()
            self.assertEqual(item.view_count, 10)
