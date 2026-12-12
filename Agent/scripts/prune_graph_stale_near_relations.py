# -*- coding: utf-8 -*-
"""显式运维命令：删除图谱里**已不成立**的 NEAR 邻近关系。

背景：``sync_heritage_graph`` 只 upsert（MERGE/SET），从不删除。当一个非遗
项目从 heritage_db 消失、或坐标移动导致原本邻近的一对超出 100 km 时，
旧边会残留成"旧版本冗余"。本命令把期望集合（按当前源坐标确定性重算）
与图谱现有边对比，**只删**期望集合之外的边，逐条按精确端点对删除。

- dry-run 默认；``--apply`` 才删；
- 只处理 ``(:Heritage)-[:NEAR]->(:Heritage)``；不触碰任何节点、也不触碰
  其它关系类型；
- 距离值不一致（但端点对仍成立）的边**不在此处删**——它们由
  ``sync_heritage_graph --apply`` 的 MERGE SET 刷新，命令只报告数量。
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
from Agent.infrastructure.knowledge_graph.near_reader import (
    delete_near_relation,
    read_near_relations,
)
from Agent.infrastructure.knowledge_graph.near_relations import iter_near_pairs
from Agent.knowledge.heritage_source import read_ro_db_config

COMMAND = "prune-stale-near-relations"

#: 距离比对容差（与 ``round(...,2)`` 的写入精度一致）。
DISTANCE_TOLERANCE = 0.011


def plan_prune(
    expected: dict[tuple[int, int], float],
    actual: dict[tuple[int, int], float | None],
    *,
    tolerance: float = DISTANCE_TOLERANCE,
) -> tuple[list[tuple[int, int]], list[tuple[int, int]], list[tuple[int, int]]]:
    """对比期望集合与图谱现状，返回 ``(失效, 缺失, 距离不一致)`` 三类端点对。

    - 失效（图谱有、期望无）→ 本命令删除；
    - 缺失（期望有、图谱无）→ 由 ``sync_heritage_graph --apply`` 补齐；
    - 距离不一致（端点对相同、值不同）→ 由 sync 的 MERGE SET 刷新。
    """
    stale = sorted(set(actual) - set(expected))
    missing = sorted(set(expected) - set(actual))
    mismatched = sorted(
        pair for pair in set(actual) & set(expected)
        if actual[pair] is None
        or abs(float(actual[pair]) - expected[pair]) > tolerance
    )
    return stale, missing, mismatched


async def _run(apply: bool, log_dir: Path | None) -> int:
    env = load_local_dev_environment(maintenance=True)
    source = MySqlHeritageGraphSource(**read_ro_db_config(env))
    rows = await source.read_all()
    expected = {(pair.from_id, pair.to_id): pair.distance_km for pair in iter_near_pairs(rows)}

    driver = create_local_neo4j_driver(env)
    try:
        actual = read_near_relations(driver)
        stale, missing, mismatched = plan_prune(expected, actual)
        base = {
            "source_rows": len(rows),
            "expected_near": len(expected),
            "actual_near": len(actual),
            "stale_near": len(stale),
            "missing_near": len(missing),
            "distance_mismatch": len(mismatched),
            "stale_sample": [f"{a}->{b}" for a, b in stale[:5]],
        }
        if not apply:
            payload = {
                **base, "applied": False,
                "message": "只读预览；添加 --apply 才会删除失效 NEAR 边"
                           "（missing/距离不一致的边由 sync 补齐与刷新）",
            }
            record_ops_run(COMMAND, payload, directory=log_dir)
            print(json.dumps(payload, ensure_ascii=False))
            return 0

        deleted = sum(1 for pair in stale if delete_near_relation(driver, *pair))
        payload = {**base, "applied": True, "deleted": deleted,
                   "undeleted": len(stale) - deleted}
    finally:
        driver.close()

    record_ops_run(COMMAND, payload, directory=log_dir)
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if payload.get("undeleted", 0) == 0 else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="删除图谱中已不成立的 NEAR 邻近关系（按当前源坐标重算对比）"
    )
    parser.add_argument("--apply", action="store_true",
                        help="执行删除；只删期望集合之外的 NEAR 边")
    parser.add_argument("--log-dir", default=None,
                        help="运维日志目录（默认 Agent/logs/ops）")
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_run(args.apply, Path(args.log_dir) if args.log_dir else None))
    except Exception as exc:
        print(f"NEAR 边清理未完成：{type(exc).__name__}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
