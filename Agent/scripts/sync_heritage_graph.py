"""Operator-only graph import, schema upkeep and bounded residue reconciliation.

Default operation previews source changes; --apply upserts public facts
(additive MERGE/SET only). Separate reconcile actions each preview first and
only remove import-owned derived residue, preserving manual/history/verified
links and all nodes:

- ``--reconcile-current``  失效的类别/级别/批次标量关系；
- ``--reconcile-origins``  无审核来源的 ORIGINATED_IN（文本词面推断的遗留）；
- ``--reconcile-delisted`` 源中已消失项目的 delisted 标记与派生关系清理；
- ``--reconcile-near``     源坐标下不再成立的导入管理 NEAR 边；
- ``--reconcile-orphans``  无关系且导入管理的派生节点；
- ``--ensure-schema``      幂等约束/索引 DDL（只加不删）。

除 --ensure-schema（纯增量 DDL）外，其余 --apply 均要求 ``--confirm-target``
逐字复述 NEO4J_URI（隔离目标保护，防止误伤共享图谱），且必须先成功保存
预览日志。Every mutation is logged.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from Agent.observability.ops_log import record_ops_run
from Agent.infrastructure.local_environment import load_local_dev_environment
from Agent.infrastructure.knowledge_graph import create_local_neo4j_driver
from Agent.infrastructure.knowledge_graph.mysql_sync_source import MySqlHeritageGraphSource
from Agent.infrastructure.knowledge_graph.near_reader import (
    delete_near_relation,
    read_imported_near_relations,
)
from Agent.infrastructure.knowledge_graph.near_relations import (
    iter_near_pairs,
    plan_prune,
    source_fingerprint,
)
from Agent.infrastructure.knowledge_graph.schema_constraints import ensure_schema, preview_schema
from Agent.infrastructure.knowledge_graph.sync_service import HeritageGraphSynchronizer
from Agent.infrastructure.knowledge_graph.sync_state import GraphSyncState
from Agent.knowledge.ingestion.heritage_source import read_ro_db_config

COMMAND = "sync-heritage-graph"


def decide_sync(stored: str | None, fingerprint: str, *, force: bool) -> str:
    """``skip`` 当且仅当已落账指纹与当前源指纹一致（``--force`` 时一律 ``sync``）。"""
    if force or stored is None:
        return "sync"
    return "skip" if stored == fingerprint else "sync"


def ensure_confirmed_target(env: dict[str, str], confirm_target: str | None) -> None:
    """清理写入的目标保护：必须显式逐字复述 NEO4J_URI 才允许 --apply。"""
    uri = (env.get("NEO4J_URI") or "").strip()
    if not uri or (confirm_target or "").strip() != uri:
        raise ValueError("清理写入需 --confirm-target 与 NEO4J_URI 完全一致（防误伤共享图谱）")


async def _read_source_rows(env: dict[str, str]) -> tuple[dict, ...]:
    source = MySqlHeritageGraphSource(**read_ro_db_config(env))
    return await source.read_all()


def _read_state(env: dict[str, str]) -> tuple[str | None, bool]:
    """读取图谱里已落账的源指纹；``(指纹, 是否读到)``。

    元节点缺失（首次同步或图谱被重建）返回 ``(None, True)``；Neo4j 不可达
    返回 ``(None, False)``——dry-run 不得因为图谱不可达而失败。
    """
    try:
        driver = create_local_neo4j_driver(env)
    except Exception:
        return None, False
    try:
        return GraphSyncState(driver).read().data_hash, True
    except Exception:
        return None, False
    finally:
        driver.close()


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
               confirm_target: str | None = None) -> int:
    env = load_local_dev_environment(maintenance=True)
    if ensure_schema_flag:
        return _run_ensure_schema(env, apply, log_dir)
    if reconcile_origins:
        return _run_reconcile_origins(env, apply, log_dir, confirm_target)
    if reconcile_orphans:
        return _run_reconcile_orphans(env, apply, log_dir, confirm_target)
    if reconcile_near:
        rows = await _read_source_rows(env)
        return _run_reconcile_near(env, rows, apply, log_dir, confirm_target)
    if reconcile_delisted:
        rows = await _read_source_rows(env)
        return _run_reconcile_delisted(env, rows, apply, log_dir, confirm_target)

    rows = await _read_source_rows(env)
    if not rows:
        payload = {"source_rows": 0, "applied": False, "action": "skip"}
        record_ops_run(COMMAND, payload, directory=log_dir)
        print(json.dumps(payload, ensure_ascii=False))
        return 0

    fingerprint = source_fingerprint(rows)
    near_pair_count = len(iter_near_pairs(rows))
    stored, state_readable = _read_state(env)
    action = decide_sync(stored, fingerprint, force=force)
    unchanged = action == "skip"
    base = {
        "source_rows": len(rows),
        "source_fingerprint": fingerprint[:12],
        "near_pairs": near_pair_count,
        "stored_fingerprint": stored[:12] if stored else None,
    }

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

    if not apply:
        payload = {
            **base,
            "action": action,
            "applied": False,
            "state_readable": state_readable,
            "message": "只读预览；添加 --apply 才会写入 Neo4j",
        }
        record_ops_run(COMMAND, payload, directory=log_dir)
        print(json.dumps(payload, ensure_ascii=False))
        return 0

    driver = create_local_neo4j_driver(env)
    try:
        if unchanged:
            payload = {**base, "action": "skip", "applied": False,
                       "reason": "源事实指纹未变，跳过同步"}
        else:
            summary = HeritageGraphSynchronizer(driver).sync(rows)
            state_write_failed = False
            if not summary.failed_heritage_ids and not summary.failed_operations:
                try:
                    GraphSyncState(driver).write(data_hash=fingerprint, row_count=len(rows))
                except Exception:
                    state_write_failed = True
            payload = {**base, "action": "sync", "applied": True,
                       "state_write_failed": state_write_failed, **summary.__dict__}
    finally:
        driver.close()

    return _finish(payload, log_dir)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="从 heritage_db 显式同步派生 Neo4j 图谱")
    parser.add_argument("--apply", action="store_true",
                        help="执行所选写入动作；未提供时只预览，不清空图谱")
    parser.add_argument("--force", action="store_true",
                        help="忽略指纹一致判定，强制重放 upsert")
    parser.add_argument("--confirm-target", default=None,
                        help="清理写入保护：逐字复述 NEO4J_URI 后才允许清理类 --apply")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--reconcile-current", action="store_true",
                       help="预览或清理导入项目中已失效的类别/级别/批次关系；保留人工与历史关系")
    group.add_argument("--ensure-schema", action="store_true",
                       help="预览或创建幂等约束/索引（只加不删）")
    group.add_argument("--reconcile-origins", action="store_true",
                       help="预览或清理无审核来源的 ORIGINATED_IN；人工与已审核关系保留")
    group.add_argument("--reconcile-delisted", action="store_true",
                       help="预览或标记源中已消失项目为 delisted 并清理其导入派生关系；不删节点")
    group.add_argument("--reconcile-near", action="store_true",
                       help="预览或删除源坐标下不再成立的导入管理 NEAR 边（精确端点）")
    group.add_argument("--reconcile-orphans", action="store_true",
                       help="预览或删除无关系且导入管理的派生节点；不删有关系的节点")
    parser.add_argument("--log-dir", default=None,
                        help="运维日志目录（默认 Agent/logs/ops）")
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_run(args.apply, args.force,
                                Path(args.log_dir) if args.log_dir else None,
                                reconcile_current=args.reconcile_current,
                                ensure_schema_flag=args.ensure_schema,
                                reconcile_origins=args.reconcile_origins,
                                reconcile_delisted=args.reconcile_delisted,
                                reconcile_near=args.reconcile_near,
                                reconcile_orphans=args.reconcile_orphans,
                                confirm_target=args.confirm_target))
    except Exception as exc:
        print(f"图谱同步未完成：{type(exc).__name__}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
