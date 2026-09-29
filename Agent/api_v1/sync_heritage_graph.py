"""Explicit operator command to synchronize MySQL facts into the derived graph.

Dry-run is the default. ``--apply`` is required to write Neo4j. The job only
upserts; it never clears a graph, deletes nodes, or touches Chroma/RAG indexes.
"""

from __future__ import annotations

import argparse
import asyncio
import json

from Agent.infrastructure.local_environment import load_local_dev_environment
from Agent.infrastructure.knowledge_graph import create_local_neo4j_driver
from Agent.infrastructure.knowledge_graph.mysql_sync_source import MySqlHeritageGraphSource
from Agent.infrastructure.knowledge_graph.sync_service import HeritageGraphSynchronizer
from Agent.infrastructure.travel.local_assembly import read_ro_db_config


async def _run(apply: bool) -> int:
    env = load_local_dev_environment()
    source = MySqlHeritageGraphSource(**read_ro_db_config(env))
    rows = await source.read_all()
    if not rows:
        print(json.dumps({"source_rows": 0, "applied": False}, ensure_ascii=False))
        return 0
    if not apply:
        print(json.dumps({"source_rows": len(rows), "applied": False,
                          "message": "只读预览；添加 --apply 才会写入 Neo4j"},
                         ensure_ascii=False))
        return 0

    driver = create_local_neo4j_driver(env)
    try:
        summary = HeritageGraphSynchronizer(driver).sync(rows)
        print(json.dumps({**summary.__dict__, "applied": True}, ensure_ascii=False))
        return 1 if summary.failed_heritage_ids or summary.failed_operations else 0
    finally:
        driver.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="从 heritage_db 显式同步派生 Neo4j 图谱")
    parser.add_argument("--apply", action="store_true",
                        help="执行 upsert；不清空图谱、不删除旧节点/关系")
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_run(args.apply))
    except Exception as exc:
        print(f"图谱同步未完成：{type(exc).__name__}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
