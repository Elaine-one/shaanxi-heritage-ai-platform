# -*- coding: utf-8 -*-
"""Search service filtering and token ordering tests."""
from datetime import date
from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from heritage_api.models import News, Policy
from heritage_api.services.search import SearchService


class SearchServiceTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(username="search-user", password="test-only-pass")
        self.now = timezone.now()

    def test_tokenize_keeps_first_seen_order(self):
        self.assertEqual(SearchService._tokenize("非遗 文化 非遗"), ["非遗", "文化"])

    def test_news_search_keeps_view_filter_queryset(self):
        News.objects.create(
            title="精选非遗资讯", summary="摘要", content="内容", publish_date=self.now,
            is_active=True, is_featured=True, tags="非遗",
        )
        News.objects.create(
            title="非精选非遗资讯", summary="摘要", content="内容", publish_date=self.now,
            is_active=True, is_featured=False, tags="非遗",
        )
        response = self.client.get("/api/news/", {"search": "非遗", "is_featured": "true"})
        self.assertEqual(response.status_code, 200, response.content)
        titles = [row["title"] for row in response.json()["results"]]
        self.assertEqual(titles, ["精选非遗资讯"])

    def test_policy_search_keeps_policy_type_filter(self):
        Policy.objects.create(
            title="法规非遗政策", summary="摘要", content="内容", issuing_authority="文旅局",
            policy_type="law", publish_date=date.today(), is_active=True, tags="非遗",
        )
        Policy.objects.create(
            title="通知非遗政策", summary="摘要", content="内容", issuing_authority="文旅局",
            policy_type="notice", publish_date=date.today(), is_active=True, tags="非遗",
        )
        response = self.client.get("/api/policies/", {"search": "非遗", "policy_type": "law"})
        self.assertEqual(response.status_code, 200, response.content)
        titles = [row["title"] for row in response.json()["results"]]
        self.assertEqual(titles, ["法规非遗政策"])
        self.assertEqual(SearchService().search_policies("非遗", queryset=Policy.objects.filter(policy_type="notice")).count(), 1)
