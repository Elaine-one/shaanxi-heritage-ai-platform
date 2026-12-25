# -*- coding: utf-8 -*-
"""时间与时区口径回归：``*_formatted`` 字段与 DRF 原生序列化同墙钟。

此前 ``format_datetime`` 对 ORM 返回的 aware datetime（UTC）直接
``strftime``，``created_at_formatted`` 等字段比 ``created_at``（DRF 按
``TIME_ZONE`` 输出 +08:00）慢 8 小时。回归锁定两者一致，并覆盖 naive
datetime 与 date 的原样语义。
"""
import datetime

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from heritage_api.models.core import News
from heritage_api.utils import format_datetime


class FormatDatetimeTimezoneTests(TestCase):
    def test_aware_datetime_converted_to_settings_timezone(self):
        utc = datetime.datetime(2026, 12, 25, 7, 48, 36, tzinfo=datetime.timezone.utc)
        self.assertEqual(format_datetime(utc), "2026-12-25 15:48")

    def test_naive_datetime_and_date_pass_through(self):
        naive = datetime.datetime(2026, 12, 25, 7, 48)
        self.assertEqual(format_datetime(naive), "2026-12-25 07:48")
        # 政策生效日期等业务日期无时区语义，原样格式化
        day = datetime.date(2026, 12, 25)
        self.assertEqual(format_datetime(day, "%Y-%m-%d"), "2026-12-25")
        self.assertIsNone(format_datetime(None))

    def test_news_formatted_matches_native_field_wall_time(self):
        """API 层：publish_date（ISO +08:00）与 publish_date_formatted 同墙钟。"""
        publish_at = datetime.datetime(2026, 12, 25, 7, 48, 36, tzinfo=datetime.timezone.utc)
        News.objects.create(
            title="时区回归新闻", summary="摘要", content="正文",
            source="测试", publish_date=publish_at)
        client = APIClient()
        response = client.get("/api/news/")
        self.assertEqual(response.status_code, 200)
        row = response.json()["results"][0]
        native = datetime.datetime.fromisoformat(row["publish_date"])
        formatted = datetime.datetime.strptime(row["publish_date_formatted"], "%Y-%m-%d %H:%M")
        self.assertEqual(native.utcoffset(), datetime.timedelta(hours=8))
        self.assertEqual(
            (native.hour, native.minute), (formatted.hour, formatted.minute))
        self.assertEqual(formatted, datetime.datetime(2026, 12, 25, 15, 48))
