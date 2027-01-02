"""Explicit operator command to remove the retired user-side graph residue.

The old stack wrote ``User`` / ``Preference`` nodes and their relationships
(``HAS_PREFERENCE`` / ``PREFERS`` / ``INTERESTED_IN`` / ``EXPORTED``) into the
derived graph. The canonical synchronizer never writes those labels and never
deletes anything, so this residue would otherwise stay forever.

Dry-run is the default; ``--apply`` is required. The command deletes only the
two retired labels (``DETACH DELETE``, which removes their relationships) and
touches nothing else — no factual node, no relationship between factual nodes.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from Agent.observability.ops_log import record_ops_run
from Agent.infrastructure.local_environment import load_local_dev_environment
from Agent.infrastructure.knowledge_graph import create_local_neo4j_driver

COMMAND = "prune-legacy-user-nodes"

#: 旧系统用户侧标签（canonical 写入器从不产生）。
LEGACY_USER_LABELS = ("User", "Preference")

# 逐标签显式计数与删除：标签只来自本模块常量，不拼装任何外部输入，
# 也不依赖 APOC 扩展。
def _count_query(label: str) -> str:
    return f"MATCH (n:`{label}`) RETURN count(n) AS count"


def _count_relations_query(label: str) -> str:
    return f"MATCH (n:`{label}`)-[r]-() RETURN count(r) AS count"


def _delete_query(label: str) -> str:
    return f"MATCH (n:`{label}`) DETACH DELETE n RETURN count(n) AS deleted"


def _survey(session) -> dict[str, object]:
    nodes: dict[str, int] = {}
    relations: dict[str, int] = {}
    for label in LEGACY_USER_LABELS:
        nodes[label] = session.run(_count_query(label)).single()["count"]
        relations[label] = session.run(_count_relations_query(label)).single()["count"]
    return {"nodes": nodes, "relations": relations}


def _run(apply: bool, log_dir: Path | None) -> int:
    env = load_local_dev_environment(maintenance=True)
    driver = create_local_neo4j_driver(env)
    try:
        with driver.session() as session:
            before = _survey(session)
            if not apply:
                payload = {
                    "applied": False,
                    "target_labels": list(LEGACY_USER_LABELS),
                    "before": before,
                    "message": "只读预览；添加 --apply 才会删除用户侧节点与关系",
                }
                record_ops_run(COMMAND, payload, directory=log_dir)
                print(json.dumps(payload, ensure_ascii=False))
                return 0
            deleted = {}
            for label in LEGACY_USER_LABELS:
                deleted[label] = session.run(_delete_query(label)).single()["deleted"]
            after = _survey(session)
            payload = {"applied": True, "deleted": deleted, "after": after}
            record_ops_run(COMMAND, payload, directory=log_dir)
            print(json.dumps(payload, ensure_ascii=False))
            return 0 if sum(after["nodes"].values()) == 0 else 1
    finally:
        driver.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="删除旧系统遗留在导数图谱中的用户侧节点（User / Preference）"
    )
    parser.add_argument("--apply", action="store_true",
                        help="执行 DETACH DELETE；只删 User / Preference 两类标签，"
                             "不触碰任何事实节点")
    parser.add_argument("--log-dir", default=None,
                        help="运维日志目录（默认 Agent/logs/ops）")
    args = parser.parse_args(argv)
    try:
        return _run(args.apply, Path(args.log_dir) if args.log_dir else None)
    except Exception as exc:
        print(f"用户侧节点清理未完成：{type(exc).__name__}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
