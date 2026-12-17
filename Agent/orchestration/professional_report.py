# -*- coding: utf-8 -*-
"""专业旅行手册默认模板的展示层映射。

只消费现有 ``build_report_days`` / ``ReportSections`` / TripFacts 数据，
不新增报告协议；旅行杂志风由同数据的 ``magazine_report`` 承载。
"""
from __future__ import annotations

import base64
import re
import hashlib
import html as html_lib
from pathlib import Path

from Agent.orchestration.simplified_report import (
    _ASSESSMENT_LABELS,
    _human_value,
    _markdown_html,
    _requirement_value,
    ReportSections,
)

PROFESSIONAL_TEMPLATE_VERSION = "professional-handbook-1"
_INTERNAL_TERMS = (
    ("本会话路线查询", "地图路线查询"),
    ("本会话天气查询", "天气预报查询"),
    ("本会话", "本次行程"),
    ("工作稿", "行程"),
    ("研究记录", "资料"),
    ("冻结行程", "当前行程"),
)


def _public_text(text) -> str:
    value = str(text or "")
    for internal, public in _INTERNAL_TERMS:
        value = value.replace(internal, public)
    return value


def _public_markdown(text: str) -> str:
    return _markdown_html(_public_text(text))
PROFESSIONAL_TEMPLATE_PATH = (
    Path(__file__).resolve().parents[1]
    / "infrastructure" / "rendering" / "templates" / "professional_report.html"
)
PROFESSIONAL_SCRIPT_PATH = PROFESSIONAL_TEMPLATE_PATH.with_suffix(".js")
PROFESSIONAL_REPORT_SCRIPT = PROFESSIONAL_SCRIPT_PATH.read_text(encoding="utf-8")


def professional_report_script_csp_source() -> str:
    digest = hashlib.sha256(PROFESSIONAL_REPORT_SCRIPT.encode("utf-8")).digest()
    return "'sha256-" + base64.b64encode(digest).decode("ascii") + "'"


def _day_stops(day: dict) -> list[str]:
    stops = []
    for item in day.get("items") or ():
        if item.get("kind") in {"transport", "rest", "lodging", "optional"}:
            continue
        label = str(item.get("place") or item.get("title") or "").strip()
        if label and label not in stops:
            stops.append(label)
    if not stops:
        for item in day.get("items") or ():
            label = str(item.get("title") or "").strip()
            if label and label not in stops:
                stops.append(label)
    return stops[:4]


def _day_primary(day: dict) -> str:
    stops = _day_stops(day)
    return stops[0] if stops else str(day.get("theme") or f"第 {day.get('day')} 天")


def _budget_total(requirements) -> str:
    value = _requirement_value(requirements, "budget_range")
    return str(value or "待定")


def _cover_dates(days: list[dict]) -> str:
    dates = [str(day.get("date")) for day in days if day.get("date")]
    if not dates:
        return "日期待定"
    return dates[0] if len(dates) == 1 else f"{dates[0]} — {dates[-1]}"


def _cover_meta(requirements, days: list[dict]) -> str:
    def cell(label, value):
        return (f'<div><span>{html_lib.escape(label)}</span>'
                f'<strong>{html_lib.escape(str(value or "待定"))}</strong></div>')

    party = _requirement_value(requirements, "companion_count")
    mode = _human_value("travel_mode", _requirement_value(requirements, "travel_mode"))
    budget = _requirement_value(requirements, "budget_range")
    return "".join((
        cell("Dates", _cover_dates(days)),
        cell("Party", party),
        cell("Getting around", mode),
        cell("Budget", budget),
    ))


def _route_line_html(days: list[dict]) -> str:
    rows = []
    for day in days:
        stops = _day_stops(day)
        detail = " → ".join(stops[1:3]) if len(stops) > 1 else str(day.get("theme") or "")
        rows.append(
            f'<div class="route-stop"><span class="route-date">'
            f'DAY {html_lib.escape(str(day.get("day")).zfill(2))}'
            f' · {html_lib.escape(str(day.get("date") or "日期待定"))}</span>'
            f'<strong>{html_lib.escape(_day_primary(day))}</strong>'
            f'<span>{html_lib.escape(detail)}</span></div>')
    return "".join(rows)


_SVG_LABEL_SEPARATORS = re.compile(r"\s*[·:：→，,、/+＋]\s*")
_SVG_LABEL_MAX_CHARS = 13
_SVG_LINE_HEIGHT = 16


def _svg_part_chunks(part: str) -> list[str]:
    """过长且无分隔符的单段按均衡长度切开，避免 8+1 产生孤字/断词。"""
    if len(part) <= _SVG_LABEL_MAX_CHARS:
        return [part]
    count = (len(part) + _SVG_LABEL_MAX_CHARS - 1) // _SVG_LABEL_MAX_CHARS
    size, extra = divmod(len(part), count)
    chunks, start = [], 0
    for index in range(count):
        end = start + size + (1 if index < extra else 0)
        chunks.append(part[start:end])
        start = end
    return chunks


def _svg_label(day: dict) -> tuple[list[str], str]:
    """路线图标签：优先用当日主题；按分隔符/均衡长度换行，不硬截断名称。"""
    raw = str(day.get("theme") or "").strip()
    if not raw:
        raw = _day_primary(day) or f"第 {day.get('day')} 天"
    parts = [part.strip() for part in _SVG_LABEL_SEPARATORS.split(raw) if part.strip()]
    if not parts:
        parts = [raw]
    lines: list[str] = []
    current = ""
    for part in parts:
        chunks = _svg_part_chunks(part)
        for chunk in chunks:
            if not current:
                current = chunk
            elif len(current) + 1 + len(chunk) <= _SVG_LABEL_MAX_CHARS:
                current = current + "·" + chunk
            else:
                lines.append(current)
                current = chunk
    if current:
        lines.append(current)
    return lines, raw


def _route_map_svg(days: list[dict]) -> str:
    if not days:
        return ""
    count = max(2, len(days))
    label_rows = [_svg_label(day) for day in days]
    # 标签变长时同步加宽左右留白，避免首个/末个节点文字被 viewBox 裁掉。
    max_chars = max((len(line) for lines, _raw in label_rows for line in lines), default=1)
    pad = max(60.0, max_chars * 6.5 + 12)
    width = max(420, 120 * count + 80, int(pad * 2 + 120 * (count - 1)))
    top_lines = max((len(lines) for index, (lines, _raw) in enumerate(label_rows)
                     if index % 2 == 0), default=1)
    bottom_lines = max((len(lines) for index, (lines, _raw) in enumerate(label_rows)
                        if index % 2 == 1), default=1)
    # 上方标签基线从 center-22 向上排列；为顶部留出字形空间，必要时下移中心线。
    center = max(110, 37 + max(0, top_lines - 1) * _SVG_LINE_HEIGHT)
    height = max(220, center + 38 + max(0, bottom_lines - 1) * _SVG_LINE_HEIGHT + 8)
    step = (width - 2 * pad) / max(1, count - 1)
    xs = [pad + i * step for i in range(count)]
    path = "M" + " L".join(f"{x:.1f} {center}" for x in xs)
    dots, labels = [], []
    for index, (x, (lines, raw)) in enumerate(zip(xs, label_rows)):
        dots.append(f'<circle cx="{x:.1f}" cy="{center}" r="5" fill="currentColor"/>')
        dots.append(f'<circle cx="{x:.1f}" cy="{center}" r="12" fill="none" '
                    f'stroke="currentColor"/>')
        if index % 2 == 0:
            first_y = center - 22 - (len(lines) - 1) * _SVG_LINE_HEIGHT
        else:
            first_y = center + 38
        spans = "".join(
            f'<tspan x="{x:.1f}" y="{first_y + row * _SVG_LINE_HEIGHT}">'
            f'{html_lib.escape(line)}</tspan>'
            for row, line in enumerate(lines))
        labels.append(f'<text text-anchor="middle" font-family="Songti SC, STSong, serif" '
                      f'font-size="13" fill="#26231d"><title>{html_lib.escape(raw)}</title>'
                      f'{spans}</text>')
    return (f'<svg viewBox="0 0 {width:.0f} {height}" role="img" aria-label="路线示意">'
            f'<g fill="none" stroke="#d7cbb8"><path d="{path}" stroke="currentColor" '
            f'stroke-width="1.4"/>{"".join(dots)}</g>{"".join(labels)}</svg>')


def _route_summary(facts) -> str:
    route = (facts or {}).get("route") or {}
    status = route.get("status")
    provider_count = int(route.get("provider_verified_count") or 0)
    provider_km = float(route.get("provider_total_km") or 0)
    total_minutes = int(round(float(route.get("verified_total_minutes") or 0)))
    advisory_count = int(route.get("advisory_count") or 0)
    unverified = route.get("unverified") or []
    region_only = bool(route.get("region_level_only"))
    if status == "complete":
        details = []
        if provider_km > 0:
            details.append(f"约 {provider_km:g} 公里")
        if total_minutes > 0:
            details.append(f"耗时合计约 {total_minutes} 分钟")
        suffix = f"（{'，'.join(details)}）" if details else ""
        boundary = ("起终点为城市/区域级估算，不含站点、线路与班次"
                    if region_only else "不含实时班次与换乘")
        extra = f"；另有 {advisory_count} 段步行等未计入测量" if advisory_count else ""
        return (f"地图路线估算已获取：{provider_count} 段{suffix}；{boundary}{extra}。"
                "出发前请用导航与官方班次确认。")
    if status in {"partial", "unavailable", "mixed_provenance"}:
        if provider_count:
            details = f"约 {provider_km:g} 公里" if provider_km > 0 else "已有耗时估算"
            text = (f"已获取地图路线估算 {provider_count} 段（{details}）；"
                    f"另有 {len(unverified)} 段路线待核实，不计入总里程。")
        else:
            text = f"路线尚未核验：{len(unverified)} 段路线待核实，不计入总里程。"
        if unverified:
            sample = "；".join(
                f"第 {row.get('day')} 天「{row.get('title')}」" for row in unverified[:3])
            text += f"例如：{sample}。"
        return text + "出发前用导航确认即可。"
    if status == "advisory_only":
        return ("步行、铁路或航班等路段未纳入路线里程测量；班次与换乘请以官方渠道为准，"
                "出发前用地图应用确认。")
    if status == "not_applicable":
        return "本行程没有需要单独测量的长途路线；市内移动请以地图应用确认。"
    if status == "synthetic_only":
        return "路线数据当前为测试构造，未调用真实地图服务，不能按已核验里程使用。"
    if status == "unverified_source":
        return "路线来源未核实，本手册不把里程当作已核验事实；出发前请用导航确认。"
    return "路线状态未提供；具体时间和换乘请以地图应用为准。"


def _lodging_summary(facts) -> str:
    lodging = (facts or {}).get("lodging") or {}
    status = lodging.get("status")
    if status == "confirmed":
        rows = "、".join(
            f"{row.get('city')}{row.get('nights')}晚"
            for row in lodging.get("by_city") or []
            if row.get("city") and row.get("city") != "unknown")
        if rows:
            if lodging.get("area_only"):
                return f"行程已列入住宿区域：{rows}（仅锁定区域与晚数，具体酒店未定、未预订）。"
            return f"行程中已列入住宿：{rows}；是否已预订请以订单为准。"
    if status == "partial":
        confirmed = int(lodging.get("confirmed_nights") or 0)
        unassigned = int(lodging.get("unassigned_nights") or 0)
        parts = []
        if confirmed:
            parts.append(f"已列入 {confirmed} 晚住宿")
        if unassigned:
            parts.append(f"{unassigned} 晚还没有确定住宿地点")
        prefix = "；".join(parts)
        lead = (prefix + "。") if prefix else "行程已列入部分住宿。"
        return lead + "以下为区域建议，未列入行程的夜次请按实际预订核实。"
    return "尚未选定具体酒店。本手册只给区域建议，不代订、不报价。"


def _handbook_item_html(item: dict, *, inactive: bool = False) -> str:
    def esc(value) -> str:
        return html_lib.escape(str(value or ""), quote=True)

    badge = f'<span class="badge">{esc(item.get("kind_cn"))}</span>' if item.get("kind_cn") else ""
    executable = bool(item.get("executable", True))
    if inactive:
        badge += '<span class="badge off">备选</span>'
    elif not executable:
        badge += '<span class="badge off">需调整</span>'
    warn_class = "warn optional" if item.get("optional") else "warn"
    warning = (f'<p class="{warn_class}">{esc(_public_text(item.get("warning")))}</p>'
               if item.get("warning") else "")
    schedule = (f'<p class="muted schedule">{esc(_public_text(item.get("schedule_note")))}</p>'
                if item.get("schedule_note") else "")
    route = (f'<p class="muted">{esc(_public_text(item.get("route")))}</p>'
             if item.get("route") else "")
    end = f"–{esc(item.get('end_time'))}" if item.get("end_time") else ""
    label = f'{esc(item.get("time_label"))} ' if item.get("time_label") else ""
    if inactive:
        return (f'<li><h4>{badge}{esc(item.get("title"))}</h4>'
                f'<p class="place">{esc(item.get("place"))}</p>'
                f'<p class="muted">原计划时间：{label}{esc(item.get("time"))}{end}'
                "（不排入正式时间线）</p>"
                f'{route}{schedule}{warning}</li>')
    li_class = ' class="not-executable"' if not executable else ""
    return (f'<li{li_class}><time>{label}{esc(item.get("time"))}{end}</time>'
            f'<div><h4>{badge}{esc(item.get("title"))}</h4>'
            f'<p class="place">{esc(item.get("place"))}</p>'
            f'{route}{schedule}{warning}</div></li>')


def _handbook_day_html(day: dict, sections: ReportSections) -> str:
    def esc(value) -> str:
        return html_lib.escape(str(value or ""), quote=True)

    rows = [_handbook_item_html(item) for item in day.get("items") or ()]
    inactive = [_handbook_item_html(item, inactive=True)
                for item in day.get("inactive_items") or ()]
    alternatives = ""
    if inactive:
        alternatives = (
            '<div class="alternatives"><h4>备选建议</h4>'
            '<p>以下项目与当前行程或资料时段冲突，未排入正式时间线；'
            '是否调整、改期或跳过由你决定。</p>'
            f'<ul>{"".join(inactive)}</ul></div>')
    note = _public_markdown(sections.day_notes.get(day.get("day"), ""))
    reading = ""
    if note.strip():
        reading = (f'<aside class="day-reading" aria-label="当日解说">'
                   f'<h4>当日解说</h4>{note}</aside>')
    theme = day.get("theme") or _day_primary(day)
    return (
        f'<article class="day" id="day{esc(day.get("day"))}">'
        f'<div class="day-head"><div class="day-number" aria-hidden="true">'
        f'{esc(str(day.get("day")).zfill(2))}</div>'
        f'<div><h3>{esc(theme)}</h3>'
        f'<p class="day-date">{esc(day.get("date") or "日期待定")}</p></div>'
        f'<p class="day-route"><strong>当日路线</strong><br>'
        f'{esc(" → ".join(_day_stops(day)))}</p></div>'
        f'<div class="day-body"><div class="day-main"><ol class="schedule">'
        f'{"".join(rows)}</ol>{alternatives}</div>'
        f'{reading}</div></article>')


def _practical_html(days: list[dict], facts, sections: ReportSections) -> str:
    lodging_html = _public_markdown(sections.lodging)
    return (
        ('<div class="practical-evidence"><h3>实用信息与查证</h3>'
         + _public_markdown(sections.practical) + '</div>' if sections.practical else '') +
        '<div class="practical-grid">'
        '<div class="practical-block"><h3>怎么走</h3>'
        f'<p>{_route_summary(facts)}</p>'
        f'<figure class="route-map">{_route_map_svg(days)}'
        '<figcaption>路线为编辑示意，不替代导航；出发前用地图应用确认步行与地铁换乘。</figcaption>'
        '</figure></div>'
        '<div class="practical-block"><h3>住哪里</h3>'
        f'<p>{_lodging_summary(facts)}</p>'
        f'{lodging_html}'
        '</div></div>')


def _prepare_html(sections: ReportSections) -> str:
    checklist = _public_markdown(sections.checklist)
    uncertain = _public_markdown(sections.uncertain)
    columns = []
    if checklist.strip():
        columns.append('<div class="prepare-col"><h3>固定行前动作</h3>'
                       f'<div class="prepare-list">{checklist}</div></div>')
    if uncertain.strip():
        columns.append('<div class="prepare-col"><h3>需要确认的事项</h3>'
                       f'<div class="prepare-list">{uncertain}</div></div>')
    if not columns:
        columns.append('<div class="prepare-col"><h3>行前准备</h3>'
                       '<p>当前行程没有额外固定动作；出发前请核对预约、票价与天气。</p></div>')
    return f'<div class="prepare-grid">{"".join(columns)}</div>'


def render_professional_report_html(days: list[dict], sections: ReportSections, *,
                                    title: str, meta: str, assessment: str,
                                    facts=None, requirements=None,
                                    template_path: Path | str | None = None) -> str:
    """专业手册默认模板；只做展示层映射，不新增报告协议。"""
    def esc(value) -> str:
        return html_lib.escape(str(value or ""), quote=True)

    title_short = title
    title_long = "旅行手册"
    days_html = "".join(_handbook_day_html(day, sections) for day in days)
    replacements = {
        "{{status}}": esc(_ASSESSMENT_LABELS.get(assessment, assessment)),
        "{{title}}": esc(title),
        "{{title_short}}": esc(title_short),
        "{{title_long}}": esc(title_long),
        "{{meta}}": esc(meta),
        "{{cover_kicker}}": esc("行程阅读版"),
        "{{cover_region}}": esc("当前行程"),
        "{{cover_subtitle}}": esc("根据当前行程整理的旅行手册；时间与顺序取自行程安排，"
                                  "预约、票价与天气以官方渠道为准。"),
        "{{cover_meta}}": _cover_meta(requirements, days),
        "{{cover_art}}": _route_map_svg(days),
        "{{cover_note}}": esc("为当前行程整理的阅读版"),
        "{{rail_brand}}": esc(title),
        "{{rail_nav}}": "".join(
            f'<li><a href="#{key}"><span>{index:02d}</span>{label}</a></li>'
            for index, (key, label) in enumerate((
                ("overview", "行程概览"), ("itinerary", "逐日行程"),
                ("practical", "实用信息"), ("budget", "预算"),
                ("prepare", "行前准备")), 1)),
        "{{rail_foot}}": esc("当前行程 · 阅读版"),
        "{{mobile_nav}}": "".join(
            f'<li><a href="#{key}">{label}</a></li>'
            for key, label in (("overview", "概览"), ("itinerary", "逐日行程"),
                               ("practical", "实用信息"), ("budget", "预算"),
                               ("prepare", "行前准备"))),
        "{{overview}}": _public_markdown(sections.overview),
        "{{route_line}}": _route_line_html(days),
        "{{days}}": days_html,
        "{{practical}}": _practical_html(days, facts, sections),
        "{{budget}}": _public_markdown(sections.budget),
        "{{budget_total}}": esc(_budget_total(requirements)),
        "{{budget_note}}": esc("预算只用于判断档位与取舍，不作为已发生的花费。"),
        "{{prepare}}": _prepare_html(sections),
        "{{footer_seal}}": esc("旅行手册"),
        "{{footer_theme}}": esc("当前行程 · 阅读版"),
        "{{footer_note}}": esc("根据当前行程整理"),
        "{{script}}": PROFESSIONAL_REPORT_SCRIPT.replace("</script", "<\/script"),
    }
    path = Path(template_path) if template_path is not None else PROFESSIONAL_TEMPLATE_PATH
    html = path.read_text(encoding="utf-8")
    for key, value in replacements.items():
        html = html.replace(key, value)
    return html
