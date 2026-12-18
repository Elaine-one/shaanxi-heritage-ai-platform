# -*- coding: utf-8 -*-
"""本会话已查资料摘要。"""

from __future__ import annotations

import json
import logging

from Agent.domain.research.usability import route_capability_state

__all__ = ["build_research_digest"]

_LOG = logging.getLogger(__name__)

_QUERY_FIELDS = (
    ("origin", "destination"),
    ("keywords",),
    ("place",),
    ("name", "limit"),
    ("query",),
)

_USABLE_STATES = {"available", "degraded"}

_DEFAULT_MAX_ENTRIES = 30
_PAGE_SIZE = 20
_MAX_SCAN_RECORDS = 200


def _query_text(row) -> str:
    tool = str(row.get("source") or row.get("tool_name") or "")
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
    for fields in _QUERY_FIELDS:
        values = [str(query[key]) for key in fields
                  if query.get(key) not in (None, "")]
        if values:
            text = "→".join(values)
            return f"{text}（{tool}）" if tool else text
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
    if isinstance(status, str) and status and status not in {"ok", "available"}:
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


def _entry(row, repeat_count: int = 1, mixed_unusable: bool = False) -> str | None:
    text = _query_text(row)[:52]
    if not text:
        return None
    record_id = str(row.get("record_id") or "")
    marker = ""
    if (row.get("source") or row.get("tool_name")) == "lookup_travel_route":
        state = route_capability_state(row)
        marker = "" if state in _USABLE_STATES else "〔不可用〕"
    if mixed_unusable and marker == "":
        marker = "〔部分不可用〕"
    repeat = f" ×{repeat_count}轮" if repeat_count > 1 else ""
    brief = _result_brief(row)
    brief_text = f"（{brief}）" if brief else ""
    queried_at = row.get("queried_at")
    time_text = f" @{str(queried_at)[:10]}" if isinstance(queried_at, str) and queried_at else ""
    if not record_id:
        return f"{marker}{text}{repeat}{brief_text}{time_text}"
    return f"{marker}{text}{repeat}{brief_text}{time_text} ⇢ {record_id}"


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
                          max_chars: int = 1800) -> str | None:
    if research_store is None or not thread_id or not actor_user_id:
        return None
    try:
        rows = _fetch_rows(research_store, thread_id, actor_user_id)
    except Exception as error:  # noqa: BLE001
        _LOG.warning("research digest skipped: %s", type(error).__name__)
        return None
    if not rows:
        return None

    groups: dict[str, list[dict]] = {}
    group_order: list[str] = []
    for row in rows:
        key = _query_key(row)
        if key not in groups:
            groups[key] = []
            group_order.append(key)
        groups[key].append(row)

    entries: list[str] = []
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
                       mixed_unusable=mixed)
        if entry:
            entries.append(entry)
        if len(entries) >= limit:
            break
    if not entries:
        return None
    # 按条目边界截断，避免切断 record_id/查询文本。
    shown_entries: list[str] = []
    used = 0
    for entry in entries:
        addition = len(entry) + (1 if shown_entries else 0)
        if shown_entries and used + addition > max_chars:
            break
        shown_entries.append(entry)
        used += addition
    if not shown_entries:
        shown_entries = [entries[0][:max_chars]]
    shown = "；".join(dict.fromkeys(shown_entries).keys())
    return (f"本会话已查资料 {len(rows)} 条、{len(shown_entries)} 个不同查询"
            f"（{shown}）。〔不可用〕= 查询未成功（如地名歧义），不要引用其"
            "数字也不要再绑定；×N轮=同一查询在多轮中重复出现，优先复用最新"
            "记录，不要重新查询同一内容；其余已有结果可引用，确需原文时用"
            "record_id 定位后 read_thread_research 取回，不要凭印象重新查询同一内容。")