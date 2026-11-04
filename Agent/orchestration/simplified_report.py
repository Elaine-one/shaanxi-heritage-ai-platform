# -*- coding: utf-8 -*-
"""简化融合版报告核心：服务端行程事实 + 模型完整解说 + 模板渲染。

边界：
- 这里只处理**报告内容**：把不可变工作稿渲染成页面事实，解析模型写好的
  Markdown 解说，按现有三态语义判定 assessment，再交给 ``MySqlReportStore``
  发布。保存/版本/来源绑定仍由现有 ReportOperation 与 Artifact 负责。
- 不引入 ReportNotes、逐句证据 JSON、独立审阅或新的状态机。
- HTML/CSS 只在模板文件里；未来 Skill 提供设计规范/模板时替换模板路径即可，
  本模块不实现模板管理系统。
"""
from __future__ import annotations

import html as html_lib
import json
import re
from dataclasses import dataclass
from pathlib import Path

import markdown

from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.itinerary.return_facts import derive_return_fact
from Agent.domain.plan_artifacts.report_operation import ReportGoal

TEMPLATE_VERSION = "simplified-1"
TEMPLATE_PATH = (Path(__file__).resolve().parents[1]
                 / "infrastructure" / "rendering" / "templates" / "simplified_report.html")

_KIND_CN = {"transport": "交通", "dining": "餐饮", "heritage": "非遗体验",
            "poi": "地点", "rest": "休息", "optional": "可选", "lodging": "住宿"}
_TIME_RANGE = re.compile(r"(\d{1,2}):(\d{2})\s*[-–~至]\s*(\d{1,2}):(\d{2})")
_ASSESSMENT_LABELS = {
    "complete": "已保存",
    "partial": "已保存 · 部分安排待落实",
    "needs_decision": "已保存 · 需要讨论取舍",
}
_MARKDOWN_EXTENSIONS = ["tables", "fenced_code", "sane_lists"]
_UNSAFE_URL = re.compile(r"""(href|src)\s*=\s*(["'])\s*(?:javascript|data|vbscript):[^"']*\2""",
                         re.IGNORECASE)
_IMG_TAG = re.compile(r"<img\b[^>]*>", re.IGNORECASE)


@dataclass(frozen=True)
class ReportSections:
    overview: str
    day_notes: dict[int, str]
    budget: str = ""
    checklist: str = ""
    uncertain: str = ""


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
    return (f"路线估算：{distance if distance is not None else '—'} 公里 · "
            f"{duration if duration is not None else '—'} 分钟")


def _opening_warning(item: dict, next_item: dict | None, records: dict) -> str:
    """标记工作稿时间与资料开放时段不符，以及改到开放时段是否撞下一项。

    只描述冲突和需要用户决定的取舍，绝不改写工作稿时间。
    """
    place = (item.get("place") or {}).get("name") or ""
    start = _minutes(item.get("start_time"))
    if not place or start is None:
        return ""
    duration = int(item.get("duration_minutes") or 0)
    end = start + duration if duration else None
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
        ranges = []
        for payload in payloads:
            for key in ("open_time", "opentime2"):
                value = str(payload.get(key) or "")
                for match in _TIME_RANGE.finditer(value):
                    start_h, start_m, end_h, end_m = (int(part) for part in match.groups())
                    ranges.append((start_h * 60 + start_m, end_h * 60 + end_m))
        if not ranges:
            continue
        if any(start >= open_start and (not end or end <= open_end)
               for open_start, open_end in ranges):
            return ""
        times = " / ".join(dict.fromkeys(
            f"{_hhmm(open_start)}–{_hhmm(open_end)}" for open_start, open_end in ranges))
        warning = f"开放时间冲突：工作稿排 {_hhmm(start)}–{_hhmm(end)}，资料标注开放时段为 {times}"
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
        warning += "。报告未改动工作稿时间，需你决定调整或取消。"
        return warning
    return ""


def build_report_days(plan_payload: dict, research_records) -> list[dict]:
    """从不可变工作稿生成页面事实；不读也不改任何用户编辑状态。"""
    records = _record_map(research_records)
    days = []
    for day in (plan_payload or {}).get("days") or []:
        raw_items = day.get("items") or []
        items = []
        for index, item in enumerate(raw_items):
            start = _minutes(item.get("start_time"))
            duration = item.get("duration_minutes")
            end = start + int(duration) if start is not None and duration else None
            if item.get("kind") == "transport":
                place = (f"{(item.get('origin') or {}).get('name')} → "
                         f"{(item.get('destination') or {}).get('name')}")
            else:
                place = (item.get("place") or {}).get("name") or ""
            next_item = raw_items[index + 1] if index + 1 < len(raw_items) else None
            items.append({
                "kind": item.get("kind"),
                "kind_cn": _KIND_CN.get(item.get("kind"), item.get("kind")),
                "title": item.get("title"), "place": place,
                "time": _hhmm(start) if start is not None else "灵活",
                "end_time": _hhmm(end) if end is not None else "",
                "route": _route_of(item, records),
                "warning": _opening_warning(item, next_item, records),
            })
        days.append({"day": day.get("day_index"), "date": day.get("plan_date"),
                     "theme": day.get("theme") or "", "items": items})
    return days


def _requirement_value(requirements, key):
    value = (requirements or {}).get(key)
    if isinstance(value, dict):
        return value.get("value")
    return value


def _human_value(key: str, value):
    maps = {
        "travel_mode": {"self_driving": "自驾", "public_transport": "公共交通",
                        "high_speed_rail": "高铁", "chartered": "包车"},
        "pace": {"balanced": "劳逸结合", "relaxed": "轻松悠闲", "packed": "紧凑深度"},
    }
    if isinstance(value, str):
        return maps.get(key, {}).get(value, value)
    return value


def build_report_meta(plan_payload: dict, requirements) -> str:
    plan_payload = plan_payload or {}
    parts = []
    requested_days = plan_payload.get("requested_days")
    if requested_days:
        parts.append(f"{requested_days} 天")
    companion = _requirement_value(requirements, "companion_count")
    if companion:
        parts.append(f"{companion} 人")
    mode = _human_value("travel_mode", _requirement_value(requirements, "travel_mode"))
    if mode:
        parts.append(str(mode))
    departure = (plan_payload.get("departure") or {}).get("name")
    if departure:
        parts.append(f"{departure}出发")
    budget = _requirement_value(requirements, "budget_range")
    if budget:
        label = str(budget) if "预算" in str(budget) else f"预算 {budget}"
        parts.append(label if "左右" in label else f"{label} 左右")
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
    buckets: dict[str, list[str]] = {"overview": [], "budget": [], "checklist": [], "uncertain": []}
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
            flush()
            buffer = []
            if day_match:
                current = ("day", int(day_match.group(1)))
            elif "总览" in title:
                current = ("overview", None)
            elif "住宿" in title or "预算" in title:
                current = ("budget", None)
            elif "清单" in title or "出发前" in title:
                current = ("checklist", None)
            elif "待核实" in title or "不确定" in title:
                current = ("uncertain", None)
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
        checklist="\n".join(buckets["checklist"]).strip(),
        uncertain="\n".join(buckets["uncertain"]).strip(),
    )


def assess_report(plan: ActivityPlan, days: list[dict],
                  goal: ReportGoal | None = None) -> tuple[str, dict]:
    """按现有三态语义判定；辅助“待核实”不改变状态。"""
    conflicts = [
        {"day": day["day"], "title": item["title"], "warning": item["warning"]}
        for day in days for item in day["items"] if item["warning"]
    ]
    if conflicts:
        return "needs_decision", {"reason": "frozen_itinerary_conflict", "conflicts": conflicts}
    actual_days = {day.day_index for day in plan.days}
    if plan.requested_days and set(range(1, plan.requested_days + 1)) - actual_days:
        return "partial", {"reason": "requested_days_incomplete"}
    fact = derive_return_fact(plan)
    items = [item for day in plan.days for item in day.items]
    for requirement in (getattr(goal, "core_requirements", ()) or ()):
        if requirement.kind == "return":
            wrong_day = requirement.day_index is not None and fact.day_index != requirement.day_index
            if fact.status != "known" or wrong_day:
                return "needs_decision", {"reason": "core_return_unmet"}
        elif requirement.kind == "include_heritage":
            if not any(item.kind == "heritage" for item in items):
                return "needs_decision", {"reason": "core_heritage_unmet"}
        elif requirement.kind == "performance" and getattr(goal, "purpose", None) == "executable":
            return "partial", {"reason": "core_performance_unverified"}
        elif requirement.kind == "other":
            return "needs_decision", {"reason": "core_requirement_ambiguous"}
    if plan.round_trip_required and fact.status != "known":
        return "partial", {"reason": "return_unverified"}
    return "complete", {"reason": "core_requirements_satisfied"}


def _markdown_html(text: str) -> str:
    # 先转义原始 `<`，避免模型正文里的 HTML 标签直接进入 artifact；Markdown
    # 自身的强调/列表/表格仍正常生成。图片会引入外部资源，直接移除。
    rendered = markdown.markdown(str(text or "").replace("<", "&lt;"),
                                 extensions=_MARKDOWN_EXTENSIONS)
    rendered = _IMG_TAG.sub("", rendered)
    return _UNSAFE_URL.sub(r'\1="about:blank"', rendered)


def render_report_html(days: list[dict], sections: ReportSections, *, title: str,
                       meta: str, assessment: str,
                       template_path: Path | str | None = None) -> str:
    """展示层：所有 CSS/布局在模板；此处只把数据填入占位符。"""
    def esc(value) -> str:
        return html_lib.escape(str(value or ""), quote=True)

    cards = []
    for day in days:
        rows = []
        for item in day["items"]:
            badge = f'<span class="badge">{esc(item["kind_cn"])}</span>' if item["kind_cn"] else ""
            warning = f'<p class="warn">{esc(item["warning"])}</p>' if item["warning"] else ""
            route = f'<p class="muted">{esc(item["route"])}</p>' if item["route"] else ""
            end = f"–{esc(item['end_time'])}" if item["end_time"] else ""
            rows.append(
                f'<li><time>{esc(item["time"])}{end}</time><div><h4>{badge}{esc(item["title"])}</h4>'
                f'<p class="place">{esc(item["place"])}</p>{route}{warning}</div></li>')
        cards.append(
            f'<section class="day"><header><h3>第 {esc(day["day"])} 天</h3>'
            f'<span class="date">{esc(day["date"] or "日期待定")}</span>'
            f'<p class="theme">{esc(day["theme"])}</p></header>'
            f'<ol class="timeline">{"".join(rows)}</ol>'
            f'<div class="note">{_markdown_html(sections.day_notes.get(day["day"], ""))}</div></section>')
    replacements = {
        "{{status}}": esc(_ASSESSMENT_LABELS.get(assessment, assessment)),
        "{{title}}": esc(title),
        "{{meta}}": esc(meta),
        "{{overview}}": _markdown_html(sections.overview),
        "{{days}}": "".join(cards),
        "{{budget}}": _markdown_html(sections.budget),
        "{{checklist}}": _markdown_html(sections.checklist),
        "{{uncertain}}": _markdown_html(sections.uncertain),
    }
    path = Path(template_path) if template_path is not None else TEMPLATE_PATH
    html = path.read_text(encoding="utf-8")
    for key, value in replacements.items():
        html = html.replace(key, value)
    return html
