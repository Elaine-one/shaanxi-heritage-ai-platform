# -*- coding: utf-8 -*-
"""私有报告对象存储。新报告正文由对象存储提供，数据库保存版本与编辑源。"""

import io
import re
from datetime import datetime, timedelta, timezone
from threading import Lock
import urllib3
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
    "report_archive_object_key",
    "report_display_basename",
    "beijing_date_text",
]

DEFAULT_BUCKET = "heritage-reports"

#: 归档目录名（对象键首段；管理员在 MinIO 控制台按此目录查阅）。
ARCHIVE_ROOT = "出行报告"

#: 用户下载/归档文件名共用的标题净化：Windows/对象键禁用字符与控制符
#: 一律替换为 ``_``，空白折叠，首尾装饰符去除，超长截断（保持简洁可读）。
_TITLE_FORBIDDEN = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')
_TITLE_LIMIT = 60


class ObjectStoreError(RuntimeError):
    """对象存储不可用（网络、鉴权或服务故障）。"""


class ObjectNotFound(ObjectStoreError):
    """对象不存在。"""


@runtime_checkable
class ReportObjectStore(Protocol):
    def put(self, key: str, data: bytes, *, content_type: str) -> None: ...
    def exists(self, key: str) -> bool: ...
    def get(self, key: str) -> bytes: ...


def beijing_date_text(created_at: str) -> str:
    """保存时刻的北京日期（``YYYY-MM-DD``；解析失败回退 UTC 当天）。

    用户下载名与归档键共用同一归日口径（北京时间），保证"下载看到的
    日期"与"控制台里的日期目录"一致。
    """
    try:
        moment = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        moment = datetime.utcnow()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")


def report_title_slug(title: str) -> str:
    """报告标题 → 文件名安全片段（净化规则与下载名同源单一实现）。"""
    clean = _TITLE_FORBIDDEN.sub("_", str(title or ""))
    clean = " ".join(clean.split()).strip(" ._")[:_TITLE_LIMIT]
    return clean or "非遗旅行攻略"


def report_display_basename(*, title: str, created_at: str,
                            report_version: int | None) -> str:
    """统一显示文件名：``标题_YYYY-MM-DD_V版本.html``（归档与下载同源）。

    历史无版本的报告（``report_version`` 为空）不带版本段。此前下载名
    含精确到秒的时间戳前缀，冗长且与归档名不一致，已统一为本格式。
    """
    date_text = beijing_date_text(created_at)
    stem = f"{report_title_slug(title)}_{date_text}"
    if report_version is not None:
        stem = f"{stem}_V{int(report_version)}"
    return f"{stem}.html"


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
    """MinIO 实现：归档是发布后的旁路，不在构造时访问网络。

    Bucket 在首次写入前惰性确认/创建；MinIO 不可用只会让该次 ``put``
    失败（由发布路径静默记录），不阻断 Agent 启动或报告发布。
    """

    def __init__(self, *, endpoint: str, access_key: str, secret_key: str,
                 bucket: str = DEFAULT_BUCKET, secure: bool = False) -> None:
        from minio import Minio  # 延迟导入：不归档的装配不依赖 SDK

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
