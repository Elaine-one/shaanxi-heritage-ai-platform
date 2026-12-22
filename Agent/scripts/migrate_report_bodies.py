"""将旧 SQL 攻略正文迁入私有对象存储，默认只统计，需显式 --apply。"""
import argparse
import json
from uuid import uuid4

from Agent.infrastructure.local_environment import load_local_dev_environment
from Agent.infrastructure.object_store import build_report_object_store
from Agent.infrastructure.persistence.config import load_persistence_config
from Agent.infrastructure.persistence.connection import PersistenceConnectionPool
from Agent.infrastructure.persistence.report_store import MySqlReportStore


def migrate_batch(pool, objects, *, apply=False, limit=100):
    with pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT artifact_id FROM artifacts WHERE format='html' "
                        "AND LENGTH(COALESCE(content,''))>0 ORDER BY artifact_id LIMIT %s", (limit,))
            ids = [row[0] for row in cur.fetchall()]
    migrated = 0
    if apply:
        writer = MySqlReportStore(pool, objects=objects)
        for artifact_id in ids:
            # 与发布使用相同的保守提交方式。对象失败或事务回滚时保留原文。
            with pool.transaction() as cur:
                cur.execute("SELECT content,metadata,owner_user_id,created_at,report_version "
                            "FROM artifacts WHERE artifact_id=%s FOR UPDATE", (artifact_id,))
                row = cur.fetchone()
                if row is None or not row[0]:
                    continue
                content, metadata, owner, created_at, version = row
                metadata = json.loads(metadata) if isinstance(metadata, str) else dict(metadata or {})
                storage = metadata.get("body_storage")
                if storage:
                    data = objects.get(storage["key"])
                    if data != content.encode("utf-8"):
                        raise ValueError("旧正文与对象内容不一致，迁移终止")
                else:
                    metadata["body_storage"] = writer._store_body(
                        owner=owner, created_at=str(created_at), content=content,
                        artifact_id=str(uuid4()), title=metadata.get("title") or "",
                        display_name="", version=version or 1)
                cur.execute("UPDATE artifacts SET content=NULL,metadata=%s WHERE artifact_id=%s",
                            (json.dumps(metadata, ensure_ascii=False), artifact_id))
                migrated += 1
    return {"candidates": len(ids), "migrated": migrated, "limit": limit}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args()
    if not 1 <= args.limit <= 1000:
        parser.error("--limit 只能为 1 到 1000")
    env = load_local_dev_environment()
    pool = PersistenceConnectionPool(load_persistence_config(env))
    try:
        objects = build_report_object_store(env) if args.apply else None
        if args.apply and objects is None:
            parser.error("迁移需要配置 MinIO")
        print(json.dumps(migrate_batch(pool, objects, apply=args.apply, limit=args.limit)))
    finally:
        pool.close()


if __name__ == "__main__":
    main()
