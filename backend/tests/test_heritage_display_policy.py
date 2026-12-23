# -*- coding: utf-8 -*-
"""公开非遗序列化展示策略：未核验降级、已核验展示、后台保留原值。"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from django.test import TestCase

from heritage_api.api.admin.content import AdminHeritageSerializer
from heritage_api.models import Heritage
from heritage_api.serializers.heritage import HeritageSerializer
from shared.fact_policy import clear_registry_cache


class HeritageDisplayPolicyTests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        registry = {
            "schema_version": "heritage-verification-v1",
            "projects": {
                "heritage-1": {
                    "fields": {
                        "official_number": {
                            "status": "conflict", "value": "Ⅷ-8",
                            "observed": ["VIII-21"],
                            "source": {"url": "https://example.test/official"},
                        },
                        "health_claims": {"status": "unverified"},
                    },
                    "identity": {
                        "level": {"status": "verified", "value": "国家级"},
                        "batch": {"status": "conflict", "value": "国家级第一批（2006年）"},
                    },
                },
            },
        }
        path = Path(self._tmp.name) / "registry.json"
        path.write_text(json.dumps(registry, ensure_ascii=False), encoding="utf-8")
        self._old = os.environ.get("HERITAGE_VERIFICATION_REGISTRY")
        os.environ["HERITAGE_VERIFICATION_REGISTRY"] = str(path)
        clear_registry_cache()
        self.obj = Heritage.objects.create(
            name="某测试项目", level="省级", category="传统技艺",
            region="铜川市", batch="国家级第二批（2008年）",
            description="历史资料", history="项目编号VIII-21。",
            value="润肠通便有效率81.3%。", inheritors="张三、李四",
        )
        # 测试库自增序列在同一 TestCase 内不随事务回滚重置；注册表按真实
        # 主键绑定，避免测试顺序改变导致策略按未配置项目降级。
        project_key = f"heritage-{self.obj.pk}"
        registry["projects"][project_key] = registry["projects"].pop("heritage-1")
        path.write_text(json.dumps(registry, ensure_ascii=False), encoding="utf-8")

    def tearDown(self):
        clear_registry_cache()
        if self._old is None:
            os.environ.pop("HERITAGE_VERIFICATION_REGISTRY", None)
        else:
            os.environ["HERITAGE_VERIFICATION_REGISTRY"] = self._old
        self._tmp.cleanup()

    def test_public_serializer_applies_verification_policy(self):
        data = HeritageSerializer(self.obj).data
        assert "Ⅷ-8" in data["history"] and "VIII-21" not in data["history"]
        assert "81.3%" not in data["value"]
        assert data["level"] == "国家级"
        assert data["batch"] == "国家级第一批（2006年）"
        assert data["inheritors"] != "张三、李四"
        meta = data["fact_credibility"]
        assert meta["status"] == "conflict"
        assert "official_number" in meta["redacted_fields"]
        assert "official_number" in meta["conflict_fields"]

    def test_admin_serializer_keeps_raw_values_for_editing(self):
        data = AdminHeritageSerializer(self.obj).data
        assert data["history"] == "项目编号VIII-21。"
        assert data["level"] == "省级"
        assert data["batch"] == "国家级第二批（2008年）"
        assert "fact_credibility" not in data
