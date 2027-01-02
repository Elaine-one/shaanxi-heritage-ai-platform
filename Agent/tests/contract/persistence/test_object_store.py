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
    report_archive_object_key,
    report_display_basename,
    report_object_key,
)


class _Response:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def close(self):
        pass

    def release_conn(self):
        pass

    def read(self) -> bytes:
        return self._data


class _FakeMinio:
    """最小 client 替身：只覆盖实现用到的三个方法。"""

    instances: list["_FakeMinio"] = []

    def __init__(self, endpoint, access_key=None, secret_key=None, secure=False, http_client=None):
        self.endpoint = endpoint
        self.secure = secure
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.buckets: list[str] = []
        self.bucket_exists_calls = 0
        _FakeMinio.instances.append(self)

    def bucket_exists(self, bucket):
        self.bucket_exists_calls += 1
        return bucket in self.buckets

    def make_bucket(self, bucket):
        self.buckets.append(bucket)

    def get_object(self, bucket, key):
        return _Response(self.objects[key][0])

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
    def test_composition_dev_optin_inmemory_and_fail_closed(self):
        """组合根 dev 替身：inmemory 显式放行，其余取值 fail-closed。"""
        from Agent.bootstrap.composition import _build_report_objects

        assert _build_report_objects({}) is None
        store = _build_report_objects({"AGENT_DEV_REPORT_OBJECT_STORE": "inmemory"})
        assert isinstance(store, InMemoryReportObjectStore)
        with pytest.raises(ValueError):
            _build_report_objects({"AGENT_DEV_REPORT_OBJECT_STORE": "minio"})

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
        # 归档是旁路能力：构造阶段不访问 MinIO，避免对象存储暂不可用时阻断启动。
        assert client.buckets == []
        assert client.bucket_exists_calls == 0
        store.put(report_object_key("u", "2026-12-14T08:30:00+00:00", "p", 1), b"x")
        assert DEFAULT_BUCKET in client.buckets

    def test_bucket_and_secure_override(self, fake_minio):
        store = build_report_object_store({
            "MINIO_ENDPOINT": "minio:9000",
            "MINIO_ACCESS_KEY": "ak",
            "MINIO_SECRET_KEY": "sk",
            "MINIO_BUCKET": "custom-bucket",
            "MINIO_SECURE": "1",
        })
        client = fake_minio.instances[-1]
        assert client.secure is True
        store.put(report_object_key("u", "2026-12-14T08:30:00+00:00", "p", 1), b"x")
        assert "custom-bucket" in client.buckets

    def test_construction_survives_unavailable_minio_and_put_reports_error(
            self, fake_minio, monkeypatch):
        def unavailable(bucket):
            raise RuntimeError("minio unavailable")
        monkeypatch.setattr(_FakeMinio, "bucket_exists", unavailable)
        store = build_report_object_store({
            "MINIO_ENDPOINT": "minio:9000",
            "MINIO_ACCESS_KEY": "ak",
            "MINIO_SECRET_KEY": "sk",
        })
        assert isinstance(store, MinioReportObjectStore)
        with pytest.raises(ObjectStoreError):
            store.put(report_object_key("u", "2026-12-14T08:30:00+00:00", "p", 1), b"x")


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


class TestArchiveKeyLayout:
    """现行归档键：出行报告/<用户名>_<用户ID>/<北京日期>/<标题_日期_V版本>。"""

    def test_display_name_and_user_id_segments(self):
        key = report_archive_object_key(
            owner_user_id="u1", display_name="张三",
            created_at="2026-12-22T04:30:00+00:00",
            title="关中非遗五日游", report_version=2)
        # UTC 04:30 → 北京 12:30 → 归日 2026-12-22；文件名与下载名同源。
        assert key == "出行报告/张三_u1/2026-12-22/关中非遗五日游_2026-12-22_V2.html"

    def test_missing_display_name_falls_back_to_user_id_only(self):
        key = report_archive_object_key(
            owner_user_id="u1", display_name="",
            created_at="2026-12-22T04:30:00+00:00",
            title="关中非遗五日游", report_version=1)
        assert key.split("/")[1] == "u1"

    def test_legacy_artifact_without_version_omits_version_segment(self):
        basename = report_display_basename(
            title="旧版报告", created_at="2026-12-22T04:30:00+00:00",
            report_version=None)
        assert basename == "旧版报告_2026-12-22.html"

    def test_special_characters_and_collision_suffix(self):
        key = report_archive_object_key(
            owner_user_id="u1", display_name="张/三:四",
            created_at="2026-12-22T04:30:00+00:00",
            title='攻略"上"篇', report_version=1, suffix="abcdef12")
        # 用户名段内的路径字符替换为 _（不产生目录歧义）；标题禁用字符同净。
        assert key == (
            "出行报告/张_三_四_u1/2026-12-22/"
            "攻略_上_篇_2026-12-22_V1_abcdef12.html")


class TestInMemoryExists:
    def test_exists_reflects_object_table(self):
        store = InMemoryReportObjectStore()
        assert store.exists("k") is False
        store.put("k", b"v")
        assert store.exists("k") is True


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
        assert store.get(key) == payload

    def test_inmemory_store_matches_protocol(self):
        store = InMemoryReportObjectStore()
        store.put("k", b"v")
        assert store.keys() == ["k"]
        assert isinstance(store, object_store.ReportObjectStore)
