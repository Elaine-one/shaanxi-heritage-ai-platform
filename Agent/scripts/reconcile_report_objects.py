# -*- coding: utf-8 -*-
"""只读对账：MySQL artifacts 引用与 MinIO 报告对象（不删除对象）。

分类口径（避免仅凭 latest_report_id 判断孤立）：
- 引用集合来自全部 artifacts 行的 ``metadata.body_storage.key``（含历史版本），
  ``plans.latest_report_id`` 只用于区分当前/历史引用，不作为“是否引用”依据；
- 缺失：引用存在但对象不存在；
- 大小/哈希不符：对象存在但与 artifact 记录不一致（提供哈希校验时）；
- 疑似孤立：对象未被任何 artifact 引用，且超过 in-flight 宽限期（写入后
  数据库提交前/并发窗口内的新对象归为 in_flight，不当作孤立）；
- 只读：默认只打印计数；``--include-keys`` 才输出对象键（可能含用户名段）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from Agent.infrastructure.local_environment import load_local_dev_environment
from Agent.infrastructure.object_store import build_report_object_store
from Agent.infrastructure.persistence.config import load_persistence_config
from Agent.infrastructure.persistence.connection import PersistenceConnectionPool
from Agent.observability.ops_log import record_ops_run

COMMAND = "reconcile-report-objects"


def _parse_metadata(value: Any) -> dict:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def classify_report_objects(
    artifacts: Iterable[Mapping[str, Any]],
    objects: Mapping[str, Mapping[str, Any]],
    *,
    latest_artifact_ids: Iterable[str] = (),
    now: datetime | None = None,
    in_flight_minutes: int = 15,
) -> dict[str, Any]:
    """Pure classification helper (unit-testable, no I/O)."""
    current = datetime.now(timezone.utc) if now is None else now
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    grace = timedelta(minutes=max(0, in_flight_minutes))
    latest_ids = {str(item) for item in latest_artifact_ids}

    referenced: dict[str, dict[str, Any]] = {}
    artifact_rows = 0
    current_keys: set[str] = set()
    historical_keys: set[str] = set()
    for row in artifacts:
        artifact_rows += 1
        metadata = _parse_metadata(row.get("metadata"))
        storage = metadata.get("body_storage")
        if not isinstance(storage, Mapping) or storage.get("backend") != "minio":
            continue
        key = storage.get("key")
        if not isinstance(key, str) or not key:
            continue
        referenced[key] = dict(storage)
        if str(row.get("artifact_id") or "") in latest_ids:
            current_keys.add(key)
        else:
            historical_keys.add(key)

    missing_keys: list[str] = []
    size_mismatch_keys: list[str] = []
    hash_mismatch_keys: list[str] = []
    for key, storage in referenced.items():
        obj = objects.get(key)
        if obj is None:
            missing_keys.append(key)
            continue
        expected_size = storage.get("size")
        actual_size = obj.get("size")
        if expected_size is not None and actual_size is not None:
            if int(expected_size) != int(actual_size):
                size_mismatch_keys.append(key)
                continue
        expected_hash = storage.get("sha256")
        actual_hash = obj.get("sha256")
        if expected_hash and actual_hash and expected_hash != actual_hash:
            hash_mismatch_keys.append(key)

    in_flight: list[str] = []
    suspected_orphans: list[str] = []
    for key, obj in objects.items():
        if key in referenced:
            continue
        modified = _parse_time(obj.get("last_modified"))
        if modified is not None and (current - modified) <= grace:
            in_flight.append(key)
        else:
            suspected_orphans.append(key)

    return {
        "artifact_rows": artifact_rows,
        "referenced_keys": len(referenced),
        "current_referenced_keys": len(current_keys),
        "historical_referenced_keys": len(historical_keys),
        "object_count": len(objects),
        "missing_keys": sorted(missing_keys),
        "size_mismatch_keys": sorted(size_mismatch_keys),
        "hash_mismatch_keys": sorted(hash_mismatch_keys),
        "in_flight_keys": sorted(in_flight),
        "suspected_orphan_keys": sorted(suspected_orphans),
        "in_flight_minutes": in_flight_minutes,
    }


def _mysql_references(env: Mapping[str, str]) -> tuple[list[dict[str, Any]], list[str]]:
    config = load_persistence_config(dict(env))
    pool = PersistenceConnectionPool(config)
    try:
        with pool.transaction() as cursor:
            cursor.execute(
                "SELECT artifact_id, metadata, status, created_at, thread_id, owner_user_id "
                "FROM artifacts"
            )
            rows = [
                {
                    "artifact_id": row[0], "metadata": row[1], "status": row[2],
                    "created_at": row[3], "thread_id": row[4], "owner_user_id": row[5],
                }
                for row in cursor.fetchall()
            ]
            cursor.execute(
                "SELECT latest_report_id FROM plans WHERE latest_report_id IS NOT NULL"
            )
            latest = [str(row[0]) for row in cursor.fetchall()]
        return rows, latest
    finally:
        pool.close()


def _minio_entries(env: Mapping[str, str], *, verify_hash: bool,
                   referenced_keys: set[str]) -> tuple[dict[str, dict[str, Any]], Any]:
    store = build_report_object_store(dict(env))
    if store is None:
        raise RuntimeError("MinIO 未配置（MINIO_ENDPOINT/ACCESS_KEY/SECRET_KEY）；无法对账")
    client = getattr(store, "_client", None)
    bucket = getattr(store, "_bucket", None)
    if client is None or not bucket:
        raise RuntimeError("对象存储实现不支持列举")
    entries: dict[str, dict[str, Any]] = {}
    for item in client.list_objects(bucket, recursive=True):
        key = str(item.object_name)
        entries[key] = {
            "size": int(item.size or 0),
            "last_modified": item.last_modified,
        }
    if verify_hash:
        for key in referenced_keys & set(entries):
            data = store.get(key)
            entries[key]["sha256"] = hashlib.sha256(data).hexdigest()
            entries[key]["size"] = len(data)
    return entries, store


def reconcile(env: Mapping[str, str] | None = None, *,
              in_flight_minutes: int = 15, verify_hash: bool = True) -> dict[str, Any]:
    environment = load_local_dev_environment(env, maintenance=True)
    artifacts, latest = _mysql_references(environment)
    keys = set()
    for row in artifacts:
        storage = _parse_metadata(row.get("metadata")).get("body_storage")
        if isinstance(storage, Mapping) and storage.get("backend") == "minio":
            key = storage.get("key")
            if isinstance(key, str) and key:
                keys.add(key)
    objects, _store = _minio_entries(
        environment, verify_hash=verify_hash, referenced_keys=keys)
    result = classify_report_objects(
        artifacts, objects, latest_artifact_ids=latest,
        in_flight_minutes=in_flight_minutes,
    )
    attention = bool(
        result["missing_keys"] or result["size_mismatch_keys"]
        or result["hash_mismatch_keys"] or result["suspected_orphan_keys"]
    )
    return {
        "status": "attention" if attention else "ok",
        **result,
    }


def _counts_only(result: Mapping[str, Any]) -> dict[str, Any]:
    out = {key: value for key, value in result.items()
           if not key.endswith("_keys")}
    for key in ("missing_keys", "size_mismatch_keys", "hash_mismatch_keys",
                "in_flight_keys", "suspected_orphan_keys"):
        out[key.replace("_keys", "_count")] = len(result.get(key) or ())
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="只读对账 MySQL 报告引用与 MinIO 对象")
    parser.add_argument("--in-flight-minutes", type=int, default=15)
    parser.add_argument("--skip-hash", action="store_true",
                        help="不读取对象内容做哈希校验（更快，仅比对存在/大小）")
    parser.add_argument("--include-keys", action="store_true",
                        help="输出对象键（默认仅计数，避免日志泄露用户名段）")
    parser.add_argument("--strict", action="store_true", help="attention 时返回 1")
    parser.add_argument("--log-dir", default=None)
    args = parser.parse_args(argv)
    result = reconcile(
        in_flight_minutes=max(0, args.in_flight_minutes),
        verify_hash=not args.skip_hash,
    )
    record_ops_run(COMMAND, _counts_only(result),
                   directory=Path(args.log_dir) if args.log_dir else None)
    output = result if args.include_keys else _counts_only(result)
    print(json.dumps(output, ensure_ascii=False))
    return 1 if args.strict and result["status"] != "ok" else 0


if __name__ == "__main__":
    raise SystemExit(main())
