# -*- coding: utf-8 -*-
"""公开与管理端非遗序列化按业务字段原样返回。"""
from __future__ import annotations

from django.test import TestCase

from heritage_api.api.admin.content import AdminHeritageSerializer
from heritage_api.models import Heritage
from heritage_api.serializers.heritage import HeritageSerializer


class HeritageSerializationTests(TestCase):
    def setUp(self):
        self.obj = Heritage.objects.create(
            name="某测试项目", level="省级", category="传统技艺", region="铜川市",
            batch="国家级第二批（2008年）",
            description="本展览不提供治疗建议。讲解员将在周末介绍传统养生文化。",
            history="项目编号VIII-21。该展馆已有十年历史。请向保护单位咨询开放时间。",
            value="润肠通便有效率81.3%。",
            inheritors="张三、李四",
        )

    def test_public_serializer_returns_business_values_unchanged(self):
        data = HeritageSerializer(self.obj).data
        assert data["history"] == self.obj.history
        assert data["value"] == self.obj.value
        assert data["description"] == self.obj.description
        assert data["inheritors"] == "张三、李四"
        assert data["level"] == "省级"
        assert data["batch"] == "国家级第二批（2008年）"
        assert "fact_credibility" not in data and "official_name" not in data

    def test_admin_serializer_returns_same_business_values(self):
        public = HeritageSerializer(self.obj).data
        admin = AdminHeritageSerializer(self.obj).data
        for key in ("name", "level", "batch", "category", "region",
                    "description", "history", "value", "inheritors"):
            assert admin[key] == public[key]

    def test_serializer_does_not_depend_on_project_identity(self):
        other = Heritage.objects.create(
            name="另一项目", level="国家级", category="传统音乐", region="延安市",
            batch="第一批", description="正常业务描述。", history="正常历史资料。",
            value="正常文化价值。", inheritors="赵丙、钱丁",
        )
        data = HeritageSerializer(other).data
        assert data["name"] == "另一项目" and data["inheritors"] == "赵丙、钱丁"
        assert data["history"] == "正常历史资料。" and "fact_credibility" not in data


class HeritageStatsEndpointTests(TestCase):
    """首页统计横幅的动态数据源：按真实名录聚合，不含固定宣传数字。"""

    def setUp(self):
        for index, level in enumerate(("国家级", "国家级", "省级", "市级", "", None)):
            Heritage.objects.create(
                name=f"统计项目{index}", level=level, category="传统戏剧", region="渭南市")

    def test_stats_aggregates_by_level_and_ignores_blank(self):
        from rest_framework.test import APIClient
        client = APIClient()
        response = client.get("/api/items/stats/")
        assert response.status_code == 200, response.content
        payload = response.json()
        by_level = {row["level"]: row["count"] for row in payload["by_level"]}
        assert by_level == {"国家级": 2, "省级": 1, "市级": 1}
        assert payload["total"] == 4

    def test_stats_is_get_only_without_side_effects(self):
        """写方法不可获得统计结果（405/403/400 等非 2xx），且无任何写副作用。"""
        from rest_framework.test import APIClient
        client = APIClient()
        for method in ("post", "put", "patch", "delete"):
            caller = getattr(client, method)
            response = caller("/api/items/stats/")
            assert response.status_code < 200 or response.status_code >= 300, (
                method, response.status_code)
        assert Heritage.objects.count() == 6
