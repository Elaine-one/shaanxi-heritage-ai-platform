# -*- coding: utf-8 -*-
"""Read-only runtime lifecycle audit for MySQL + SQLite checkpoint data.

Default behavior only reports.  ``--compact-checkpoint --apply`` performs a
SQLite ``VACUUM`` of the checkpoint database and must only be run while the
Agent service is stopped.

The audit distinguishes:
- anomalies: orphan runs/checkpoints/receipts or broken report references;
- normal policy: reports intentionally retained after a Thread is deleted;
- reclaimable: checkpoints of terminal Runs (safe to clean offline, not
  automatically deleted by this command).
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
from pathlib import Path

from Agent.infrastructure.local_environment import load_local_dev_environment
from Agent.infrastructure.persistence.config import load_persistence_config
from Agent.infrastructure.persistence.connection import PersistenceConnectionPool
from Agent.scripts.ops_log import record_ops_run

COMMAND = "audit-runtime-lifecycle"
DEFAULT_CHECKPOINT_DB = "Agent/data/runtime/checkpoint.db"


def classify_checkpoint_references(checkpoint_threads, runs):
    """Pure classification of checkpoint threads against MySQL Run rows.

    ``runs`` maps run_id -> status.  Returns counts only; no ids are logged.
    """
    checkpoint_threads = set(checkpoint_threads)
    checkpoint_run_ids = {
        tid[5:] for tid in checkpoint_threads if str(tid).startswith("ckpt:")
    }
    run_ids = set(runs)
    resumable = {
        run_id for run_id, status in runs.items()
        if status in ("running", "waiting_for_user")
    }
    return {
        "checkpoint_threads": len(checkpoint_threads),
        "orphan_checkpoint_threads": len(checkpoint_run_ids - run_ids),
        "resumable_runs": len(resumable),
        "resumable_without_checkpoint": len(resumable - checkpoint_run_ids),
        "terminal_runs_with_checkpoint": len(
            (run_ids - resumable) & checkpoint_run_ids
        ),
    }


def _mysql_metrics(pool):
    with pool.transaction() as cur:
        def scalar(sql):
            cur.execute(sql)
            return int(cur.fetchone()[0])

        out = {
            "threads": scalar("SELECT COUNT(*) FROM threads"),
            "runs": scalar("SELECT COUNT(*) FROM runs"),
            "orphan_runs": scalar(
                "SELECT COUNT(*) FROM runs r LEFT JOIN threads t "
                "ON t.thread_id=r.thread_id WHERE t.thread_id IS NULL"
            ),
            "orphan_plans": scalar(
                "SELECT COUNT(*) FROM plans p LEFT JOIN threads t "
                "ON t.thread_id=p.thread_id WHERE t.thread_id IS NULL"
            ),
            "orphan_revisions": scalar(
                "SELECT COUNT(*) FROM plan_revisions r LEFT JOIN threads t "
                "ON t.thread_id=r.thread_id WHERE t.thread_id IS NULL"
            ),
            "orphan_artifacts": scalar(
                "SELECT COUNT(*) FROM artifacts a LEFT JOIN threads t "
                "ON t.thread_id=a.thread_id WHERE t.thread_id IS NULL"
            ),
            "artifacts_without_plan": scalar(
                "SELECT COUNT(*) FROM artifacts a LEFT JOIN plans p "
                "ON p.plan_id=a.plan_id WHERE p.plan_id IS NULL"
            ),
            "artifacts_without_source_revision": scalar(
                "SELECT COUNT(*) FROM artifacts a LEFT JOIN plan_revisions r "
                "ON r.revision_id=a.revision_id WHERE r.revision_id IS NULL"
            ),
            "operations_without_plan": scalar(
                "SELECT COUNT(*) FROM report_operations o LEFT JOIN plans p "
                "ON p.plan_id=o.plan_id WHERE p.plan_id IS NULL"
            ),
            "open_operations": scalar(
                "SELECT COUNT(*) FROM report_operations WHERE status='open'"
            ),
            "retained_reports_without_thread": scalar(
                "SELECT COUNT(*) FROM plans p "
                "LEFT JOIN threads t ON t.thread_id=p.thread_id "
                "LEFT JOIN artifacts a ON a.artifact_id=p.latest_report_id "
                "WHERE t.thread_id IS NULL AND p.latest_report_id IS NOT NULL "
                "AND a.artifact_id IS NOT NULL"
            ),
            "orphan_events": scalar(
                "SELECT COUNT(*) FROM runtime_events e LEFT JOIN runs r "
                "ON r.run_id=e.run_id WHERE r.run_id IS NULL"
            ),
            "orphan_recovery_rows": scalar(
                "SELECT COUNT(*) FROM recovery_checkpoints c LEFT JOIN threads t "
                "ON t.thread_id=c.thread_id WHERE t.thread_id IS NULL"
            ),
            "orphan_research_rows": scalar(
                "SELECT COUNT(*) FROM thread_research_records x LEFT JOIN threads t "
                "ON t.thread_id=x.thread_id WHERE t.thread_id IS NULL"
            ),
        }
        cur.execute("SELECT run_id, status FROM runs")
        runs = {str(row[0]): str(row[1]) for row in cur.fetchall()}
    return out, runs


def _checkpoint_metrics(path, runs):
    path = Path(path)
    if not path.is_file():
        return {"exists": False}
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        cur = con.cursor()
        cur.execute("PRAGMA integrity_check")
        integrity = cur.fetchone()[0]
        cur.execute("PRAGMA page_count")
        page_count = int(cur.fetchone()[0])
        cur.execute("PRAGMA page_size")
        page_size = int(cur.fetchone()[0])
        cur.execute("PRAGMA freelist_count")
        freelist = int(cur.fetchone()[0])
        counts = {}
        for table in ("checkpoints", "writes", "heritage_stage_receipts", "heritage_tool_receipts"):
            cur.execute(f"SELECT COUNT(*) FROM {table}")
            counts[table] = int(cur.fetchone()[0])
        cur.execute("SELECT DISTINCT thread_id FROM checkpoints")
        checkpoint_threads = [row[0] for row in cur.fetchall()]
        for table in ("heritage_stage_receipts", "heritage_tool_receipts"):
            cur.execute(f"SELECT DISTINCT run_id FROM {table}")
            receipt_runs = {row[0] for row in cur.fetchall()}
            counts[f"{table}_orphan_runs"] = len(receipt_runs - set(runs))
    finally:
        con.close()
    return {
        "exists": True,
        "path": str(path),
        "bytes": path.stat().st_size,
        "integrity_check": integrity,
        "page_count": page_count,
        "page_size": page_size,
        "freelist_pages": freelist,
        "reclaimable_bytes": freelist * page_size,
        "checkpoint_counts": counts,
        **classify_checkpoint_references(checkpoint_threads, runs),
    }


def audit(env=None, checkpoint_path=None):
    environment = load_local_dev_environment(env, maintenance=True)
    config = load_persistence_config(environment)
    pool = PersistenceConnectionPool(config)
    try:
        mysql, runs = _mysql_metrics(pool)
    finally:
        pool.close()
    cp = checkpoint_path or environment.get("AGENT_CHECKPOINT_DB") or DEFAULT_CHECKPOINT_DB
    checkpoint = _checkpoint_metrics(cp, runs)
    anomaly_keys = (
        "orphan_runs", "orphan_plans", "orphan_revisions", "orphan_artifacts",
        "artifacts_without_plan", "artifacts_without_source_revision",
        "operations_without_plan", "orphan_events", "orphan_recovery_rows",
        "orphan_research_rows",
    )
    anomalies = {key: mysql[key] for key in anomaly_keys if mysql[key]}
    normal_policy = {
        "retained_reports_without_thread": mysql["retained_reports_without_thread"],
        "open_operations": mysql["open_operations"],
    }
    if checkpoint.get("exists"):
        for key in ("orphan_checkpoint_threads", "resumable_without_checkpoint"):
            if checkpoint.get(key):
                anomalies[f"checkpoint.{key}"] = checkpoint[key]
        for key in ("heritage_stage_receipts_orphan_runs", "heritage_tool_receipts_orphan_runs"):
            if checkpoint["checkpoint_counts"].get(key):
                anomalies[f"checkpoint.{key}"] = checkpoint["checkpoint_counts"][key]
        if checkpoint["integrity_check"] != "ok":
            anomalies["checkpoint.integrity_check"] = checkpoint["integrity_check"]
    return {
        "status": "attention" if anomalies else "ok",
        "mysql": mysql,
        "checkpoint": checkpoint,
        "anomalies": anomalies,
        "normal_policy": normal_policy,
        "reclaimable": {
            "terminal_runs_with_checkpoint": checkpoint.get("terminal_runs_with_checkpoint", 0),
            "checkpoint_freelist_bytes": checkpoint.get("reclaimable_bytes", 0),
        },
    }


def _compact_checkpoint(path):
    target = Path(path)
    before = target.stat().st_size
    con = sqlite3.connect(target)
    try:
        con.execute("VACUUM")
    finally:
        con.close()
    return {"before_bytes": before, "after_bytes": target.stat().st_size}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="审计运行时生命周期并可选压实 checkpoint")
    parser.add_argument("--strict", action="store_true", help="存在异常时返回 1")
    parser.add_argument("--compact-checkpoint", action="store_true",
                        help="压实 checkpoint.db（必须停止 Agent 并同时传 --apply）")
    parser.add_argument("--apply", action="store_true", help="允许写操作（目前仅 checkpoint 压实）")
    parser.add_argument("--log-dir", default=None)
    args = parser.parse_args(argv)
    result = audit()
    if args.compact_checkpoint:
        cp_path = result["checkpoint"].get("path") or DEFAULT_CHECKPOINT_DB
        if args.apply:
            outcome = _compact_checkpoint(cp_path)
            result = audit(checkpoint_path=cp_path)
            result["compacted"] = outcome
        else:
            result["compacted"] = {"preview": True, "path": cp_path,
                                   "freelist_bytes": result["checkpoint"].get("reclaimable_bytes", 0)}
    record_ops_run(COMMAND, result, directory=Path(args.log_dir) if args.log_dir else None)
    print(json.dumps(result, ensure_ascii=False))
    return 1 if args.strict and result["status"] != "ok" else 0


if __name__ == "__main__":
    raise SystemExit(main())
