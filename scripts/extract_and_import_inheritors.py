# -*- coding: utf-8 -*-
"""
从 heritage_corrected.json 提取传承人数据并导入 Neo4j 知识图谱

纯正则解析，无需 LLM。可独立运行，也可在同步流程中调用。

用法: python scripts/extract_and_import_inheritors.py
"""
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from Agent.infrastructure.knowledge_graph import create_local_neo4j_driver
from Agent.infrastructure.knowledge_graph.sync_service import (
    HeritageGraphSynchronizer,
    parse_inheritors,
)

DATA_DIR = PROJECT_ROOT / "data"


def main():
    # 读取数据
    with open(DATA_DIR / "heritage_corrected.json", "r", encoding="utf-8") as f:
        heritage_list = json.load(f)

    print(f"读取 {len(heritage_list)} 条非遗记录")

    # 先预览解析结果
    print("\n" + "=" * 60)
    print("第一步：预览解析结果")
    print("=" * 60)

    total_inheritors = 0
    total_teachers = 0
    collective_count = 0

    for h in heritage_list:
        text = h.get('inheritors', '')
        results = parse_inheritors(text)

        if not results:
            collective_count += 1
            if not any(kw in text for kw in ['集体传承', '传承人众多', '尚未有公布']):
                print(f"  [{h['id']}] {h['name']}: 0 个传承人（可能遗漏）")
            continue

        total_inheritors += len(results)
        for r in results:
            if r.get('teacher'):
                total_teachers += 1

    print(f"\n解析结果: {total_inheritors} 个传承人, "
          f"{total_teachers} 条师承关系, "
          f"{collective_count} 个集体传承项目")

    # 确认导入
    print(f"\n{'=' * 60}")
    print("第二步：导入 Neo4j")
    print("=" * 60)

    driver = create_local_neo4j_driver()
    try:
        stats = HeritageGraphSynchronizer(driver).sync_inheritors(heritage_list)
    finally:
        driver.close()
    print(f"\n导入完成:")
    print(f"  传承人节点: {stats['inheritor_nodes']}")
    print(f"  HAS_INHERITOR 关系: {stats['has_inheritor_relations']}")
    print(f"  STUDIED_UNDER 关系: {stats['studied_under_relations']}")

    if stats["failed_operations"]:
        print(f"  失败写入: {stats['failed_operations']}；请检查 Neo4j 后重试")
        sys.exit(1)


if __name__ == "__main__":
    main()
