"""Publish an isolated graph from the Django catalog snapshot.

Dry run by default. An explicit target confirmation and a saved preview
are required before a transactional replacement of catalog-owned data.
Historical graph audit actions cannot run against a catalog deployment.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from Agent.observability.ops_log import record_ops_run
from Agent.infrastructure.local_environment import load_local_dev_environment
from Agent.infrastructure.knowledge_graph import create_local_neo4j_driver
from Agent.infrastructure.knowledge_graph.catalog_graph import project_catalog, publish_graph
from Agent.infrastructure.knowledge_graph.near_reader import (
    delete_near_relation,
    read_imported_near_relations,
)
from Agent.infrastructure.knowledge_graph.near_relations import (
    iter_near_pairs,
    plan_prune,
)
from Agent.infrastructure.knowledge_graph.schema_constraints import ensure_schema, preview_schema
from Agent.infrastructure.knowledge_graph.sync_service import HeritageGraphSynchronizer
from Agent.knowledge.ingestion.catalog_snapshot import read_catalog

COMMAND = "sync-heritage-graph"


def decide_sync(stored: str | None, fingerprint: str, *, force: bool) -> str:
    """``skip`` 当且仅当已记录指纹与当前源指纹一致（``--force`` 时一律 ``sync``）。"""
    if force or stored is None:
        return "sync"
    return "skip" if stored == fingerprint else "sync"


def ensure_confirmed_target(env: dict[str, str], confirm_target: str | None) -> None:
    """写入前校验显式确认的目标与 NEO4J_URI 完全一致。"""
    uri = (env.get("NEO4J_URI") or "").strip()
    if not uri or (confirm_target or "").strip() != uri:
        raise ValueError("清理写入需 --confirm-target 与 NEO4J_URI 完全一致（防误伤共享图谱）")


def _publish_catalog(env, apply, force, log_dir, confirm_target):
    data = read_catalog(env.get("AGENT_CATALOG_SNAPSHOT"))
    projection = project_catalog(data)
    payload = {"digest": data["digest"], "source_rows": len(data["projects"]),
               **projection.counts, "applied": False}
    if apply:
        ensure_confirmed_target(env, confirm_target)
        if record_ops_run(COMMAND, payload, directory=log_dir) is None:
            raise ValueError("无法保存图谱变更预览，拒绝写入")
        driver = create_local_neo4j_driver(env)
        try:
            payload["applied"] = publish_graph(
                driver, data, projection, catalog_path=env.get("AGENT_CATALOG_SNAPSHOT"), force=force,
            )
        finally:
            driver.close()
    return _finish(payload, log_dir)


def _finish(payload: dict, log_dir: Path | None) -> int:
    record_ops_run(COMMAND, payload, directory=log_dir)
    print(json.dumps(payload, ensure_ascii=False))
    failures = payload.get("failed_heritage_ids") or payload.get("failed_operations")
    return 1 if failures or payload.get("state_write_failed") else 0


def _run_ensure_schema(env: dict[str, str], apply: bool, log_dir: Path | None) -> int:
    """约束/索引只加不删：apply 无需 confirm-target（IF NOT EXISTS 幂等 DDL）。"""
    driver = create_local_neo4j_driver(env)
    try:
        if apply:
            result = ensure_schema(driver)
            payload = {"action": "ensure_schema", "applied": True,
                       "statements_applied": result["applied"], "failed": result["failed"]}
        else:
            payload = {
                "action": "ensure_schema", "applied": False, **preview_schema(driver),
                "message": "只读预览；添加 --apply 才会创建缺失的约束/索引（幂等 DDL）",
            }
    finally:
        driver.close()
    return _finish(payload, log_dir)


def _run_reconcile_origins(env: dict[str, str], apply: bool, log_dir: Path | None,
                           confirm_target: str | None) -> int:
    driver = create_local_neo4j_driver(env)
    try:
        synchronizer = HeritageGraphSynchronizer(driver)
        changes = synchronizer.obsolete_origin_relations()
        payload = {
            "action": "reconcile_origins", "applied": False, "changes": changes,
            "note": "只清理导入管理且无审核来源的 ORIGINATED_IN；人工关系与已审核（verified）关系保留",
        }
        preview_log = record_ops_run(COMMAND, payload, directory=log_dir)
        if apply:
            ensure_confirmed_target(env, confirm_target)
            if changes and preview_log is None:
                raise ValueError("无法保存关系变更预览，拒绝清理")
            payload["removed"] = synchronizer.remove_obsolete_origin_relations(changes)
            payload["applied"] = True
    finally:
        driver.close()
    record_ops_run(COMMAND, payload, directory=log_dir)
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def _run_reconcile_delisted(env: dict[str, str], rows: tuple[dict, ...], apply: bool,
                            log_dir: Path | None, confirm_target: str | None) -> int:
    if not rows:
        payload = {"source_rows": 0, "action": "reconcile_delisted", "applied": False,
                   "message": "源行为空，拒绝下架对账（疑似源读取异常）"}
        record_ops_run(COMMAND, payload, directory=log_dir)
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    current_ids = sorted({int(row["id"]) for row in rows})
    driver = create_local_neo4j_driver(env)
    try:
        synchronizer = HeritageGraphSynchronizer(driver)
        changes = synchronizer.delisted_heritage_nodes(rows)
        payload = {
            "source_rows": len(rows), "action": "reconcile_delisted",
            "applied": False, "changes": changes,
            "note": "只标记 delisted 并清理其导入派生关系；保留节点、人工关系与已审核关系",
        }
        preview_log = record_ops_run(COMMAND, payload, directory=log_dir)
        if apply:
            ensure_confirmed_target(env, confirm_target)
            if changes and preview_log is None:
                raise ValueError("无法保存节点变更预览，拒绝标记")
            payload.update(synchronizer.mark_delisted_heritage_nodes(
                [change["heritage_id"] for change in changes], current_ids))
            payload["applied"] = True
    finally:
        driver.close()
    record_ops_run(COMMAND, payload, directory=log_dir)
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def _run_reconcile_near(env: dict[str, str], rows: tuple[dict, ...], apply: bool,
                        log_dir: Path | None, confirm_target: str | None) -> int:
    if not rows:
        payload = {"source_rows": 0, "action": "reconcile_near", "applied": False,
                   "message": "源行为空，拒绝 NEAR 对账（疑似源读取异常）"}
        record_ops_run(COMMAND, payload, directory=log_dir)
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    expected = {(pair.from_id, pair.to_id): pair.distance_km
                for pair in iter_near_pairs(rows)}
    driver = create_local_neo4j_driver(env)
    try:
        actual = read_imported_near_relations(driver)
        stale, missing, mismatched = plan_prune(expected, actual)
        payload = {
            "source_rows": len(rows), "expected_near": len(expected),
            "imported_near": len(actual), "stale_near": len(stale),
            "missing_near": len(missing), "distance_mismatch": len(mismatched),
            "stale_sample": [f"{a}->{b}" for a, b in stale[:5]],
            "action": "reconcile_near", "applied": False,
            "note": "NEAR 是可选派生索引：nearby 工具按 Haversine 现算距离，不消费 NEAR；"
                    "只删除导入管理的失效边（精确端点），人工 NEAR 保留",
        }
        preview_log = record_ops_run(COMMAND, payload, directory=log_dir)
        if apply:
            ensure_confirmed_target(env, confirm_target)
            if stale and preview_log is None:
                raise ValueError("无法保存关系变更预览，拒绝清理")
            deleted = sum(1 for pair in stale if delete_near_relation(driver, *pair))
            payload["deleted"] = deleted
            payload["undeleted"] = len(stale) - deleted
            payload["applied"] = True
    finally:
        driver.close()
    record_ops_run(COMMAND, payload, directory=log_dir)
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if payload.get("undeleted", 0) == 0 else 1


def _run_reconcile_orphans(env: dict[str, str], apply: bool, log_dir: Path | None,
                           confirm_target: str | None) -> int:
    driver = create_local_neo4j_driver(env)
    try:
        synchronizer = HeritageGraphSynchronizer(driver)
        changes = synchronizer.orphan_derived_nodes()
        payload = {
            "action": "reconcile_orphans", "applied": False, "changes": changes,
            "note": "只删无关系且导入管理的派生节点；有关系的节点与带人工属性的节点保留",
        }
        preview_log = record_ops_run(COMMAND, payload, directory=log_dir)
        if apply:
            ensure_confirmed_target(env, confirm_target)
            if changes and preview_log is None:
                raise ValueError("无法保存节点变更预览，拒绝清理")
            payload["removed"] = synchronizer.remove_orphan_derived_nodes(changes)
            payload["applied"] = True
    finally:
        driver.close()
    record_ops_run(COMMAND, payload, directory=log_dir)
    print(json.dumps(payload, ensure_ascii=False))
    return 0


async def _run(apply: bool, force: bool, log_dir: Path | None, *,
               reconcile_current=False, ensure_schema_flag=False,
               reconcile_origins=False, reconcile_delisted=False,
               reconcile_near=False, reconcile_orphans=False,
               confirm_target: str | None = None,
               audit_rows: tuple[dict, ...] | None = None) -> int:
    env = load_local_dev_environment(maintenance=True)
    if not any((reconcile_current, reconcile_near, ensure_schema_flag, reconcile_origins,
                reconcile_delisted, reconcile_orphans)):
        return _publish_catalog(env, apply, force, log_dir, confirm_target)
    if env.get("AGENT_CATALOG_SNAPSHOT"):
        raise ValueError("目录图谱由快照整体发布，不支持旧图谱清理操作")
    if ensure_schema_flag:
        return _run_ensure_schema(env, apply, log_dir)
    if reconcile_origins:
        return _run_reconcile_origins(env, apply, log_dir, confirm_target)
    if reconcile_orphans:
        return _run_reconcile_orphans(env, apply, log_dir, confirm_target)
    # 旧图谱的有源对账只接受显式提供的只读快照，绝不连接业务表。
    if audit_rows is None:
        raise ValueError("对账必须显式提供已隔离的审计行")
    rows = audit_rows
    if reconcile_near:
        return _run_reconcile_near(env, rows, apply, log_dir, confirm_target)
    if reconcile_delisted:
        return _run_reconcile_delisted(env, rows, apply, log_dir, confirm_target)
    if not rows:
        return _finish({"source_rows": 0, "applied": False, "action": "skip"}, log_dir)
    base = {"source_rows": len(rows)}
    if reconcile_current:
        driver = create_local_neo4j_driver(env)
        try:
            synchronizer = HeritageGraphSynchronizer(driver)
            changes = synchronizer.obsolete_current_relations(rows)
            payload = {**base, "action": "reconcile_current", "applied": False, "changes": changes}
            # Preserve the exact public-data preview before any deletion.
            preview_log = record_ops_run(COMMAND, payload, directory=log_dir)
            if apply:
                ensure_confirmed_target(env, confirm_target)
                if changes and preview_log is None:
                    raise ValueError("无法保存关系变更预览，拒绝清理")
                payload["removed"] = synchronizer.remove_obsolete_current_relations(changes)
                payload["applied"] = True
            record_ops_run(COMMAND, payload, directory=log_dir)
            print(json.dumps(payload, ensure_ascii=False))
            return 0
        finally:
            driver.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="从 Django 公开快照发布独立 Neo4j 图谱")
    parser.add_argument("--apply", action="store_true",
                        help="替换专用数据库的目录图谱，未提供时只预览")
    parser.add_argument("--force", action="store_true",
                        help="忽略指纹一致判定，强制重新发布快照")
    parser.add_argument("--confirm-target", default=None,
                        help="写入时须逐字复述 NEO4J_URI")
    parser.add_argument("--log-dir", default=None,
                        help="运维日志目录（默认 Agent/logs/ops）")
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_run(args.apply, args.force,
                                Path(args.log_dir) if args.log_dir else None,
                                confirm_target=args.confirm_target))
    except Exception as exc:
        print(f"图谱同步未完成：{type(exc).__name__}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
