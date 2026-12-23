# -*- coding: utf-8 -*-
"""私有报告对象存储。新报告正文由对象存储提供，数据库保存版本与编辑源。"""

import io
from datetime import datetime
from threading import Lock
import urllib3
from typing import Mapping, Protocol, runtime_checkable

from Agent.domain.plan_artifacts.report_naming import (
    beijing_date_text,
    report_display_basename,
    report_title_slug,
)

__all__ = [
    "DEFAULT_BUCKET",
    "ObjectStoreError",
    "ObjectNotFound",
    "ReportObjectStore",
    "MinioReportObjectStore",
    "InMemoryReportObjectStore",
    "build_report_object_store",
    "report_object_key",
    "report_archive_object_key",
    "report_display_basename",
    "beijing_date_text",
]

DEFAULT_BUCKET = "heritage-reports"

#: 归档目录名（对象键首段；管理员在 MinIO 控制台按此目录查阅）。
ARCHIVE_ROOT = "出行报告"

class ObjectStoreError(RuntimeError):
    """对象存储不可用（网络、鉴权或服务故障）。"""


class ObjectNotFound(ObjectStoreError):
    """对象不存在。"""


@runtime_checkable
class ReportObjectStore(Protocol):
    def put(self, key: str, data: bytes, *, content_type: str) -> None: ...
    def exists(self, key: str) -> bool: ...
    def get(self, key: str) -> bytes: ...


def report_archive_object_key(
    *, owner_user_id: str, display_name: str = "", created_at: str,
    title: str, report_version: int | None, artifact_id: str = "",
    suffix: str = "",
) -> str:
    """现行归档键：``出行报告/<用户名>_<用户ID>/<日期>/<文件名>``。

    - 用户名段净化（保留中日文/字母数字/``-``/``_``，其余替换 ``_``，
      长度截断）；显示名缺省时退化为仅 ``用户ID``；
    - ``suffix`` 用于同名冲突消解（同一用户同日同标题同版本的另一份
      报告），调用方传入 ``artifact_id`` 前 8 位等短区分符；
    - ``artifact_id`` 仅用于键稳定性说明，不进键（同名冲突由调用方
      探测后以 ``suffix`` 处理，键由输入确定性推导）。
    """
    owner = _segment(owner_user_id)
    name = _display_segment(display_name)
    user_dir = f"{name}_{owner}" if name else owner
    basename = report_display_basename(
        title=title, created_at=created_at, report_version=report_version)
    if suffix:
        stem, _, ext = basename.rpartition(".")
        basename = f"{stem}_{_display_segment(suffix)}.{ext or 'html'}"
    return f"{ARCHIVE_ROOT}/{user_dir}/{beijing_date_text(created_at)}/{basename}"


def _display_segment(value: str) -> str:
    clean = "".join(
        char if (char.isalnum() or char in "-_") or ord(char) > 127 else "_"
        for char in str(value or "")
    ).strip("_ .")[:40]
    return clean


def report_object_key(
    owner_user_id: str, created_at: str, plan_id: str, report_version: int,
) -> str:
    """历史归档键（仅用于核对既有对象，不再产生新归档）：
    ``reports/<用户ID>/<年>/<月>/<日>/<计划>/v<版本>.html``。

    ``created_at`` 为 UTC ISO 字符串；日期层级按 UTC 归日，保证同一键在
    不同时区部署下稳定可比。用户与计划分段先做最小化：只保留字母数字、
    ``-`` 与 ``_``，其余字符替换为 ``_``（对象键不允许路径歧义）。
    """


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
    """MinIO 报告正文存储，构造时不访问网络。

    首次写入前确认或创建 Bucket。写入失败由发布服务处理，不能发布缺少正文的
    报告；读取失败也必须明确返回错误，避免产生空白成功页。
    """

    def __init__(self, *, endpoint: str, access_key: str, secret_key: str,
                 bucket: str = DEFAULT_BUCKET, secure: bool = False) -> None:
        from minio import Minio  # 延迟导入：未配置对象存储的装配不依赖 SDK

        self._bucket = bucket
        self._client = Minio(
            endpoint, access_key=access_key, secret_key=secret_key, secure=secure,
            http_client=urllib3.PoolManager(timeout=urllib3.Timeout(connect=3, read=10), retries=0),
        )
        self._bucket_ready = False
        self._bucket_lock = Lock()

    def _ensure_bucket(self) -> None:
        if self._bucket_ready:
            return
        with self._bucket_lock:
            if self._bucket_ready:
                return
            if not self._client.bucket_exists(self._bucket):
                try:
                    self._client.make_bucket(self._bucket)
                except Exception:
                    # 并发建桶或 MinIO 不可用：以再次探测为准，失败照常上抛。
                    if not self._client.bucket_exists(self._bucket):
                        raise
            self._bucket_ready = True

    def put(self, key: str, data: bytes, *, content_type: str = "text/html; charset=utf-8") -> None:
        try:
            self._ensure_bucket()
            self._client.put_object(
                self._bucket, key, io.BytesIO(data), len(data),
                content_type=content_type,
            )
        except Exception as exc:  # noqa: BLE001
            raise ObjectStoreError("报告归档写入失败") from exc

    def get(self, key: str) -> bytes:
        response = None
        try:
            response = self._client.get_object(self._bucket, key)
            return response.read()
        except Exception as exc:
            if _is_not_found(exc):
                raise ObjectNotFound("报告对象不存在") from exc
            raise ObjectStoreError("报告对象读取失败") from exc
        finally:
            if response is not None:
                response.close()
                response.release_conn()

    def exists(self, key: str) -> bool:
        """同名冲突探测（归档防覆盖）；探测失败按"状态未知"上抛，由调用
        方保守处理（宁可加区分后缀也不覆盖既有对象）。"""
        try:
            self._ensure_bucket()
            self._client.stat_object(self._bucket, key)
            return True
        except Exception as exc:  # noqa: BLE001
            if _is_not_found(exc):
                return False
            raise ObjectStoreError("报告归档探测失败") from exc


def _is_not_found(exc: Exception) -> bool:
    """MinIO S3Error 的 not-found 判定（SDK 异常携带 code；其余按未知）。"""
    code = str(getattr(exc, "code", "") or "")
    return code in {"NoSuchKey", "NoSuchBucket", "NotFound"}


class InMemoryReportObjectStore:
    """测试替身：进程内对象表（语义与 MinIO 实现一致）。"""

    def __init__(self) -> None:
        self._objects: dict[str, bytes] = {}

    def put(self, key: str, data: bytes, *, content_type: str = "text/html; charset=utf-8") -> None:
        self._objects[key] = bytes(data)

    def exists(self, key: str) -> bool:
        return key in self._objects

    def get(self, key: str) -> bytes:  # 与生产适配器使用相同的正文读取协议
        if key not in self._objects:
            raise ObjectNotFound("对象不存在")
        return self._objects[key]

    def keys(self) -> list[str]:
        return sorted(self._objects)


def build_report_object_store(
    env: Mapping[str, str] | None,
) -> ReportObjectStore | None:
    """按 ``MINIO_*`` 装配报告存储；三键全缺返回 ``None``，发布报告时会明确拒绝。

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
