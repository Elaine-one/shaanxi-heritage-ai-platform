# -*- coding: utf-8 -*-
"""报告审计归档存储契约：配置装配、层级键规范、MinIO 写入与错误分类。"""

from datetime import datetime

import pytest

from Agent.infrastructure import object_store
from Agent.infrastructure.object_store import (
    DEFAULT_BUCKET,
    InMemoryReportObjectStore,
    MinioReportObjectStore,
    ObjectStoreError,
    build_report_object_store,
    report_object_key,
)


class _Response:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self) -> bytes:
        return self._data


class _FakeMinio:
    """最小 client 替身：只覆盖实现用到的三个方法。"""

    instances: list["_FakeMinio"] = []

    def __init__(self, endpoint, access_key=None, secret_key=None, secure=False):
        self.endpoint = endpoint
        self.secure = secure
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.buckets: list[str] = []
        _FakeMinio.instances.append(self)

    def bucket_exists(self, bucket):
        return bucket in self.buckets

    def make_bucket(self, bucket):
        self.buckets.append(bucket)

    def put_object(self, bucket, key, data, length, content_type=None):
        assert bucket in self.buckets
        payload = data.read()
        assert len(payload) == length
        self.objects[key] = (payload, content_type)


@pytest.fixture
def fake_minio(monkeypatch):
    _FakeMinio.instances = []
    monkeypatch.setattr("minio.Minio", _FakeMinio)
    return _FakeMinio


class TestBuildReportObjectStore:
    def test_all_missing_returns_none(self):
        assert build_report_object_store({}) is None
        assert build_report_object_store(None) is None

    def test_half_configuration_rejected(self):
        with pytest.raises(ObjectStoreError) as exc:
            build_report_object_store({"MINIO_ENDPOINT": "minio:9000"})
        assert "配置不完整" in str(exc.value)

    def test_full_configuration_builds_minio_store(self, fake_minio):
        store = build_report_object_store({
            "MINIO_ENDPOINT": "minio:9000",
            "MINIO_ACCESS_KEY": "ak",
            "MINIO_SECRET_KEY": "sk",
        })
        assert isinstance(store, MinioReportObjectStore)
        client = fake_minio.instances[-1]
        assert client.endpoint == "minio:9000"
        assert DEFAULT_BUCKET in client.buckets  # 构造时确保 bucket 存在

    def test_bucket_and_secure_override(self, fake_minio):
        build_report_object_store({
            "MINIO_ENDPOINT": "minio:9000",
            "MINIO_ACCESS_KEY": "ak",
            "MINIO_SECRET_KEY": "sk",
            "MINIO_BUCKET": "custom-bucket",
            "MINIO_SECURE": "1",
        })
        client = fake_minio.instances[-1]
        assert client.secure is True
        assert "custom-bucket" in client.buckets


class TestObjectKeyLayout:
    def test_user_then_date_then_plan_then_version(self):
        key = report_object_key(
            "user-42", "2026-12-14T08:30:00+00:00", "plan-7", 3)
        assert key == "reports/user-42/2026/12/14/plan-7/v3.html"

    def test_unusual_segments_are_sanitized(self):
        key = report_object_key(
            "u/../x", "2026-01-02T00:00:00", "p 1", 1)
        # 非白名单字符（含 / 与 .）全部替换，分段内不残留路径片段。
        assert key == "reports/u____x/2026/01/02/p_1/v1.html"

    def test_invalid_timestamp_falls_back_without_crash(self):
        assert report_object_key("u", "not-a-date", "p", 1).startswith(
            "reports/u/")
        assert report_object_key("u", "not-a-date", "p", 1).endswith("/v1.html")


class TestMinioPut:
    def test_put_writes_object_with_content_type(self, fake_minio):
        store = build_report_object_store({
            "MINIO_ENDPOINT": "minio:9000",
            "MINIO_ACCESS_KEY": "ak",
            "MINIO_SECRET_KEY": "sk",
        })
        key = report_object_key("u1", datetime.utcnow().isoformat(), "p1", 1)
        store.put(key, "<p>报告</p>".encode("utf-8"))
        client = fake_minio.instances[-1]
        payload, content_type = client.objects[key]
        assert payload == "<p>报告</p>".encode("utf-8")
        assert content_type.startswith("text/html")

    def test_inmemory_store_matches_protocol(self):
        store = InMemoryReportObjectStore()
        store.put("k", b"v")
        assert store.keys() == ["k"]
        assert isinstance(store, object_store.ReportObjectStore)
