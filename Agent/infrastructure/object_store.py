# -*- coding: utf-8 -*-
"""报告正文的审计归档存储（MinIO）。

MinIO 只承担**开发审计归档**：报告发布成功后静默上传一份原始 HTML，
按「用户 / 日期 / 计划 / 版本」分层，供日后在 MinIO 控制台直接查阅；
应用自身的读取链路不变（仍读 MySQL ``content`` 列）。归档失败只记日志，
不影响报告发布与用户可见结果。未配置 ``MINIO_*`` 时跳过归档。
"""

from __future__ import annotations

import io
import json
from datetime import datetime
from typing import Mapping, Protocol, runtime_checkable

__all__ = [
    "DEFAULT_BUCKET",
    "ObjectStoreError",
    "ObjectNotFound",
    "ReportObjectStore",
    "MinioReportObjectStore",
    "InMemoryReportObjectStore",
    "build_report_object_store",
    "report_object_key",
]

DEFAULT_BUCKET = "heritage-reports"


class ObjectStoreError(RuntimeError):
    """对象存储不可用（网络、鉴权或服务故障）。"""


class ObjectNotFound(ObjectStoreError):
    """对象不存在。"""


@runtime_checkable
class ReportObjectStore(Protocol):
    def put(self, key: str, data: bytes, *, content_type: str) -> None: ...


def report_object_key(
    owner_user_id: str, created_at: str, plan_id: str, report_version: int,
) -> str:
    """审计归档的层级键：``reports/<用户>/<年>/<月>/<日>/<计划>/v<版本>.html``。

    ``created_at`` 为 UTC ISO 字符串；日期层级按 UTC 归日，保证同一键在
    不同时区部署下稳定可比。用户与计划分段先做最小化：只保留字母数字、
    ``-`` 与 ``_``，其余字符替换为 ``_``（对象键不允许路径歧义）。
    """
    try:
        moment = datetime.fromisoformat(created_at)
    except (TypeError, ValueError):
        moment = datetime.utcnow()
    owner = _segment(owner_user_id)
    plan = _segment(plan_id)
    return (
        f"reports/{owner}/{moment.year:04d}/{moment.month:02d}/{moment.day:02d}/"
        f"{plan}/v{int(report_version)}.html"
    )


def _segment(value: str) -> str:
    clean = "".join(
        char if (char.isalnum() or char in "-_") else "_" for char in str(value)
    )
    return clean or "unknown"


class MinioReportObjectStore:
    """MinIO 实现；构造时确保 bucket 存在（compose 侧也做一次 mk）。"""

    def __init__(self, *, endpoint: str, access_key: str, secret_key: str,
                 bucket: str = DEFAULT_BUCKET, secure: bool = False) -> None:
        from minio import Minio  # 延迟导入：不归档的装配不依赖 SDK

        self._bucket = bucket
        self._client = Minio(
            endpoint, access_key=access_key, secret_key=secret_key, secure=secure,
        )
        try:
            if not self._client.bucket_exists(bucket):
                self._client.make_bucket(bucket)
        except Exception as exc:  # noqa: BLE001 — 统一收敛为存储不可用
            raise ObjectStoreError("对象存储初始化失败（bucket 不可用）") from exc

    def put(self, key: str, data: bytes, *, content_type: str = "text/html; charset=utf-8") -> None:
        try:
            self._client.put_object(
                self._bucket, key, io.BytesIO(data), len(data),
                content_type=content_type,
            )
        except Exception as exc:  # noqa: BLE001
            raise ObjectStoreError("报告归档写入失败") from exc


class InMemoryReportObjectStore:
    """测试替身：进程内对象表（语义与 MinIO 实现一致）。"""

    def __init__(self) -> None:
        self._objects: dict[str, bytes] = {}

    def put(self, key: str, data: bytes, *, content_type: str = "text/html; charset=utf-8") -> None:
        self._objects[key] = bytes(data)

    def get(self, key: str) -> bytes:  # 测试读取辅助（生产只写归档）
        if key not in self._objects:
            raise ObjectNotFound("对象不存在")
        return self._objects[key]

    def keys(self) -> list[str]:
        return sorted(self._objects)


def build_report_object_store(
    env: Mapping[str, str] | None,
) -> ReportObjectStore | None:
    """按 ``MINIO_*`` 装配归档存储；三键全缺返回 ``None``（不做归档）。

    半配置（给了地址缺凭据等）直接拒绝：不猜测、不静默降级。
    """
    source = env or {}
    endpoint = (source.get("MINIO_ENDPOINT") or "").strip()
    access_key = (source.get("MINIO_ACCESS_KEY") or "").strip()
    secret_key = (source.get("MINIO_SECRET_KEY") or "").strip()
    if not (endpoint or access_key or secret_key):
        return None
    if not (endpoint and access_key and secret_key):
        raise ObjectStoreError(
            "MinIO 配置不完整：MINIO_ENDPOINT / MINIO_ACCESS_KEY / MINIO_SECRET_KEY 需同时提供"
        )
    bucket = (source.get("MINIO_BUCKET") or "").strip() or DEFAULT_BUCKET
    secure = (source.get("MINIO_SECURE") or "").strip() in {"1", "true", "True"}
    return MinioReportObjectStore(
        endpoint=endpoint, access_key=access_key, secret_key=secret_key,
        bucket=bucket, secure=secure,
    )
