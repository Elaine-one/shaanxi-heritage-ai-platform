# -*- coding: utf-8 -*-
"""简化融合版报告核心：服务端行程事实 + 模型完整解说 + 模板渲染。

边界：
- 这里只处理**报告内容**：把不可变工作稿渲染成页面事实，解析模型写好的
  Markdown 解说，按现有三态语义判定 assessment，再交给 ``MySqlReportStore``
  发布。保存/版本/来源绑定仍由现有 ReportOperation 与 Artifact 负责。
- 不引入 ReportNotes、逐句证据 JSON、独立审阅或新的状态机。
- 本模块不再承载展示层；HTML/CSS 由 ``professional_report`` 与
  ``magazine_report`` 按报告目标 style 渲染。
"""
from __future__ import annotations

import html as html_lib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date

import markdown

from Agent.domain.itinerary.activity_plan import (
    REQUIRED_ROUTE_MEASUREMENT_MODES,
    ActivityPlan,
    day_display_title,
    departure_findings,
    delivery_gap_fields,
    expected_trip_nights,
    implicit_moves_with_scope,
    lodging_coverage,
)
from Agent.domain.itinerary.opening_hours import opening_conflict, parse_opening_hours
from Agent.domain.itinerary.route_timing import (
    date_in_evidence, route_schedule_issues, schedule_evidence_issues,
)
from Agent.domain.research.usability import (
    coarse_route_endpoint, record_evidence_text, route_endpoint_compatible, route_evidence_purpose,
    route_query_endpoints,
)

from Agent.domain.itinerary.return_facts import derive_return_fact
from Agent.domain.plan_artifacts.report_operation import ReportGoal
from Agent.domain.research.fact_credibility import (
    UNVERIFIED_PROTECTION_PLACEHOLDER,
    sanitize_heritage_payload,
    sanitize_heritage_record,
    sanitize_heritage_text,
)
from Agent.orchestration.place_scope import place_scope_from_records

_KIND_CN = {"transport": "交通", "dining": "餐饮", "heritage": "非遗体验",
            "poi": "地点", "rest": "休息", "optional": "可选", "lodging": "住宿"}
_ASSESSMENT_LABELS = {
    "complete": "行程攻略 · 内容已保存",
    "partial": "预览 · 部分安排待补齐",
    "needs_decision": "预览 · 需要先确认",
}


def assessment_label(assessment: str, purpose: str | None = None) -> str:
    """状态标签同时表达用途（意向/出行）与保存完整性，避免互相矛盾。

    draft 永远是“意向预览”（完整也不叫最终攻略）；executable 仅在
    complete 时叫“最终攻略”，partial/needs_decision 仍是待补齐/待确认。
    """
    assessment = str(assessment or "")
    if assessment not in {"complete", "partial", "needs_decision"}:
        return _ASSESSMENT_LABELS.get(assessment, assessment)
    if purpose == "draft":
        prefix = "意向预览"
    elif purpose == "executable":
        prefix = "最终攻略" if assessment == "complete" else "出行攻略"
    else:
        prefix = "行程攻略" if assessment == "complete" else "预览"
    suffix = {"complete": "内容已保存",
              "partial": "部分安排待补齐",
              "needs_decision": "需要先确认"}[assessment]
    return f"{prefix} · {suffix}"
_MARKDOWN_EXTENSIONS = ["tables", "fenced_code", "sane_lists"]
_UNSAFE_URL = re.compile(r"""(href|src)\s*=\s*(["'])\s*(?:javascript|data|vbscript):[^"']*\2""",
                         re.IGNORECASE)
_IMG_TAG = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
#: 演出/剧场类活动：场馆营业时间不是演出场次；只有查到指定日期的
#: 具体场次时间时才取消“建议时间”标记。
_PERFORMANCE_HINT = re.compile(
    r"(演出|剧场|剧院|戏楼|戏台|皮影戏|看戏|听戏|秦腔|戏曲|说书|腰鼓|展演|表演|民歌|秧歌)")
_EXHIBITION_HINT = re.compile(
    r"(博物馆|纪念馆|美术馆|展览馆|文化馆|文物馆|陈列馆|非遗馆|民俗馆|展馆|展陈)")
_CLOCK = r"(?<![\d–—~至-])([01]?\d|2[0-3])[:：]([0-5]\d)(?![\d–—~至-])"
_PERFORMANCE_TIME = re.compile(
    rf"(?:演出场次|演出时间|开演时间|场次|开演|演出安排)[:：为]?{_CLOCK}"
    rf"|{_CLOCK}(?:正式|准时)?(?:开演|演出|场次)")
_WORKSHOP_TIME = re.compile(
    rf"(?:体验课|手作课|开课|体验时间|体验场次)[:：为]?{_CLOCK}"
    rf"|{_CLOCK}(?:开始)?(?:开课|体验课|手作课)")
#: 走强演出线索（区别于展馆叙述里的“听戏/腰鼓展陈”）。
_STRONG_PERFORMANCE_HINT = re.compile(
    r"(剧场|剧院|演出|戏楼|戏台|表演|展演|说书|民歌|秧歌)")
#: 闭馆/停演必须有明确措辞且与计划日期或场馆名同段，不得凭猜测推断。
_CLOSED_OR_STOPPED_HINT = re.compile(r"(停演|无演出|闭馆|不开放|暂停(?:演出|开放|营业|接待)|休馆)")
#: 周期性闭馆表述（“每周一闭馆”“周一、周二闭馆/法定节假日除外”）只有与
#: 计划日期星期匹配时才算当天停业；否则“每周一闭馆”会被误当周二也闭馆。
_PERIODIC_CLOSED_WORD = re.compile(r"(?:闭馆|休馆|停演|不开放|暂停开放|休息)")
_PERIODIC_WEEKDAY = re.compile(r"(?:每周|每星期|周|星期)([一二三四五六日天])")
_WEEKDAY_NAMES = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


_WEEKDAY_NUMBER = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4,
                   "六": 5, "日": 6, "天": 6}


def _periodic_clause_views(segment: str) -> list[str]:
    """括号内容与主句分别解析，避免去掉括号时切断“周一至周三”或“每周一”的上下文。"""
    text = str(segment or "")
    inner = re.findall(r"[（(]([^（）()]*)[）)]", text)
    outer = re.sub(r"[（(][^（）()]*[）)]", "", text)
    return [outer, *inner]


def _periodic_closed_weekdays(segment: str) -> set[str]:
    """从闭馆子句提取周期停业日；支持顿号/及/至范围，括号内外分别判断。"""
    days: set[str] = set()
    for view in _periodic_clause_views(segment):
        for clause in re.split(r"[，。；;,\n]", view):
            if not _PERIODIC_CLOSED_WORD.search(clause):
                continue
            for closure in _PERIODIC_CLOSED_WORD.finditer(clause):
                prefix = clause[:closure.start()]
                open_marks = [(prefix.rfind(token), token) for token in
                              ("开放", "营业", "接待", "开馆", "正常")
                              if prefix.rfind(token) >= 0]
                if open_marks:
                    cut, token = max(open_marks)
                    prefix = prefix[cut + len(token):]
                tokens = list(_PERIODIC_WEEKDAY.finditer(prefix))
                for index, match in enumerate(tokens):
                    start = _WEEKDAY_NUMBER[match.group(1)]
                    if index + 1 < len(tokens):
                        next_match = tokens[index + 1]
                        between = prefix[match.end():next_match.start()]
                        if re.search(r"[至到]", between):
                            end = _WEEKDAY_NUMBER[next_match.group(1)]
                            span = (range(start, end + 1) if start <= end
                                    else list(range(start, 7)) + list(range(0, end + 1)))
                            for value in span:
                                days.add(_WEEKDAY_NAMES[value])
                            continue
                    days.add(_WEEKDAY_NAMES[start])
    return days
_RESERVATION_HINT = re.compile(r"(?<!无)(?:需|须|需要|必须)(?:提前|实名|线上|电话|网上)*预约|预约制")
_BOOKING_BLOCKED = re.compile(r"已满|约满|售罄|满员|仅限团队|不接待散客|停止报名|名额已尽")
_HANDS_ON_HINT = re.compile(r"(亲手|手作|手工|制作|体验课|工坊|研习|体验|动手)")
_SYNTHETIC_RUN_IDS = {"seed", "fixture", "synthetic", "test"}
#: 只有这两类活动有 provider 路线测量契约（单一来源在 domain）；步行/骑行/
#: 铁路/航班没有可绑定的路线工具，缺路线记录只是工作稿已声明的 advisory。
_ROUTE_WARNING_TEXT = {
    "route_record_wrong_tool": "所引用的记录不是路线测量，未计入路线统计；出发前用导航确认即可。",
    "route_endpoint_too_coarse": "路线仅定位到行政区域，具体地点间的耗时与距离待核实。",
    "route_record_direction_mismatch": "路线记录的起终点与行程不一致，未计入路线统计；出发前用导航确认即可。",
    "route_record_mode_mismatch": "路线记录的交通方式与当前安排不一致，未计入路线统计；出发前用导航确认即可。",
    "route_record_unavailable": "路线查询当时没有可用结果，未计入路线统计；出发前用导航确认即可。",
    "route_measurement_missing": "路线记录缺少距离和耗时，未计入路线统计；出发前用导航确认即可。",
    "route_distance_missing": "路线记录缺少距离和耗时，未计入路线统计；出发前用导航确认即可。",
}
_ROUTE_ADVISORY_TEXT = {
    "rail_schedule_unverified": "铁路车次与时长以 12306 为准；未计入路线里程与耗时统计",
    "route_record_missing": "路线尚未测量（未计入路线统计）；出发前用导航确认",
    "schedule_times_only": "班次时刻来自结构化班次证据，未计入路线里程与耗时统计",
    "schedule_evidence_invalid": "班次证据与行程日期或来源不符，未计入路线统计；请按资料核实后再出行",
}


def _record_provenance(record: dict) -> str:
    """研究记录来源：真实 provider / 测试构造 / 未核实来源。

    研究仓库只持久化实际工具调用，但验收夹具会以 ``run_id=seed`` 直接
    注入。普通 run_id 本身不能证明 Provider 调用；只有上游用执行事件
    成功核验过的记录才带 ``provider_verified=True``。缺少这个标记时一律
    当作未核实，不能按真实地图核验计入报告。
    """
    if record.get("synthetic") is True:
        return "synthetic_fixture"
    run_id = str(record.get("run_id") or "").strip().lower()
    if run_id in _SYNTHETIC_RUN_IDS:
        return "synthetic_fixture"
    if record.get("provider_verified") is True:
        return "provider"
    if record.get("provider_verified") is False or run_id:
        return "unverified_source"
    return "unknown"


@dataclass(frozen=True)
class ReportSections:
    overview: str
    day_notes: dict[int, str]
    budget: str = ""
    lodging: str = ""
    checklist: str = ""
    uncertain: str = ""
    practical: str = ""


_COMMENTARY_FIELDS = ("overview", "lodging", "budget", "practical", "checklist", "uncertain")


def commentary_snapshot(sections: ReportSections) -> dict[str, str]:
    """保留经解析的模型输入，不从最终 HTML 反推正文或复制时间表。"""
    return {**{field: getattr(sections, field) for field in _COMMENTARY_FIELDS},
            **{f"day:{day}": note for day, note in sections.day_notes.items()}}


def edit_commentary(source: Mapping, scope, edits, *, required_days: int) -> ReportSections:
    """精确编辑同一版本的指定章节。章节内容不重新解析成其他章节。"""
    values = dict(source)
    days = range(1, required_days + 1)
    if (set(values) != set(_COMMENTARY_FIELDS) | {f"day:{i}" for i in days}
            or not all(isinstance(v, str) for v in values.values())):
        raise ValueError("旧版缺少完整章节，不能局部修改")
    changed = set()
    for edit in edits:
        key = edit.get("section")
        if key not in scope or key not in values:
            raise ValueError("编辑目标不在本次指定章节内")
        text = edit.get("text")
        if not isinstance(text, str):
            raise ValueError("编辑必须提供 text")
        before = values[key]
        if "find" in edit:
            target = edit["find"]
            if (not isinstance(target, str) or not target.strip()
                    or before.find(target) < 0 or before.find(target) != before.rfind(target)):
                raise ValueError("find 须在目标章节中恰好出现一次，请带上相邻原文再试")
            after = before.replace(target, text, 1)
        else:
            if not text.strip():
                raise ValueError("追加文字不能为空")
            after = (before + "\n\n" if before else "") + text.strip()
        if not after.strip() or after == before:
            raise ValueError("编辑未产生有效变更或清空了章节")
        values[key] = after
        changed.add(key)
    if changed != set(scope) - {"title"}:
        raise ValueError("请一次提交所有指定章节的修改")
    if sum(map(len, values.values())) > 60000:
        raise ValueError("合并后的攻略解说超过 60000 字")
    return ReportSections(day_notes={i: values[f"day:{i}"] for i in days},
                          **{key: values[key] for key in _COMMENTARY_FIELDS})


def _minutes(value: str | None) -> int | None:
    if not value:
        return None
    match = re.match(r"^(\d{1,2}):(\d{2})$", str(value).strip())
    return int(match.group(1)) * 60 + int(match.group(2)) if match else None


def _hhmm(value: int | None) -> str:
    return f"{value // 60:02d}:{value % 60:02d}" if value is not None else "灵活"


def _record_map(research_records) -> dict:
    return {record.get("record_id"): record for record in (research_records or ())
            if isinstance(record, dict) and record.get("record_id")}


def _record_source(record: dict) -> str:
    return str(record.get("source") or record.get("tool_name") or "")


def _record_query(record: dict) -> dict:
    value = (record or {}).get("query")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return {}
    return value if isinstance(value, dict) else {}


def _record_payload(record: dict) -> dict:
    value = (record or {}).get("result")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return {}
    if isinstance(value, dict) and isinstance(value.get("result"), dict):
        return value["result"]
    return value if isinstance(value, dict) else {}


_HOTEL_PLACE_HINT = re.compile(r"(住宿服务|酒店|宾馆|旅馆|民宿|客栈|青年旅舍|招待所|旅店)")


def _hotel_place_keys(records: Mapping) -> frozenset:
    """从地图详情/检索证据识别酒店类 POI；无证据不把任意地点名当酒店。"""
    keys = set()
    for record in (records or {}).values():
        if _record_source(record) not in {"amap_maps_search_detail", "amap_maps_text_search"}:
            continue
        payload = _record_payload(record)
        rows = payload.get("pois") if isinstance(payload, Mapping) else None
        if not isinstance(rows, list):
            rows = [payload]
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            type_text = " ".join(str(row.get(key) or "")
                                 for key in ("type", "typecode", "category"))
            typecode = str(row.get("typecode") or "")
            if not (_HOTEL_PLACE_HINT.search(type_text) or typecode.startswith("1001")):
                continue
            for key in ("id", "name"):
                value = str(row.get(key) or "").strip()
                if value:
                    keys.add(value)
    return frozenset(keys)


_HERITAGE_FIELD_LABELS = {"level": "级别", "category": "类别",
                          "region": "地区", "batch": "批次",
                          "protection_unit": "保护单位"}
_GRAPH_HERITAGE_NOTE_FIELDS = (
    ("introduction", "项目简介"),
    ("history", "历史渊源"),
    ("features", "艺术与技艺特色"),
    ("value", "文化价值"),
    ("protection", "保护与传承"),
    ("inheritors", "代表性传承人"),
    ("transmission_status", "存续状况"),
    ("related_works", "代表作品"),
)
_HERITAGE_NOTE_PRIORITY = (
    "项目简介", "历史渊源", "艺术与技艺特色", "基本内容与特征", "文化价值",
    "保护与传承", "存续状况", "代表性传承人", "代表作品", "保护单位",
)


def _normalized_note_text(text: str) -> str:
    value = re.sub(r"\s+", "", str(text or ""))
    # 同一正文在不同字段以不同上限截断时末尾省略号不同；比较前去掉尾省略号，
    # 使“基本内容与特征”这类近似/前缀摘录能按正文归并。
    return re.sub(r"(?:…|⋯|\.{3,}|。{2,})+$", "", value)


def _dedupe_heritage_notes(notes) -> list[dict]:
    """跨标签按规范化正文去重：完全相同或互为前缀（同一正文在不同来源
    以不同上限截断）只保留信息量更长的一条，避免“艺术与技艺特色”与
    “基本内容与特征”双份近似内容。"""
    kept: list[dict] = []
    for note in notes:
        if not isinstance(note, Mapping):
            continue
        text = str(note.get("text") or "").strip()
        label = str(note.get("label") or "").strip()
        if not text:
            continue
        key = _normalized_note_text(text)
        duplicate = None
        for index, row in enumerate(kept):
            existing = _normalized_note_text(str(row.get("text") or ""))
            comparable_prefix = min(len(key), len(existing)) >= 12
            if existing and (key == existing
                             or (comparable_prefix and (
                                 key.startswith(existing)
                                 or existing.startswith(key)))):
                duplicate = index
                break
        if duplicate is None:
            kept.append({"label": label, "text": text})
        elif len(key) > len(_normalized_note_text(str(kept[duplicate].get("text") or ""))):
            kept[duplicate] = {"label": label, "text": text}
    return kept


def _ordered_heritage_notes(notes, limit: int = 6) -> list[dict]:
    """按阅读价值排序、跨标签去重并限量，避免报告卡片过长影响分页。"""
    rows = [note for note in (notes or ()) if isinstance(note, Mapping)]
    rank = {label: index for index, label in enumerate(_HERITAGE_NOTE_PRIORITY)}
    rows.sort(key=lambda note: rank.get(str(note.get("label") or ""), len(rank)))
    deduped = _dedupe_heritage_notes(rows)
    return [{"label": str(note.get("label") or ""),
             "text": str(note.get("text") or "")} for note in deduped[:limit]]


#: 摘录的“完整保留”上限：文本不超过这个长度时不截断，避免为省几十
#: 字丢掉一条完整资料；超过才按 limit 窗口收敛。
_EXCERPT_FULL_LIMIT = 220
#: 英文词/URL/数字等不可分割连续段（用于避免把省略号加在半个词后）。
_ASCII_RUN_CHARS = r"A-Za-z0-9._~/?:#&=+%$@!\-,()\[\]"
_ASCII_TAIL_RUN = re.compile(rf"[{_ASCII_RUN_CHARS}]+$")
_ASCII_RUN_CHAR = re.compile(rf"[{_ASCII_RUN_CHARS}]")
#: 截断点不得落在未闭合的括号/书名号/引号结构内。
_BRACKET_CLOSE = {"(": ")", "（": "）", "【": "】", "《": "》",
                  "“": "”", "「": "」", "『": "』"}


def _balanced_prefix_end(window: str) -> int:
    """最后一个所有已开括号/引号全部闭合的前缀长度；未闭合则返回该位置。"""
    pending: list[str] = []
    last_balanced = 0
    for index, char in enumerate(window):
        if char in _BRACKET_CLOSE:
            pending.append(_BRACKET_CLOSE[char])
        elif pending and char == pending[-1]:
            pending.pop()
            if not pending:
                last_balanced = index + 1
    return len(window) if not pending else last_balanced


_TERMINAL_SENTENCE_MARKS = "。；！？!?;"


def _last_sentence_boundary(window: str) -> int:
    """最后一个句读边界；排除数字后的点号（列表序数「3.」「5.」/小数）。"""
    boundary = -1
    for index, char in enumerate(window):
        if char in _TERMINAL_SENTENCE_MARKS:
            boundary = index
        elif char == ".":
            if index > 0 and window[index - 1].isdigit():
                continue
            boundary = index
    return boundary


def _tidy_short_truncated_tail(cleaned: str) -> str:
    """原始字段被上游截断时，避免以半句/半个词结尾。

    只处理未以句末/省略号结束且长度足以判断的文本：优先退到最后完整句，
    否则加省略号表明截断；短词与完整句子不改动。
    """
    if not cleaned or cleaned[-1] in "。！？；!?;…」』）”’":
        return cleaned
    last_end = max(cleaned.rfind(mark) for mark in _TERMINAL_SENTENCE_MARKS)
    if last_end >= 0:
        # 已有完整句、末尾拖着被上游截断的半句：退到最后的完整句。
        if len(cleaned) >= 24 and last_end >= int(len(cleaned) * 0.6):
            return cleaned[:last_end + 1]
    if len(cleaned) >= 60:
        return cleaned.rstrip() + "…"
    return cleaned


def _smart_excerpt(text, limit: int = 140) -> str:
    """按句读边界收敛摘录，避免在词句中间截断；只有确实截断才加省略号。

    无标点时按空格/英文词边界回退，绝不把「…」加在半个英文词、半个 URL
    或未闭合括号结构后；文本可完整放进 ``_EXCERPT_FULL_LIMIT`` 时直接
    完整保留。窗口内不存在完全平衡的安全边界（整段超长 URL、从头未闭合
    的引号等）时输出也必须有界：退化为窗口内最后的句读/空格边界，其次
    退到越过边界的 ASCII 连续段之前，都没有时按 limit 硬截，绝不返回
    远超 limit 的全文。
    """
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(cleaned) <= _EXCERPT_FULL_LIMIT:
        return _tidy_short_truncated_tail(cleaned)
    if len(cleaned) <= limit:
        return cleaned
    window = cleaned[:limit]
    run = _ASCII_TAIL_RUN.search(window)
    # 连续段（英文词/URL/数字）越过窗口边界时，窗口内任何更晚的截点
    # （包括 URL 里的点号）都会切出半个词/半个 URL：只允许在段首之前
    # 截断；段前没有安全边界时退到段首（见下方退化路径）。
    run_overflows = bool(run) and bool(
        _ASCII_RUN_CHAR.match(cleaned[limit:limit + 1] or ""))
    max_cut = run.start() if run_overflows else limit

    def safe(segment: str) -> bool:
        return bool(segment) and _balanced_prefix_end(segment) == len(segment)

    def not_ordinal_cut(segment: str) -> bool:
        # 不在“3.”“5.”等列表序数后截断，避免出现孤立编号加省略号。
        return not re.search(r"(?:^|[。；;:：\s])\d+\.$", segment)

    def allowed(cut: int) -> bool:
        if run is None:
            return True
        return cut <= run.start() or (cut == limit and not run_overflows)

    candidates = []
    boundary = _last_sentence_boundary(window)
    if boundary >= int(limit * 0.45):
        candidates.append(boundary + 1)
    for mark_group in ("，,、", " "):
        position = max(window.rfind(mark) for mark in mark_group)
        if position >= int(limit * 0.45):
            # 列表序数后的空格/逗号不是句读边界。
            if not re.search(r"\d+\.$", window[:position]):
                candidates.append(position)
    ordered = sorted({value for value in candidates
                      if 0 < value <= max_cut and allowed(value)}, reverse=True)
    for cut in ordered:
        segment = window[:cut].rstrip()
        if safe(segment) and not_ordinal_cut(segment):
            return segment + "…"
    cut = _balanced_prefix_end(window)
    if not allowed(cut):
        cut = run.start() if run else 0
    if cut >= int(limit * 0.3):
        segment = window[:cut].rstrip()
        if segment and not_ordinal_cut(segment):
            return segment + "…"
    # 退化路径：窗口内不存在完全平衡的安全边界（如整段超长 URL、从头
    # 未闭合的引号）。输出必须是有界的，不返回远超 limit 的全文：先回
    # 退到窗口内最后的句读/空格边界（即使整体仍处于未闭合引号内，也不
    # 在词句中间截断）；再退到越过边界的 ASCII 连续段之前；连这些都没
    # 有时按 limit 硬截——这是唯一可能落在半个 URL 之后的兜底，用来
    # 换取输出有界。
    for cut in ordered:
        segment = window[:cut].rstrip()
        if segment and not_ordinal_cut(segment):
            return segment + "…"
    if run is not None and run_overflows and run.start() > 0:
        return window[:run.start()].rstrip() + "…"
    return window.rstrip() + "…"


def _rag_heritage_notes(content: str, heritage_id: str | None = None) -> list[dict]:
    """把 RAG 资料按【小节】转成可读摘录；无小节时保留一段摘要。

    未核验的编号/保护单位/传承人先降级为占位，报告不复述旧记录里的
    错误具体值；已核验字段按注册表正常展示。
    """
    content = sanitize_heritage_text(str(content or ""), heritage_id=heritage_id)
    normalized = re.sub(r"(?m)(^|\n)\s*([^【】\n]{1,14})】", r"\1【\2】", content)
    notes: list[dict] = []
    for match in re.finditer(r"【([^】]{1,14})】\s*([^【]+)", normalized):
        label = re.sub(r"\s+", " ", match.group(1)).strip(" ：:·")
        body = _smart_excerpt(match.group(2), 160)
        if label and body and body not in {note["text"] for note in notes}:
            notes.append({"label": label, "text": body})
        if len(notes) >= 4:
            break
    if notes:
        return notes
    cleaned = re.sub(r"【[^】]{1,14}】", " ", content)
    cleaned = _smart_excerpt(cleaned, 180)
    return [{"label": "资料摘要", "text": cleaned}] if cleaned else []


def _rag_heritage_fact(row: Mapping, heritage_id: str) -> dict | None:
    """从 RAG evidence 提取结构化身份事实；字段缺失保持空，不补猜。

    正文先做可信度降级：未核验编号/保护单位/传承人不再当作真实值
    抽取或展示；protection_unit 只剩未核验占位时保持空。
    """
    provenance = row.get("provenance") if isinstance(row.get("provenance"), Mapping) else {}
    # 续块可能缺少表头。正文和结构化身份均由工具使用的同一策略生成。
    evidence = sanitize_heritage_payload({
        "heritage_id": heritage_id, "content": str(row.get("content") or ""),
        "provenance": provenance,
    })
    content = evidence["content"]
    title = str(provenance.get("title") or "").strip()
    if not title:
        match = re.search(r"《([^》]{1,80})》", content[:200])
        title = match.group(1).strip() if match else ""
    if not title:
        return None
    facts = {"heritage_id": heritage_id, "name": title}
    for key, label in _HERITAGE_FIELD_LABELS.items():
        match = re.search(rf"{label}[:：]\s*([^｜|\s\n]{{1,80}})", content[:500])
        value = evidence.get(key) or (match.group(1).strip() if match else "")
        if key == "protection_unit" and UNVERIFIED_PROTECTION_PLACEHOLDER in value:
            value = ""
        facts[key] = value
    if not facts.get("protection_unit"):
        meta = evidence["fact_credibility"]
        canonical = (meta.get("verified_values") or {}).get("protection_unit")
        if isinstance(canonical, str) and canonical.strip():
            facts["protection_unit"] = canonical.strip()
    facts["source"] = "rag_evidence"
    notes = _rag_heritage_notes(content, heritage_id=heritage_id)
    if notes:
        facts["notes"] = notes
    return facts


def _graph_heritage_rows(payload: Mapping) -> list:
    """图谱记录可能带 full_result（完整字段）；优先使用未截断版本。"""
    for container in (payload.get("full_result"), payload.get("_full_result"), payload):
        if not isinstance(container, Mapping):
            continue
        nested = container.get("result")
        if isinstance(nested, Mapping) and isinstance(nested.get("items"), list):
            return list(nested["items"])
        rows = container.get("items")
        if isinstance(rows, list):
            return list(rows)
    return []


def _graph_heritage_fact(match: Mapping, heritage_id: str) -> dict:
    sanitized = sanitize_heritage_record(dict(match), heritage_id=heritage_id)
    meta = sanitized.get("fact_credibility") or {}

    def clean(key: str) -> str:
        return str(sanitized.get(key) or "").strip()

    info = {key: clean(key) for key in
            ("name", "level", "batch", "category", "region")}
    info["protection_unit"] = clean("protection_unit")
    if UNVERIFIED_PROTECTION_PLACEHOLDER in info["protection_unit"]:
        info["protection_unit"] = ""
    if not info["protection_unit"]:
        canonical = (meta.get("verified_values") or {}).get("protection_unit")
        if isinstance(canonical, str) and canonical.strip():
            info["protection_unit"] = canonical.strip()
    info["heritage_id"] = heritage_id
    notes = []
    for field, label in _GRAPH_HERITAGE_NOTE_FIELDS:
        raw = str(match.get(field) or "")
        if field == "inheritors":
            text = clean("inheritors") if raw.strip() else ""
        else:
            text = _smart_excerpt(clean(field), 170)
        if text and text not in {note["text"] for note in notes}:
            notes.append({"label": label, "text": text})
    info["notes"] = notes
    info["source"] = "knowledge_graph"
    return info


def _merge_heritage_info(info: dict, incoming: Mapping | None) -> None:
    """合并同一项目的多条资料记录：身份字段取首个非空，摘录按标签去重。"""
    if not isinstance(incoming, Mapping):
        return
    for key in ("name", "level", "batch", "category", "region", "protection_unit"):
        value = str(incoming.get(key) or "").strip()
        if value and not str(info.get(key) or "").strip():
            info[key] = value
    sources = list(info.get("_sources") or ())
    source = str(incoming.get("source") or "").strip()
    if source and source not in sources:
        sources.append(source)
    info["_sources"] = sources
    notes = list(info.get("notes") or ())
    by_label = {str(note.get("label") or ""): index for index, note in enumerate(notes)}
    for note in incoming.get("notes") or ():
        if not isinstance(note, Mapping):
            continue
        label = str(note.get("label") or "").strip()
        text = str(note.get("text") or "").strip()
        if not label or not text:
            continue
        # 同一段资料可能同时出现在图谱和 RAG 小节里，换标签也不重复展示。
        if any(text == str(existing.get("text") or "").strip() for existing in notes):
            continue
        if label in by_label:
            current = notes[by_label[label]]
            # 同一标签保留信息量更大的摘录，避免区域记录的空泛摘要盖过详情。
            if len(text) > len(str(current.get("text") or "")):
                notes[by_label[label]] = {"label": label, "text": text}
            continue
        by_label[label] = len(notes)
        notes.append({"label": label, "text": text})
    info["notes"] = notes


def _collect_heritage_info(records: Mapping, heritage_id: str) -> dict:
    """按 heritage_id 合并会话内全部已冻结研究记录（图谱优先，RAG 补充）。

    同一项目可能被绑定到区域列表记录，而完整详情/RAG 证据在同一会话的
    其他研究记录里；报告事实按 heritage_id 汇总，不只读取活动
    observation_ids 指向的第一条。
    """
    info: dict = {}
    rag_matches = []
    for record in (records or {}).values():
        payload = _record_payload(record)
        if not isinstance(payload, Mapping):
            continue
        graph_rows = _graph_heritage_rows(payload)
        if graph_rows:
            for row in graph_rows:
                if isinstance(row, Mapping) and row.get("heritage_id") == heritage_id:
                    _merge_heritage_info(info, _graph_heritage_fact(row, heritage_id))
            continue
        rag_rows = payload.get("evidence")
        if isinstance(rag_rows, list):
            for row in rag_rows:
                if not isinstance(row, Mapping):
                    continue
                if row.get("heritage_id") != heritage_id:
                    continue
                rag_matches.append(row)
    for row in rag_matches:
        _merge_heritage_info(info, _rag_heritage_fact(row, heritage_id))
    return info


def _heritage_fact_entry(info: Mapping) -> dict:
    return {
        "heritage_id": str(info.get("heritage_id") or ""),
        "name": str(info.get("name") or ""),
        "level": str(info.get("level") or ""),
        "batch": str(info.get("batch") or ""),
        "category": str(info.get("category") or ""),
        "region": str(info.get("region") or ""),
        "protection_unit": str(info.get("protection_unit") or ""),
        "source": "+".join(info.get("_sources") or ()) or str(info.get("source") or ""),
        "notes": _ordered_heritage_notes(info.get("notes")),
    }


def _research_heritage_catalog(records: Mapping) -> dict[str, str]:
    """从图谱/RAG 记录列出可用的非遗项目（heritage_id -> 名称）。"""
    catalog: dict[str, str] = {}
    for record in (records or {}).values():
        payload = _record_payload(record)
        if not isinstance(payload, Mapping):
            continue
        graph_rows = _graph_heritage_rows(payload)
        if graph_rows:
            for row in graph_rows:
                if not isinstance(row, Mapping):
                    continue
                heritage_id = str(row.get("heritage_id") or "").strip()
                name = str(row.get("name") or "").strip()
                if heritage_id and name:
                    catalog.setdefault(heritage_id, name)
            continue
        rag_rows = payload.get("evidence")
        if isinstance(rag_rows, list):
            for row in rag_rows:
                if not isinstance(row, Mapping):
                    continue
                heritage_id = str(row.get("heritage_id") or "").strip()
                if not heritage_id:
                    continue
                fact = _rag_heritage_fact(row, heritage_id)
                name = str((fact or {}).get("name") or "").strip()
                if name:
                    catalog.setdefault(heritage_id, name)
    return catalog


def _plan_activity_texts(plan: ActivityPlan) -> list[str]:
    texts: list[str] = []
    for day in plan.days:
        for item in day.items:
            values = [item.title, getattr(item, "description", "") or "",
                      item.place.name if item.place else "",
                      item.origin.name if item.origin else "",
                      item.destination.name if item.destination else ""]
            text = " ".join(str(value) for value in values if value)
            if text:
                texts.append(text)
    return texts


def point_route_durations(rows):
    """只用来源可核实、两端均定位到点的估算倒推接驳上限。"""
    return {row["activity_id"]: row["duration_minutes"]
            for row in rows or ()
            if isinstance(row, Mapping) and row.get("activity_id")
            and row.get("duration_minutes") is not None
            and row.get("provenance") == "provider"
            and all((row.get("endpoint_precision") or {}).get(side) in {"exact", "approximate"}
                    for side in ("origin", "destination"))}


def _route_fact(item: dict, records: dict, coordinate_index=None) -> tuple[dict | None, str | None]:
    """验证一条交通路线记录；只有起终点/方式一致才返回距离。

    ``coordinate_index`` 由调用方一次构建并共用（报告级，不是逐活动重建）。
    """
    key = item.get("route_record_id")
    record = records.get(key) if key else None
    if not record:
        return None, "route_record_missing"
    source = _record_source(record)
    if source != "lookup_travel_route":
        return None, "route_record_wrong_tool"
    query = _record_query(record)
    # 与工作稿编辑层同源：端点以 provider 实际解析结果为准，查询原文
    # 同名巧合不能把别处的测量安到这段上。只有 driving/public_transit
    # 有对应测量语义；rail 不得借用综合公交/自驾记录（高铁车次与时长
    # 以 12306 为准），步行/骑行/航班也不得绑定路线测量，即使旧绑定
    # 残留也不计入事实。
    endpoints_query = route_query_endpoints({"query": query, "result": record.get("result")})
    expected_mode = {"driving": "self_driving",
                     "public_transit": "public_transport"}.get(item.get("mode"))
    if expected_mode is None:
        return None, "route_record_mode_mismatch"
    origin = (item.get("origin") or {}).get("name")
    destination = (item.get("destination") or {}).get("name")
    if coarse_route_endpoint(_record_payload(record).get("endpoints"), origin, destination):
        return None, "route_endpoint_too_coarse"
    if not all(route_endpoint_compatible(recorded, expected, index=coordinate_index)
               for recorded, expected in ((endpoints_query.get("origin"), origin),
                                          (endpoints_query.get("destination"), destination))):
        return None, "route_record_direction_mismatch"
    # 与编辑/自动绑定层同口径：缺省 transport_mode 即 self_driving。
    recorded_mode = query.get("transport_mode", "self_driving")
    if recorded_mode != expected_mode:
        return None, "route_record_mode_mismatch"
    payload = _record_payload(record)
    if (payload.get("capability") or {}).get("state") not in {"available", "degraded"}:
        return None, "route_record_unavailable"
    distance = payload.get("distance_km")
    duration = payload.get("duration_minutes")
    # 公共交通路线 provider 只给耗时（distance_km=null）；两者都无才视为无测量。
    if distance is None and duration is None:
        return None, "route_measurement_missing"
    endpoints = payload.get("endpoints") if isinstance(payload.get("endpoints"), Mapping) else {}
    capability = payload.get("capability") if isinstance(payload.get("capability"), Mapping) else {}

    def _precision(side):
        node = endpoints.get(side) if isinstance(endpoints.get(side), Mapping) else {}
        value = node.get("precision")
        return value.lower() if isinstance(value, str) and value else "unknown"

    return {"distance_km": distance, "duration_minutes": duration,
            "information_status": payload.get("information_status"),
            "evidence_purpose": route_evidence_purpose(record),
            "endpoint_precision": {"origin": _precision("origin"),
                                   "destination": _precision("destination")},
            "provider": capability.get("provider") if isinstance(capability.get("provider"), str) else None,
            "provenance": _record_provenance(record)}, None


def _format_distance(value) -> str:
    if value is None:
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    text = f"{round(number, 1):.1f}".rstrip("0").rstrip(".")
    return text or "0"


_SCHEDULE_BASIS_LABELS = {
    "reference": "参考班次",
    "target_date": "目标日期班次",
    "confirmed": "已确认班次",
}


def _schedule_row_from_item(item: Mapping) -> dict | None:
    schedule = item.get("schedule")
    if not isinstance(schedule, Mapping):
        return None
    departure = _minutes(str(schedule.get("departure_time") or ""))
    arrival = _minutes(str(schedule.get("arrival_time") or ""))
    service = str(schedule.get("service") or "").strip()
    if departure is None or arrival is None or arrival <= departure or not service:
        return None
    basis = str(schedule.get("basis") or "reference")
    if basis not in _SCHEDULE_BASIS_LABELS:
        basis = "reference"
    return {
        "service": service,
        "departure_time": _hhmm(departure),
        "arrival_time": _hhmm(arrival),
        "basis": basis,
        "service_date": schedule.get("service_date"),
        "record_id": schedule.get("record_id"),
    }


def _schedule_route_text(row: Mapping) -> str:
    """结构化班次的来源等级说明：参考/目标日期/已确认不混称。"""
    basis = str(row.get("basis") or "reference")
    service = str(row.get("service") or "")
    date_text = str(row.get("service_date") or "").strip()
    if basis == "confirmed":
        return f"已确认班次 {service}（{date_text or '日期待核'}）"
    if basis == "target_date":
        return (f"目标日期班次 {service}（来源显示 {date_text or '出行日'}；"
                "出行前仍以 12306/官方实际班次为准）")
    suffix = (f"来源显示日期 {date_text}，非出行日" if date_text
              else "来源未注明适用日期")
    return (f"参考班次 {service}（{suffix}；实际车次时刻与余票以 12306/官方为准，"
            "不冒充目标日已确认班次）")


def _route_of(item: dict, records: dict) -> str:
    key = item.get("route_record_id")
    record = records.get(key) if key else None
    if not record:
        return ""
    payload = record.get("result") or {}
    payload = payload.get("result", payload) if isinstance(payload, dict) else {}
    distance, duration = payload.get("distance_km"), payload.get("duration_minutes")
    if distance is None and duration is None:
        return ""
    parts = []
    if distance is not None:
        parts.append(f"{_format_distance(distance)} 公里")
    if duration is not None:
        parts.append(f"{duration} 分钟")
    return "路线估算：" + " · ".join(parts)


def _hours_text_from_records(place: str, records: dict) -> str:
    """从研究记录详情中取该地点的营业时间原文（优先 opentime2）。"""
    for record in records.values():
        if _record_source(record) not in {"amap_maps_search_detail", "amap_maps_text_search"}:
            continue
        result = record.get("result") or {}
        if place not in json.dumps(result, ensure_ascii=False):
            continue
        payloads = result.get("pois") if isinstance(result, dict) else None
        if payloads:
            payloads = [row for row in payloads if place in str(row.get("name") or "")]
        else:
            payloads = [result] if place in str(result.get("name") or "") else []
        for payload in payloads:
            for key in ("opentime2", "open_time"):
                value = str(payload.get(key) or "").strip()
                if value:
                    return value
    return ""


def _opening_warning(item: dict, next_item: dict | None, records: dict,
                     plan_date: str | None = None) -> str:
    """标记工作稿时间与资料开放时段不符，以及改到开放时段是否撞下一项。

    冲突判断与工作稿 findings 共用领域解析器（opening_conflict）：
    营业时间原文优先取落稿时存入的 place.opening_hours，其次研究记录
    详情。只描述冲突和需要用户决定的取舍，绝不改写工作稿时间。
    """
    place = item.get("place") or {}
    start = _minutes(item.get("start_time"))
    if not place.get("name") or start is None:
        return ""
    duration = int(item.get("duration_minutes") or 0)
    end = start + duration if duration else None
    hours_text = str(place.get("opening_hours") or "") \
        or _hours_text_from_records(str(place.get("name") or ""), records)
    if not hours_text:
        return ""
    conflict = opening_conflict(hours_text, plan_date, str(item.get("start_time")), duration)
    if not conflict:
        return ""
    warning = f"开放时间冲突：工作稿排 {_hhmm(start)}–{_hhmm(end)}，{conflict}"
    ranges: tuple[tuple[int, int], ...] = ()
    parsed = parse_opening_hours(hours_text)
    if parsed is not None and plan_date:
        try:
            weekday = date.fromisoformat(str(plan_date)).weekday()
            ranges = parsed.get(weekday, ())
        except ValueError:
            ranges = ()
    candidate = next(
        (open_start for open_start, open_end in sorted(ranges)
         if open_start >= start and (not duration or open_start + duration <= open_end)),
        None)
    if candidate is None:
        warning += "；当天资料时段内无法完整容纳该时长"
    elif next_item is not None:
        next_start = _minutes(next_item.get("start_time"))
        if next_start is not None and candidate + duration > next_start:
            warning += (f"；若改到 {_hhmm(candidate)} 进馆，会与下一项"
                        f"「{next_item.get('title')}」（{_hhmm(next_start)}）重叠")
    if item.get("kind") == "optional":
        warning += "。这是可选项目，不影响主行程；可按开放时段自行调整或跳过，报告未改动工作稿时间。"
    else:
        warning += "。报告未改动工作稿时间，需你决定调整或取消。"
    return warning


def _place_coordinates(plan, records: dict, verified_route_records) -> dict[str, dict]:
    """报告展示用的地点坐标索引（仅用于位置示意与地图跳转，不参与事实判定）。

    来源与优先级：地图详情/地点解析（精确坐标）> 已核验路线 provider 端点
    （仅精确/近似精度；城市/区域中心点不当作具体地点坐标）。只按计划
    地点全名匹配；同一名称出现多个相距较远的坐标时不猜、不生成坐标。
    """
    wanted: set[str] = set()
    for day in plan.days:
        for item in day.items:
            if item.kind == "transport":
                for side in (item.origin, item.destination):
                    if side is not None and side.name.strip():
                        wanted.add(side.name.strip())
            elif item.place is not None and item.place.name.strip():
                wanted.add(item.place.name.strip())
    if not wanted:
        return {}
    ranks = {"exact": 3, "approximate": 2, "region": 1}
    coords: dict[str, dict] = {}
    candidates: dict[str, list[tuple[float, float]]] = {}

    def add(name, lon, lat, precision, region=""):
        name = str(name or "").strip()
        precision = str(precision or "exact").strip().lower() or "exact"
        if name not in wanted or precision not in {"exact", "approximate", "region"}:
            return
        try:
            lon_f, lat_f = float(lon), float(lat)
        except (TypeError, ValueError):
            return
        if not (-180.0 <= lon_f <= 180.0 and -90.0 <= lat_f <= 90.0):
            return
        candidates.setdefault(name, []).append((lon_f, lat_f))
        current = coords.get(name)
        if current is not None and current["_rank"] >= ranks[precision]:
            return
        coords[name] = {"name": name, "longitude": round(lon_f, 6),
                        "latitude": round(lat_f, 6), "precision": precision,
                        "admin_region": str(region or ""), "_rank": ranks[precision]}

    def parse_location_text(value):
        text = str(value or "").strip()
        if "," not in text:
            return None
        lon, _, lat = text.partition(",")
        try:
            return float(lon), float(lat)
        except ValueError:
            return None

    for record in (records or {}).values():
        source = _record_source(record)
        payload = _record_payload(record)
        if not isinstance(payload, Mapping):
            continue
        if source in {"amap_maps_search_detail", "amap_maps_text_search"}:
            rows = payload.get("pois") if isinstance(payload.get("pois"), list) else [payload]
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                name = str(row.get("name") or "").strip()
                pair = parse_location_text(row.get("location"))
                if name in wanted and pair is not None:
                    add(name, pair[0], pair[1], "exact",
                        str(row.get("city") or row.get("district") or ""))
        elif source == "lookup_travel_location":
            node = payload.get("location") if isinstance(payload.get("location"), Mapping) else payload
            name = str(node.get("raw_text") or "").strip()
            if name not in wanted:
                full = str(node.get("name") or "").strip()
                name = full if full in wanted else ""
            lon = node.get("longitude", node.get("lon"))
            lat = node.get("latitude", node.get("lat"))
            if name and lon not in (None, "") and lat not in (None, ""):
                precision = str(node.get("precision") or "approximate")
                if not coarse_route_endpoint({"origin": node}, name, None):
                    add(name, lon, lat, precision, node.get("admin_region") or "")
    for day in plan.days:
        for item in day.items:
            if item.kind != "transport" or not item.route_record_id:
                continue
            if str((verified_route_records or {}).get(item.route_record_id) or "") != "provider":
                continue
            record = (records or {}).get(item.route_record_id)
            payload = _record_payload(record) if record else {}
            endpoints = payload.get("endpoints") if isinstance(payload, Mapping) else None
            if not isinstance(endpoints, Mapping):
                continue
            for side, place in (("origin", item.origin), ("destination", item.destination)):
                node = endpoints.get(side)
                if place is None or not isinstance(node, Mapping):
                    continue
                precision = str(node.get("precision") or "unknown").lower()
                if precision not in {"exact", "approximate"}:
                    continue
                lon = node.get("longitude", node.get("lon"))
                lat = node.get("latitude", node.get("lat"))
                if lon not in (None, "") and lat not in (None, ""):
                    add(place.name, lon, lat, precision, node.get("admin_region") or "")
    result = {}
    for name, row in coords.items():
        points = candidates.get(name) or []
        # 同名地点若出现相距超过约 2km 的多个坐标（例如不同城市的同名
        # POI），无法证明是行程地点，宁可不给链接也不张冠李戴。
        if any(abs(lon - points[0][0]) > 0.02 or abs(lat - points[0][1]) > 0.02
               for lon, lat in points[1:]):
            continue
        result[name] = {key: value for key, value in row.items() if key != "_rank"}
    return result


def build_trip_facts(plan_payload: dict, research_records) -> dict:
    """轻量只读聚合：晚数/住宿确认/路线可信度；不持久化、不推断住宿城市。"""
    plan = ActivityPlan.from_payload(plan_payload)
    records = _record_map(research_records)
    days = plan_payload.get("days") or []
    day_count = len(plan.days)
    dates = [day.get("plan_date") for day in days if day.get("plan_date")]
    # 返程事实与工作稿读模型同一归属口径：有核实记录用核实归属，
    # 无记录时按结构性身份兜底（与 working_place_scope 的 fallback 一致）。
    place_scope = place_scope_from_records(research_records, plan, fallback="structural")
    fact = derive_return_fact(plan, place_scope)
    last_day = plan.days[-1].day_index if plan.days else None
    nights_value, nights_status = None, "unconfirmed"
    if fact.status == "known" and fact.day_index is not None and day_count > 1:
        nights_value = max(0, int(fact.day_index) - 1)
        nights_status = "estimated_from_return"
    expected_nights = nights_value if nights_value is not None else expected_trip_nights(plan)
    lodging = lodging_coverage(
        plan, expected_nights, hotel_place_keys=_hotel_place_keys(records))
    explicit_lodging = [
        item for day in plan.days for item in day.items if item.kind == "lodging"
    ]
    lodging_status = lodging["status"]
    if not explicit_lodging and expected_nights > 0:
        lodging_status = "unconfirmed"
        lodging["status"] = lodging_status
    elif expected_nights == 0 and not explicit_lodging:
        # 有显式住宿活动时保持 coverage 的状态，不覆盖成"无需住宿"。
        lodging_status = "not_needed"
        lodging["status"] = lodging_status
    by_city = lodging["by_city"]
    confirmed_nights = lodging["confirmed_nights"]
    unassigned_nights = lodging["unassigned_nights"]
    area_only = lodging["area_only"]
    route_rows, unverified, advisory = [], [], []
    schedule_rows: list[dict] = []
    route_durations: dict[str, object] = {}
    referenced_schedule_ids = {
        item.schedule.record_id
        for day in plan.days for item in day.items
        if item.kind == "transport" and item.schedule is not None
    }
    schedule_texts = {
        record_id: record_evidence_text(records.get(record_id))
        for record_id in referenced_schedule_ids if records.get(record_id)
    }
    schedule_issues = schedule_evidence_issues(plan, schedule_texts)
    schedule_issue_by_activity = {
        str(row.get("activity_id")): row for row in schedule_issues
        if row.get("activity_id")
    }
    verified_km = verified_minutes = 0.0
    distance_count = duration_count = 0
    provider_km = synthetic_km = unknown_km = 0.0
    provider_count = synthetic_count = unknown_count = 0
    transport_count = 0
    # 坐标关联索引整篇只建一次（记录多时也不逐活动重复扫描）。
    from Agent.domain.research.usability import place_coordinate_index
    coordinate_index = place_coordinate_index(records.values())
    for day in plan.days:
        for item in day.items:
            if item.kind != "transport":
                continue
            transport_count += 1
            # 结构化班次证据（有具体班次/时刻及依据记录）：结构化时刻与报告
            # 使用同一适用事实，不再引用综合公交估算；参考/目标日期/已确认
            # 分别标注，避免样本日参考班次冒充目标日或已确认班次。
            if item.schedule is not None:
                schedule = item.schedule
                issue = schedule_issue_by_activity.get(item.activity_id)
                schedule_rows.append({
                    "day": day.day_index, "activity_id": item.activity_id,
                    "title": item.title,
                    "service": schedule.service,
                    "departure_time": schedule.departure_time,
                    "arrival_time": schedule.arrival_time,
                    "basis": schedule.basis,
                    "service_date": schedule.service_date,
                    "record_id": schedule.record_id,
                    "plan_date": day.plan_date,
                })
                reason = "schedule_evidence_invalid" if issue else "schedule_times_only"
                advisory.append({
                    "day": day.day_index, "activity_id": item.activity_id,
                    "title": item.title,
                    "origin": item.origin.name if item.origin else None,
                    "destination": item.destination.name if item.destination else None,
                    "reason": reason,
                    **({"issue": issue} if issue else {}),
                })
                continue
            # 铁路不借用综合公交/自驾路线估算：车次与时长以 12306 为准。
            # 无论是否残留旧绑定都按未测量 advisory 处理，不引用
            # public_transport 数字，也不因此把整篇判成 partial。
            if item.mode == "rail":
                advisory.append({
                    "day": day.day_index, "activity_id": item.activity_id,
                    "title": item.title,
                    "origin": item.origin.name if item.origin else None,
                    "destination": item.destination.name if item.destination else None,
                    "reason": "rail_schedule_unverified",
                })
                continue
            # 步行/骑行/航班没有可绑定的路线测量：无论是否残留旧绑定都按
            # 未测量提示处理，不引用自驾/公交数字，也不因此判报告不完整。
            if item.mode not in {"driving", "public_transit"}:
                advisory.append({
                    "day": day.day_index, "activity_id": item.activity_id,
                    "title": item.title,
                    "origin": item.origin.name if item.origin else None,
                    "destination": item.destination.name if item.destination else None,
                    "reason": "route_record_missing",
                })
                continue
            if (not item.route_record_id
                    and item.mode not in REQUIRED_ROUTE_MEASUREMENT_MODES):
                advisory.append({
                    "day": day.day_index, "activity_id": item.activity_id,
                    "title": item.title,
                    "origin": item.origin.name if item.origin else None,
                    "destination": item.destination.name if item.destination else None,
                    "reason": "route_record_missing",
                })
                continue
            route, reason = _route_fact({
                "route_record_id": item.route_record_id,
                "mode": item.mode,
                "origin": item.origin.model_dump() if item.origin else None,
                "destination": item.destination.model_dump() if item.destination else None,
            }, records, coordinate_index)
            if route is None:
                unverified.append({"day": day.day_index, "activity_id": item.activity_id,
                                   "title": item.title, "mode": item.mode,
                                   "origin": item.origin.name if item.origin else None,
                                   "destination": item.destination.name if item.destination else None,
                                   "reason": reason})
                continue
            distance_value = route.get("distance_km")
            distance_km = float(distance_value) if distance_value is not None else 0.0
            if distance_value is not None:
                verified_km += distance_km
                distance_count += 1
            if route.get("duration_minutes") is not None:
                verified_minutes += float(route["duration_minutes"])
                duration_count += 1
            provenance = route.get("provenance") or "unknown"
            if provenance == "provider":
                provider_km += distance_km
                provider_count += 1
            elif provenance == "synthetic_fixture":
                synthetic_km += distance_km
                synthetic_count += 1
            else:
                unknown_km += distance_km
                unknown_count += 1
            route_rows.append({"day": day.day_index, "activity_id": item.activity_id,
                               "title": item.title,
                               "origin": item.origin.name if item.origin else None,
                               "destination": item.destination.name if item.destination else None,
                               "distance_km": route["distance_km"],
                               "duration_minutes": route.get("duration_minutes"),
                               "information_status": route.get("information_status"),
                               "evidence_purpose": route.get("evidence_purpose"),
                               "endpoint_precision": route.get("endpoint_precision"),
                               "provider": route.get("provider"),
                               "provenance": provenance})
            if (item.route_record_id and route.get("duration_minutes") is not None
                    and item.mode in REQUIRED_ROUTE_MEASUREMENT_MODES):
                route_durations[item.route_record_id] = route["duration_minutes"]
    route_time_conflicts = route_schedule_issues(plan, route_durations)
    if transport_count == 0:
        route_status = "not_applicable"
    elif unverified:
        route_status = "partial" if route_rows else "unavailable"
    elif not route_rows:
        # 只有步行/铁路/航班等不提供路线测量的普通段：如实提示未测量，
        # 但不降级整篇报告。
        route_status = "advisory_only"
    elif provider_count == len(route_rows):
        route_status = "complete"
    elif synthetic_count == len(route_rows):
        route_status = "synthetic_only"
    elif unknown_count == len(route_rows):
        route_status = "unverified_source"
    else:
        route_status = "mixed_provenance"
    delivery_gaps = list(plan.delivery_gaps())
    optional_dependencies = list(plan.optional_dependencies())
    heritage_facts = []
    seen_heritage = set()
    referenced_observations = set()
    verified_route_records: dict[str, str] = {}
    for day in plan.days:
        for item in day.items:
            referenced_observations.update(item.observation_ids)
            if item.kind != "heritage" or not item.heritage_id:
                continue
            if item.heritage_id in seen_heritage:
                continue
            info = _collect_heritage_info(records, item.heritage_id)
            if not info or not str(info.get("name") or "").strip():
                continue
            seen_heritage.add(item.heritage_id)
            info["heritage_id"] = item.heritage_id
            heritage_facts.append(_heritage_fact_entry(info))
    # 行程把非遗项目写成 poi（如“延安曲艺馆 · 陕北说书”）时，项目资料
    # 不会通过 heritage_id 绑定：只要研究记录里的项目名称出现在行程活动
    # 文本中，就纳入报告事实；名称匹配是通用规则，不针对具体项目。
    activity_texts = _plan_activity_texts(plan)
    for heritage_id, name in _research_heritage_catalog(records).items():
        if heritage_id in seen_heritage or len(name) < 2:
            continue
        if not any(name in text for text in activity_texts):
            continue
        info = _collect_heritage_info(records, heritage_id)
        if not info or not str(info.get("name") or "").strip():
            continue
        seen_heritage.add(heritage_id)
        info["heritage_id"] = heritage_id
        heritage_facts.append(_heritage_fact_entry(info))
    for day in plan.days:
        for item in day.items:
            if item.kind == "transport" and item.route_record_id:
                row = next((r for r in route_rows
                            if r.get("activity_id") == item.activity_id), None)
                if row is not None:
                    verified_route_records[item.route_record_id] = str(
                        row.get("provenance") or "")
    place_coordinates = _place_coordinates(plan, records, verified_route_records)
    dining_days = [day.day_index for day in plan.days
                   if any(item.kind == "dining" for item in day.items)]
    meal_gap_days = [day.day_index for day in plan.days
                     if day.items and not any(item.kind == "dining" for item in day.items)]
    meal_uncovered = bool(meal_gap_days)
    region_level_only = bool(route_rows) and all(
        isinstance(row.get("endpoint_precision"), Mapping)
        and row["endpoint_precision"].get("origin") == "region"
        and row["endpoint_precision"].get("destination") == "region"
        for row in route_rows)
    region_endpoint_count = sum(
        1 for row in route_rows
        if isinstance(row.get("endpoint_precision"), Mapping)
        and (row["endpoint_precision"].get("origin") == "region"
             or row["endpoint_precision"].get("destination") == "region"))
    implicit_moves = implicit_moves_with_scope(plan, place_scope)
    important_implicit_moves = [row for row in implicit_moves if row.get("cross_city")]
    return {
        "_place_scope": place_scope,
        "departure": str((plan_payload.get("departure") or {}).get("name") or "").strip(),
        "day_count": day_count,
        "date_start": dates[0] if dates else None,
        "date_end": dates[-1] if dates else None,
        "nights": {"value": nights_value, "status": nights_status},
        "lodging": {"status": lodging_status, "confirmed_nights": confirmed_nights,
                    "unassigned_nights": unassigned_nights, "by_city": by_city,
                    "area_only": area_only, **lodging},
        "route": {"status": route_status, "transport_count": transport_count,
                  "verified_count": len(route_rows),
                  "distance_count": distance_count,
                  "duration_count": duration_count,
                  "verified_total_km": round(verified_km, 1),
                  "verified_total_minutes": round(verified_minutes, 1),
                  "distance_total_km": round(verified_km, 1),
                  "duration_total_minutes": round(verified_minutes, 1),
                  "provider_verified_count": provider_count,
                  "provider_total_km": round(provider_km, 1),
                  "synthetic_count": synthetic_count,
                  "synthetic_total_km": round(synthetic_km, 1),
                  "unknown_count": unknown_count,
                  "unknown_total_km": round(unknown_km, 1),
                  "rows": route_rows, "schedule_rows": schedule_rows,
                  "scheduled_count": len(schedule_rows),
                  "schedule_issues": schedule_issues,
                  "schedule_advisory_count": sum(
                      1 for row in advisory if row.get("reason") in {
                          "schedule_times_only", "schedule_evidence_invalid"}),
                  "unverified": unverified,
                  "advisory": advisory, "advisory_count": len(advisory),
                  "rail_advisory_count": sum(
                      1 for row in advisory
                      if row.get("reason") == "rail_schedule_unverified"),
                  "departure_issues": [row.model_dump() for row in departure_findings(
                      plan, point_route_durations(route_rows))],
                  "route_time_conflicts": route_time_conflicts,
                  "route_time_conflict_count": len(route_time_conflicts),
                  "region_level_only": region_level_only,
                  "region_endpoint_count": region_endpoint_count},
        "structure": {"gap_count": len(delivery_gaps),
                      "gaps": delivery_gaps[:8],
                      "optional_dependencies": optional_dependencies[:8],
                      "implicit_moves": implicit_moves[:20],
                      "important_implicit_moves": important_implicit_moves[:8]},
        "heritage": heritage_facts,
        "places": place_coordinates,
        "research": {"referenced_record_ids": sorted(referenced_observations)},
        "coverage": {"dining_days": dining_days, "meal_gap_days": meal_gap_days,
                     "meal_uncovered": meal_uncovered},
    }


def route_coverage_summary(facts) -> dict:
    """工作台/报告共用的路线覆盖口径。

    只有 driving/public_transit 段有 provider 路线测量契约：它们没有有效
    测量（缺记录、有记录但缺距离/耗时或记录不可用等）才算“未测量”；铁路、
    步行、骑行与航班只进 advisory，不计入未测量。返回 ``rows`` 供工作稿
    读模型按同一批活动生成 findings，避免两处各自数出不同数字。
    """
    route = (facts or {}).get("route") or {}
    advisory_rows = [row for row in (route.get("advisory") or ())
                     if isinstance(row, Mapping)]
    unverified_rows = []
    for row in (route.get("unverified") or ()):
        if not isinstance(row, Mapping):
            continue
        mode = row.get("mode")
        # 兼容未带 mode 的历史 facts：build_trip_facts 只会把必需测量模式
        # 的失败段放进 unverified，因此缺省按必需测量模式处理。
        if mode is not None and mode not in REQUIRED_ROUTE_MEASUREMENT_MODES:
            continue
        unverified_rows.append(row)
    reasons = [str(row.get("reason") or "") for row in unverified_rows]
    return {
        "route_unmeasured_count": len(unverified_rows),
        "route_record_missing_count": reasons.count("route_record_missing"),
        "route_measurement_missing_count": reasons.count("route_measurement_missing"),
        "rail_advisory_count": sum(
            1 for row in advisory_rows
            if row.get("reason") == "rail_schedule_unverified"),
        "advisory_count": len(advisory_rows),
        "rows": unverified_rows,
    }


def _performance_evidence_texts(result: object) -> list[str]:
    """从一条研究结果提取可作为演出排期证据的正文片段。

    搜索类记录按单条命中收集（标题+摘要），避免用查询时间或把两条命中
    拼在一起；其他记录保留正文对象（不含查询信封）。
    """
    if isinstance(result, Mapping):
        for key in ("results", "records", "items"):
            hits = result.get(key)
            if isinstance(hits, list) and hits:
                texts = []
                for hit in hits:
                    if isinstance(hit, Mapping):
                        text = " ".join(
                            str(hit.get(field) or "")
                            for field in ("title", "name", "snippet", "content", "text")
                            if hit.get(field)
                        ).strip()
                        if text:
                            texts.append(text)
                    elif isinstance(hit, str) and hit.strip():
                        texts.append(hit)
                if texts:
                    return texts
        if isinstance(result.get("result"), Mapping):
            return _performance_evidence_texts(result["result"])
        text = " ".join(str(result.get(key) or "") for key in
                        ("title", "name", "snippet", "content", "text")).strip()
        return [text] if text else []
    if isinstance(result, str) and result.strip():
        return [result]
    return []


def _matching_session(text, plan_date, start_time, pattern):
    """同一条公告中的日期、活动和开场钟点必须对应，营业区间不算场次。"""
    for clause in re.split(r"[。；;！!？?\n]", re.sub(r"[ \t]+", "", text)):
        if re.search(r"待定|未定|未公布|另行通知|取消|以现场为准", clause):
            continue
        for match in pattern.finditer(clause):
            hour, minute = [value for value in match.groups() if value is not None]
            if start_time and f"{int(hour):02d}:{minute}" != start_time:
                continue
            # 同一行列出多日场次时，以场次前最近的日期为准。
            dates = re.findall(r"(?:\d{4}[-/年])?\d{1,2}[-/月]\d{1,2}日?", clause[:match.start()])
            if dates and date_in_evidence(dates[-1], plan_date):
                return True
    return False


def _plan_weekday(plan_date: str | None) -> str | None:
    """计划日期 → 「周一..周日」；非法/缺失返回 None（不猜测）。"""
    if not plan_date:
        return None
    try:
        return _WEEKDAY_NAMES[date.fromisoformat(str(plan_date)).weekday()]
    except (TypeError, ValueError):
        return None


def _closed_evidence(evidence: str, plan_date: str | None, place: str, title: str) -> bool:
    """只看对应场馆的闭馆/停演公告，忽略明确属于其他日期的消息。"""
    weekday = _plan_weekday(plan_date)
    for segment in re.split(r"[。；\n！？!?]", str(evidence)):
        if not _CLOSED_OR_STOPPED_HINT.search(segment):
            continue
        if not ((place and place in segment) or (title and title in segment)):
            continue
        if date_in_evidence(segment, plan_date):
            return True
        if re.search(r"\d{1,2}\s*[-/月]\s*\d{1,2}", segment):
            continue
        periodic_days = _periodic_closed_weekdays(segment)
        if periodic_days:
            # 只有闭馆措辞对应的星期与计划日期一致且同段提到场馆时才算
            # 当天停业；“周二至周日开放，周一闭馆”不能把周日判成闭馆。
            if weekday and weekday in periodic_days:
                return True
            continue
        return True
    return False


#: 核心体验场次状态 → 用户向说明。只陈述已见证据与不确定性，不写执行指令。
_PERFORMANCE_STATE_NOTES = {
    "exhibition_only": (
        "场馆以展陈为主，当天是否有演出或讲解尚未核实，时间仅供参考，"
        "出发前以场馆公告为准。"),
    "performance_unconfirmed": (
        "演出场次未确认：场馆营业时间不能证明这一时段有演出。"
        "计划时间仅作建议，实际开演时间与预约方式待确认。"),
    "reservation_required": "查到对应场次，资料注明需要预约。请确认名额并完成预约后再安排行程。",
    "booking_restricted": "对应场次有名额或接待限制，不能保证入场。请核实资格或另选场次。",
    "workshop_listed": "查到对应体验课，尚未确认名额与参与条件，请向主办方确认。",
    "closed_or_stopped": (
        "资料显示当天可能闭馆或无演出，请出发前向场馆确认；"
        "如无法确认，可考虑同城其他展陈或活动作为备选。"),
    "hands_on_unconfirmed": (
        "亲手体验/工坊是否开放、场次与预约方式尚未核实：项目或场馆存在不等于"
        "可参与体验，时间仅供参考，出发前请确认体验安排与预约。"),
}


def _performance_schedule_kind(item: dict, records: Mapping,
                               plan_date: str | None = None) -> tuple[str, bool]:
    """返回 (状态, 是否已核实到指定日期的具体场次)。

    只消费同一条研究记录的正文证据。排期、预约条件与实际可参与性分开判断。
    """
    if str(item.get("kind") or "") in {"dining", "lodging", "transport", "rest"}:
        return "", False
    title = str(item.get("title") or "")
    place = str((item.get("place") or {}).get("name") or "")
    label = f"{title} {place}"
    is_exhibition = bool(_EXHIBITION_HINT.search(label))
    has_performance = bool(_PERFORMANCE_HINT.search(label))
    is_hands_on = bool(_HANDS_ON_HINT.search(label))
    if not (has_performance or is_exhibition or is_hands_on):
        return "", False
    strong = bool(_STRONG_PERFORMANCE_HINT.search(label))
    # “参观体验”不等于报名上课。展馆/剧场中明确的动手活动才覆盖参观语义。
    hands_on = is_hands_on and (not (is_exhibition or strong)
                                or bool(re.search(r"亲手|手作|体验课|制作|动手", title)))
    evidence_texts = []
    for record in records.values():
        # 项目资料、地图营业时间和工具查询信封均不构成当日场次。
        if _record_source(record) not in {"", "internet_search", "fetch_webpage"}:
            continue
        for hit in _performance_evidence_texts(record.get("result") or {}):
            segments = re.split(r"[。；;！？!?\n]", hit)
            for index, segment in enumerate(segments):
                if not (place in segment if place else title and title in segment):
                    continue
                # 同一命中的紧邻预约提示可限制已有场次，不能用来补日期或钟点。
                if index + 1 < len(segments):
                    following = segments[index + 1].strip()
                    if _BOOKING_BLOCKED.match(following) or _RESERVATION_HINT.match(following):
                        segment += "，" + following
                evidence_texts.append(segment)
    if any(_closed_evidence(text, plan_date, place, title) for text in evidence_texts):
        return "closed_or_stopped", False
    if is_exhibition and not strong and not hands_on:
        return "exhibition_only", False
    pattern = _WORKSHOP_TIME if hands_on else _PERFORMANCE_TIME
    matched = [text for text in evidence_texts
               if _matching_session(text, plan_date, item.get("start_time"), pattern)]
    if matched:
        if any(_BOOKING_BLOCKED.search(text) for text in matched):
            return "booking_restricted", False
        if any(_RESERVATION_HINT.search(text) for text in matched):
            return "reservation_required", False
        if hands_on:
            return "workshop_listed", False
        return "", True
    return ("hands_on_unconfirmed" if hands_on else "performance_unconfirmed"), False


def _performance_schedule_state(item: dict, records: Mapping,
                                plan_date: str | None = None) -> tuple[str, bool]:
    kind, confirmed = _performance_schedule_kind(item, records, plan_date)
    return _PERFORMANCE_STATE_NOTES.get(kind, ""), confirmed


def _performance_schedule_note(item: dict, records: dict,
                               plan_date: str | None = None) -> str:
    """演出类活动只查到场馆营业时间时，明确场次仍未核实。"""
    return _performance_schedule_state(item, records, plan_date)[0]


def build_report_days(plan_payload: dict, research_records, facts: dict | None = None) -> list[dict]:
    """从不可变工作稿生成页面事实；不读也不改任何用户编辑状态。

    ``items`` 只放正式时间线；不可执行的可选活动进入 ``inactive_items``，
    由模板渲染到单独备选区，不再以删除线混在正式时间里。
    """
    records = _record_map(research_records)
    route_rows = {row["activity_id"]: row for row in
                  ((facts or {}).get("route") or {}).get("rows", [])}
    unverified = {row["activity_id"]: row for row in
                  ((facts or {}).get("route") or {}).get("unverified", [])}
    advisory = {row["activity_id"]: row for row in
                ((facts or {}).get("route") or {}).get("advisory", [])}
    schedule_rows = {
        row["activity_id"]: row
        for row in ((facts or {}).get("route") or {}).get("schedule_rows", [])
        if isinstance(row, Mapping) and row.get("activity_id")
    }
    schedule_issues = {
        row.get("activity_id"): row
        for row in ((facts or {}).get("route") or {}).get("schedule_issues", [])
        if isinstance(row, Mapping) and row.get("activity_id")
    }
    departures = {row["activity_id"]: row["message"]
                  for row in ((facts or {}).get("route") or {}).get("departure_issues", [])}
    route_time_issues = {
        row.get("activity_id"): row
        for row in ((facts or {}).get("route") or {}).get("route_time_conflicts", [])
        if isinstance(row, Mapping)
    }
    dependency_rows = {
        (row.get("day"), row.get("activity_id")): row
        for row in ((facts or {}).get("structure") or {}).get("optional_dependencies") or ()
        if isinstance(row, Mapping)
    }
    days = []
    for day in (plan_payload or {}).get("days") or []:
        raw_items = day.get("items") or []
        items, inactive_items = [], []
        for index, item in enumerate(raw_items):
            start = _minutes(item.get("start_time"))
            duration = item.get("duration_minutes")
            activity_id = item.get("activity_id")
            # 铁路车次与时长以 12306 为准：即使工作稿残留估算时长，也不在
            # 报告里据此推导结束时间，避免把综合公交耗时显示成铁路区间。
            is_rail = item.get("kind") == "transport" and item.get("mode") == "rail"
            schedule_issue = schedule_issues.get(activity_id)
            schedule_invalid = item.get("kind") == "transport" and schedule_issue is not None
            schedule_row = None
            if item.get("kind") == "transport":
                schedule_row = schedule_rows.get(activity_id) or _schedule_row_from_item(item)
                if schedule_issue is not None:
                    # 证据日期/依据不成立时 fail-closed：不把该班次当作已适用时刻
                    schedule_row = None
            route_row = route_rows.get(activity_id) if facts is not None else None
            route_duration = route_row.get("duration_minutes") if route_row else None
            schedule_active = schedule_row is not None
            if schedule_active:
                start = _minutes(str(schedule_row.get("departure_time")))
                end = _minutes(str(schedule_row.get("arrival_time")))
            elif schedule_invalid:
                # 班次证据不适用（日期/来源/依据不成立）时 fail-closed：
                # 无论活动 mode，都不按无效班次/残留时长推导到达时刻。
                end = None
            elif is_rail:
                end = None
            elif start is not None and route_duration is not None:
                # 绑定路线有效时以路线证据耗时为有效时长，不只看活动字段。
                end = start + int(round(float(route_duration)))
            elif start is not None and duration:
                end = start + int(duration)
            else:
                end = None
            if item.get("kind") == "transport":
                place = (f"{(item.get('origin') or {}).get('name')} → "
                         f"{(item.get('destination') or {}).get('name')}")
            else:
                place = (item.get("place") or {}).get("name") or ""
            next_item = raw_items[index + 1] if index + 1 < len(raw_items) else None
            route_text, route_warning = "", ""
            if item.get("kind") == "transport":
                if schedule_active:
                    route_text = _schedule_route_text(schedule_row)
                elif facts is not None:
                    row = route_rows.get(activity_id)
                    if row is not None:
                        if row.get("provenance") == "synthetic_fixture":
                            prefix = "测试构造路线"
                        elif row.get("provenance") == "unverified_source":
                            prefix = "路线估算（来源未核实）"
                        else:
                            prefix = "路线估算"
                        parts = []
                        if row.get("distance_km") is not None:
                            parts.append(f"{_format_distance(row['distance_km'])} 公里")
                        if row.get("duration_minutes") is not None:
                            parts.append(f"{row['duration_minutes']} 分钟")
                        route_text = (f"{prefix}：" + " · ".join(parts)
                                      if parts else f"{prefix}：已测得")
                    elif activity_id in unverified or activity_id in advisory:
                        reason = (unverified.get(activity_id)
                                  or advisory[activity_id]).get("reason")
                        if reason in _ROUTE_ADVISORY_TEXT:
                            # 没测量不等于不能按计划出行；不要用“不执行”把
                            # 正常交通段从正式时间线里打掉。铁路以 12306 为准，
                            # 不引用综合公交估算，也不计入里程/耗时统计。
                            route_text = _ROUTE_ADVISORY_TEXT[reason]
                        else:
                            route_warning = _ROUTE_WARNING_TEXT.get(
                                str(reason),
                                "路线资料待核实，未计入路线统计；出发前用导航确认即可。",
                            )
                else:
                    route_text = _route_of(item, records)
            opening_warning = _opening_warning(item, next_item, records, day.get("plan_date"))
            schedule_kind, performance_confirmed = _performance_schedule_kind(
                item, records, day.get("plan_date"))
            schedule_note = _PERFORMANCE_STATE_NOTES.get(schedule_kind, "")
            route_time_issue = route_time_issues.get(activity_id)
            route_time_warning = (str(route_time_issue.get("message") or "")
                                  if route_time_issue else "")
            schedule_warning = (str(schedule_issue.get("message") or "")
                                if isinstance(schedule_issue, Mapping) else "")
            # lodging_arrangement=none 表示“无需住宿/行程结束”的说明项，
            # 不是需要落点的住宿安排：不按住宿要求追要地点与时间。
            lodging_none = (item.get("kind") == "lodging"
                            and item.get("lodging_arrangement") == "none")
            gap_fields = () if lodging_none else delivery_gap_fields(item.get("kind"))
            structure_gaps = []
            if "place" in gap_fields and item.get("place") is None:
                structure_gaps.append("缺少具体地点，出发前需确认")
            # 时间状态的单一权威来源：scheduled=已排时刻；flex=餐饮/住宿/
            # 休息/可选等本身不限时刻的项；suggested=规划层给了建议时段
            # （time_note）但未确认；missing=必须时段却没有时刻，需规划层
            # 补齐。渲染层消费 time/time_label/time_note，entry 保留
            # time_status 供契约/下游判断；warning 不重复时间状态（避免
            # 同一项两处说“时间未定”）。
            time_note = str(item.get("time_note") or "").strip()
            if start is not None:
                time_status = "scheduled"
            elif "start_time" not in gap_fields:
                time_status = "flex"
            elif time_note:
                time_status = "suggested"
            else:
                time_status = "missing"
            dependency = dependency_rows.get((day.get("day_index"), item.get("activity_id")))
            if dependency:
                structure_gaps.append(
                    f"起点依赖备选活动「{dependency.get('optional_title') or ''}」；"
                    "备选未成行时需改为从上一项确定安排出发")
            warning = "；".join(value for value in (
                opening_warning, route_warning, route_time_warning, schedule_warning,
                departures.get(activity_id),
                *structure_gaps) if value)
            optional = item.get("kind") == "optional"
            experience_kind = item.get("kind") in {"heritage", "poi", "optional"}
            schedule_unconfirmed = bool(schedule_active
                                        and schedule_row.get("basis") != "confirmed")
            if time_status == "suggested":
                # 时间列只放短标记：完整 time_note（最长 160 字）进入条目
                # 正文（time_note 字段），不再塞进约 92px 的窄时间列；
                # time_label 置空，避免渲染成“建议 建议”。
                time_label = ""
            elif time_status != "scheduled":
                time_label = ""
            elif (schedule_invalid or schedule_unconfirmed
                  or (is_rail and not schedule_active) or schedule_note):
                time_label = "建议"
            elif experience_kind and not performance_confirmed:
                # 核心体验/场馆的入场时段未经预约或官方排期确认时，也如实
                # 标为建议；只有查到指定日期的具体场次证据才取消标记。
                time_label = "建议"
            else:
                time_label = ""
            if time_status == "scheduled":
                time_text = _hhmm(start)
            elif time_status == "flex":
                time_text = "灵活"
            elif time_status == "suggested":
                time_text = "建议时段"
            else:
                time_text = "时间待补"
            entry = {
                "activity_id": activity_id,
                "kind": item.get("kind"),
                "kind_cn": ("行程说明" if lodging_none
                            else _KIND_CN.get(item.get("kind"), item.get("kind"))),
                # 交通方式供模板按真实方式措辞（不假设地铁/换乘）；
                # 起终点名供地图跳转（仅在有精确坐标时生成链接）。
                "mode": item.get("mode"),
                "origin": (item.get("origin") or {}).get("name") or "",
                "destination": (item.get("destination") or {}).get("name") or "",
                "title": item.get("title"), "place": place,
                "time": time_text,
                # 完整建议时段说明只在正文渲染（professional/magazine 的
                # 条目说明区）；非 suggested 状态不外露，避免与已排时刻重复。
                "time_note": time_note if time_status == "suggested" else "",
                "time_status": time_status,
                "structure_gaps": structure_gaps,
                "time_label": time_label,
                "end_time": _hhmm(end) if end is not None else "",
                "route": route_text,
                "schedule": schedule_row if schedule_active else None,
                "schedule_issue": (dict(schedule_issue)
                                   if isinstance(schedule_issue, Mapping) else None),
                "warning": warning,
                "opening_warning": opening_warning,
                "route_warning": route_warning,
                "route_time_warning": route_time_warning,
                "schedule_note": schedule_note,
                "schedule_state": schedule_kind,
                "optional": optional,
                # 路线未核实是行程可执行性的提示，不应把必须乘坐的交通标成
                # “不执行”；只有开放时间冲突或需改期的可选演出才移出/标记。
                "executable": not bool(opening_warning) and not (
                    optional and bool(schedule_note)),
            }
            (inactive_items if optional and not entry["executable"] else items).append(entry)
        display_title = day_display_title(day)
        days.append({"day": day.get("day_index"), "date": day.get("plan_date"),
                     "display_title": display_title,
                     "theme": display_title, "items": items,
                     "inactive_items": inactive_items})
    return days


def _requirement_value(requirements, key):
    value = (requirements or {}).get(key)
    if isinstance(value, dict):
        return value.get("value")
    return value


def _human_value(key: str, value):
    maps = {
        "travel_mode": {"self_driving": "自驾", "public_transport": "公共交通",
                        "high_speed_rail": "高铁", "chartered": "包车",
                        "charter": "包车", "undecided": "待定"},
        "companion_group": {"solo": "一个人", "couple": "情侣/夫妻",
                            "family": "家庭出行", "friends": "朋友结伴",
                            "group": "团体"},
        "budget_tier": {"economy": "经济实惠", "standard": "标准",
                        "comfort": "舒适", "premium": "品质优先"},
        "pace": {"balanced": "劳逸结合", "relaxed": "轻松悠闲",
                 "intensive": "紧凑深度", "packed": "紧凑深度"},
    }
    if isinstance(value, str):
        return maps.get(key, {}).get(value, value)
    return value


def build_report_meta(plan_payload: dict, requirements, facts: dict | None = None) -> str:
    plan_payload = plan_payload or {}
    parts = []
    requested_days = plan_payload.get("requested_days")
    if requested_days:
        parts.append(f"{requested_days} 天")
    if facts:
        nights = (facts.get("nights") or {})
        if nights.get("value") is not None:
            parts.append(f"{'预计 ' if nights.get('status') != 'confirmed' else ''}"
                         f"{nights['value']} 晚")
        route = (facts.get("route") or {})
        distance_count = int(route.get("distance_count") or 0)
        duration_count = int(route.get("duration_count") or 0)
        route_km = round(float(route.get("verified_total_km") or 0), 1)
        route_minutes = round(float(route.get("verified_total_minutes") or 0))
        measured_details = []
        if distance_count:
            measured_details.append(f"{distance_count} 段有里程，合计约 {route_km:g} 公里")
        if duration_count:
            measured_details.append(f"{duration_count} 段有耗时，合计约 {route_minutes:g} 分钟")
        if route.get("status") == "complete":
            verified_count = int(route.get("verified_count") or 0)
            advisory_count = int(route.get("advisory_count") or 0)
            if measured_details:
                if route.get("region_level_only"):
                    parts.append("路线耗时已估算（区域级）")
                elif not distance_count:
                    parts.append("路线耗时已估算（" + "，".join(measured_details) + "）")
                else:
                    coverage = ("全程交通段" if verified_count
                                and verified_count == int(route.get("transport_count") or 0)
                                and not advisory_count and not route.get("unverified")
                                else f"{verified_count} 段已测量，非全程合计")
                    parts.append(f"路线估算（{coverage}）：" + "，".join(measured_details))
                if advisory_count:
                    rail_count = int(route.get("rail_advisory_count") or 0)
                    scheduled_count = int(route.get("scheduled_count") or 0)
                    suffix = (f"（铁路 {rail_count} 段以 12306 为准）" if rail_count
                              else (f"（含 {scheduled_count} 段班次时刻证据）"
                                    if scheduled_count else ""))
                    parts.append(f"另有 {advisory_count} 段未纳入测量{suffix}")
            elif route.get("region_level_only"):
                parts.append("路线耗时已估算（区域级）")
            elif int(route.get("region_endpoint_count") or 0) > 0:
                parts.append("路线耗时已估算（含区域级估算）")
            else:
                parts.append("路线耗时已估算")
        elif route.get("status") == "synthetic_only":
            parts.append(f"测试构造路线约 {round(float(route.get('synthetic_total_km') or 0))} 公里"
                         "（未调用真实地图服务）")
        elif route.get("status") == "unverified_source":
            parts.append("路线来源未核实")
        elif route.get("status") == "advisory_only":
            scheduled_count = int(route.get("scheduled_count") or 0)
            if scheduled_count:
                parts.append(f"班次时刻来自查证资料（{scheduled_count} 段），"
                             "未纳入路线里程/耗时统计")
            elif int(route.get("rail_advisory_count") or 0):
                parts.append("铁路以 12306 为准，未纳入路线里程/耗时统计")
            else:
                parts.append("部分步行、铁路或航班路段未纳入路线里程统计")
        elif route.get("status") in {"partial", "unavailable", "mixed_provenance"}:
            count = len(route.get("unverified") or [])
            if route.get("provider_verified_count"):
                provider_count = int(route.get("provider_verified_count") or 0)
                verified_count = int(route.get("verified_count") or 0)
                unknown_count = int(route.get("unknown_count") or 0)
                synthetic_count = int(route.get("synthetic_count") or 0)
                details = []
                if distance_count:
                    total_km = round(float(route.get("verified_total_km") or 0), 1)
                    if total_km > 0:
                        details.append(f"{distance_count} 段有里程，约 {total_km:g} 公里")
                if duration_count:
                    total_minutes = round(float(route.get("verified_total_minutes") or 0))
                    details.append(f"{duration_count} 段有耗时，合计约 {total_minutes:g} 分钟")
                detail_text = ("：" + "，".join(details)) if details else ""
                if provider_count == verified_count:
                    parts.append(f"已获取地图路线 {provider_count} 段{detail_text}"
                                 f"（{count} 段待核实）")
                else:
                    mix = []
                    if provider_count:
                        mix.append(f"地图服务 {provider_count} 段")
                    if unknown_count:
                        mix.append(f"来源未核实 {unknown_count} 段")
                    if synthetic_count:
                        mix.append(f"测试构造 {synthetic_count} 段")
                    parts.append(f"已测量 {verified_count} 段（{'，'.join(mix)}）"
                                 f"{detail_text}（{count} 段待核实）")
            elif route.get("synthetic_count"):
                parts.append(f"测试构造路线约 {round(float(route.get('synthetic_total_km') or 0))} 公里"
                             "（未调用真实地图服务）")
            else:
                parts.append("路线待核实")
    companion = _requirement_value(requirements, "companion_count")
    if companion:
        companion_text = str(companion).strip()
        if companion_text and not companion_text.endswith("人"):
            companion_text += " 人"
        if companion_text:
            parts.append(companion_text)
    mode = _human_value("travel_mode", _requirement_value(requirements, "travel_mode"))
    if mode:
        parts.append(str(mode))
    departure = (plan_payload.get("departure") or {}).get("name")
    if departure:
        parts.append(f"{departure}出发")
    budget = _requirement_value(requirements, "budget_range")
    if budget:
        label = str(budget) if "预算" in str(budget) else f"预算 {budget}"
        if str(budget).strip() in {"暂不确定", "不确定", "未定", "待定", "还没想好", "未知"}:
            parts.append("预算暂不确定")
        elif any(token in label for token in ("左右", "以内", "以上", "至", "–", "-")):
            parts.append(label)
        else:
            parts.append(f"{label} 左右")
    return " · ".join(parts)


def _strip_code_fence(text: str) -> str:
    value = text.strip()
    if value.startswith("```"):
        value = re.sub(r"^```[a-zA-Z0-9_-]*\s*\n?", "", value)
        value = re.sub(r"\n?```\s*$", "", value)
    return value.strip()


def parse_commentary(markdown_text: str, *, required_days: int) -> ReportSections:
    """解析模型写的完整解说；只做章节结构校验，不做逐句审计。"""
    text = _strip_code_fence(str(markdown_text or ""))
    text = re.sub(r"^\s*#\s+.*?\n+", "", text, count=1)
    if not text:
        raise ValueError("报告正文为空")
    buckets: dict[str, list[str]] = {
        "overview": [], "budget": [], "lodging": [], "checklist": [], "uncertain": [], "practical": []}
    day_buffers: dict[int, list[str]] = {}
    preamble: list[str] = []
    current: tuple[str, int | None] | None = None
    buffer: list[str] = []

    def flush():
        if current is None:
            preamble.extend(buffer)
        elif current[0] == "day":
            day_buffers.setdefault(int(current[1]), []).extend(buffer)
        elif current[0] in buckets:
            buckets[current[0]].extend(buffer)

    for line in text.splitlines():
        heading = re.match(r"^(#{1,4})\s+(.+?)\s*$", line)
        if heading:
            title = heading.group(2).strip()
            day_match = re.search(r"第\s*(\d+)\s*天", title)
            # 章节内的自由小标题属于该章节，保留原 Markdown 层级与正文。
            # 只有约定的报告章节边界才切换存储区域。
            section_title = any(word in title for word in (
                "总览", "住宿", "实用信息", "预算", "出发前确认", "待核实",
                "不确定", "清单", "出发前", "逐日"))
            if current is not None and not day_match and not section_title:
                buffer.append(line)
                continue
            flush()
            buffer = []
            if day_match:
                current = ("day", int(day_match.group(1)))
            elif "总览" in title:
                current = ("overview", None)
            elif "住宿" in title and "预算" in title:
                # 旧格式兼容：合并章节仍进预算区，不猜测哪一段是住宿。
                current = ("budget", None)
            elif "住宿" in title:
                current = ("lodging", None)
            elif "实用信息" in title:
                current = ("practical", None)
            elif "预算" in title:
                current = ("budget", None)
            elif "出发前确认" in title or "待核实" in title or "不确定" in title:
                current = ("uncertain", None)
            elif "清单" in title or "出发前" in title:
                current = ("checklist", None)
            elif "逐日" in title:
                current = ("ignore", None)
            else:
                current = ("ignore", None)
            continue
        buffer.append(line)
    flush()

    overview = "\n".join(buckets["overview"]).strip() or "\n".join(preamble).strip()
    day_notes = {index: "\n".join(lines).strip() for index, lines in day_buffers.items()}
    missing = [index for index in range(1, required_days + 1) if not day_notes.get(index)]
    if not overview:
        raise ValueError("缺少「总览」章节：请用 `## 总览` 写完整概述")
    if missing:
        raise ValueError(f"缺少第 {'、'.join(str(index) for index in missing)} 天的解说："
                         "请每天用 `### 第 N 天` 写一节")
    return ReportSections(
        overview=overview,
        day_notes={index: day_notes[index] for index in range(1, required_days + 1)},
        budget="\n".join(buckets["budget"]).strip(),
        lodging="\n".join(buckets["lodging"]).strip(),
        checklist="\n".join(buckets["checklist"]).strip(),
        uncertain="\n".join(buckets["uncertain"]).strip(),
        practical="\n".join(buckets["practical"]).strip(),
    )


def _conflict_rows(day: dict, items: list[dict]) -> list[dict]:
    return [
        {"day": day.get("day"), "activity_title": item.get("title"),
         "kind": "opening_hours" if item.get("opening_warning") else "schedule",
         "message": item.get("opening_warning") or item.get("schedule_note"),
         "optional": bool(item.get("optional"))}
        for item in items
        if item.get("opening_warning") or item.get("schedule_note")
    ]


def supplementary_conflicts(plan_payload: dict, frozen_records,
                            supplementary_records, facts: dict | None = None) -> list[dict]:
    """报告阶段补查记录与冻结行程的确定性冲突（仅开放时段冲突）。

    冻结事实（路线/住宿/预算/逐日安排）不因补查改变；这里只对比在
    冻结记录集与“冻结+补查”记录集下新出现的开放时段冲突，与冻结
    ``assess_report`` 只看 opening_warning 的口径一致。演出排期未确认
    仍由逐日 schedule_note 呈现，不因补查先后被升级为冲突。返回空表示
    补查未与冻结安排冲突；非空由调用方明确标注并把核心冲突降级为
    needs_decision。
    """
    supplementary = list(supplementary_records or ())
    if not supplementary:
        return []
    frozen = list(frozen_records or ())
    frozen_days = build_report_days(plan_payload, frozen, facts=facts)
    # 补查记录在前：同一地点的最新详情优先于冻结前旧详情（不改变冻结行程事实）。
    merged_days = build_report_days(
        plan_payload, list(supplementary) + frozen, facts=facts)
    existing: set[tuple] = set()
    for day in frozen_days:
        for row in _conflict_rows(day, list(day.get("items") or ())
                                  + list(day.get("inactive_items") or ())):
            if row["kind"] != "opening_hours":
                continue
            existing.add((row["day"], row["activity_title"], row["kind"],
                          row["message"], row["optional"]))
    conflicts: list[dict] = []
    seen: set[tuple] = set()
    for day in merged_days:
        for row in _conflict_rows(day, list(day.get("items") or ())
                                  + list(day.get("inactive_items") or ())):
            if row["kind"] != "opening_hours":
                continue
            key = (row["day"], row["activity_title"], row["kind"],
                   row["message"], row["optional"])
            if key in existing or key in seen:
                continue
            seen.add(key)
            conflicts.append(row)
    return conflicts


def assess_report(plan: ActivityPlan, days: list[dict],
                  goal: ReportGoal | None = None, facts: dict | None = None) -> tuple[str, dict]:
    """按现有三态语义判定；辅助“待核实”不改变状态。"""
    conflicts = [
        {"day": day["day"], "title": item["title"], "warning": item["warning"] or item.get("schedule_note"),
         "optional": bool(item.get("optional"))}
        for day in days for item in (*day["items"], *day.get("inactive_items", ()))
        if item.get("opening_warning", item["warning"])
        or item.get("schedule_state") in {"closed_or_stopped", "booking_restricted"}
    ]
    core_conflicts = [item for item in conflicts if not item["optional"]]
    if core_conflicts:
        return "needs_decision", {"reason": "frozen_itinerary_conflict",
                                  "conflicts": core_conflicts,
                                  "optional_conflicts": [item for item in conflicts if item["optional"]]}
    route = (facts or {}).get("route") or {}
    schedule_issues = list(route.get("schedule_issues") or ())
    if schedule_issues:
        return "needs_decision", {
            "reason": "schedule_evidence_invalid",
            "schedule_issues": schedule_issues[:8],
            "optional_conflicts": [item for item in conflicts if item["optional"]],
        }
    route_time_conflicts = list(route.get("route_time_conflicts") or ())
    if route_time_conflicts:
        return "needs_decision", {
            "reason": "route_time_conflict",
            "conflicts": route_time_conflicts,
            "route_time_conflicts": route_time_conflicts,
            "optional_conflicts": [item for item in conflicts if item["optional"]],
        }
    departures = route.get("departure_issues")
    if departures is None:
        departures = [row.model_dump() for row in departure_findings(plan)]
    tight = [row for row in departures if row["code"] == "transfer_buffer_short"]
    if tight:
        return "needs_decision", {"reason": "transfer_buffer_short", "departure_issues": departures[:8]}
    if route.get("status") in {"partial", "unavailable"}:
        return "partial", {"reason": "route_facts_incomplete",
                           "unverified": (route.get("unverified") or [])[:8]}
    if route.get("status") in {"synthetic_only", "unverified_source", "mixed_provenance"}:
        return "partial", {"reason": "route_facts_unverified_source",
                           "provider_verified_count": route.get("provider_verified_count", 0),
                           "synthetic_count": route.get("synthetic_count", 0)}
    actual_days = {day.day_index for day in plan.days}
    if plan.requested_days and set(range(1, plan.requested_days + 1)) - actual_days:
        return "partial", {"reason": "requested_days_incomplete"}
    fact = derive_return_fact(plan, (facts or {}).get("_place_scope"))
    items = [item for day in plan.days for item in day.items]
    advisories = []
    for requirement in (getattr(goal, "core_requirements", ()) or ()):
        if requirement.kind == "return":
            wrong_day = requirement.day_index is not None and fact.day_index != requirement.day_index
            if fact.status != "known" or wrong_day:
                return "needs_decision", {"reason": "core_return_unmet"}
        elif requirement.kind == "include_heritage":
            if not any(item.kind == "heritage" for item in items):
                return "needs_decision", {"reason": "core_heritage_unmet"}
        elif requirement.kind == "visit":
            if requirement.day_index is not None:
                day_items = [item for day in plan.days
                             if day.day_index == requirement.day_index
                             for item in day.items]
                if not any(item.kind in {"heritage", "poi"} for item in day_items):
                    return "needs_decision", {"reason": "core_visit_unmet"}
            else:
                # 无指定日：只能确认行程中有可参观安排，原文进 advisories
                if not any(item.kind in {"heritage", "poi"} for item in items):
                    return "needs_decision", {"reason": "core_visit_unmet"}
                advisories.append(requirement.statement)
        elif requirement.kind == "date":
            if requirement.day_index is not None:
                if requirement.day_index not in actual_days:
                    return "needs_decision", {"reason": "core_date_unmet"}
            else:
                advisories.append(requirement.statement)
        elif requirement.kind == "performance" and getattr(goal, "purpose", None) == "executable":
            return "partial", {"reason": "core_performance_unverified"}
        elif requirement.kind == "other":
            # 普通路线/人数/住宿等目标没有结构化校验器；作为内容覆盖提示，
            # 不把整份报告判成 needs_decision。真正无法执行的核心冲突由
            # 上面的 return/include_heritage 与日程冲突处理。
            advisories.append(requirement.statement)
    if plan.round_trip_required and fact.status != "known":
        return "partial", {"reason": "return_unverified"}
    delivery_gaps = list(plan.delivery_gaps())
    if delivery_gaps:
        return "partial", {"reason": "core_arrangements_incomplete",
                           "gap_count": len(delivery_gaps),
                           "gaps": delivery_gaps[:10],
                           "optional_conflicts": [item for item in conflicts if item["optional"]],
                           "advisories": advisories}
    lodging = (facts or {}).get("lodging") or {}
    expected_nights = int(lodging.get("expected_nights") or 0)
    unresolved_nights = int(lodging.get("unresolved_nights") or 0)
    if expected_nights > 0 and unresolved_nights > 0:
        return "partial", {"reason": "lodging_coverage_incomplete",
                           "expected_nights": expected_nights,
                           "unresolved_nights": unresolved_nights,
                           "unplaced_nights": int(lodging.get("unplaced_nights") or 0),
                           "missing_nights": int(lodging.get("missing_nights") or 0),
                           "night_slots": lodging.get("night_slots") or [],
                           "optional_conflicts": [item for item in conflicts if item["optional"]],
                           "advisories": advisories}
    important_implicit = (
        ((facts or {}).get("structure") or {}).get("important_implicit_moves") or [])
    if important_implicit:
        return "partial", {"reason": "cross_city_implicit_move",
                           "moves": important_implicit[:8],
                           "optional_conflicts": [item for item in conflicts if item["optional"]],
                           "advisories": advisories}
    optional_dependencies = list(plan.optional_dependencies())
    if optional_dependencies:
        return "partial", {"reason": "optional_activity_dependency",
                           "dependencies": optional_dependencies[:8],
                           "optional_conflicts": [item for item in conflicts if item["optional"]],
                           "advisories": advisories}
    if any(item.get("schedule_state") in {"reservation_required", "workshop_listed",
                                          "hands_on_unconfirmed", "performance_unconfirmed"}
           for day in days for item in day["items"] if not item.get("optional")):
        return "partial", {"reason": "core_experience_unverified"}
    if departures:
        return "partial", {"reason": "departure_access_unverified", "departure_issues": departures[:8]}
    return "complete", {"reason": "core_requirements_satisfied",
                        "optional_conflicts": [item for item in conflicts if item["optional"]],
                        "advisories": advisories}


_LIST_ITEM_LINE = re.compile(r"^\s{0,3}(?:[-*+]|\d{1,9}\.)\s+")
_FENCE_LINE = re.compile(r"^\s*```")
_TAG_SPLIT = re.compile(r"(<[^>]+>)")
#: URL 只认 RFC3986 ASCII 字符；紧贴的中文正文（无空格）不算 URL 的一部分。
_BARE_URL_TOKEN = re.compile(
    r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+", re.IGNORECASE)
_URL_ENTITY_TAIL = re.compile(r"(?:&(?:amp|lt|gt|quot|#39);)+$")
#: URL 尾部不该进入链接的标点（中文收尾括号等不可能是 URL 的一部分）。
_URL_TRAILING_PUNCT = ".,;:!?、。！？；：）】」》〉”’…"


def _ensure_list_breaks(text: str) -> str:
    """在普通段落/加粗标题行与紧随的列表行之间补空行。

    模型正文常把「**小标题**」下一行直接写列表，Python-Markdown 会把列表
    当作段落延续行渲染成纯文本；插入空行让 `-/*/1.` 正常生成
    ``<ul>/<ol>``。表格后紧跟列表时也补空行，避免列表被吸进表格；
    引用行、标题行、代码围栏与已有空行不动。
    """
    lines = str(text or "").splitlines()
    out: list[str] = []
    in_fence = False
    for line in lines:
        if _FENCE_LINE.match(line):
            in_fence = not in_fence
            out.append(line)
            continue
        if (not in_fence and _LIST_ITEM_LINE.match(line) and out
                and out[-1].strip()
                and not _LIST_ITEM_LINE.match(out[-1])
                and not out[-1].lstrip().startswith((">", "#", "    ", "\t"))):
            out.append("")
        out.append(line)
    return "\n".join(out)


def _linkify_bare_urls(rendered: str) -> str:
    """把正文文本节点里的裸 http(s) URL 转成可点击 <a>。

    只处理标签之间的文本（不碰已有 href/代码块）；尾部标点与转义实体
    不进入链接；以 ``...``/``…`` 结尾的 URL 属于被硬截断的地址，渲染层
    无法还原完整记录，保留原文不加链接（不伪造目标）。
    """
    parts = _TAG_SPLIT.split(rendered)
    skip_depth = 0
    for index, part in enumerate(parts):
        if index % 2:
            lowered = part.lower()
            if lowered.startswith(("<pre", "<code")) and not lowered.endswith("/>"):
                skip_depth += 1
            elif lowered.startswith(("</pre", "</code")) and skip_depth:
                skip_depth -= 1
            continue
        if skip_depth:
            continue

        def _replace(match: re.Match) -> str:
            url = match.group(0)
            if url.endswith(("...", "…")):
                # 被硬截断的 URL：渲染层无法还原完整记录，保留原文不加
                # 链接（不伪造目标）。
                return match.group(0)
            trail = ""
            entity = _URL_ENTITY_TAIL.search(url)
            if entity:
                trail, url = url[entity.start():], url[:entity.start()]
            while url and url[-1] in _URL_TRAILING_PUNCT:
                trail, url = url[-1] + trail, url[:-1]
            while url.endswith(")") and url.count("(") < url.count(")"):
                trail, url = ")" + trail, url[:-1]
            href = html_lib.escape(url.replace("&amp;", "&"), quote=True)
            return (f'<a href="{href}" target="_blank" rel="noopener noreferrer">'
                    f'{url}</a>{trail}')

        parts[index] = _BARE_URL_TOKEN.sub(_replace, part)
    return "".join(parts)


def _markdown_html(text: str) -> str:
    # 先转义原始 `<`，避免模型正文里的 HTML 标签直接进入 artifact；Markdown
    # 自身的强调/列表/表格仍正常生成。图片会引入外部资源，直接移除；
    # 裸 URL 在标签文本节点内补成可点击链接。
    escaped = str(text or "").replace("<", "&lt;")
    rendered = markdown.markdown(_ensure_list_breaks(escaped),
                                 extensions=_MARKDOWN_EXTENSIONS)
    rendered = _IMG_TAG.sub("", rendered)
    rendered = _linkify_bare_urls(rendered)
    return _UNSAFE_URL.sub(r'\1="about:blank"', rendered)

