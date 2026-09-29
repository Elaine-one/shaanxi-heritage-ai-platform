# -*- coding: utf-8 -*-
"""
测试传承人正则解析器 — 对 32 条实际数据反复验证修正
"""
import json
import re
from pathlib import Path
from typing import List, Dict

DATA_DIR = Path(__file__).parent.parent / "data"

# 非人名的词（避免被误识别为传承人姓名）
NON_PERSON_NAMES = {
    '第一代', '第二代', '第三代', '第四代', '第五代',
    '早期传承人', '传承方式', '传统谱系', '另有',
    '艺术大师', '代表性传', '传承人',
}

# 非法师傅名（常见动词/名词/亲属称谓误匹配）
INVALID_TEACHERS = {
    '培养', '教授', '学习', '从事', '担任', '负责', '曾赴',
    '自幼', '自幼师', '骨干', '启蒙',
    '父亲', '母亲', '伯父', '祖父', '外祖母', '姥姥', '家人',
    '多人', '多名',
}


def _is_valid_person_name(name: str) -> bool:
    """检查是否为合法的人名"""
    if not name or name in NON_PERSON_NAMES:
        return False
    # 排除以"等"结尾（如"薛凤琴等"）
    if name.endswith('等'):
        return False
    # 排除含"村""社""系"等非人名词
    if re.search(r'[村社系]', name):
        return False
    # 排除纯数字开头
    if re.match(r'^\d', name):
        return False
    # 排除"第X代"模式
    if re.match(r'^第[一二三四五六七八九十\d]', name):
        return False
    return True


def _extract_level(bio_text: str) -> str:
    """从 bio 文本提取级别，优先匹配高级别"""
    # 国家级
    if re.search(r'国家级(?:代表性)?传承人', bio_text):
        return '国家级'
    # 省级（排除"已推荐申报国家级"的干扰 — 仍为省级）
    if re.search(r'省级(?:代表性)?传承人', bio_text):
        return '省级'
    # 市级（需要在"第X代代表性传承人"之前匹配）
    if re.search(r'市级(?:非遗)?代表性传承人|西安市(?:非遗)?代表性传承人|延安市级非遗', bio_text):
        return '市级'
    # 县级
    if re.search(r'县级(?:代表性)?传承人', bio_text):
        return '县级'
    # 未明确级别但提到传承相关
    if re.search(r'新一代传承人|传承人|老艺人|著名画家|[第第].*传人', bio_text):
        return '未定级'
    # 含"代表人"但未明确级别（如"西安市工艺美术大师"不算级别）
    return ''


def _extract_birth_year(bio_text: str) -> tuple:
    """返回 (birth_year, death_year)"""
    # 优先: XXXX年生 (最可靠)
    m = re.search(r'(\d{4})年生', bio_text)
    if m:
        y = int(m.group(1))
        if 1900 <= y <= 2020:
            return (y, None)

    # 生卒年: XXXX-YYYY (如 "1947-2021" 或 "1949-2013")
    m = re.search(r'(?:^|[,\s])(\d{4})-(\d{4})(?:$|[,\s)])', bio_text)
    if m:
        return (int(m.group(1)), int(m.group(2)))

    # "XXXX年" 作为生年 — 极其谨慎，只匹配紧随"第X批,"之后的年份
    # 这种情况通常格式为: "代表性传承人,第X批,XXXX年生,..."
    # 已经在第一个规则中覆盖

    return (None, None)


def _extract_gender(bio_text: str) -> str:
    """提取性别"""
    # 以逗号分隔的独立"女"或"男"
    if re.search(r'(?:^|[,\s])女(?:$|[,\s,;])', bio_text):
        return '女'
    if re.search(r'(?:^|[,\s])男(?:$|[,\s,;])', bio_text):
        return '男'
    return ''


def _extract_generation(bio_text: str) -> int | None:
    """提取第几代传人"""
    m = re.search(r'第([一二三四五六七八九十\d]+)代(?:\s*传人|\s*代表性传承人)?', bio_text)
    if not m:
        m = re.search(r'第([一二三四五六七八九十\d]+)代(?:$|[,\s;])', bio_text)
    if m:
        gen_str = m.group(1)
        gen_map = {
            '一': 1, '二': 2, '三': 3, '四': 4, '五': 5,
            '六': 6, '七': 7, '八': 8, '九': 9, '十': 10,
            '十一': 11, '十二': 12, '十八': 18, '十九': 19, '二十': 20,
        }
        if gen_str.isdigit():
            return int(gen_str)
        return gen_map.get(gen_str)
    return None


def _is_valid_teacher(t: str, name: str = '') -> bool:
    """校验师傅名是否合法"""
    if t == name:
        return False
    for inv in INVALID_TEACHERS:
        if inv in t:
            return False
    if t.endswith(('学', '和', '的', '了', '是', '等')):
        return False
    if len(t) < 2:
        return False
    return True


def _extract_teacher(bio_text: str, name: str = '') -> str | None:
    """提取师承关系中的师父名"""
    # "师从XXX" — 2-3字中文名
    m = re.search(r'师从([一-鿿·]{2,3})', bio_text)
    if m and _is_valid_teacher(m.group(1), name):
        return m.group(1)

    # "XXX弟子" — XXX 是师父
    m = re.search(r'([一-鿿·]{2,3})弟子', bio_text)
    if m and _is_valid_teacher(m.group(1), name):
        return m.group(1)

    # "XXX之侄" / "XXX之孙" / "XXX之子" / "XXX之女"
    # 词边界避免"艺人肖绪发之孙"中匹配"绪发"
    m = re.search(r'(?<![一-鿿·])([一-鿿·]{2,3})之(?:子|女|侄|孙)', bio_text)
    if m and _is_valid_teacher(m.group(1), name):
        return m.group(1)

    # "随祖父XXX学艺" — 过滤亲属称谓
    m = re.search(r'随(?:祖父|父亲|外祖母|伯父|外祖父|家人|母亲|姥姥|和|的)?([一-鿿·]{2,3})(?:学艺|学习|学)', bio_text)
    if m and _is_valid_teacher(m.group(1), name):
        return m.group(1)

    return None


def parse_inheritors_from_text(text: str, heritage_name: str = '') -> List[Dict]:
    """
    从 inheritors 文本中解析结构化传承人数据
    """
    if not text or not text.strip():
        return []

    original = text.strip()

    # ── 预处理 ──
    text = text.replace('（', '(').replace('）', ')')
    text = text.replace('；', ';')

    # ── 检测：集体传承 / 无特定传承人 ──
    collective_patterns = [
        r'以.*集体传承.*为主',
        r'无特定的代表性传承人认定',
        r'以班社集体传承为主',
        r'以村社和社火队集体传承为主',
        r'以集体传承为主',
        r'以家庭传承和餐饮业传承为主',
        r'以乐社集体传承为主要方式',
        r'尚未有公布国家级或省级代表性传承人',
        r'采用院团集体传承与师徒个体传承相结合',
        r'传承人众多',
    ]
    if any(re.search(p, original) for p in collective_patterns):
        return []

    # ── 分离尾部描述 ──
    # 截断 "另有..."、"其中..."、谱系描述等
    tail_cut = re.search(r'[。;；](?:另有|其中|传统班社|全县|各社均|历代传承谱系|历史谱系|历史上|家族传承谱系|传承方式|早期传承人)', text)
    if tail_cut:
        text = text[:tail_cut.start()]

    # ── 分离 "历史上:" 等前缀中的历史人物（独立处理）──
    hist_entries = []
    hist_match = re.search(
        r'(?:历代传承谱系|历史谱系|历史上)[:：]\s*(.+?)(?:[。]|$)',
        original
    )
    if hist_match:
        hist_text = hist_match.group(1)
        for m in re.finditer(r'([一-鿿·]{2,4})\(([^)]+)\)', hist_text):
            hist_name = m.group(1)
            if _is_valid_person_name(hist_name):
                hist_entries.append((hist_name, m.group(2)))

    # ── 拆分主文本中的个体条目 ──
    # 使用栈匹配括号，正确处理嵌套: Name(bio(inner)...)
    entries = []
    for m in re.finditer(r'([一-鿿·]{2,4})\(', text):
        name = m.group(1)
        if not _is_valid_person_name(name):
            continue
        # 从 name 后的 ( 开始，用栈找到匹配的 )
        start = m.end() - 1  # 指向 '('
        depth = 0
        end = start
        for i in range(start, len(text)):
            if text[i] == '(':
                depth += 1
            elif text[i] == ')':
                depth -= 1
                if depth == 0:
                    end = i
                    break
        if end > start:
            bio_text = text[start + 1:end]
            entries.append((name, bio_text))

    # ── 链式谱系: A(...)→B(...)→C ──
    chain_teachers = {}
    chain_match = re.search(
        r'(?:历代传承谱系|历史谱系)[:：]\s*(.+?)(?:[。]|$)',
        original
    )
    if chain_match:
        chain_text = chain_match.group(1)
        chain_names = re.findall(r'[一-鿿·]{2,4}(?=\(|→|$)', chain_text)
        for i in range(len(chain_names) - 1):
            chain_teachers[chain_names[i + 1]] = chain_names[i]

    # ── 解析每个条目 ──
    all_entries = entries + hist_entries
    seen_names = set()
    results = []

    for name, bio_text in all_entries:
        if name in seen_names:
            # 合并：将历史谱系中的 bio 信息追加
            for r in results:
                if r['name'] == name:
                    if bio_text and bio_text not in r['bio']:
                        r['bio'] += '; ' + bio_text
                    break
            continue
        seen_names.add(name)

        birth_year, death_year = _extract_birth_year(bio_text)

        inheritor = {
            'name': name.strip(),
            'level': _extract_level(bio_text),
            'birth_year': birth_year,
            'death_year': death_year,
            'status': '已故' if ('已故' in bio_text or '逝世' in bio_text or death_year) else '健在',
            'gender': _extract_gender(bio_text),
            'generation': _extract_generation(bio_text),
            'bio': bio_text.strip(),
            'teacher': _extract_teacher(bio_text, name),
        }

        # 历史谱系链中的师承
        if not inheritor['teacher'] and inheritor['name'] in chain_teachers:
            inheritor['teacher'] = chain_teachers[inheritor['name']]

        results.append(inheritor)

    return results


def main():
    with open(DATA_DIR / "heritage_corrected.json", "r", encoding="utf-8") as f:
        heritage_list = json.load(f)

    total_inheritors = 0
    total_with_teacher = 0
    total_collective = 0
    issues = []

    for h in heritage_list:
        hid = h['id']
        hname = h['name']
        text = h.get('inheritors', '')

        results = parse_inheritors_from_text(text, hname)

        if not results:
            print(f'[{hid}] {hname} → 0 个传承人（集体传承或无结构化数据）')
            total_collective += 1
        else:
            print(f'[{hid}] {hname} → {len(results)} 个传承人:')
            for r in results:
                total_inheritors += 1
                parts = [f'    {r["name"]}']
                if r['level']:
                    parts.append(f'级别={r["level"]}')

                # 标记问题
                if r['birth_year']:
                    if r['birth_year'] < 1900 or r['birth_year'] > 2020:
                        issues.append(f'[{hid}] {r["name"]}: 生年可疑={r["birth_year"]}')
                        parts.append(f'生年={r["birth_year"]}⚠️')
                    else:
                        parts.append(f'生年={r["birth_year"]}')
                if r['death_year']:
                    parts.append(f'卒年={r["death_year"]}')
                if r['status'] == '已故':
                    parts.append('已故')
                if r['gender']:
                    parts.append(f'性别={r["gender"]}')
                if r['generation']:
                    parts.append(f'第{r["generation"]}代')
                if r['teacher']:
                    if r['teacher'] in INVALID_TEACHERS:
                        issues.append(f'[{hid}] {r["name"]}: 师傅名可疑={r["teacher"]}')
                        parts.append(f'师从={r["teacher"]}⚠️')
                    else:
                        parts.append(f'师从={r["teacher"]}')
                        total_with_teacher += 1

                short_bio = r['bio'][:80] + '...' if len(r['bio']) > 80 else r['bio']
                parts.append(f'bio={short_bio}')
                print(', '.join(parts))

        print()

    print(f'{"="*60}')
    print(f'总计: {total_inheritors} 个传承人')
    print(f'含有效师承关系: {total_with_teacher} 个')
    print(f'集体传承/无数据: {total_collective} 个遗产项目')
    if issues:
        print(f'\n⚠️  需人工检查 {len(issues)} 项:')
        for i in issues:
            print(f'  - {i}')


if __name__ == '__main__':
    main()
