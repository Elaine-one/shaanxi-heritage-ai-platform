# -*- coding: utf-8 -*-
"""旅行杂志风正式渲染器：只做展示层映射，共用报告数据与评估结果。

与专业手册同源：输入是 ``build_report_days`` / ``ReportSections`` / TripFacts，
不反向解析任何已渲染 HTML，也不改变事实、assessment 或版本交付。
"""
from __future__ import annotations

import html as html_lib
import re
from pathlib import Path

from Agent.domain.itinerary.activity_plan import day_display_title
from Agent.orchestration.professional_report import (
    _budget_total,
    _cover_meta,
    _day_primary,
    _day_stops,
    _heritage_facts_html,
    _lodging_summary,
    _map_places,
    _movement_list_html,
    _public_markdown,
    _public_text,
    _route_map_svg,
    _route_summary,
    _supplementary_html,
)
from Agent.orchestration.simplified_report import assessment_label

MAGAZINE_TEMPLATE_VERSION = "travel-magazine-1"
MAGAZINE_TEMPLATE_PATH = (
    Path(__file__).resolve().parents[1]
    / "infrastructure" / "rendering" / "templates" / "magazine_report.html"
)


def _esc(value) -> str:
    return html_lib.escape(str(value or ""), quote=True)


def _split_overview(markdown: str) -> tuple[str, str]:
    """把总览拆成导语和正文；只拆第一个顶层段落，其余 HTML 原样保留。"""
    html = _public_markdown(markdown)
    match = re.match(r"\s*<p>.*?</p>", html, re.S)
    if not match:
        return "", html
    return match.group(0).strip(), html[match.end():].lstrip()


def _amount_parts(total: str) -> tuple[str, str]:
    match = re.match(r"^([0-9][0-9,]*)(.*)$", str(total or "").strip())
    if not match:
        return str(total or ""), ""
    return match.group(1), match.group(2).strip()


def _item_time(item: dict) -> str:
    """正式时间线完整保留开始/结束时间与“建议”标记。"""
    label = f"{_esc(item.get('time_label'))} " if item.get("time_label") else ""
    end = f"–{_esc(item.get('end_time'))}" if item.get("end_time") else ""
    return f"{label}{_esc(item.get('time'))}{end}"


def _item_notes(item: dict, *, inactive: bool) -> str:
    notes = []
    if inactive:
        notes.append("不排入正式时间线")
    # 建议时段说明进正文（.item-note），不进窄时间列；与专业手册同口径。
    for key in ("route", "time_note", "schedule_note", "warning"):
        value = _public_text(item.get(key))
        if value:
            notes.append(_esc(value))
    return "".join(f'<span class="item-note">{note}</span>' for note in notes)


def _item_html(item: dict, *, inactive: bool = False) -> str:
    badge = f'<span class="item-kind">{_esc(item.get("kind_cn"))}</span>' if item.get("kind_cn") else ""
    if inactive:
        badge += '<span class="item-kind">备选</span>'
    title = _esc(item.get("title"))
    place = f'<span class="item-place">{_esc(item.get("place"))}</span>' if item.get("place") else ""
    return (
        '<li class="day-item">'
        f'<span class="item-time">{_item_time(item)}</span>'
        '<div class="item-body">'
        f'{badge}<h4>{title}</h4>'
        f'{place}{_item_notes(item, inactive=inactive)}</div></li>')


def _day_html(day: dict, sections) -> str:
    items = "".join(_item_html(item) for item in day.get("items") or ())
    inactive_items = "".join(
        _item_html(item, inactive=True) for item in day.get("inactive_items") or ())
    alternatives = ""
    if inactive_items:
        alternatives = (
            '<aside class="alternatives"><h3>如果计划变了</h3>'
            '<p>以下项目未排入正式时间线；是否调整、改期或跳过由你决定。</p>'
            f'<ul>{inactive_items}</ul></aside>')
    note = _public_markdown(sections.day_notes.get(day.get("day"), ""))
    stops = _day_stops(day)
    return (
        f'<section class="day-section" id="day{_esc(day.get("day"))}">'
        '<div class="shell">'
        '<div class="day-head">'
        f'<div class="day-number">{_esc(str(day.get("day")).zfill(2))}</div>'
        '<div class="day-title">'
        f'<p class="eyebrow">DAY {_esc(day.get("day"))} / {_esc(day.get("date") or "日期待定")}</p>'
        f'<h2>{_esc(day_display_title(day))}</h2>'
        f'<p class="day-route">{_esc(" → ".join(stops))}</p>'
        '</div></div>'
        '<div class="day-grid"><div class="day-schedule">'
        '<h3>当天动线</h3><ol>'
        f'{items}</ol></div>'
        '<article class="day-note"><h3>现场笔记</h3>'
        f'{note}</article></div>'
        f'{alternatives}</div></section>')


def _route_rows_html(days: list[dict]) -> str:
    rows = []
    for day in days:
        stops = _day_stops(day)
        detail = " → ".join(stops[1:3]) if len(stops) > 1 else day_display_title(day)
        rows.append(
            '<div class="route-row">'
            f'<span class="route-row-date">DAY {_esc(str(day.get("day")).zfill(2))} · '
            f'{_esc(day.get("date") or "日期待定")}</span>'
            f'<strong>{_esc(day_display_title(day))}</strong>'
            f'<span>{_esc(detail)}</span></div>')
    return "".join(rows)


def _practical_html(days: list[dict], facts, sections) -> str:
    movement = _movement_list_html(days, _map_places(facts))
    return (
        ('<div class="practical-evidence"><h3>实用信息与查证</h3>'
         + _public_markdown(sections.practical) + '</div>' if sections.practical else '') +
        '<div class="service-grid">'
        '<div class="service-card">'
        '<h3>怎么走</h3>'
        f'<p>{_route_summary(facts)}</p>'
        f'{movement}'
        '</div>'
        '<div class="service-card">'
        '<h3>住哪里</h3>'
        f'<p>{_lodging_summary(facts)}</p>'
        f'{_public_markdown(sections.lodging)}'
        '</div>'
        f'{_heritage_facts_html(facts)}'
        '</div>')


def _prepare_html(sections) -> str:
    checklist = _public_markdown(sections.checklist)
    uncertain = _public_markdown(sections.uncertain)
    columns = []
    if checklist.strip():
        columns.append('<div class="note-card"><h3>固定行前动作</h3>'
                       f'<div class="note-body">{checklist}</div></div>')
    if uncertain.strip():
        columns.append('<div class="note-card"><h3>需要确认的事项</h3>'
                       f'<div class="note-body">{uncertain}</div></div>')
    if not columns:
        columns.append('<div class="note-card"><h3>行前准备</h3><div class="note-body">'
                       '<p>当前行程没有额外固定动作；出发前请核对预约、票价与天气。</p></div></div>')
    return f'<div class="prepare-grid">{"".join(columns)}</div>'


def render_magazine_report_html(days: list[dict], sections, *,
                                title: str, meta: str, assessment: str,
                                purpose: str | None = None,
                                facts=None, requirements=None,
                                template_path: Path | str | None = None,
                                supplementary=None) -> str:
    """旅行杂志风正式渲染；只做展示层映射，不改变事实或评估。"""
    overview_first, overview_rest = _split_overview(sections.overview)
    amount, suffix = _amount_parts(_budget_total(requirements))
    day_titles = " / ".join(day_display_title(day) for day in days)
    route_deck = " · ".join(dict.fromkeys(_day_primary(day) for day in days))
    replacements = {
        "{{title}}": _esc(title),
        "{{subtitle}}": _esc(meta or "按当前行程整理的旅行杂志"),
        "{{status}}": _esc(assessment_label(assessment, purpose)),
        "{{cover_meta}}": _cover_meta(requirements, days),
        "{{cover_route}}": _esc(route_deck),
        "{{cover_day_count}}": _esc(str(len(days))),
        "{{cover_art}}": _route_map_svg(days),
        "{{overview_first}}": overview_first,
        "{{overview_rest}}": overview_rest,
        "{{route_summary}}": _esc(_route_summary(facts)),
        "{{day_titles}}": _esc(day_titles),
        "{{day_count}}": _esc(str(len(days))),
        "{{budget_total}}": _esc(_budget_total(requirements)),
        "{{route_map}}": _movement_list_html(days, _map_places(facts)),
        "{{route_rows}}": _route_rows_html(days),
        "{{days}}": "".join(_day_html(day, sections) for day in days),
        "{{practical}}": _practical_html(days, facts, sections),
        "{{budget_amount}}": _esc(amount),
        "{{budget_suffix}}": _esc(suffix),
        "{{budget_note}}": _esc("预算按你给的口径展示；已明确的价格与待核实项分开看。"),
        "{{budget}}": _public_markdown(sections.budget),
        "{{prepare}}": _prepare_html(sections),
        "{{supplementary}}": _supplementary_html(supplementary),
        "{{footer_note}}": _esc("根据当前行程整理；预约、票价与天气以官方渠道为准。"),
    }
    path = Path(template_path) if template_path is not None else MAGAZINE_TEMPLATE_PATH
    html = path.read_text(encoding="utf-8")
    for key, value in replacements.items():
        html = html.replace(key, value)
    return html
