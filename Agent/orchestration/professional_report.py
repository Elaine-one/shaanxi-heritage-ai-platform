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
from Agent.domain.research.fact_credibility import (
    UNVERIFIED_INHERITORS_PLACEHOLDER,
    UNVERIFIED_NUMBER_PLACEHOLDER,
    UNVERIFIED_PROTECTION_PLACEHOLDER,
)
from Agent.orchestration.simplified_report import (
    _human_value,
    _markdown_html,
    _requirement_value,
    assessment_label,
    ReportSections,
    route_coverage_summary,
)

PROFESSIONAL_TEMPLATE_VERSION = "professional-handbook-2"
_INTERNAL_TERMS = (
    ("本会话路线查询", "地图路线查询"),
    ("本会话天气查询", "天气预报查询"),
    ("平台路线估算", "路线估算"),
    ("平台知识库", "现有资料"),
    ("平台估算", "路线估算"),
    ("平台资料", "现有资料"),
    ("本会话", "本次行程"),
    ("工作稿", "行程"),
    ("研究记录", "资料"),
    ("冻结行程", "当前行程"),
)


_DISPLAY_PLACEHOLDER_PATTERNS = (
    (re.compile(r"(?:项目)?编号\s*[:：]?\s*" + re.escape(UNVERIFIED_NUMBER_PLACEHOLDER)),
     "项目编号待官方名录核实"),
    (re.compile(r"保护单位\s*[:：]?\s*" + re.escape(UNVERIFIED_PROTECTION_PLACEHOLDER)),
     "保护单位待官方名录核实"),
    (re.compile(r"(?:代表性传承人|项目传承人|传承人名单)\s*(?:包括|有|为|是)?\s*[:：]?\s*"
                + re.escape(UNVERIFIED_INHERITORS_PLACEHOLDER)),
     "代表性传承人名单待官方核实"),
)


def _naturalize_placeholders(text) -> str:
    """把未核验占位转成自然表达，报告里不暴露方括号内部占位文本。"""
    value = str(text or "")
    for pattern, replacement in _DISPLAY_PLACEHOLDER_PATTERNS:
        value = pattern.sub(replacement, value)
    return (value.replace(UNVERIFIED_NUMBER_PLACEHOLDER, "项目编号待官方名录核实")
            .replace(UNVERIFIED_PROTECTION_PLACEHOLDER, "保护单位待官方名录核实")
            .replace(UNVERIFIED_INHERITORS_PLACEHOLDER, "代表性传承人名单待官方核实"))


def _public_text(text) -> str:
    value = _naturalize_placeholders(str(text or ""))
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
    """当日动线站点：按时间顺序；有核心体验/地点时不把餐饮住宿塞满封面。"""
    primary: set[str] = set()
    fallback: list[str] = []
    for item in day.get("items") or ():
        kind = item.get("kind")
        if kind in {"transport", "rest", "optional"}:
            continue
        label = str(item.get("place") or item.get("title") or "").strip()
        if not label:
            continue
        if kind in {"heritage", "poi"}:
            primary.add(label)
        elif label not in fallback:
            fallback.append(label)
    allowed = primary if primary else set(fallback)
    stops: list[str] = []
    for item in day.get("items") or ():
        kind = item.get("kind")
        if kind in {"transport", "rest", "optional"}:
            continue
        label = str(item.get("place") or item.get("title") or "").strip()
        if label and label in allowed and label not in stops:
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


def _pretty_dates(days: list[dict]) -> str:
    """封面日期：紧凑中文格式，避免在窄栏/移动端把年份拆行。"""
    values = [str(day.get("date") or "").strip() for day in days if day.get("date")]
    values = [value for value in values if value]
    if not values:
        return "日期待定"
    parsed = []
    for value in (values[0], values[-1]):
        try:
            year, month, day = (int(part) for part in value.split("-"))
            parsed.append((year, month, day))
        except (TypeError, ValueError):
            parsed.append(None)
    start, end = parsed
    if start is None or end is None:
        return values[0] if len(values) == 1 or values[0] == values[-1] else f"{values[0]} 起"
    if len(values) == 1 or start == end:
        return f"{start[0]}.{start[1]:02d}.{start[2]:02d}"
    if start[0] == end[0]:
        if start[1] == end[1]:
            return f"{start[0]}.{start[1]:02d}.{start[2]:02d}–{end[2]:02d}"
        return f"{start[0]}.{start[1]:02d}.{start[2]:02d}–{end[1]:02d}.{end[2]:02d}"
    return f"{start[0]}.{start[1]:02d}.{start[2]:02d}–{end[0]}.{end[1]:02d}.{end[2]:02d}"


def _cover_dates(days: list[dict]) -> str:
    return _pretty_dates(days)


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
    def source_of(key: str) -> str:
        entry = requirements.get(key) if isinstance(requirements, Mapping) else None
        return str(entry.get("source") or "") if isinstance(entry, Mapping) else ""

    def annotated(value, *keys: str) -> str:
        """推测值（source=inferred）必须标明来源，不能被当成用户确认。"""
        text = str(value or "").strip()
        if not text or text == "待定":
            return text
        if any(source_of(key) == "inferred" for key in keys):
            return f"{text}（系统推测，尚未确认）"
        return text

    def cell(label, value):
        return (f'<div><span>{html_lib.escape(label)}</span>'
                f'<strong>{html_lib.escape(str(value or "待定"))}</strong></div>')

    party = annotated(_requirement_value(requirements, "companion_count"),
                      "companion_count")
    group = annotated(_human_value("companion_group",
                                   _requirement_value(requirements, "companion_group")),
                      "companion_group")
    party_text = " · ".join(str(part) for part in (party, group) if part) or "待定"
    mode_value = _requirement_value(requirements, "travel_mode")
    mode = annotated(_human_value("travel_mode", mode_value), "travel_mode")
    if not mode_value:
        # 需求未定但行程按某种方式排了：封面必须同时说清“当前按什么排”
        # 与“尚未确认”，不能一边写待定一边整篇按自驾展开。
        used = _used_travel_modes(days)
        mode = f"{used}（当前安排，未确认）" if used else None
    budget = annotated(_requirement_value(requirements, "budget_range"),
                       "budget_range")
    date_text = _cover_dates(days)
    date_source = source_of("plan_date")
    if date_source == "default":
        # 默认出发日期是服务端建议值，不是用户明确日期：在用户可见封面标明。
        date_text = f"{date_text}（建议日期，可调整）"
    elif date_source == "inferred":
        # 推测日期同样不能显示成确定日期：连“建议”的来源一起说清。
        date_text = f"{date_text}（建议日期，系统推测，尚未确认，可调整）"
    return "".join((
        cell("行程日期", date_text),
        cell("同行", party_text),
        cell("交通", mode),
        cell("预算", budget),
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


def _cover_route_board_html(days: list[dict]) -> str:
    """封面逐日路线栏：使用可换行的 HTML 节点，避免窄屏缩放后字号过小。"""
    cards = []
    for index, day in enumerate(days or ()):
        stops = _day_stops(day)
        shown = stops[:4]
        chips = []
        for stop_index, stop in enumerate(shown):
            if stop_index:
                chips.append('<span class="cover-board-arrow" aria-hidden="true">→</span>')
            chips.append(f'<span class="cover-board-stop">'
                         f'{html_lib.escape(stop)}</span>')
        if len(stops) > len(shown):
            chips.append(f'<span class="cover-board-more">等 {len(stops)} 站</span>')
        if not chips:
            chips.append(f'<span class="cover-board-stop">'
                         f'{html_lib.escape(_day_title(day))}</span>')
        color = _DAY_COLORS[index % len(_DAY_COLORS)]
        day_no = html_lib.escape(str(day.get("day")).zfill(2))
        cards.append(
            f'<div class="cover-board-day" style="--day-color:{color}">'
            f'<span class="cover-board-tag">DAY {day_no}'
            f'<em>{html_lib.escape(str(day.get("date") or "日期待定"))}</em></span>'
            f'<div class="cover-board-stops">{"".join(chips)}</div></div>')
    if not cards:
        return ""
    return ('<div class="cover-board" role="img" aria-label="逐日行程路线概览">'
            + "".join(cards) + '</div>')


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
    verified_count = int(route.get("verified_count") or 0)
    transport_count = int(route.get("transport_count") or 0)
    distance_count = int(route.get("distance_count") or 0)
    duration_count = int(route.get("duration_count") or 0)
    total_km = float(route.get("verified_total_km") or 0)
    total_minutes = float(route.get("verified_total_minutes") or 0)
    advisory_count = int(route.get("advisory_count") or 0)
    rail_count = int(route.get("rail_advisory_count") or 0)
    unverified = route.get("unverified") or []
    region_only = bool(route.get("region_level_only"))
    coverage = route_coverage_summary(facts)
    # 有记录但缺有效测量 = 全部未测量 - 完全缺路线记录，覆盖 measurement_missing、
    # unavailable、mode/direction mismatch 等，保证 N = X + Y。
    with_record_count = (coverage["route_unmeasured_count"]
                         - coverage["route_record_missing_count"])
    unmeasured_detail = (
        f"{coverage['route_unmeasured_count']} 段路线未测量"
        f"（{coverage['route_record_missing_count']} 段缺路线记录，"
        f"{with_record_count} 段有记录但缺有效测量）")
    if coverage["rail_advisory_count"]:
        unmeasured_detail += (
            f"；铁路 {coverage['rail_advisory_count']} 段以 12306 为准，未纳入统计")
    unmeasured_detail += "。"
    measured = []
    if distance_count:
        measured.append(f"{distance_count} 段有里程，合计约 {total_km:g} 公里")
    if duration_count:
        measured.append(f"{duration_count} 段有耗时，合计约 {total_minutes:g} 分钟")
    measured_text = "，".join(measured)
    if status == "complete":
        scope = ("覆盖行程全部交通段"
                 if verified_count and verified_count == transport_count
                 and not advisory_count and not unverified
                 else f"仅统计已测量的 {verified_count} 段，不代表全程合计")
        boundary = ("起终点为城市/区域级估算，不含站点、线路与班次"
                    if region_only else "不含实时班次与换乘")
        text = f"地图路线估算 {verified_count} 段"
        if measured_text:
            text += f"（{measured_text}）"
        text += f"；{scope}；{boundary}。"
        if advisory_count:
            scheduled_count = int(route.get("scheduled_count") or 0)
            rail_note = (f"铁路 {rail_count} 段以 12306 为准" if rail_count
                         else (f"班次时刻证据 {scheduled_count} 段（参考/目标日期/已确认分别标注）"
                               if scheduled_count else "步行/铁路/航班等段未测量"))
            text += f"另有 {advisory_count} 段未纳入统计（{rail_note}）。"
        return text
    if status in {"partial", "unavailable", "mixed_provenance"}:
        if provider_count:
            details = []
            if distance_count:
                details.append(f"{distance_count} 段有里程，合计约 {total_km:g} 公里")
            if duration_count:
                details.append(f"{duration_count} 段有耗时，合计约 {total_minutes:g} 分钟")
            detail_text = f"（{'，'.join(details)}）" if details else ""
            if provider_count == verified_count:
                text = (f"已获取地图路线估算 {provider_count} 段{detail_text}；"
                        f"另有 {unmeasured_detail}")
            else:
                unknown_count = int(route.get("unknown_count") or 0)
                synthetic_count = int(route.get("synthetic_count") or 0)
                mix = []
                if provider_count:
                    mix.append(f"地图服务 {provider_count} 段")
                if unknown_count:
                    mix.append(f"来源未核实 {unknown_count} 段")
                if synthetic_count:
                    mix.append(f"测试构造 {synthetic_count} 段")
                text = (f"已测量 {verified_count} 段（{'，'.join(mix)}）{detail_text}；"
                        f"另有 {unmeasured_detail}")
        else:
            text = f"路线尚未核验：{unmeasured_detail}"
        if unverified:
            sample = "；".join(
                f"第 {row.get('day')} 天「{row.get('title')}」" for row in unverified[:3])
            text += f"例如：{sample}。"
        return text
    if status == "advisory_only":
        scheduled_count = int(route.get("scheduled_count") or 0)
        if scheduled_count:
            return ("班次时刻来自结构化班次证据（参考/目标日期/已确认分别标注），"
                    "未纳入路线里程与耗时统计；实际车次、余票与换乘以 12306 或官方为准。")
        if rail_count:
            return ("铁路车次与时长以 12306 为准，未纳入路线里程与耗时统计；"
                    "其余路段请以地图应用确认。")
        return ("步行、铁路或航班等路段未纳入路线里程测量；"
                "班次与换乘请以官方渠道为准。")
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
            return ("住宿夜次尚未完整覆盖；以下为区域建议，"
                    "未列入行程的夜次请自行核实。")
        return "尚未选定具体酒店；以下为区域建议，预订以实际订单为准。"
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
    return lead + ("" if "预订" in lead else "预订与房态以实际订单为准。")


from urllib.parse import quote as url_quote

_DAY_COLORS = ("#9c3d2e", "#45594c", "#8a6a3f", "#5c5470", "#2f6f73")
_MAP_ROUTE_MODES = {"driving": "car", "public_transit": "bus",
                    "walking": "walk", "rail": "bus"}


def _map_places(facts) -> dict:
    places = (facts or {}).get("places") if isinstance(facts, Mapping) else None
    if not isinstance(places, Mapping):
        return {}
    return {str(name): row for name, row in places.items()
            if isinstance(row, Mapping)
            and str(row.get("precision") or "") in {"exact", "approximate"}}


def _valid_coord(place) -> tuple[float, float] | None:
    if not isinstance(place, Mapping):
        return None
    if str(place.get("precision") or "") not in {"exact", "approximate"}:
        return None
    try:
        lon, lat = float(place.get("longitude")), float(place.get("latitude"))
    except (TypeError, ValueError):
        return None
    if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
        return None
    return lon, lat


def _amap_marker_url(place) -> str:
    coord = _valid_coord(place)
    if coord is None:
        return ""
    position = f"{coord[0]:.6f},{coord[1]:.6f}"
    name = str(place.get("name") or "").strip()
    return ("https://uri.amap.com/marker?position=" + url_quote(position, safe=",")
            + "&name=" + url_quote(name, safe="")
            + "&coordinate=gaode&callnative=0&src=heritage-handbook")


def _amap_navigation_url(origin, destination, mode) -> str:
    map_mode = _MAP_ROUTE_MODES.get(str(mode or ""))
    origin_coord, dest_coord = _valid_coord(origin), _valid_coord(destination)
    if not map_mode or origin_coord is None or dest_coord is None:
        return ""
    from_text = (f"{origin_coord[0]:.6f},{origin_coord[1]:.6f},"
                 f"{str(origin.get('name') or '').strip()}")
    to_text = (f"{dest_coord[0]:.6f},{dest_coord[1]:.6f},"
               f"{str(destination.get('name') or '').strip()}")
    return ("https://uri.amap.com/navigation?from=" + url_quote(from_text, safe=",")
            + "&to=" + url_quote(to_text, safe=",")
            + f"&mode={map_mode}&callnative=0&src=heritage-handbook")


def _map_link_html(href: str, label: str, *, title: str = "") -> str:
    if not href:
        return ""
    title_attr = f' title="{html_lib.escape(title, quote=True)}"' if title else ""
    return (f'<a class="map-link" href="{html_lib.escape(href, quote=True)}" '
            f'target="_blank" rel="noopener noreferrer"{title_attr}>'
            f'{html_lib.escape(label)}</a>')


def _item_map_link(item: dict, places: Mapping) -> str:
    kind = str(item.get("kind") or "")
    if kind == "transport":
        origin = places.get(str(item.get("origin") or "").strip())
        destination = places.get(str(item.get("destination") or "").strip())
        url = _amap_navigation_url(origin, destination, item.get("mode"))
        return _map_link_html(url, "地图确认路线 ↗",
                              title="在高德地图打开该段路线确认（外部链接，非已核验导航）")
    name = str(item.get("place") or "").strip()
    place = places.get(name)
    url = _amap_marker_url(place)
    return _map_link_html(url, "地图 ↗", title=f"在高德地图查看「{name}」（外部链接）")


def _handbook_item_html(item: dict, *, inactive: bool = False,
                        places: Mapping | None = None) -> str:
    def esc(value) -> str:
        return html_lib.escape(str(value or ""), quote=True)

    places = places if isinstance(places, Mapping) else {}
    badge = f'<span class="badge">{esc(item.get("kind_cn"))}</span>' if item.get("kind_cn") else ""
    executable = bool(item.get("executable", True))
    if inactive:
        badge += '<span class="badge off">备选</span>'
    elif not executable:
        badge += '<span class="badge off">需调整</span>'
    warn_class = "warn optional" if item.get("optional") else "warn"
    warning = (f'<p class="{warn_class}">{esc(_public_text(item.get("warning")))}</p>'
               if item.get("warning") else "")
    schedule = (f'<p class="schedule-note">{esc(_public_text(item.get("schedule_note")))}</p>'
                if item.get("schedule_note") else "")
    # 建议时段说明：时间列只放短标记，完整 time_note（规划层建议）在
    # 正文渲染；复用 schedule-note 样式（金色说明文字，移动端/打印可读）。
    time_note = (f'<p class="schedule-note">{esc(_public_text(item.get("time_note")))}</p>'
                 if item.get("time_note") else "")
    route = (f'<p class="item-route">{esc(_public_text(item.get("route")))}</p>'
             if item.get("route") else "")
    end = f"–{esc(item.get('end_time'))}" if item.get("end_time") else ""
    label = f'{esc(item.get("time_label"))} ' if item.get("time_label") else ""
    map_link = _item_map_link(item, places)
    place_text = str(item.get("place") or "").strip()
    title_text = str(item.get("title") or "").strip()
    show_place = bool(place_text) and place_text not in title_text
    if show_place:
        place = (f'<p class="place">{esc(place_text)}'
                 f'{(" " + map_link) if map_link else ""}</p>')
    elif map_link:
        place = f'<p class="place">{map_link}</p>'
    else:
        place = ""
    if inactive:
        return (f'<li><h4>{badge}{esc(item.get("title"))}</h4>'
                f'{place}'
                f'<p class="muted">原计划时间：{esc(item.get("time_label"))} '
                f'{esc(item.get("time"))}{end}（不排入正式时间线）</p>'
                f'{route}{time_note}{schedule}{warning}</li>')
    li_class = ' class="not-executable"' if not executable else ""
    return (f'<li{li_class}><time>{label}{esc(item.get("time"))}{end}</time>'
            f'<div class="item-body"><h4>{badge}{esc(item.get("title"))}</h4>'
            f'{place}{route}{time_note}{schedule}{warning}</div></li>')


def _handbook_day_html(day: dict, sections: ReportSections, *,
                       places: Mapping | None = None) -> str:
    def esc(value) -> str:
        return html_lib.escape(str(value or ""), quote=True)

    places = places if isinstance(places, Mapping) else {}
    rows = [_handbook_item_html(item, places=places)
            for item in day.get("items") or ()]
    inactive = [_handbook_item_html(item, inactive=True, places=places)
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
    day_no = esc(str(day.get("day")).zfill(2))
    stops = _day_stops(day)
    if stops:
        chips = "".join(f'<span class="route-stop-chip">{esc(stop)}</span>'
                        for stop in stops)
    else:
        chips = f'<span class="route-stop-chip">{esc(theme)}</span>'
    return (
        f'<article class="day" id="day{esc(day.get("day"))}">'
        '<header class="day-head">'
        f'<div class="day-number" aria-hidden="true">{day_no}</div>'
        '<div class="day-title">'
        f'<p class="day-kicker"><span>DAY {day_no}</span>'
        f'<span class="day-date">{esc(day.get("date") or "日期待定")}</span></p>'
        f'<h3>{esc(theme)}</h3>'
        f'<p class="day-route"><span class="day-route-label">当日动线</span>'
        f'{chips}</p></div></header>'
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
    """已绑定非遗项目资料：项目身份、背景摘要与体验真实性边界。"""
    rows = [row for row in ((facts or {}).get("heritage") or [])
            if isinstance(row, Mapping) and str(row.get("name") or "").strip()]
    if not rows:
        return ""
    cards = []
    for row in rows[:8]:
        name = html_lib.escape(str(row["name"]), quote=True)
        chips = []
        for key, label in (("category", "类别"), ("level", "级别"),
                           ("batch", "批次"), ("region", "地区"),
                           ("protection_unit", "保护单位")):
            value = str(row.get(key) or "").strip()
            if value:
                chips.append(
                    f'<li><span>{label}</span>'
                    f'<strong>{html_lib.escape(value, quote=True)}</strong></li>')
        notes = []
        for note in row.get("notes") or ():
            if not isinstance(note, Mapping):
                continue
            text = _naturalize_placeholders(str(note.get("text") or "").strip())
            if text:
                notes.append(
                    f'<p><strong>{html_lib.escape(str(note.get("label") or ""), quote=True)}</strong>'
                    f'{html_lib.escape(text, quote=True)}</p>')
        cards.append(
            '<article class="heritage-card">'
            f'<header><h4>{name}</h4></header>'
            + (f'<ul class="heritage-meta">{"".join(chips)}</ul>' if chips else '')
            + (f'<div class="heritage-notes">{"".join(notes)}</div>' if notes else '')
            + '<p class="heritage-caveat">以上名称、级别、批次、类别与地区仅为平台资料记录，'
              '尚未逐项与官方名录独立核对，可能与正式名录项目或地方代表性项目混同；'
              '请以官方名录为准。项目存在不等于当天有演出、开放体验或可预约场次，'
              '出发前请确认官方排期。</p></article>')
    return ('<div class="practical-block heritage-facts">'
            '<div class="block-head"><h3>非遗项目资料</h3>'
            '<p class="block-lede">以下为平台资料记录的文化背景、艺术特色与现场看点（尚未与官方名录独立核验），'
            '帮助理解体验内容；演出、开放体验与预约以官方渠道为准。</p></div>'
            f'<div class="heritage-grid">{"".join(cards)}</div></div>')


def _supplementary_html(supplementary) -> str:
    """报告阶段补查的来源/查询时间/版本归属与冲突提示（确定性展示）。

    冻结行程事实不变：冲突只提示、不改写时间与安排；无补查时返回空串。
    """
    data = supplementary if isinstance(supplementary, Mapping) else {}
    records = [row for row in (data.get("records") or ()) if isinstance(row, Mapping)]
    conflicts = [row for row in (data.get("conflicts") or ()) if isinstance(row, Mapping)]
    blocks: list[str] = []
    if conflicts:
        items = []
        for row in conflicts[:8]:
            tag = "可选项目" if row.get("optional") else "核心安排"
            items.append(
                f'<li><span class="supp-tag">{html_lib.escape(tag, quote=True)}</span>'
                f'第 {html_lib.escape(str(row.get("day") or ""), quote=True)} 天'
                f'「{html_lib.escape(str(row.get("activity_title") or ""), quote=True)}」：'
                f'{html_lib.escape(_public_text(row.get("message")), quote=True)}</li>')
        blocks.append(
            '<div class="supp-conflicts"><h3>本版补查发现的冲突</h3>'
            '<p class="supp-lead">以下为报告阶段补查公开资料时发现、与当前行程安排不一致的信息。'
            '本手册未改动行程的时间、地点与安排；出发前请核实，并决定是否调整行程。</p>'
            f'<ul>{"".join(items)}</ul></div>')
    if records:
        items = []
        for row in records[:8]:
            source = html_lib.escape(str(row.get("source") or "公开资料"), quote=True)
            query = html_lib.escape(str(row.get("query") or ""), quote=True)
            when = html_lib.escape(str(row.get("queried_at") or ""), quote=True)
            items.append(
                '<li><strong>' + source + '</strong>'
                + (f'<span>{query}</span>' if query else '')
                + (f'<time>{when}</time>' if when else '') + '</li>')
        blocks.append(
            '<div class="supp-records"><h3>本版补查记录</h3>'
            '<p class="supp-lead">报告阶段补充查询的公开资料，仅用于文化背景与实用建议，'
            '不改动行程事实；来源与查询时间随本报告版本一并归档。</p>'
            f'<ul>{"".join(items)}</ul></div>')
    return f'<aside class="supplementary" aria-label="补查记录">{"".join(blocks)}</aside>' if blocks else ""


def _movement_day_entries(days: list[dict], places: Mapping | None) -> list[dict]:
    """按天收集动线站点（位置示意图与文本动线共用同一口径）。

    只收正式时间线上的核心地点：跳过交通/休息/备选，未定位的餐饮不算
    地理站点；同一地点同日去重，并带上上一段交通的路线估算说明。
    """
    places = places if isinstance(places, Mapping) else {}
    entries: list[dict] = []
    for day in days or ():
        stops: list[dict] = []
        seen: set[str] = set()
        pending_route = ""
        for item in day.get("items") or ():
            if item.get("kind") == "transport":
                route_text = str(item.get("route") or "").strip()
                if route_text:
                    pending_route = route_text
                continue
            if item.get("kind") in {"rest", "optional"}:
                continue
            if item.get("kind") == "dining" and not str(item.get("place") or "").strip():
                # 未定位餐饮不是地图上的地理站点，避免示意被“未定位”占满。
                continue
            name = str(item.get("place") or item.get("title") or "").strip()
            if not name or name in seen:
                continue
            seen.add(name)
            stops.append({"name": name, "place_row": places.get(name),
                          "coord": _valid_coord(places.get(name)),
                          "route_from_prev": pending_route})
            pending_route = ""
        if stops:
            entries.append({"day": day, "stops": stops})
    return entries


def _movement_list_html(days: list[dict], places: Mapping | None = None) -> str:
    """无足够精确坐标时的文本动线：按天列地点、路线估算与地图链接。

    取代旧的装饰性直线“路线图”：没有地理信息时不再画假路线，改为逐天
    文本列表；无坐标的地点明确标注待核实。
    """
    entries = _movement_day_entries(days, places)
    if not entries:
        return ""
    day_blocks: list[str] = []
    for index, entry in enumerate(entries):
        day = entry["day"]
        color = _DAY_COLORS[index % len(_DAY_COLORS)]
        day_no = str(day.get("day")).zfill(2)
        rows: list[str] = []
        for stop in entry["stops"]:
            leg = str(stop.get("route_from_prev") or "").strip()
            if leg.startswith("路线估算："):
                leg = "路程 " + leg[len("路线估算："):]
            leg_html = (f'<small class="atlas-leg">{html_lib.escape(leg, quote=True)}</small>'
                        if leg else "")
            name_html = html_lib.escape(stop["name"], quote=True)
            if stop["coord"] is not None:
                link = _map_link_html(
                    _amap_marker_url(stop["place_row"]), "地图 ↗",
                    title=f"在高德地图查看「{stop['name']}」（外部链接）")
                rows.append(f'<li><span class="atlas-name">{name_html}{leg_html}</span>'
                            f'{link}</li>')
            else:
                rows.append(
                    f'<li class="is-unlocated"><span class="atlas-name">{name_html}'
                    f'{leg_html}</span>'
                    '<span class="atlas-hint">坐标/位置待核实，出发前用地图确认</span></li>')
        day_blocks.append(
            f'<div class="atlas-day"><h4><span class="atlas-day-dot" '
            f'style="--atlas-color:{color}"></span>DAY {day_no}'
            f'<span class="atlas-day-date">{html_lib.escape(str(day.get("date") or ""), quote=True)}'
            '</span></h4>'
            f'<ol>{"".join(rows)}</ol></div>')
    return (f'<div class="movement-list" aria-label="按天整理的文本动线">'
            f'<div class="atlas-legend">{"".join(day_blocks)}</div></div>')


def _map_atlas_html(days: list[dict], facts) -> str:
    """按已查询坐标绘制的位置关系示意 + 地点地图链接（无坐标则返回空，退回文本动线）。"""
    places = _map_places(facts)
    if not places:
        return ""
    day_entries = _movement_day_entries(days, places)
    all_points: list[tuple[float, float]] = []
    for entry in day_entries:
        for stop in entry["stops"]:
            if stop["coord"] is not None:
                all_points.append(stop["coord"])
    if len(all_points) < 2:
        return ""
    lons = [point[0] for point in all_points]
    lats = [point[1] for point in all_points]
    min_lon, max_lon = min(lons), max(lons)
    min_lat, max_lat = min(lats), max(lats)
    if max_lon - min_lon < 0.012:
        center = (min_lon + max_lon) / 2
        min_lon, max_lon = center - 0.006, center + 0.006
    if max_lat - min_lat < 0.012:
        center = (min_lat + max_lat) / 2
        min_lat, max_lat = center - 0.006, center + 0.006
    width, height = 760.0, 320.0
    pad_x, pad_y = 64.0, 58.0

    def project(coord):
        x = pad_x + (coord[0] - min_lon) / (max_lon - min_lon) * (width - 2 * pad_x)
        y = pad_y + (max_lat - coord[1]) / (max_lat - min_lat) * (height - 2 * pad_y)
        return round(x, 1), round(y, 1)

    svg_paths: list[str] = []
    pin_html: list[str] = []
    legend_days: list[str] = []
    placed: list[tuple[float, float]] = []
    for index, entry in enumerate(day_entries):
        day = entry["day"]
        color = _DAY_COLORS[index % len(_DAY_COLORS)]
        day_no = str(day.get("day")).zfill(2)
        markers: list[dict] = []
        for stop in entry["stops"]:
            coord = stop["coord"]
            if coord is None:
                markers.append({"stop": stop, "xy": None})
                continue
            x, y = project(coord)
            # 相近坐标（同街区/同馆区）错开少量距离，避免编号圆点互相遮挡；
            # 以 760x320 坐标系预留手机端最小可点尺寸。
            for _ in range(8):
                if all(abs(x - px) > 50 or abs(y - py) > 40 for px, py in placed):
                    break
                candidates = ((58, 0), (-58, 0), (0, 48), (0, -48),
                              (48, 40), (-48, 40), (48, -40), (-48, -40))
                moved = False
                for step_x, step_y in candidates:
                    nx = max(pad_x, min(width - pad_x, round(x + step_x, 1)))
                    ny = max(24.0, min(height - 24.0, round(y + step_y, 1)))
                    if all(abs(nx - px) > 50 or abs(ny - py) > 40 for px, py in placed):
                        x, y, moved = nx, ny, True
                        break
                if not moved:
                    x = max(pad_x, min(width - pad_x, round(x + 58, 1)))
                    y = max(24.0, min(height - 24.0, round(y, 1)))
            placed.append((x, y))
            markers.append({"stop": stop, "xy": (x, y)})
        points = [m["xy"] for m in markers if m["xy"] is not None]
        if len(points) >= 2:
            path = " ".join(f"{'M' if i == 0 else 'L'}{x} {y}"
                            for i, (x, y) in enumerate(points))
            dash = ' stroke-dasharray="6 5"' if index else ""
            svg_paths.append(
                f'<path d="{path}" fill="none" stroke="{color}" stroke-width="2.2" '
                f'stroke-linecap="round" stroke-linejoin="round" opacity=".85" '
                f'vector-effect="non-scaling-stroke"{dash}/>')
        legend_rows = []
        number = 0
        unlocated: list[str] = []
        for marker in markers:
            stop = marker["stop"]
            place = places.get(stop["name"]) if marker["xy"] is not None else None
            link = _map_link_html(
                _amap_marker_url(place), "地图 ↗",
                title=f"在高德地图查看「{stop['name']}」（外部链接）")
            if marker["xy"] is not None:
                number += 1
                x, y = marker["xy"]
                short_name = (stop["name"] if len(stop["name"]) <= 12
                              else stop["name"][:11] + "…")
                label_class = ("atlas-pin-label is-above"
                               if y > height * 0.78 else "atlas-pin-label")
                pin_html.append(
                    f'<span class="atlas-pin" style="left:{x / width * 100:.2f}%;'
                    f'top:{y / height * 100:.2f}%;--atlas-color:{color}" '
                    f'title="{html_lib.escape(stop["name"], quote=True)}">{number}</span>'
                    f'<span class="{label_class}" style="left:{x / width * 100:.2f}%;'
                    f'top:{y / height * 100:.2f}%">'
                    f'{html_lib.escape(short_name, quote=True)}</span>')
                leg = str(stop.get("route_from_prev") or "").strip()
                if leg.startswith("路线估算："):
                    leg = "路程 " + leg[len("路线估算："):]
                leg_html = (f'<small class="atlas-leg">{html_lib.escape(leg, quote=True)}</small>'
                            if leg else "")
                legend_rows.append(
                    f'<li><span class="atlas-num" style="--atlas-color:{color}">{number}</span>'
                    f'<span class="atlas-name">{html_lib.escape(stop["name"], quote=True)}'
                    f'{leg_html}</span>{link}</li>')
            else:
                unlocated.append(stop["name"])
        if unlocated:
            shown = "、".join(unlocated[:4])
            if len(unlocated) > 4:
                shown += f" 等 {len(unlocated)} 项"
            legend_rows.append(
                '<li class="is-unlocated"><span class="atlas-num">–</span>'
                f'<span class="atlas-name">未定位：{html_lib.escape(shown, quote=True)}</span>'
                '<span class="atlas-hint">坐标待核实</span></li>')
        legend_days.append(
            f'<div class="atlas-day"><h4><span class="atlas-day-dot" '
            f'style="--atlas-color:{color}"></span>DAY {day_no}'
            f'<span class="atlas-day-date">{html_lib.escape(str(day.get("date") or ""), quote=True)}'
            '</span></h4>'
            f'<ol>{"".join(legend_rows)}</ol></div>')
    canvas = (
        f'<div class="atlas-canvas" role="img" aria-label="按已查询坐标绘制的位置关系示意">'
        f'<svg class="atlas-lines" viewBox="0 0 {int(width)} {int(height)}" '
        'preserveAspectRatio="none" aria-hidden="true">'
        + "".join(svg_paths) + '</svg>'
        '<span class="atlas-north">北 ↑</span>'
        + "".join(pin_html) + '</div>')
    return (
        '<figure class="atlas-map">'
        + canvas +
        '<figcaption class="atlas-caption">位置示意：按已查询坐标标注当日先后顺序，'
        '路段距离与时间随图例列出；出发前请用地图应用确认实际路线。</figcaption>'
        f'<div class="atlas-legend">{"".join(legend_days)}</div>'
        '</figure>')


def _practical_html(days: list[dict], facts, sections: ReportSections) -> str:
    lodging_html = _public_markdown(sections.lodging)
    lodging_status = ((facts or {}).get("lodging") or {}).get("status")
    lodging_summary = ""
    if not (lodging_status == "not_needed" and lodging_html.strip()):
        lodging_summary = f'<p>{_lodging_summary(facts)}</p>'
    atlas = _map_atlas_html(days, facts)
    if atlas:
        route_visual = atlas
        route_lede = "按已查询坐标标出当日顺序；未取得坐标的地点列在图例中。"
    else:
        route_visual = _movement_list_html(days, _map_places(facts))
        route_lede = _movement_caption(days)
    evidence = (
        '<div class="practical-evidence"><div class="block-head"><h3>实用信息与查证</h3>'
        '<p class="block-lede">来源与查询时间随文标注，固定规则和动态信息分开看。</p></div>'
        + _public_markdown(sections.practical) + '</div>'
        if sections.practical else '')
    return (
        '<div class="practical-route"><div class="block-head"><h3>位置与路线</h3>'
        f'<p class="block-lede">{route_lede}</p></div>'
        f'{route_visual}</div>'
        '<div class="practical-grid">'
        '<div class="practical-block"><div class="block-head"><h3>怎么走</h3></div>'
        f'<p class="route-summary">{_route_summary(facts)}</p></div>'
        '<div class="practical-block"><div class="block-head"><h3>住哪里</h3></div>'
        f'{lodging_summary}'
        f'{lodging_html}'
        '</div>'
        '</div>' +
        evidence +
        _heritage_facts_html(facts))


def _prepare_html(sections: ReportSections, days: list[dict] | None = None) -> str:
    checklist = _public_markdown(sections.checklist)
    uncertain = _public_markdown(sections.uncertain)
    columns = []
    if checklist.strip():
        columns.append('<div class="prepare-col"><h3>先做：固定行前动作</h3>'
                       f'<div class="prepare-list checklist">{checklist}</div></div>')
    if uncertain.strip():
        columns.append('<div class="prepare-col"><h3>再确认：影响成行的事项</h3>'
                       f'<div class="prepare-list confirm">{uncertain}</div></div>')
    if not columns:
        columns.append('<div class="prepare-col"><h3>行前准备</h3>'
                       '<p>当前行程没有额外固定动作；出发前请核对预约、票价与天气。</p></div>')
    modes = {
        str(item.get("mode") or "")
        for day in (days or ())
        for item in day.get("items") or ()
        if item.get("kind") == "transport" and item.get("mode")
    }
    has_lodging = any(
        item.get("kind") == "lodging"
        for day in (days or ())
        for item in (*day.get("items", ()), *day.get("inactive_items", ())))
    has_experience = any(
        item.get("kind") in {"heritage", "poi", "optional"}
        for day in (days or ())
        for item in (*day.get("items", ()), *day.get("inactive_items", ())))
    confirm = []
    if has_experience:
        confirm.append("演出/开放场次与预约")
    if modes & {"public_transit", "rail", "flight"}:
        confirm.append("往返车票/班次")
    elif "driving" in modes:
        confirm.append("自驾路况与停车")
    if has_lodging:
        confirm.append("住宿")
    priority = ('<p class="prepare-priority">优先确认：' + "、".join(confirm)
                + '；其余按出发时间补齐。</p>'
                if confirm and (uncertain.strip() or checklist.strip()) else "")
    return f'{priority}<div class="prepare-grid">{"".join(columns)}</div>'


_ETHNIC_GROUPS = (
    "维吾尔", "柯尔克孜", "哈萨克", "塔吉克", "乌孜别克", "俄罗斯", "鄂温克",
    "鄂伦春", "达斡尔", "撒拉", "保安", "裕固", "土家", "朝鲜", "蒙古",
    "回", "藏", "壮", "苗", "彝", "白", "傣", "黎", "傈僳", "景颇", "羌",
    "哈尼", "布依", "侗", "瑶", "满", "水", "佤", "纳西", "拉祜", "土",
    "仫佬", "毛南", "布朗", "怒", "德昂", "京", "独龙", "赫哲", "基诺",
    "锡伯", "仡佬", "阿昌", "普米", "门巴", "珞巴", "塔塔尔",
)


def _city_from_region(region) -> str:
    text = str(region or "").strip()
    if "省" in text:
        text = text.split("省", 1)[1]
    if "自治区" in text:
        text = text.split("自治区", 1)[1]
    match = re.match(r"([\u4e00-\u9fa5]{2,10}?)(?:市|地区|自治州|盟)", text)
    if not match:
        return ""
    city = match.group(1)
    # “临夏回族自治州/延边朝鲜族自治州”去掉民族名称后缀，保留地名主体；
    # 至少保留 2 字，避免把整个地名误删。
    while True:
        stripped = next((city[: -len(group + "族")] for group in _ETHNIC_GROUPS
                         if city.endswith(group + "族")
                         and len(city) - len(group + "族") >= 2), None)
        if stripped is None:
            break
        city = stripped
    return city or match.group(1)


def _destination_label(facts, requirements=None) -> str:
    """封面目的地：从已查询地点的行政归属统计，排除出发城市。"""
    counts: dict[str, int] = {}
    # 只从行程实际到访地点的行政归属统计目的地；非遗项目的资料归属
    # （如项目核心在延安）不是旅行目的地，不能写进封面。
    for row in ((facts or {}).get("places") or {}).values():
        if not isinstance(row, Mapping):
            continue
        city = _city_from_region(row.get("admin_region"))
        if city:
            counts[city] = counts.get(city, 0) + 1
    departure = str(_requirement_value(requirements, "departure_location")
                    or (facts or {}).get("departure") or "").strip()
    departure = departure.removesuffix("市")
    candidates = [(city, count) for city, count in counts.items()
                  if not (departure and city == departure)]
    if not candidates:
        candidates = list(counts.items())
    candidates.sort(key=lambda item: (-item[1], item[0]))
    return " · ".join(city for city, _count in candidates[:2])


def render_professional_report_html(days: list[dict], sections: ReportSections, *,
                                    title: str, meta: str, assessment: str,
                                    purpose: str | None = None,
                                    facts=None, requirements=None,
                                    template_path: Path | str | None = None,
                                    supplementary=None) -> str:
    """专业手册默认模板（陕西非遗行走手册）；只做展示层映射，不新增报告协议。"""
    def esc(value) -> str:
        return html_lib.escape(str(value or ""), quote=True)

    places = _map_places(facts)
    days_html = "".join(_handbook_day_html(day, sections, places=places)
                        for day in days)
    destination = _destination_label(facts, requirements)
    cover_region = f"陕西非遗 · {destination}" if destination else "陕西非遗旅行"
    replacements = {
        "{{status}}": esc(assessment_label(assessment, purpose)),
        "{{title}}": esc(title),
        "{{meta}}": esc(meta),
        "{{cover_kicker}}": esc("行程阅读版"),
        "{{cover_region}}": esc(cover_region),
        "{{cover_subtitle}}": esc("把路线、非遗看点与行前准备收进一本小册子；"
                                  "时间与顺序按当前行程整理。"),
        "{{cover_meta}}": _cover_meta(requirements, days),
        "{{cover_art}}": _cover_route_board_html(days),
        "{{cover_caption}}": esc("按日主题串联的行程骨架；具体时间与衔接见逐日行程。"),
        "{{cover_note}}": esc("为当前行程整理的阅读版"),
        "{{rail_brand}}": esc(title),
        "{{rail_foot}}": esc("当前行程 · 阅读版"),
        "{{rail_nav}}": "".join(
            f'<li><a href="#{key}"><span>{index:02d}</span>{label}</a></li>'
            for index, (key, label) in enumerate((
                ("overview", "行程概览"), ("itinerary", "逐日行程"),
                ("practical", "实用信息"), ("budget", "预算"),
                ("prepare", "行前准备")), 1)),
        "{{mobile_nav}}": "".join(
            f'<li><a href="#{key}">{label}</a></li>'
            for key, label in (("overview", "概览"), ("itinerary", "逐日行程"),
                               ("practical", "实用信息"), ("budget", "预算"),
                               ("prepare", "行前准备"))),
        "{{overview}}": _public_markdown(sections.overview),
        "{{route_line}}": _route_line_html(days),
        "{{days}}": days_html,
        "{{practical}}": _practical_html(days, facts, sections),
        "{{supplementary}}": _supplementary_html(supplementary),
        "{{budget}}": _public_markdown(sections.budget),
        "{{budget_total}}": esc(_budget_total(requirements)),
        "{{budget_note}}": esc("预算按你给的口径展示；已明确的价格与待核实项分开看。"),
        "{{prepare}}": _prepare_html(sections, days),
        "{{footer_seal}}": esc("旅行手册"),
        "{{footer_theme}}": esc("当前行程 · 阅读版"),
        "{{footer_note}}": esc("根据当前行程与公开资料整理"),
        "{{script}}": PROFESSIONAL_REPORT_SCRIPT.replace("</script", "<\\/script"),
    }
    path = Path(template_path) if template_path is not None else PROFESSIONAL_TEMPLATE_PATH
    html = path.read_text(encoding="utf-8")
    for key, value in replacements.items():
        html = html.replace(key, value)
    return html
