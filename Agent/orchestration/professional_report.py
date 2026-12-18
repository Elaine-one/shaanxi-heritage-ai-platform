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
from collections.abc import Mapping
from pathlib import Path

from Agent.domain.itinerary.activity_plan import day_display_title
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


def _day_title(day: dict) -> str:
    """日标题：优先 fact 视图已派生的 display_title，否则由当前 items 派生。

    不把持久化的编辑性 ``theme`` 当事实；只有没有任何活动可派生时才回退。
    """
    return day_display_title(day)


def _day_primary(day: dict) -> str:
    return _day_title(day)


def _budget_total(requirements) -> str:
    value = _requirement_value(requirements, "budget_range")
    return str(value or "待定")


def _cover_dates(days: list[dict]) -> str:
    dates = [str(day.get("date")) for day in days if day.get("date")]
    if not dates:
        return "日期待定"
    return dates[0] if len(dates) == 1 else f"{dates[0]} — {dates[-1]}"


_TRAVEL_MODE_LABELS = {"driving": "自驾", "public_transit": "公共交通",
                       "walking": "步行", "bicycling": "骑行",
                       "rail": "铁路", "flight": "航班"}


def _used_travel_modes(days: list[dict]) -> str:
    """行程里实际出现过的交通方式（用户未确认需求时如实呈现假设）。"""
    modes = []
    for day in days or ():
        for item in day.get("items") or ():
            mode = item.get("mode")
            if item.get("kind") == "transport" and mode and mode not in modes:
                modes.append(mode)
    return "、".join(_TRAVEL_MODE_LABELS.get(mode, mode) for mode in modes)


def _cover_meta(requirements, days: list[dict]) -> str:
    def cell(label, value):
        return (f'<div><span>{html_lib.escape(label)}</span>'
                f'<strong>{html_lib.escape(str(value or "待定"))}</strong></div>')

    party = _requirement_value(requirements, "companion_count")
    mode_value = _requirement_value(requirements, "travel_mode")
    mode = _human_value("travel_mode", mode_value)
    if not mode_value:
        # 需求未定但行程按某种方式排了：封面必须同时说清“当前按什么排”
        # 与“尚未确认”，不能一边写待定一边整篇按自驾展开。
        used = _used_travel_modes(days)
        mode = f"{used}（当前安排，未确认）" if used else None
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
        detail = " → ".join(stops[1:3]) if len(stops) > 1 else _day_title(day)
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
    raw = _day_title(day).strip()
    if not raw:
        raw = f"第 {day.get('day')} 天"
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
    expected = int(lodging.get("expected_nights") or 0)
    if status == "not_needed":
        return "本行程无需住宿。"
    if expected <= 0:
        if int(lodging.get("explicit_count") or 0) > 0:
            return "行程已列入住宿安排；预订状态以订单为准，具体以行程条目为准。"
        # 旧 facts 最小形状（只给 status）保持保守提示，不伪造已确认。
        if status == "confirmed":
            return "行程已列入住宿；预订状态以订单为准。"
        if status == "partial":
            return ("住宿夜次尚未完整覆盖；以下为区域建议，预订与房态以实际订单为准，"
                    "未列入行程的夜次请自行核实。")
        return "尚未选定具体酒店。本手册只给区域建议，不代订、不报价。"
    stayed = []
    for stay in lodging.get("stays") or []:
        place = str(stay.get("place") or "").strip()
        title = str(stay.get("title") or "").strip()
        nights = int(stay.get("nights") or 0)
        kind = stay.get("status")
        if kind == "hotel":
            label = f"{place or title or '具体酒店'}{nights}晚（具体酒店）"
        elif kind == "area":
            label = f"{place or title or '住宿地点'}{nights}晚"
        else:
            continue
        stayed.append(label)
    parts = []
    if stayed:
        parts.append("已列入住宿" + "、".join(stayed))
    self_n = int(lodging.get("self_arranged_nights") or 0)
    if self_n:
        parts.append(f"自行安排 {self_n} 晚")
    none_n = int(lodging.get("no_lodging_nights") or 0)
    if none_n:
        parts.append(f"无需住宿 {none_n} 晚")
    unplaced = int(lodging.get("unassigned_nights") or 0)
    if unplaced:
        parts.append(f"{unplaced} 晚还没有确定住宿地点")
    missing = int(lodging.get("missing_nights") or 0)
    if missing:
        parts.append(f"{missing} 晚未安排住宿")
    if status == "confirmed":
        rows = "、".join(stayed)
        if lodging.get("area_only"):
            lead = (f"行程已列入住宿区域：{rows}"
                    "（仅锁定区域与晚数，具体酒店未定；预订状态以订单为准）。")
        else:
            lead = f"行程中已列入住宿：{rows}；预订状态以订单为准。"
    elif status == "arranged":
        lead = ("住宿安排已全部明确：" + "、".join(parts) + "。"
                if parts else "住宿安排已全部明确。")
    else:
        body = "；".join(parts) if parts else "尚无住宿安排"
        if status == "unconfirmed":
            lead = f"预计 {expected} 晚住宿尚未选定具体酒店（{body}）。"
        else:
            lead = f"住宿覆盖 {expected} 晚：{body}。"
    return lead + "本手册只提供区域/候选建议，不代订，预订与房态以实际订单为准。"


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
    theme = _day_title(day)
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


def _movement_caption(days: list[dict]) -> str:
    """路线示意的说明：按行程里真实出现过的交通方式措辞，不假设地铁。"""
    modes = {str(item.get("mode") or "").strip()
             for day in days or ()
             for item in day.get("items") or ()
             if item.get("kind") == "transport" and item.get("mode")}
    if not modes:
        return "路线为编辑示意，不替代导航。"
    if modes == {"driving"}:
        return "路线为编辑示意，不替代导航；自驾路段出发前用导航确认实时路况与停车。"
    if modes <= {"walking", "bicycling"}:
        return "路线为编辑示意，不替代导航；步行/骑行路段出发前用地图确认距离与路口。"
    labels = {"driving": "自驾", "walking": "步行", "bicycling": "骑行",
              "public_transit": "公共交通", "rail": "铁路", "flight": "航班"}
    shown = "、".join(labels.get(mode, mode) for mode in sorted(modes))
    return (f"路线为编辑示意，不替代导航；{shown}路段出发前用地图应用"
            "确认换乘、班次与实时路况。")


def _heritage_facts_html(facts) -> str:
    """已绑定非遗项目资料（仅展示平台已核实绑定到的名称/级别/批次等）。"""
    rows = [row for row in ((facts or {}).get("heritage") or [])
            if isinstance(row, Mapping) and str(row.get("name") or "").strip()]
    if not rows:
        return ""
    items = []
    for row in rows[:8]:
        details = [str(row.get(key) or "").strip()
                   for key in ("level", "batch", "category", "region")]
        detail = " · ".join(part for part in details if part)
        items.append(
            f'<li><strong>{html_lib.escape(str(row["name"]), quote=True)}</strong>'
            + (f'<span>{html_lib.escape(detail, quote=True)}</span>' if detail else '')
            + '</li>')
    return ('<div class="practical-block heritage-facts"><h3>非遗项目资料</h3>'
            f'<ul>{"".join(items)}</ul>'
            '<p class="heritage-note">名称、级别与批次来自平台已绑定项目资料，'
            '出发前以官方公布为准。</p></div>')


def _practical_html(days: list[dict], facts, sections: ReportSections) -> str:
    lodging_html = _public_markdown(sections.lodging)
    return (
        ('<div class="practical-evidence"><h3>实用信息与查证</h3>'
         + _public_markdown(sections.practical) + '</div>' if sections.practical else '') +
        '<div class="practical-grid">'
        '<div class="practical-block"><h3>怎么走</h3>'
        f'<p>{_route_summary(facts)}</p>'
        f'<figure class="route-map">{_route_map_svg(days)}'
        f'<figcaption>{_movement_caption(days)}</figcaption>'
        '</figure></div>'
        '<div class="practical-block"><h3>住哪里</h3>'
        f'<p>{_lodging_summary(facts)}</p>'
        f'{lodging_html}'
        '</div>'
        f'{_heritage_facts_html(facts)}'
        '</div>')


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
