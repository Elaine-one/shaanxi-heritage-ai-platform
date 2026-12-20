"""Explicit graph maintenance: upsert audited public facts and reconcile import residue.

Normal sync is additive (MERGE/SET) and never deletes; every node/relation it
writes carries provenance (``source``/``managed_by``/``certainty``). Dynasty
word-matching in free text is recorded as ``MENTIONS_DYNASTY`` (``mention_only``)
and **never** as ``ORIGINATED_IN`` — origins require an explicit reviewed record
(``certainty='verified'`` with source and review time).

Reconciliation is a separate operator action that only removes import-owned
derived residue, preserving manual/history/verified links and all nodes:
contradicted category/level/batch links, unverified ``ORIGINATED_IN``,
delisted-project residue, stale NEAR edges (via near_reader + plan_prune) and
orphaned derived nodes.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from .near_relations import SYNCED_FIELDS, iter_near_pairs


@dataclass(frozen=True)
class GraphSyncSummary:
    source_rows: int
    heritage_nodes_written: int
    failed_heritage_ids: tuple[int, ...]
    categories: int
    regions: int
    levels: int
    batches: int
    dynasty_nodes: int
    originated_in_relations: int
    inheritor_nodes: int
    inheritor_relations: int
    failed_operations: tuple[str, ...] = ()
    near_relations: int = 0
    mentions_relations: int = 0


#: 导入资产的统一出处标识（与 mysql_sync_source 的源库/表一致）。
AUDIT_SOURCE = "heritage_db.heritage_api_heritage"
#: 导入写入的节点/关系的所有权标识；人工接管（改写为其他值）永远优先保留。
MANAGED_BY = "heritage_import"

#: 导入写入的关系确定性语义：
#: - derived：由源结构化列/坐标/固定区域树确定性推导；
#: - mention_only：仅表示文本提及，绝不冒充起源；
#: - unverified_source_text：解析自平台未核验文本（继承/师承）；
#: - verified：仅来自显式审核记录（ORIGINATED_IN 专属）。
RELATION_CERTAINTY = {
    "BELONGS_TO": "derived",
    "HAS_LEVEL": "derived",
    "IN_BATCH": "derived",
    "LOCATED_AT": "derived",
    "AT_LOCATION": "derived",
    "NEAR": "derived",
    "PART_OF": "derived",
    "MENTIONS_DYNASTY": "mention_only",
    "HAS_INHERITOR": "unverified_source_text",
    "STUDIED_UNDER": "unverified_source_text",
}

#: 关系清理的属性允许集合：导入固定属性。任何未知/人工附加属性都会使
#: 该关系被跳过保留（人工标注不可被对账误删）。
RELATION_AUDIT_KEYS = ("updated_at", "managed_by", "source", "certainty")

#: 下架清理涉及的派生关系类型（不含 Region 树的 PART_OF 与继承人间
#: 的 STUDIED_UNDER——它们不直接挂在 Heritage 上）；已审核关系
#: （certainty='verified'）一律保留。
DELIST_RELATION_TYPES = (
    "BELONGS_TO", "HAS_LEVEL", "IN_BATCH", "LOCATED_AT", "AT_LOCATION",
    "NEAR", "MENTIONS_DYNASTY", "ORIGINATED_IN", "HAS_INHERITOR",
)
#: 下架清理允许的关系属性全集（NEAR 携带 distance_km）。
DELIST_RELATION_KEYS = RELATION_AUDIT_KEYS + ("distance_km",)

#: 孤儿派生节点候选标签 → (身份属性, 该标签导入节点允许的数据属性)。
#: 清理条件：无任何关系 + 导入管理 + 属性全集都在允许集合内（有人工
#: 属性即保留）。Heritage 永不物理删除，不在候选之列。
ORPHAN_NODE_POLICIES = {
    "Dynasty": ("name", ("start_year", "end_year", "capital")),
    "Category": ("name", ("description",)),
    "Region": ("name", ("province", "city", "level", "latitude", "longitude")),
    "Level": ("name", ("priority",)),
    "Batch": ("name", ("year",)),
    "Location": ("name", ("latitude", "longitude", "type", "region")),
    "Inheritor": ("name", ("level", "birth_year", "death_year", "status", "gender",
                           "generation", "bio")),
}
NODE_AUDIT_KEYS = ("source", "managed_by", "certainty", "updated_at")

#: 审核起源记录必填字段：没有这套审计结构就不允许写 ORIGINATED_IN。
REQUIRED_ORIGIN_KEYS = ("heritage_id", "dynasty", "source", "verified_at", "certainty")


REGION_TREE = {
    "西安市": ("鄠邑区", "长安区", "蓝田县", "高陵区", "新城区", "雁塔区", "莲湖区", "碑林区"),
    "延安市": ("安塞区", "富县"),
    "渭南市": ("合阳县", "华阴市", "韩城市", "临渭区", "富平县"),
    "宝鸡市": ("陈仓区", "凤翔区", "陇县", "金台区"),
    "咸阳市": ("秦都区", "杨陵区"),
    "铜川市": ("耀州区", "王益区"),
    "榆林市": ("府谷县",),
    "汉中市": ("镇巴县",),
    "安康市": ("紫阳县",),
    "商洛市": ("洛南县",),
}

DISTRICT_TO_CITY = {district: city for city, districts in REGION_TREE.items() for district in districts}

DYNASTY_TABLE = {
    "上古": (None, -2071, None), "夏": (-2070, -1600, None), "商": (-1600, -1046, "殷"),
    "西周": (-1046, -771, "镐京"), "东周": (-770, -256, "洛邑"), "秦": (-221, -206, "咸阳"),
    "西汉": (-206, 25, "长安"), "东汉": (25, 220, "洛阳"), "三国": (220, 280, None),
    "晋": (265, 420, None), "南北朝": (420, 589, None), "隋": (581, 618, "大兴"),
    "唐": (618, 907, "长安"), "五代十国": (907, 960, None), "宋": (960, 1279, "开封/临安"),
    "元": (1271, 1368, "大都"), "明": (1368, 1644, "北京"), "清": (1644, 1912, "北京"),
    "民国": (1912, 1949, "南京"), "当代": (1949, None, "北京"),
}
DYNASTY_PATTERNS = (
    (r"秦汉(?:时期)?", "秦"), (r"秦(?:朝|代|时期)", "秦"), (r"西汉(?:时期)?", "西汉"),
    (r"东汉(?:时期)?", "东汉"), (r"隋(?:朝|代)", "隋"), (r"唐代|唐朝", "唐"),
    (r"宋代|宋朝|北宋|南宋", "宋"), (r"元代|元朝", "元"), (r"明代|明朝", "明"),
    (r"清代|清朝", "清"), (r"周(?:朝|代)", "东周"), (r"西周", "西周"), (r"东周", "东周"),
    (r"商(?:朝|代|周)", "商"), (r"民国(?:时期)?", "民国"),
    (r"当代|新中国成立|改革开放后", "当代"), (r"远古|上古时期|原始社会|旧石器|新石器", "上古"),
    (r"光绪|乾隆|同治|康熙", "清"), (r"万历|嘉靖", "明"),
)
MULTI_DYNASTY_PATTERNS = (
    (r"隋唐(?:时期)?", {"隋", "唐"}), (r"唐宋(?:时期)?", {"唐", "宋"}),
    (r"宋元(?:时期)?", {"宋", "元"}), (r"明清(?:时期)?", {"明", "清"}),
    (r"金元(?:时期)?", {"宋", "元"}), (r"夏商周", {"夏", "商", "西周"}),
)
DYNASTY_ALIASES = {
    "唐代": "唐", "唐朝": "唐", "盛唐": "唐", "中唐": "唐", "晚唐": "唐", "初唐": "唐", "大唐": "唐",
    "清代": "清", "清朝": "清", "清光绪年间": "清", "清乾隆年间": "清", "清同治年间": "清",
    "清康熙年间": "清", "清末": "清", "晚清": "清", "清初": "清", "明代": "明", "明朝": "明",
    "明嘉靖年间": "明", "明万历年间": "明", "明末": "明", "明末清初": "明", "明正德": "明",
    "宋代": "宋", "宋朝": "宋", "北宋": "宋", "南宋": "宋", "元代": "元", "元朝": "元",
    "元灭金": "元", "秦代": "秦", "秦朝": "秦", "秦汉时期": "秦", "秦汉": "秦", "先秦时期": "东周",
    "先秦": "东周", "汉代": "东汉", "汉朝": "东汉", "西汉时期": "西汉", "汉武帝": "西汉",
    "隋代": "隋", "隋朝": "隋", "隋唐": "隋", "周代": "东周", "商周时期": "西周", "商周": "西周",
    "西周时期": "西周", "东周时期": "东周", "南北朝时期": "南北朝", "民国时期": "民国",
    "近现代以来": "当代", "现代": "当代", "新中国成立后": "当代", "改革开放后": "当代",
    "远古时期": "上古", "上古时期": "上古", "原始社会": "上古", "新石器时代": "上古", "旧石器时代": "上古",
}


def match_dynasties(history: str) -> set[str]:
    if not history or not history.strip():
        return set()
    found = {name for pattern, name in DYNASTY_PATTERNS if re.search(pattern, history)}
    for pattern, names in MULTI_DYNASTY_PATTERNS:
        if re.search(pattern, history):
            found.update(names)
    for alias, name in DYNASTY_ALIASES.items():
        if alias in history:
            found.add(name)
    if len(found) > 1 and found - {"上古"}:
        found.discard("上古")
    return found


def build_dynasty_verify_prompt(history_text: str, rule_matched: set[str]) -> str:
    """Build the bounded review prompt used by the optional operator script."""
    matched = ", ".join(sorted(rule_matched)) if rule_matched else "（无）"
    return f"""你是陕西非遗历史文化专家。请复核以下非遗项目的起源朝代识别结果。

【历史渊源文本】
{history_text[:2000]}

【规则匹配到的朝代】
{matched}

请完成以下任务，仅返回 JSON：
1. confirm: 确认正确的朝代列表（使用标准朝代名：上古/夏/商/西周/东周/秦/西汉/东汉/三国/晋/南北朝/隋/唐/五代十国/宋/元/明/清/民国/当代）
2. remove: 需要删除的误匹配朝代列表
3. add: 规则遗漏的朝代列表
4. reason: 简短说明修正理由（50字以内）

返回格式：{{\"confirm\": [\"唐\", \"宋\"], \"remove\": [], \"add\": [\"秦\"], \"reason\": \"...\"}}"""


def parse_inheritors(text: str) -> list[dict]:
    """Extract inheritor facts using the legacy synchronizer's established rules.

    This is intentionally kept as pure parsing code beside the maintenance writer,
    so graph writes no longer require constructing the legacy graph facade.
    """
    if not text or not text.strip():
        return []
    original = text.strip()
    source = text.replace("（", "(").replace("）", ")").replace("；", ";")
    collective_patterns = (
        r"以.*集体传承.*为主", r"无特定的代表性传承人认定", r"以班社集体传承为主",
        r"以村社和社火队集体传承为主", r"以集体传承为主", r"以家庭传承和餐饮业传承为主",
        r"以乐社集体传承为主要方式", r"尚未有公布国家级或省级代表性传承人",
        r"采用院团集体传承与师徒个体传承相结合", r"传承人众多",
    )
    if any(re.search(pattern, original) for pattern in collective_patterns):
        return []
    tail = re.search(r"[。;；](?:另有|其中|传统班社|全县|各社均|历代传承谱系|历史谱系|历史上|家族传承谱系|传承方式|早期传承人)", source)
    if tail:
        source = source[:tail.start()]
    invalid_teacher_words = {
        "培养", "教授", "学习", "从事", "担任", "负责", "曾赴", "自幼", "自幼师", "骨干", "启蒙",
        "父亲", "母亲", "伯父", "祖父", "外祖母", "姥姥", "家人", "多人", "多名",
    }
    invalid_names = {"第一代", "第二代", "第三代", "第四代", "第五代", "早期传承人", "传承方式",
                     "传统谱系", "另有", "艺术大师", "代表性传", "传承人"}
    entries = []
    for match in re.finditer(r"([一-鿿･]{2,4})\(", source):
        name = match.group(1)
        if name in invalid_names or name.endswith("等") or re.search(r"[村社系]", name) or re.match(r"^第[一二三四五六七八九十\d]", name):
            continue
        start, depth, end = match.end() - 1, 0, None
        for index in range(start, len(source)):
            if source[index] == "(": depth += 1
            elif source[index] == ")":
                depth -= 1
                if depth == 0:
                    end = index
                    break
        if end is not None and end > start:
            entries.append((name, source[start + 1:end]))
    historical = re.search(r"(?:历代传承谱系|历史谱系|历史上)[:：]\s*(.+?)(?:[。]|$)", original)
    historical_entries, chain_teachers = [], {}
    if historical:
        tail_text = historical.group(1)
        historical_entries = [(m.group(1), m.group(2)) for m in re.finditer(r"([一-鿿･]{2,4})\(([^)]+)\)", tail_text)
                              if m.group(1) not in invalid_names]
        chain_names = re.findall(r"[一-鿿･]{2,4}(?=\(|→|$)", tail_text)
        chain_teachers = {chain_names[i + 1]: chain_names[i] for i in range(len(chain_names) - 1)}

    def valid_teacher(candidate, name):
        if candidate == name or any(word in candidate for word in invalid_teacher_words): return False
        if candidate.endswith(("学", "和", "的", "了", "是", "等")): return False
        return len(candidate) >= 2

    def extract_teacher(bio, name):
        for pattern in (r"师从([一-鿿･]{2,3})", r"([一-鿿･]{2,3})弟子",
                        r"(?<![一-鿿･])([一-鿿･]{2,3})之(?:子|女|侄|孙)",
                        r"随(?:祖父|父亲|外祖母|伯父|外祖父|家人|母亲|姥姥|和|的)?([一-鿿･]{2,3})(?:学艺|学习|学)"):
            found = re.search(pattern, bio)
            if found and valid_teacher(found.group(1), name): return found.group(1)
        return None

    results, seen = [], set()
    for name, bio in entries + historical_entries:
        if name in seen:
            for record in results:
                if record["name"] == name and bio and bio not in record["bio"]:
                    record["bio"] += "; " + bio
            continue
        seen.add(name)
        year = re.search(r"(\d{4})年生", bio)
        year_range = re.search(r"(?:^|[,\s])(\d{4})-(\d{4})(?:$|[,\s)])", bio)
        birth = int(year.group(1)) if year and 1900 <= int(year.group(1)) <= 2020 else (int(year_range.group(1)) if year_range else None)
        death = int(year_range.group(2)) if year_range else None
        if re.search(r"国家级(?:代表性)?传承人", bio): level = "国家级"
        elif re.search(r"省级(?:代表性)?传承人", bio): level = "省级"
        elif re.search(r"市级(?:非遗)?代表性传承人|西安市(?:非遗)?代表性传承人|延安市级非遗", bio): level = "市级"
        elif re.search(r"县级(?:代表性)?传承人", bio): level = "县级"
        elif re.search(r"新一代传承人|传承人|老艺人|著名画家|第.*传人", bio): level = "未定级"
        else: level = ""
        gender = "女" if re.search(r"(?:^|[,\s])女(?:$|[,\s,;])", bio) else "男" if re.search(r"(?:^|[,\s])男(?:$|[,\s,;])", bio) else ""
        generation = re.search(r"第([一二三四五六七八九十\d]+)代(?:\s*传人|\s*代表性传承人)?", bio) or re.search(r"第([一二三四五六七八九十\d]+)代(?:$|[,\s;])", bio)
        numeral = generation.group(1) if generation else None
        numeral_map = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
                       "十一": 11, "十二": 12, "十八": 18, "十九": 19, "二十": 20}
        teacher = extract_teacher(bio, name) or chain_teachers.get(name)
        results.append({"name": name.strip(), "level": level, "birth_year": birth, "death_year": death,
                        "status": "已故" if ("已故" in bio or "逝世" in bio or death) else "健在",
                        "gender": gender, "generation": (numeral_map.get(numeral, int(numeral) if numeral.isdigit() else None) if numeral else None),
                        "bio": bio.strip(), "teacher": teacher})
    return results


class HeritageGraphSynchronizer:
    """Maintain imported graph facts; explicit reconciliation only touches import residue."""

    def __init__(self, driver):
        if driver is None:
            raise ValueError("Neo4j driver is required")
        self._driver = driver
        self._failures: list[str] = []

    def obsolete_current_relations(self, rows) -> list[dict]:
        """Preview unowned legacy/imported scalar links contradicted by the current source."""
        changes = []
        for relation, field in (("BELONGS_TO", "category"), ("HAS_LEVEL", "level"), ("IN_BATCH", "batch")):
            projects = [{"id": int(row["id"]), "expected": row[field]} for row in rows if row.get(field)]
            with self._driver.session() as session:
                records = session.run(f"""
                    UNWIND $projects AS project
                    MATCH (h:Heritage {{id: project.id}})-[r:{relation}]->(target)
                    WHERE h.{field} = project.expected AND target.name <> project.expected
                      AND coalesce(r.managed_by, 'heritage_import') = 'heritage_import'
                      AND all(key IN keys(r) WHERE key IN ['updated_at', 'managed_by', 'source', 'certainty'])
                    RETURN elementId(r) AS relation_id, h.id AS heritage_id,
                           target.name AS obsolete, project.expected AS expected,
                           properties(r) AS properties
                    ORDER BY heritage_id, obsolete
                """, projects=projects)
                for record in records:
                    change = {**dict(record), "relation": relation}
                    properties = dict(change.get("properties") or {})
                    if properties.get("updated_at") is not None:
                        properties["updated_at"] = str(properties["updated_at"])
                    change["properties"] = properties
                    changes.append(change)
        return changes

    def remove_obsolete_current_relations(self, changes) -> int:
        """Recheck the preview in one transaction; preserve manual and historical links."""
        if not changes:
            return 0
        if any(change.get("relation") not in {"BELONGS_TO", "HAS_LEVEL", "IN_BATCH"} for change in changes):
            raise ValueError("关系清理类型不支持")

        def apply(tx):
            removed = 0
            for relation, field in (("BELONGS_TO", "category"), ("HAS_LEVEL", "level"), ("IN_BATCH", "batch")):
                selected = [change for change in changes if change["relation"] == relation]
                if not selected:
                    continue
                result = tx.run(f"""
                    UNWIND $changes AS change
                    MATCH (h:Heritage {{id: change.heritage_id}})-[r:{relation}]->(target)
                    WHERE elementId(r) = change.relation_id AND target.name = change.obsolete
                      AND h.{field} = change.expected
                      AND coalesce(r.managed_by, 'heritage_import') = 'heritage_import'
                      AND all(key IN keys(r) WHERE key IN ['updated_at', 'managed_by', 'source', 'certainty'])
                    DELETE r RETURN count(*) AS removed
                """, changes=selected).single()
                count = int(result["removed"]) if result else 0
                if count != len(selected):
                    raise ValueError("图谱关系已变化，请重新预览")
                removed += count
            return removed

        with self._driver.session() as session:
            return session.execute_write(apply)

    def obsolete_origin_relations(self) -> list[dict]:
        """Preview import-owned ``ORIGINATED_IN`` edges without a verified review source.

        人工接管（managed_by 改写）与已审核（certainty='verified'）关系不在
        预览内；带有人工附加未知属性的关系同样跳过。
        """
        with self._driver.session() as session:
            records = session.run("""
                MATCH (h:Heritage)-[r:ORIGINATED_IN]->(d:Dynasty)
                WHERE coalesce(r.managed_by, 'heritage_import') = 'heritage_import'
                  AND coalesce(r.certainty, '') <> 'verified'
                  AND all(key IN keys(r) WHERE key IN ['updated_at', 'managed_by', 'source', 'certainty'])
                RETURN elementId(r) AS relation_id, h.id AS heritage_id,
                       h.name AS heritage_name, d.name AS dynasty,
                       properties(r) AS properties
                ORDER BY heritage_id, dynasty
            """)
            changes = []
            for record in records:
                change = {**dict(record), "relation": "ORIGINATED_IN"}
                properties = dict(change.get("properties") or {})
                if properties.get("updated_at") is not None:
                    properties["updated_at"] = str(properties["updated_at"])
                change["properties"] = properties
                changes.append(change)
        return changes

    def remove_obsolete_origin_relations(self, changes) -> int:
        """Recheck the origin preview in one transaction before deleting exact edges."""
        if not changes:
            return 0
        if any(change.get("relation") != "ORIGINATED_IN" for change in changes):
            raise ValueError("关系清理类型不支持")

        def apply(tx):
            result = tx.run("""
                UNWIND $changes AS change
                MATCH (h:Heritage {id: change.heritage_id})-[r:ORIGINATED_IN]->(d:Dynasty {name: change.dynasty})
                WHERE elementId(r) = change.relation_id
                  AND coalesce(r.managed_by, 'heritage_import') = 'heritage_import'
                  AND coalesce(r.certainty, '') <> 'verified'
                  AND all(key IN keys(r) WHERE key IN ['updated_at', 'managed_by', 'source', 'certainty'])
                DELETE r RETURN count(*) AS removed
            """, changes=list(changes)).single()
            removed = int(result["removed"]) if result else 0
            if removed != len(changes):
                raise ValueError("图谱关系已变化，请重新预览")
            return removed

        with self._driver.session() as session:
            return session.execute_write(apply)

    def delisted_heritage_nodes(self, rows) -> list[dict]:
        """Preview Heritage nodes absent from the current source rows (not yet delisted)."""
        current_ids = sorted({int(row["id"]) for row in rows})
        with self._driver.session() as session:
            records = session.run("""
                MATCH (h:Heritage)
                WHERE NOT h.id IN $ids AND coalesce(h.delisted, false) = false
                RETURN h.id AS heritage_id, h.name AS name
                ORDER BY heritage_id
            """, ids=current_ids)
            return [dict(record) for record in records]

    def mark_delisted_heritage_nodes(self, heritage_ids, current_ids) -> dict:
        """Mark the previewed nodes delisted and drop their import-owned derived relations.

        单事务复核：仅当节点仍不在当前源 id 集内才落标记；关系删除只针对
        导入管理的派生类型且 certainty <> 'verified'，人工关系与已审核关系
        （如 verified ORIGINATED_IN）保留；节点本身永不删除。
        """
        ids = sorted({int(heritage_id) for heritage_id in heritage_ids})
        if not ids:
            return {"delisted": [], "removed_relations": 0}

        def apply(tx):
            result = tx.run("""
                UNWIND $ids AS hid
                MATCH (h:Heritage {id: hid})
                WHERE NOT h.id IN $current_ids
                SET h.delisted = true, h.delisted_at = datetime()
                WITH h, hid
                OPTIONAL MATCH (h)-[r]-()
                WHERE type(r) IN $derived_types
                  AND coalesce(r.managed_by, 'heritage_import') = 'heritage_import'
                  AND coalesce(r.certainty, '') <> 'verified'
                  AND all(key IN keys(r) WHERE key IN $allowed_keys)
                DELETE r
                RETURN count(*) AS removed
            """, ids=ids, current_ids=sorted({int(i) for i in current_ids}),
                derived_types=list(DELIST_RELATION_TYPES),
                allowed_keys=list(DELIST_RELATION_KEYS)).single()
            removed = int(result["removed"]) if result else 0
            return {"delisted": ids, "removed_relations": removed}

        with self._driver.session() as session:
            return session.execute_write(apply)

    def orphan_derived_nodes(self) -> list[dict]:
        """Preview relation-less, import-owned derived nodes (per-label allowed keys)."""
        changes = []
        with self._driver.session() as session:
            for label, (key, data_keys) in ORPHAN_NODE_POLICIES.items():
                # 键属性本身必须进入允许集合：派生节点必有 name，缺了它
                # all(key IN keys(n) ...) 永远为假，孤儿将永远无法检出。
                allowed = [key] + list(NODE_AUDIT_KEYS) + list(data_keys)
                records = session.run(f"""
                    MATCH (n:{label})
                    WHERE NOT (n)--()
                      AND coalesce(n.managed_by, 'heritage_import') = 'heritage_import'
                      AND all(key IN keys(n) WHERE key IN $allowed)
                    RETURN n.name AS name, properties(n) AS properties
                    ORDER BY name
                """, allowed=allowed)
                for record in records:
                    properties = dict(record.get("properties") or {})
                    if properties.get("updated_at") is not None:
                        properties["updated_at"] = str(properties["updated_at"])
                    changes.append({"label": label, "name": record["name"],
                                    "properties": properties})
        return changes

    def remove_orphan_derived_nodes(self, changes) -> int:
        """Recheck orphan state inside one transaction; nodes that gained relations stay."""
        if not changes:
            return 0
        if any(change.get("label") not in ORPHAN_NODE_POLICIES for change in changes):
            raise ValueError("节点清理类型不支持")

        def apply(tx):
            removed = 0
            for label, (key, data_keys) in ORPHAN_NODE_POLICIES.items():
                selected = [change for change in changes if change["label"] == label]
                if not selected:
                    continue
                allowed = [key] + list(NODE_AUDIT_KEYS) + list(data_keys)
                result = tx.run(f"""
                    UNWIND $changes AS change
                    MATCH (n:{label} {{name: change.name}})
                    WHERE NOT (n)--()
                      AND coalesce(n.managed_by, 'heritage_import') = 'heritage_import'
                      AND all(key IN keys(n) WHERE key IN $allowed)
                    DELETE n RETURN count(*) AS removed
                """, changes=selected, allowed=allowed).single()
                count = int(result["removed"]) if result else 0
                if count > len(selected):
                    raise ValueError("图谱节点已变化，请重新预览")
                removed += count
            return removed

        with self._driver.session() as session:
            return session.execute_write(apply)

    def _write(self, query: str, **params) -> bool:
        try:
            with self._driver.session() as session:
                session.run(query, **params).consume()
            return True
        except Exception:
            self._failures.append("neo4j_upsert_failed")
            return False

    def _write_single(self, query: str, *, result_key: str, **params) -> bool:
        """Run a write that must return a row (e.g. MERGE after MATCH endpoints).

        查询成功但未命中端点（返回 None/空键）按失败记录，避免"审核记录
        声称已写入而图谱静默无变化"。
        """
        try:
            with self._driver.session() as session:
                record = session.run(query, **params).single()
            if record is None or record.get(result_key) is None:
                self._failures.append(f"{result_key}_missing")
                return False
            return True
        except Exception:
            self._failures.append("neo4j_upsert_failed")
            return False

    def _node(self, label: str, key: str, value, *, certainty: str = "derived",
              **properties) -> bool:
        if not value:
            return False
        safe_properties = {name: item for name, item in properties.items()}
        assignments = ", ".join(f"n.{name} = ${name}" for name in safe_properties)
        suffix = f", {assignments}" if assignments else ""
        return self._write(
            f"MERGE (n:{label} {{{key}: $identity}}) SET "
            f"n.source = coalesce(n.source, '{AUDIT_SOURCE}'), "
            f"n.managed_by = coalesce(n.managed_by, '{MANAGED_BY}'), "
            f"n.certainty = coalesce(n.certainty, '{certainty}'), n.updated_at = datetime(){suffix}",
            identity=value, **safe_properties,
        )

    def _relation(self, from_label: str, from_key: str, from_value, relation: str,
                  to_label: str, to_key: str, to_value) -> bool:
        certainty = RELATION_CERTAINTY.get(relation, "derived")
        return self._write(
            f"MATCH (a:{from_label} {{{from_key}: $from_value}}) "
            f"MATCH (b:{to_label} {{{to_key}: $to_value}}) "
            f"MERGE (a)-[r:{relation}]->(b) "
            f"SET r.source = coalesce(r.source, '{AUDIT_SOURCE}'), "
            f"r.managed_by = coalesce(r.managed_by, '{MANAGED_BY}'), "
            f"r.certainty = coalesce(r.certainty, '{certainty}'), r.updated_at = datetime()",
            from_value=from_value, to_value=to_value,
        )

    def _ensure_teacher(self, name: str) -> bool:
        # A name-only reference must not overwrite a previously imported biography.
        return self._write(
            "MERGE (n:Inheritor {name: $name}) "
            "ON CREATE SET n.updated_at = datetime(), "
            f"n.source = '{AUDIT_SOURCE}', n.managed_by = '{MANAGED_BY}', "
            "n.certainty = 'unverified_source_text'",
            name=name,
        )

    def sync_near_relations(self, heritage_rows) -> int:
        """upsert ``(:Heritage)-[:NEAR {distance_km}]->(:Heritage)``。

        规则由 ``iter_near_pairs`` 确定性给出（阈值/方向/取整固定）；只
        MERGE/SET，不删除任何关系——过期邻近对的清理见显式对账命令
        ``sync_heritage_graph --reconcile-near``（只清导入管理的边）。
        NEAR 是可选派生索引：nearby 工具用 Haversine 现算距离，不消费 NEAR。
        """
        written = 0
        for pair in iter_near_pairs(heritage_rows):
            if self._write(
                "MATCH (a:Heritage {id: $from_id}) "
                "MATCH (b:Heritage {id: $to_id}) "
                "MERGE (a)-[r:NEAR]->(b) "
                f"SET r.distance_km = $distance_km, r.source = '{AUDIT_SOURCE}', "
                f"r.managed_by = coalesce(r.managed_by, '{MANAGED_BY}'), "
                "r.certainty = 'derived', r.updated_at = datetime()",
                from_id=pair.from_id, to_id=pair.to_id, distance_km=pair.distance_km,
            ):
                written += 1
        return written

    def _region(self, name: str, province="陕西省", city="", level="", latitude=None, longitude=None):
        return self._node("Region", "name", name, province=province, city=city, level=level,
                          latitude=latitude, longitude=longitude)

    def sync_inheritors(self, heritage_rows) -> dict[str, int]:
        """Upsert parsed inheritors and their heritage/teacher relations only."""
        people_by_heritage = {
            int(row["id"]): parse_inheritors(row.get("inheritors") or "")
            for row in heritage_rows
        }
        return self.upsert_inheritor_people(people_by_heritage)

    def upsert_inheritor_people(self, people_by_heritage) -> dict[str, int]:
        """Upsert reviewed structured inheritor records and their relations."""
        self._failures = []
        nodes = relations = teachers = 0
        for raw_heritage_id, people in people_by_heritage.items():
            heritage_id = int(raw_heritage_id)
            for item in people:
                name = item.get("name", "").strip()
                if not name:
                    continue
                if not self._node(
                    "Inheritor", "name", name,
                    level=item.get("level", ""),
                    birth_year=item.get("birth_year"),
                    death_year=item.get("death_year"),
                    status=item.get("status", ""),
                    gender=item.get("gender", ""),
                    generation=item.get("generation"),
                    bio=item.get("bio", ""),
                ):
                    continue
                nodes += 1
                if self._relation("Heritage", "id", heritage_id,
                                  "HAS_INHERITOR", "Inheritor", "name", name):
                    relations += 1
                teacher = item.get("teacher")
                if teacher and teacher != name:
                    self._ensure_teacher(teacher)
                    if self._relation("Inheritor", "name", name,
                                      "STUDIED_UNDER", "Inheritor", "name", teacher):
                        teachers += 1
        return {"inheritor_nodes": nodes, "has_inheritor_relations": relations,
                "studied_under_relations": teachers,
                "failed_operations": len(self._failures)}

    def sync_verified_dynasties(self, verified_origins) -> dict[str, int]:
        """Write ``ORIGINATED_IN`` only from reviewed records — never raw text matches.

        每条记录必须携带 ``heritage_id/dynasty/source/verified_at`` 且
        ``certainty='verified'``；裸朝代名列表（旧 ``{id: [names]}`` 形态）
        一律拒绝。接受按 heritage_id 分组的注册表形态 ``{id: [record, ...]}``。
        """
        self._failures = []
        records = self._normalize_verified_origins(verified_origins)
        nodes = relations = 0
        seen: set[tuple[int, str]] = set()
        for record in records:
            name = record["dynasty"]
            info = DYNASTY_TABLE.get(name)
            if info is None:
                raise ValueError(f"审核记录包含未知朝代：{name}")
            key = (record["heritage_id"], name)
            if key in seen:
                continue
            seen.add(key)
            start, end, capital = info
            if self._node("Dynasty", "name", name, certainty="derived",
                          start_year=start, end_year=end, capital=capital or ""):
                nodes += 1
            if self._write_single(
                "MATCH (h:Heritage {id: $heritage_id}) "
                "MATCH (d:Dynasty {name: $dynasty}) "
                "MERGE (h)-[r:ORIGINATED_IN]->(d) "
                "SET r.source = $origin_source, r.verified_at = $verified_at, "
                "r.certainty = 'verified', "
                f"r.managed_by = coalesce(r.managed_by, '{MANAGED_BY}'), "
                "r.updated_at = datetime() "
                "RETURN elementId(r) AS relation_id",
                result_key="relation_id",
                heritage_id=record["heritage_id"], dynasty=name,
                origin_source=record["source"], verified_at=record["verified_at"],
            ):
                relations += 1
        return {"dynasty_nodes": nodes, "originated_in_relations": relations,
                "failed_operations": len(self._failures)}

    def _normalize_verified_origins(self, verified_origins) -> list[dict]:
        if isinstance(verified_origins, Mapping):
            items = [record for group in verified_origins.values() for record in group]
        else:
            items = list(verified_origins)
        records = []
        for record in items:
            if not isinstance(record, Mapping) or any(key not in record for key in REQUIRED_ORIGIN_KEYS):
                raise ValueError(
                    "ORIGINATED_IN 只接受含 heritage_id/dynasty/source/verified_at/certainty "
                    "的审核记录；裸朝代名列表已停用（文本命中只能是 mention_only）")
            if record["certainty"] != "verified":
                raise ValueError("只有 certainty='verified' 的审核记录才能写入 ORIGINATED_IN")
            heritage_id = record["heritage_id"]
            if isinstance(heritage_id, bool) or not isinstance(heritage_id, int) or heritage_id <= 0:
                raise ValueError("审核记录的 heritage_id 必须是正整数")
            for field in ("dynasty", "source", "verified_at"):
                value = record[field]
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(f"审核记录的 {field} 必须是非空字符串")
            records.append({
                "heritage_id": heritage_id,
                "dynasty": record["dynasty"].strip(),
                "source": record["source"].strip(),
                "verified_at": record["verified_at"].strip(),
            })
        return records

    def sync(self, heritage_rows) -> GraphSyncSummary:
        rows = tuple(heritage_rows)
        if not rows:
            return GraphSyncSummary(0, 0, (), 0, 0, 0, 0, 0, 0, 0, 0)
        self._failures = []
        categories = {row.get("category") for row in rows if row.get("category")}
        regions = {row.get("region") for row in rows if row.get("region")}
        levels = {row.get("level") for row in rows if row.get("level")}
        batches = {row.get("batch") for row in rows if row.get("batch")}
        for value in categories:
            self._node("Category", "name", value, description="")
        for value in regions:
            self._region(value, province="陕西", city="", level="地级市")
        for value in levels:
            self._node("Level", "name", value, priority=0)
        for value in batches:
            self._node("Batch", "name", value, year=None)

        for name, (start, end, capital) in DYNASTY_TABLE.items():
            self._node("Dynasty", "name", name, start_year=start, end_year=end, capital=capital or "")

        # Preserve the legacy region tree semantics using only non-destructive MERGE.
        self._region("陕西省", province="陕西省", level="省", latitude=34.2658, longitude=108.9541)
        for city, districts in REGION_TREE.items():
            self._region(city, province="陕西省", level="地级市")
            self._relation("Region", "name", city, "PART_OF", "Region", "name", "陕西省")
            for district in districts:
                self._region(district, province="陕西省", city=city, level="区县")
                self._relation("Region", "name", district, "PART_OF", "Region", "name", city)

        failed_ids, written, inheritor_nodes, inheritor_relations = [], 0, 0, 0
        mentions = 0
        for row in rows:
            hid = int(row["id"])
            props = {name: row.get(name) for name in SYNCED_FIELDS}
            ok = self._write(
                "MERGE (h:Heritage {id: $id}) SET "
                "h.name=$name, h.pinyin_name=$pinyin_name, h.level=$level, h.category=$category, "
                "h.region=$region, h.batch=$batch, h.description=$description, h.history=$history, "
                "h.features=$features, h.value=$value, h.status=$status, "
                "h.protection_measures=$protection_measures, h.inheritors=$inheritors, "
                "h.related_works=$related_works, h.latitude=$latitude, h.longitude=$longitude, "
                "h.main_image_url=$main_image_url, h.gallery_image_urls=$gallery_image_urls, "
                "h.updated_at=datetime(), "
                f"h.source = coalesce(h.source, '{AUDIT_SOURCE}'), "
                f"h.managed_by = coalesce(h.managed_by, '{MANAGED_BY}'), "
                "h.certainty = coalesce(h.certainty, 'derived'), "
                # 项目重新出现在源行即恢复在架（下架标记由对账命令显式落账）。
                "h.delisted = false, h.delisted_at = null",
                id=hid, **props,
            )
            if not ok:
                failed_ids.append(hid)
                continue
            written += 1
            links = (
                ("Category", "BELONGS_TO", row.get("category")),
                ("Region", "LOCATED_AT", row.get("region")),
                ("Level", "HAS_LEVEL", row.get("level")),
                ("Batch", "IN_BATCH", row.get("batch")),
            )
            row_failed = False
            for label, relation, target in links:
                if target and not self._relation("Heritage", "id", hid, relation, label, "name", target):
                    row_failed = True
            name, lat, lon = row.get("name"), row.get("latitude"), row.get("longitude")
            if name and lat is not None and lon is not None:
                if self._node("Location", "name", name, latitude=lat, longitude=lon,
                              type="heritage", region=row.get("region") or ""):
                    if not self._relation("Heritage", "id", hid, "AT_LOCATION", "Location", "name", name):
                        row_failed = True
                else:
                    row_failed = True
            text = f"{row.get('description') or ''} {row.get('history') or ''}"
            for district, city in DISTRICT_TO_CITY.items():
                if district in text:
                    if not self._region(district, province="陕西省", city=city, level="区县") or not self._relation(
                        "Heritage", "id", hid, "LOCATED_AT", "Region", "name", district
                    ):
                        row_failed = True
            # 文本词面命中只记为"提及"（mention_only），绝不冒充起源：
            # ORIGINATED_IN 必须来自显式审核记录（sync_verified_dynasties）。
            for dynasty in sorted(match_dynasties(row.get("history") or "")):
                if self._relation("Heritage", "id", hid, "MENTIONS_DYNASTY",
                                  "Dynasty", "name", dynasty):
                    mentions += 1
                else:
                    row_failed = True
            for item in parse_inheritors(row.get("inheritors") or ""):
                if not self._node("Inheritor", "name", item["name"], level=item["level"],
                                  birth_year=item["birth_year"], death_year=item["death_year"],
                                  status=item["status"], gender=item["gender"], generation=item["generation"], bio=item["bio"]):
                    row_failed = True
                    continue
                inheritor_nodes += 1
                if self._relation("Heritage", "id", hid, "HAS_INHERITOR", "Inheritor", "name", item["name"]):
                    inheritor_relations += 1
                else:
                    row_failed = True
                teacher = item.get("teacher")
                if teacher:
                    self._ensure_teacher(teacher)
                    if not self._relation("Inheritor", "name", item["name"], "STUDIED_UNDER", "Inheritor", "name", teacher):
                        row_failed = True
            if row_failed:
                failed_ids.append(hid)

        near_relations = self.sync_near_relations(rows)
        return GraphSyncSummary(
            source_rows=len(rows), heritage_nodes_written=written,
            failed_heritage_ids=tuple(sorted(set(failed_ids))), categories=len(categories),
            regions=len(regions), levels=len(levels), batches=len(batches),
            dynasty_nodes=len(DYNASTY_TABLE),
            # 文本命中不再产生起源关系；起源只能经审核注册表写入。
            originated_in_relations=0,
            inheritor_nodes=inheritor_nodes, inheritor_relations=inheritor_relations,
            failed_operations=tuple(self._failures), near_relations=near_relations,
            mentions_relations=mentions,
        )
