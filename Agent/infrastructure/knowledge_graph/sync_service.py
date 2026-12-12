"""Explicit graph maintenance: upsert public facts and reconcile current scalar links.

Normal sync preserves existing links. Reconciliation is a separate operator action;
it only removes contradicted import-owned/legacy category, level and batch links.
"""

from __future__ import annotations

import re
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
    """Maintain imported graph facts; explicit reconciliation only touches current scalar links."""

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
                      AND all(key IN keys(r) WHERE key IN ['updated_at', 'managed_by'])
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
                      AND all(key IN keys(r) WHERE key IN ['updated_at', 'managed_by'])
                    DELETE r RETURN count(*) AS removed
                """, changes=selected).single()
                count = int(result["removed"]) if result else 0
                if count != len(selected):
                    raise ValueError("图谱关系已变化，请重新预览")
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

    def _node(self, label: str, key: str, value, **properties) -> bool:
        if not value:
            return False
        safe_properties = {name: item for name, item in properties.items()}
        assignments = ", ".join(f"n.{name} = ${name}" for name in safe_properties)
        suffix = f", {assignments}" if assignments else ""
        return self._write(
            f"MERGE (n:{label} {{{key}: $identity}}) SET n.updated_at = datetime(){suffix}",
            identity=value, **safe_properties,
        )

    def _relation(self, from_label: str, from_key: str, from_value, relation: str,
                  to_label: str, to_key: str, to_value) -> bool:
        owner = (", r.managed_by = coalesce(r.managed_by, 'heritage_import')"
                 if from_label == "Heritage" and relation in {"BELONGS_TO", "HAS_LEVEL", "IN_BATCH"} else "")
        return self._write(
            f"MATCH (a:{from_label} {{{from_key}: $from_value}}) "
            f"MATCH (b:{to_label} {{{to_key}: $to_value}}) "
            f"MERGE (a)-[r:{relation}]->(b) SET r.updated_at = datetime(){owner}",
            from_value=from_value, to_value=to_value,
        )

    def _ensure_teacher(self, name: str) -> bool:
        # A name-only reference must not overwrite a previously imported biography.
        return self._write(
            "MERGE (n:Inheritor {name: $name}) ON CREATE SET n.updated_at = datetime()",
            name=name,
        )

    def sync_near_relations(self, heritage_rows) -> int:
        """upsert ``(:Heritage)-[:NEAR {distance_km}]->(:Heritage)``。

        规则由 ``iter_near_pairs`` 确定性给出（阈值/方向/取整固定）；只
        MERGE/SET，不删除任何关系——过期邻近对的清理见显式运维命令
        ``Agent.scripts.prune_graph_stale_near_relations``。
        """
        written = 0
        for pair in iter_near_pairs(heritage_rows):
            if self._write(
                "MATCH (a:Heritage {id: $from_id}) "
                "MATCH (b:Heritage {id: $to_id}) "
                "MERGE (a)-[r:NEAR]->(b) "
                "SET r.distance_km = $distance_km, r.updated_at = datetime()",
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

    def sync_verified_dynasties(self, heritage_matches) -> dict[str, int]:
        """Upsert only reviewed Heritage→Dynasty matches from an operator review."""
        self._failures = []
        nodes = relations = 0
        for heritage_id, names in heritage_matches.items():
            for name in sorted(set(names)):
                info = DYNASTY_TABLE.get(name)
                if info is None:
                    continue
                start, end, capital = info
                if self._node("Dynasty", "name", name, start_year=start,
                              end_year=end, capital=capital or ""):
                    nodes += 1
                    if self._relation("Heritage", "id", int(heritage_id),
                                      "ORIGINATED_IN", "Dynasty", "name", name):
                        relations += 1
        return {"dynasty_nodes": nodes, "originated_in_relations": relations,
                "failed_operations": len(self._failures)}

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

        failed_ids, written, dynasty_relations, inheritor_nodes, inheritor_relations = [], 0, 0, 0, 0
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
                "h.updated_at=datetime()",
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
            for dynasty in match_dynasties(row.get("history") or ""):
                if self._relation("Heritage", "id", hid, "ORIGINATED_IN", "Dynasty", "name", dynasty):
                    dynasty_relations += 1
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
            dynasty_nodes=len(DYNASTY_TABLE), originated_in_relations=dynasty_relations,
            inheritor_nodes=inheritor_nodes, inheritor_relations=inheritor_relations,
            failed_operations=tuple(self._failures), near_relations=near_relations,
        )
