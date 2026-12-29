# -*- coding: utf-8 -*-
"""本会话已查资料摘要。"""

from __future__ import annotations

import json
import logging

from Agent.domain.research.freshness import record_freshness
from Agent.domain.research.usability import (
    normalize_route_transport_mode, route_capability_state)

__all__ = ["build_research_digest", "record_citation"]

_LOG = logging.getLogger(__name__)

_QUERY_FIELDS = (
    ("origin", "destination"),
    ("keywords",),
    ("place",),
    ("name",),
    ("subject",),
    ("query",),
    ("url",),
)

#: 摘要里的来源短标签：让模型一眼区分路线/公交/天气/图谱/知识等记录类型，
#: 同时比完整工具名节省大量字符预算（同样 1800 字内可容纳更多不同查询）。
_TOOL_LABELS = {
    "lookup_travel_route": "路线",
    "lookup_travel_transit": "公交",
    "lookup_travel_weather": "天气",
    "lookup_travel_location": "定位",
    "query_heritage_graph": "图谱",
    "search_heritage_knowledge": "知识",
    "amap_maps_search_detail": "详情",
    "amap_maps_text_search": "搜索",
    "amap_maps_around_search": "周边",
    "amap_maps_regeocode": "逆地理",
    "internet_search": "网页",
    "fetch_webpage": "网页",
}

_USABLE_STATES = {"available", "degraded"}

#: 过期条目标记：该记录超过其工具类别的新鲜窗口（判据唯一来源是
#: ``Agent.domain.research.freshness``），不能当最新事实，需要时重新查询。
STALE_MARKER = "〔过期/需重查〕"

_DEFAULT_MAX_ENTRIES = 30
_PAGE_SIZE = 20
_MAX_SCAN_RECORDS = 200


def _tool_name(row) -> str:
    return str(row.get("source") or row.get("tool_name") or "")


def _tool_label(row) -> str:
    tool = _tool_name(row)
    return _TOOL_LABELS.get(tool, tool)


def _result_payload(row):
    result = row.get("result")
    return result.get("result", result) if isinstance(result, dict) else result


def _detail_name(row) -> str:
    """详情记录的结果里带 POI 名称：用它代替 {"id": ...} 作为摘要标识。"""
    if _tool_name(row) != "amap_maps_search_detail":
        return ""
    payload = _result_payload(row)
    if not isinstance(payload, dict):
        return ""
    name = payload.get("name")
    return name.strip() if isinstance(name, str) else ""


def _query_text(row) -> str:
    tool = _tool_name(row)
    query = row.get("query")
    if isinstance(query, str):
        return query.strip()
    if not isinstance(query, dict):
        if query is None:
            return ""
        try:
            return json.dumps(query, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(query)
    detail_name = _detail_name(row)
    if detail_name:
        return detail_name
    if tool == "lookup_travel_weather":
        place = query.get("place")
        if isinstance(place, str) and place.strip():
            start, end = query.get("date_start"), query.get("date_end")
            span = ""
            if isinstance(start, str) and start:
                end_text = end[:10] if isinstance(end, str) and end else ""
                span = f" {start[:10]}" + (f"~{end_text}" if end_text and end_text != start[:10] else "")
            elif isinstance(end, str) and end:
                span = f" ~{end[:10]}"
            return place.strip() + span
    if tool == "lookup_travel_route":
        origin, destination = query.get("origin"), query.get("destination")
        if (isinstance(origin, str) and origin.strip()
                and isinstance(destination, str) and destination.strip()):
            mode = normalize_route_transport_mode(
                query.get("transport_mode"), default=None)
            label = {"self_driving": "自驾", "public_transport": "公交"}.get(
                mode or "", "")
            text = f"{origin.strip()}→{destination.strip()}"
            return f"{text}（{label}）" if label else text
    for fields in _QUERY_FIELDS:
        values = [str(query[key]) for key in fields
                  if query.get(key) not in (None, "")]
        if values:
            return "→".join(values)
    if query.get("id") not in (None, ""):
        return f"id={query['id']}"
    try:
        return json.dumps(query, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(query)


def _row_identity(row) -> str:
    record_id = row.get("record_id")
    if isinstance(record_id, str) and record_id:
        return record_id
    tool = str(row.get("source") or row.get("tool_name") or "")
    query = row.get("query")
    try:
        return tool + ":" + json.dumps(query, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return tool + ":" + str(query)


def _query_key(row) -> str:
    tool = str(row.get("source") or row.get("tool_name") or "")
    query = row.get("query")
    try:
        return tool + ":" + json.dumps(query, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return tool + ":" + str(query)


def _usability_score(row) -> int:
    source = row.get("source") or row.get("tool_name")
    if source == "lookup_travel_route":
        state = route_capability_state(row)
        if state == "available":
            return 2
        if state == "degraded":
            return 1
        return 0
    return 1


def _result_brief(row) -> str:
    result = row.get("result")
    payload = result.get("result", result) if isinstance(result, dict) else result
    if not isinstance(payload, dict):
        return ""
    snippets = []
    for key, label in (("distance_km", "km"), ("duration_minutes", "min")):
        value = payload.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            snippets.append(f"{value:g}{label}")
    status = payload.get("status") or payload.get("information_status")
    if (isinstance(status, str) and status
            and status not in {"ok", "available", "fresh"}):
        snippets.append(status)
    value = payload.get("count")
    if isinstance(value, int) and not isinstance(value, bool):
        snippets.append(f"{value}条")
    for key, label in (("items", "项"), ("pois", "点"), ("windows", "天")):
        value = payload.get(key)
        if isinstance(value, list) and value:
            snippets.append(f"{len(value)}{label}")
    unique = list(dict.fromkeys(snippets))
    return "，".join(unique)[:48]


def _row_is_stale(row) -> bool:
    freshness = record_freshness(row)
    return isinstance(freshness, dict) and freshness.get("state") == "stale"


def _entry(row, repeat_count: int = 1, mixed_unusable: bool = False,
           *, include_time: bool = True) -> str | None:
    text = _query_text(row)[:48]
    if not text:
        return None
    record_id = str(row.get("record_id") or "")
    marker = ""
    if _tool_name(row) == "lookup_travel_route":
        state = route_capability_state(row)
        marker = "" if state in _USABLE_STATES else "〔不可用〕"
    if mixed_unusable and marker == "":
        marker = "〔部分不可用〕"
    if _row_is_stale(row):
        marker += STALE_MARKER
    label = _tool_label(row)
    prefix = f"[{label}] " if label else ""
    repeat = f" ×{repeat_count}轮" if repeat_count > 1 else ""
    brief = _result_brief(row)
    brief_text = f"（{brief}）" if brief else ""
    time_text = ""
    if include_time:
        queried_at = row.get("queried_at")
        time_text = f" @{str(queried_at)[:10]}" if isinstance(queried_at, str) and queried_at else ""
    body = f"{prefix}{marker}{text}{repeat}{brief_text}{time_text}"
    if not record_id:
        return body
    return f"{body} ⇢ {record_id}"


def record_citation(row) -> dict:
    """单条研究记录的面向用户来源摘要（来源标签、查询内容、查询时间）。

    不输出内部工具名与 record_id；供报告“本版补查记录”等展示使用。
    """
    from datetime import datetime, timedelta, timezone

    if not isinstance(row, dict):
        return {"source": "公开资料", "query": "", "queried_at": ""}
    raw_at = row.get("queried_at")
    when = ""
    if isinstance(raw_at, str) and raw_at:
        try:
            parsed = datetime.fromisoformat(raw_at.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            when = parsed.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
        except ValueError:
            when = raw_at[:10]
    return {
        "source": _tool_label(row) or "公开资料",
        "query": _query_text(row)[:90],
        "queried_at": when,
    }


def _fetch_rows(research_store, thread_id, actor_user_id):
    rows = []
    seen: set[str] = set()
    offset = 0
    import inspect

    try:
        params = inspect.signature(research_store.list_for_thread).parameters
        supports_offset = ("offset" in params or
                           any(p.kind == inspect.Parameter.VAR_KEYWORD
                               for p in params.values()))
    except (TypeError, ValueError):
        supports_offset = True
    while len(rows) < _MAX_SCAN_RECORDS:
        try:
            if supports_offset:
                page = research_store.list_for_thread(
                    thread_id=thread_id, actor_user_id=actor_user_id,
                    limit=_PAGE_SIZE, offset=offset)
            else:
                page = research_store.list_for_thread(
                    thread_id=thread_id, actor_user_id=actor_user_id,
                    limit=_PAGE_SIZE)
                offset = _MAX_SCAN_RECORDS
        except Exception as error:  # noqa: BLE001
            _LOG.warning("research digest fetch skipped: %s", type(error).__name__)
            return rows
        if not isinstance(page, list) or not page:
            break
        new_count = 0
        for row in page:
            if not isinstance(row, dict):
                continue
            identity = _row_identity(row)
            if identity in seen:
                continue
            seen.add(identity)
            rows.append(row)
            new_count += 1
            if len(rows) >= _MAX_SCAN_RECORDS:
                break
        if len(page) < _PAGE_SIZE or new_count == 0 or offset >= _MAX_SCAN_RECORDS:
            break
        offset += len(page)
    return rows


def build_research_digest(research_store, thread_id: str, actor_user_id: str,
                          *, limit: int = _DEFAULT_MAX_ENTRIES,
                          max_chars: int = 2000) -> str | None:
    if research_store is None or not thread_id or not actor_user_id:
        return None
    try:
        rows = _fetch_rows(research_store, thread_id, actor_user_id)
    except Exception as error:  # noqa: BLE001
        _LOG.warning("research digest skipped: %s", type(error).__name__)
        return None
    if not rows:
        return None

    dates = {
        str(row.get("queried_at"))[:10] for row in rows
        if isinstance(row.get("queried_at"), str) and row.get("queried_at")
    }
    # 全部记录同一日期时只在头部标一次（避免每条重复 12 字符的日期）；
    # 跨日期时逐条保留完整日期，防止把旧记录误当最新。
    single_date = next(iter(dates)) if len(dates) == 1 else ""

    groups: dict[str, list[dict]] = {}
    group_order: list[str] = []
    for row in rows:
        key = _query_key(row)
        if key not in groups:
            groups[key] = []
            group_order.append(key)
        groups[key].append(row)

    entries: list[str] = []
    stale_flags: list[bool] = []
    for key in group_order:
        group = groups[key]
        best_index = 0
        best_score = _usability_score(group[0])
        for idx, row in enumerate(group[1:], 1):
            score = _usability_score(row)
            if score > best_score:
                best_score = score
                best_index = idx
        representative = group[best_index]
        mixed = any(_usability_score(row) == 0 for row in group) and any(
            _usability_score(row) > 0 for row in group)
        entry = _entry(representative, repeat_count=len(group),
                       mixed_unusable=mixed, include_time=not single_date)
        if entry:
            entries.append(entry)
            stale_flags.append(_row_is_stale(representative))
        if len(entries) >= limit:
            break
    if not entries:
        return None
    # 按条目边界截断，避免切断 record_id/查询文本。
    shown_entries: list[str] = []
    shown_stale = False
    used = 0
    for entry, stale in zip(entries, stale_flags):
        addition = len(entry) + (1 if shown_entries else 0)
        if shown_entries and used + addition > max_chars:
            break
        shown_entries.append(entry)
        shown_stale = shown_stale or stale
        used += addition
    if not shown_entries:
        shown_entries = [entries[0][:max_chars]]
        shown_stale = bool(stale_flags) and stale_flags[0]
    shown = "；".join(dict.fromkeys(shown_entries).keys())
    date_note = f" @{single_date}" if single_date else ""
    head = (f"本会话已查资料 {len(rows)} 条、{len(shown_entries)} 个不同查询"
            f"{date_note}")
    if shown_stale:
        # 头部提示：过期记录不能当最新事实（判据见 domain/research/freshness），
        # 但记录本身与 record_id 保留，仍可回读原文。
        head += (f"；标注{STALE_MARKER}的记录已超过新鲜窗口（天气/路线/公交类），"
                 "不能当最新事实，涉及时效需重新查询")
    return (f"{head}（{shown}）。〔不可用〕=查询未成功（如地名歧义），"
            "勿引用其数字或绑定；×N轮=同查询重复出现，优先用最新记录；"
            "其余可引用，需原文用 record_id 调 read_thread_research 取回，"
            "不要凭印象重新查询同一内容。")