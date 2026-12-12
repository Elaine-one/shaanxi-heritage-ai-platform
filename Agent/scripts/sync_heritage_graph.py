"""Operator-only graph import and current-link reconciliation.

Default operation previews source changes; --apply upserts public facts.
--reconcile-current separately previews/removes contradicted imported scalar
links, preserving manual/history links and all nodes. Every mutation is logged.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from Agent.scripts.ops_log import record_ops_run
from Agent.infrastructure.local_environment import load_local_dev_environment
from Agent.infrastructure.knowledge_graph import create_local_neo4j_driver
from Agent.infrastructure.knowledge_graph.mysql_sync_source import MySqlHeritageGraphSource
from Agent.infrastructure.knowledge_graph.near_relations import (
    iter_near_pairs,
    source_fingerprint,
)
from Agent.infrastructure.knowledge_graph.sync_service import HeritageGraphSynchronizer
from Agent.infrastructure.knowledge_graph.sync_state import GraphSyncState
from Agent.knowledge.heritage_source import read_ro_db_config

COMMAND = "sync-heritage-graph"


def decide_sync(stored: str | None, fingerprint: str, *, force: bool) -> str:
    """``skip`` 当且仅当已落账指纹与当前源指纹一致（``--force`` 时一律 ``sync``）。"""
    if force or stored is None:
        return "sync"
    return "skip" if stored == fingerprint else "sync"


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


async def _run(apply: bool, force: bool, log_dir: Path | None, *, reconcile_current=False) -> int:
    env = load_local_dev_environment(maintenance=True)
    source = MySqlHeritageGraphSource(**read_ro_db_config(env))
    rows = await source.read_all()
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

    record_ops_run(COMMAND, payload, directory=log_dir)
    print(json.dumps(payload, ensure_ascii=False))
    failures = payload.get("failed_heritage_ids") or payload.get("failed_operations")
    return 1 if failures or payload.get("state_write_failed") else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="从 heritage_db 显式同步派生 Neo4j 图谱")
    parser.add_argument("--apply", action="store_true",
                        help="执行所选写入动作；未提供时只预览，不清空图谱")
    parser.add_argument("--force", action="store_true",
                        help="忽略指纹一致判定，强制重放 upsert")
    parser.add_argument("--reconcile-current", action="store_true",
                        help="预览或清理导入项目中已失效的类别/级别/批次关系；保留人工与历史关系")
    parser.add_argument("--log-dir", default=None,
                        help="运维日志目录（默认 Agent/logs/ops）")
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_run(args.apply, args.force,
                                Path(args.log_dir) if args.log_dir else None,
                                reconcile_current=args.reconcile_current))
    except Exception as exc:
        print(f"图谱同步未完成：{type(exc).__name__}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
