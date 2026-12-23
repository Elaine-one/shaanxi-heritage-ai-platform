# -*- coding: utf-8 -*-
"""
朝代匹配脚本 — 规则初筛 + LLM 复核

从 32 条非遗记录的 history 字段中识别起源朝代，
输出匹配结果供人工审核确认。

用法:
  python scripts/match_dynasties.py              # 仅规则匹配
  python scripts/match_dynasties.py --llm         # 规则 + LLM 复核
  python scripts/match_dynasties.py --import      # 匹配后直接导入 Neo4j
"""
import json
import sys
import argparse
import asyncio
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "Agent"))

DATA_DIR = Path(__file__).parent.parent / "data"


def load_data():
    with open(DATA_DIR / "heritage_corrected.json", "r", encoding="utf-8") as f:
        return json.load(f)


def rule_match(heritage_list):
    """纯规则匹配，输出匹配结果"""
    from Agent.infrastructure.knowledge_graph.sync_service import match_dynasties

    results = []
    for h in heritage_list:
        history = h.get('history', '')
        dynasties = match_dynasties(history)
        results.append({
            'id': h['id'],
            'name': h['name'],
            'history_preview': history[:120] + '...' if len(history) > 120 else history,
            'matched_dynasties': sorted(dynasties) if dynasties else [],
        })
    return results


def llm_verify(results):
    """对规则匹配结果使用 canonical LLM provider 复核"""
    return asyncio.run(_llm_verify(results))


async def _llm_verify(results):
    from Agent.infrastructure.knowledge_graph.sync_service import build_dynasty_verify_prompt
    from Agent.infrastructure.local_environment import load_local_dev_environment
    from Agent.core.contracts.limits import load_runtime_limits
    from Agent.runtime.models.model import ModelRequest
    from Agent.runtime.model_provider import build_canonical_production_model

    env = load_local_dev_environment()
    model = build_canonical_production_model(env, limits=load_runtime_limits(env))
    verified_results = []

    try:
        for r in results:
            if not r['matched_dynasties']:
                verified_results.append({**r, 'verified': [], 'removed': [],
                                         'added': [], 'llm_reason': ''})
                continue

        # 需要原始完整 history 文本
        # 从已加载数据中获取
            prompt = build_dynasty_verify_prompt(
                r.get('history_full', r['history_preview']),
                set(r['matched_dynasties'])
            )

            try:
                response = await model.step(ModelRequest(user_input=prompt))
                content = response.content.strip()
                if content.startswith('```'):
                    lines = content.split('\n')
                    content = '\n'.join(lines[1:-1] if lines[-1].strip() == '```' else lines[1:])

                parsed = json.loads(content)
                verified_results.append({
                    **r,
                    'verified': parsed.get('confirm', r['matched_dynasties']),
                    'removed': parsed.get('remove', []),
                    'added': parsed.get('add', []),
                    'llm_reason': parsed.get('reason', ''),
                })
            except Exception as exc:
                print(f"  LLM 复核失败 [{r['id']}] {r['name']}: {type(exc).__name__}")
                verified_results.append({
                    **r,
                    'verified': r['matched_dynasties'],
                    'removed': [], 'added': [], 'llm_reason': 'LLM复核失败，保留规则结果',
                })
    finally:
        await model.aclose()

    return verified_results


def print_results(results):
    """打印匹配结果"""
    print(f"\n{'=' * 70}")
    print(f"朝代匹配结果 ({len(results)} 条记录)")
    print(f"{'=' * 70}")

    matched_count = 0
    multi_count = 0
    empty_count = 0

    for r in results:
        dynasties = r.get('verified', r['matched_dynasties'])
        removed = r.get('removed', [])
        added = r.get('added', [])

        if dynasties:
            matched_count += 1
            if len(dynasties) > 1:
                multi_count += 1
        else:
            empty_count += 1

        status = ''
        if removed:
            status += f' -{",".join(removed)}'
        if added:
            status += f' +{",".join(added)}'

        dyn_str = ', '.join(dynasties) if dynasties else '（未匹配）'
        print(f"\n[{r['id']:2d}] {r['name']}")
        print(f"    朝代: {dyn_str}{status}")
        if r.get('llm_reason'):
            print(f"    理由: {r['llm_reason']}")
        print(f"    原文: {r['history_preview']}")

    print(f"\n{'=' * 70}")
    print(f"统计: {matched_count}/{len(results)} 匹配到朝代, "
          f"{multi_count} 个跨多朝代, {empty_count} 个未匹配")


def import_to_neo4j(results):
    """将人工确认过的审核记录通过新版写入器写入 Neo4j。

    新策略：写入器只接受含 source/verified_at/certainty='verified' 的审核
    记录；裸朝代名列表已停用。--import 必须配合 --confirm-reviewed 使用，
    表示操作者已人工复核过打印结果。
    """
    from datetime import datetime, timezone

    from Agent.infrastructure.knowledge_graph import create_local_neo4j_driver
    from Agent.infrastructure.knowledge_graph.sync_service import HeritageGraphSynchronizer

    verified_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    records = []
    for r in results:
        for name in sorted(set(r.get('verified', r['matched_dynasties']))):
            records.append({
                'heritage_id': r['id'],
                'dynasty': name,
                'source': 'scripts/match_dynasties.py rule+llm review (human confirmed)',
                'verified_at': verified_at,
                'certainty': 'verified',
            })
    if not records:
        print("\n无可导入的审核记录")
        return {"dynasty_nodes": 0, "originated_in_relations": 0, "failed_operations": 0}
    driver = create_local_neo4j_driver()
    try:
        stats = HeritageGraphSynchronizer(driver).sync_verified_dynasties(records)
    finally:
        driver.close()
    print(f"\n导入完成: {stats['dynasty_nodes']} 个 Dynasty 节点, {stats['originated_in_relations']} 条 ORIGINATED_IN 关系")
    if stats['failed_operations']:
        raise RuntimeError(f"图谱写入失败 {stats['failed_operations']} 次")
    return stats


def main():
    parser = argparse.ArgumentParser(description='朝代匹配脚本')
    parser.add_argument('--llm', action='store_true', help='启用 LLM 复核')
    parser.add_argument('--import', dest='do_import', action='store_true',
                        help='匹配后导入 Neo4j（须同时提供 --confirm-reviewed）')
    parser.add_argument('--confirm-reviewed', dest='confirm_reviewed', action='store_true',
                        help='人工确认已复核打印结果；--import 必须配合本开关')
    args = parser.parse_args()

    if args.do_import and not args.confirm_reviewed:
        parser.error("--import 需要人工复核后显式传入 --confirm-reviewed（起源关系只接受审核记录）")

    print("加载数据...")
    heritage_list = load_data()
    print(f"读取 {len(heritage_list)} 条非遗记录")

    # Step 1: 规则匹配
    print("\n第一步：规则匹配...")
    results = rule_match(heritage_list)

    # 保留完整 history 文本供 LLM 复核使用
    if args.llm:
        history_map = {h['id']: h.get('history', '') for h in heritage_list}
        for r in results:
            r['history_full'] = history_map.get(r['id'], '')

    # Step 2: LLM 复核（可选）
    if args.llm:
        print("\n第二步：LLM 复核...")
        results = llm_verify(results)

    # Step 3: 输出
    print_results(results)

    # Step 4: 导入（可选）
    if args.do_import:
        print("\n第三步：导入 Neo4j...")
        import_to_neo4j(results)

    # 输出 JSON 供后续使用
    output_file = DATA_DIR / "dynasty_match_results.json"
    with open(output_file, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print(f"\n结果已保存至: {output_file}")


if __name__ == "__main__":
    main()
