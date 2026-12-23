# -*- coding: utf-8 -*-
"""
传承人 LLM 补全脚本 — 正则初筛 + LLM 查漏补缺

对 32 条 records 的 inheritors 字段做二次提取：
  1. 正则解析（已有 84 人）
  2. LLM 全量提取（包括正则遗漏的）
  3. Diff → 只保留 LLM 新发现的人
  4. 人工审核后导入 Neo4j

用法:
  python scripts/llm_verify_inheritors.py              # 预览
  python scripts/llm_verify_inheritors.py --import      # 审核后导入
  python scripts/llm_verify_inheritors.py --skip 1,4,20 # 跳过指定 ID
"""
import json
import sys
import argparse
import asyncio
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

DATA_DIR = PROJECT_ROOT / "data"


def _robust_json_parse(content: str):
    """鲁棒解析 LLM 返回的 JSON，处理各种格式问题"""
    import re

    # 尝试 1：直接解析
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        pass

    # 尝试 2：提取第一个 JSON 数组
    array_match = re.search(r'\[\s*\{.*?\}\s*\]', content, re.DOTALL)
    if array_match:
        try:
            return json.loads(array_match.group(0))
        except json.JSONDecodeError:
            pass

    # 尝试 3：逐个提取 JSON 对象，拼成数组
    objects = re.findall(r'\{[^{}]*\}', content, re.DOTALL)
    if objects:
        result = []
        for obj_str in objects:
            try:
                result.append(json.loads(obj_str))
            except json.JSONDecodeError:
                # 尝试修复常见问题：尾部逗号
                fixed = re.sub(r',\s*}', '}', obj_str)
                try:
                    result.append(json.loads(fixed))
                except json.JSONDecodeError:
                    continue
        if result:
            return result

    # 尝试 4：提取大括号包围的整体
    brace_match = re.search(r'\[.*\]', content, re.DOTALL)
    if brace_match:
        try:
            return json.loads(brace_match.group(0))
        except json.JSONDecodeError:
            pass

    raise ValueError(f"无法解析 JSON: {content[:300]}")


def load_data():
    with open(DATA_DIR / "heritage_corrected.json", "r", encoding="utf-8") as f:
        return json.load(f)


def regex_parse(heritage_list):
    """运行现有正则解析器，获取已匹配的传承人姓名集合（按 heritage_id 分组）"""
    from Agent.infrastructure.knowledge_graph.sync_service import parse_inheritors

    results = {}
    for h in heritage_list:
        text = h.get('inheritors', '')
        inheritors = parse_inheritors(text)
        results[h['id']] = {
            'names': {inh['name'] for inh in inheritors},
            'details': inheritors,
        }
    return results


def build_llm_prompt(heritage_name, raw_text, regex_names):
    """构建 LLM 全量提取 prompt"""
    names_str = '、'.join(sorted(regex_names)) if regex_names else '（正则未提取到任何人）'
    return f"""你是陕西非遗专家。请从以下传承人文本中提取所有人的结构化信息。

【非遗项目】{heritage_name}
【原始文本】
{raw_text}

【正则已提取到的人名】
{names_str}

请仔细阅读原始文本，提取其中提到的所有传承人。
特别注意正则容易遗漏的：
1. 用顿号(、)或斜杠(/)分隔的名单（如"马有弟、马孝娃、马存弟"或"唐志魁/RQ张云/张春堂"）
2. 分代列举的名单（如"第一代:xxx、xxx；第二代:yyy、yyy"）
3. "另有xxx、xxx等"结尾的兜底名单
4. 带前缀的名字（如"RQ张云"，RQ表示已故）
5. 家族谱系中的历代传人

请提取以下信息（能提取多少提取多少），返回 JSON 数组：
[
  {{
    "name": "姓名",
    "level": "国家级/省级/市级/县级/未定级（如可判断）",
    "birth_year": 出生年份数字或null,
    "status": "已故/健在（如可判断，带RQ前缀=已故）",
    "gender": "男/女（如可判断）",
    "generation": 第几代数字或null,
    "bio": "简介（原文中的描述）",
    "teacher": "师傅姓名或null"
  }}
]

只返回 JSON 数组，不要任何解释文字。"""  # noqa: E501


def llm_extract(heritage_list, regex_results, skip_ids=None):
    """使用 canonical provider 对每条记录做全量提取。"""
    return asyncio.run(_llm_extract(heritage_list, regex_results, skip_ids))


async def _llm_extract(heritage_list, regex_results, skip_ids=None):
    from Agent.infrastructure.local_environment import load_local_dev_environment
    from Agent.core.contracts.limits import load_runtime_limits
    from Agent.runtime.models.model import ModelRequest
    from Agent.runtime.model_provider import build_canonical_production_model

    skip_ids = skip_ids or set()
    env = load_local_dev_environment()
    model = build_canonical_production_model(env, limits=load_runtime_limits(env))
    all_results = {}

    try:
        for h in heritage_list:
            hid = h['id']
            if hid in skip_ids:
                continue

            text = h.get('inheritors', '')
            if not text or not text.strip():
                all_results[hid] = []
                continue

            regex_names = regex_results[hid]['names']
            prompt = build_llm_prompt(h['name'], text, regex_names)

            try:
                response = await model.step(ModelRequest(user_input=prompt))
                content = response.content.strip()

                # 清理 markdown 代码块
                if content.startswith('```'):
                    lines = content.split('\n')
                    content = '\n'.join(lines[1:-1] if lines[-1].strip() == '```' else lines[1:])

                inheritors = _robust_json_parse(content)
                if isinstance(inheritors, dict):
                    inheritors = [inheritors]
                all_results[hid] = inheritors
                print(f"  [{hid:2d}] {h['name']}: LLM提取 {len(inheritors)} 人")
            except Exception as exc:
                print(f"  [{hid:2d}] {h['name']}: LLM提取失败 - {type(exc).__name__}")
                all_results[hid] = []
    finally:
        await model.aclose()

    return all_results


def diff_results(regex_results, llm_results):
    """对比正则和 LLM 结果，返回 LLM 新发现的人"""
    new_finds = {}
    stats = {'total_regex': 0, 'total_llm': 0, 'total_new': 0}

    for hid, llm_list in llm_results.items():
        regex_names = regex_results[hid]['names']
        stats['total_regex'] += len(regex_names)
        stats['total_llm'] += len(llm_list)

        new_people = []
        for person in llm_list:
            name = person.get('name', '').strip()
            if name and name not in regex_names:
                new_people.append(person)

        if new_people:
            new_finds[hid] = new_people
            stats['total_new'] += len(new_people)

    return new_finds, stats


def print_diff(new_finds, heritage_list):
    """打印 LLM 新发现的人"""
    name_map = {h['id']: h['name'] for h in heritage_list}

    print(f"\n{'=' * 70}")
    print(f"LLM 新发现的传承人 ({sum(len(v) for v in new_finds.values())} 人)")
    print(f"{'=' * 70}")

    for hid in sorted(new_finds.keys()):
        people = new_finds[hid]
        print(f"\n[{hid}] {name_map.get(hid, '?')} → +{len(people)} 人:")
        for p in people:
            parts = [f"    {p['name']}"]
            if p.get('level'):
                parts.append(f"级别={p['level']}")
            if p.get('birth_year'):
                parts.append(f"生年={p['birth_year']}")
            if p.get('status'):
                parts.append(p['status'])
            if p.get('teacher'):
                parts.append(f"师从={p['teacher']}")
            if p.get('bio'):
                bio = p['bio'][:60] + '...' if len(p['bio']) > 60 else p['bio']
                parts.append(f"bio={bio}")
            print(', '.join(parts))


def import_new_finds(new_finds, heritage_list):
    """将经人工确认的新发现通过 canonical Neo4j writer 导入。"""
    from Agent.infrastructure.knowledge_graph import create_local_neo4j_driver
    from Agent.infrastructure.knowledge_graph.sync_service import HeritageGraphSynchronizer

    driver = create_local_neo4j_driver()
    try:
        stats = HeritageGraphSynchronizer(driver).upsert_inheritor_people(new_finds)
    finally:
        driver.close()
    node_count = stats['inheritor_nodes']
    has_inh_count = stats['has_inheritor_relations']
    teacher_count = stats['studied_under_relations']

    print(f"\n导入完成:")
    print(f"  新增 Inheritor 节点: {node_count}")
    print(f"  新增 HAS_INHERITOR 关系: {has_inh_count}")
    print(f"  新增 STUDIED_UNDER 关系: {teacher_count}")
    if stats['failed_operations']:
        raise RuntimeError(f"Neo4j 写入失败 {stats['failed_operations']} 次")

    return {'nodes': node_count, 'has_inheritor': has_inh_count, 'studied_under': teacher_count}


def main():
    parser = argparse.ArgumentParser(description='传承人 LLM 补全脚本')
    parser.add_argument('--import', dest='do_import', action='store_true',
                        help='审核后导入 Neo4j')
    parser.add_argument('--skip', type=str, default='',
                        help='跳过的 heritage ID，逗号分隔（如 1,4,20）')
    parser.add_argument('--only', type=str, default='',
                        help='只处理的 heritage ID，逗号分隔')
    args = parser.parse_args()

    skip_ids = {int(x.strip()) for x in args.skip.split(',') if x.strip()}
    only_ids = {int(x.strip()) for x in args.only.split(',') if x.strip()} if args.only else None

    print("加载数据...")
    heritage_list = load_data()
    if only_ids:
        heritage_list = [h for h in heritage_list if h['id'] in only_ids]
    print(f"处理 {len(heritage_list)} 条非遗记录")

    # Step 1: 正则解析
    print("\n第一步：正则解析...")
    regex_results = regex_parse(heritage_list)
    total_regex = sum(len(v['names']) for v in regex_results.values())
    print(f"正则提取: {total_regex} 人")

    # Step 2: LLM 全量提取
    print("\n第二步：LLM 全量提取...")
    llm_results = llm_extract(heritage_list, regex_results, skip_ids)

    # Step 3: Diff
    print("\n第三步：对比差异...")
    new_finds, stats = diff_results(regex_results, llm_results)
    print(f"正则: {stats['total_regex']} 人, LLM: {stats['total_llm']} 人, 新发现: {stats['total_new']} 人")

    # Step 4: 输出
    print_diff(new_finds, heritage_list)

    # Step 5: 保存结果
    output_file = DATA_DIR / "inheritor_llm_new_finds.json"
    output_data = {
        'stats': stats,
        'new_finds': {str(k): v for k, v in new_finds.items()},
    }
    with open(output_file, "w", encoding="utf-8") as f:
        json.dump(output_data, f, ensure_ascii=False, indent=2)
    print(f"\n结果已保存至: {output_file}")

    # Step 6: 导入
    if args.do_import:
        if new_finds:
            print("\n⚠️  请先审核上面的新发现名单，确认无误后继续导入。")
            confirm = input("确认导入? (yes/no): ")
            if confirm.lower() == 'yes':
                print("\n第五步：导入 Neo4j...")
                import_new_finds(new_finds, heritage_list)
            else:
                print("已取消导入")
        else:
            print("\n没有新发现，无需导入")


if __name__ == "__main__":
    main()
