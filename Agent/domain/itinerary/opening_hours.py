# -*- coding: utf-8 -*-
"""地图营业时间原文的排程核对（解析与冲突判断）。

地图详情返回的 `opentime2`/`open_time` 是自由文本（如
"全年 周二–周日 09:00–17:00开放；全年 周一 全天不开放"、
"09:00-12:00 15:00-18:00"）。本模块只解析其中可确定的部分：

- 按分号分段；提到具体节假日名称的段落无法自动判断日期归属，整段跳过；
- 星期范围（周二–周日 / 周一至周五）与单日（周一）、中文顿号列举均可展开；
- "不开放/闭馆"段落标记闭馆日；只有开放段落而无闭馆段落时，
  未被任何开放段落覆盖的星期视为闭馆（与原文的列举语义一致）；
- 没有星期信息的开放段落（如简写 "09:00-12:00 15:00-18:00"）视为每天；
- 任何形态都解析不出时返回 None（未知），调用方按“无数据”处理，不猜测。

冲突判断只回答一件事：某活动在给定日期的起止时间是否落在开放区间内。
结束时间恰好等于闭馆时刻视为不冲突（闭馆时刻离开）；跨过午休空档或
结束晚于闭馆时刻视为冲突。
"""

from __future__ import annotations

import re
from datetime import date

__all__ = ["opening_conflict", "parse_opening_hours"]

_WEEKDAY_CHARS = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
_HOLIDAY_NAMES = ("元旦", "春节", "清明", "劳动节", "端午", "中秋", "国庆")
_RANGE_RE = re.compile(r"(\d{1,2}):(\d{2})\s*[-–—~]\s*(\d{1,2}):(\d{2})")
_WEEKDAY_RANGE_RE = re.compile(r"周([一二三四五六日天])\s*[-–—~至到]\s*周([一二三四五六日天])")
_WEEKDAY_RE = re.compile(r"周([一二三四五六日天])")


def _to_minutes(hour: str, minute: str) -> int | None:
    h, m = int(hour), int(minute)
    if 0 <= h <= 24 and 0 <= m < 60 and (h < 24 or m == 0):
        return h * 60 + m
    return None


def _expand_weekdays(segment: str) -> set[int] | None:
    """段落里的星期集合；没有任何星期词时返回 None（=每天）。"""
    range_match = _WEEKDAY_RANGE_RE.search(segment)
    days: set[int] = set()
    if range_match:
        start = _WEEKDAY_CHARS[range_match.group(1)]
        end = _WEEKDAY_CHARS[range_match.group(2)]
        current = start
        while True:
            days.add(current)
            if current == end:
                break
            current = (current + 1) % 7
    for match in _WEEKDAY_RE.finditer(segment):
        days.add(_WEEKDAY_CHARS[match.group(1)])
    return days or None


_CLOSED_CLAUSE_RE = re.compile(
    r"(?:周[一二三四五六日天](?:\s*[-–—~至到]\s*周[一二三四五六日天])?"
    r"(?:\s*周[一二三四五六日天]){0,3})"
    r"\s*(?:全天)?(?:不开放|闭馆|不营业)"
)


def _extract_closed(segment: str) -> tuple[set[int], str]:
    """从一段中抽出闭馆子句（可与开放子句用逗号并列），返回闭馆日与剩余文本。"""
    closed: set[int] = set()
    for match in _CLOSED_CLAUSE_RE.finditer(segment):
        clause = match.group(0)
        range_match = _WEEKDAY_RANGE_RE.search(clause)
        if range_match:
            start = _WEEKDAY_CHARS[range_match.group(1)]
            end = _WEEKDAY_CHARS[range_match.group(2)]
            current = start
            while True:
                closed.add(current)
                if current == end:
                    break
                current = (current + 1) % 7
        for weekday_match in _WEEKDAY_RE.finditer(clause):
            closed.add(_WEEKDAY_CHARS[weekday_match.group(1)])
    cleaned = _CLOSED_CLAUSE_RE.sub("", segment)
    return closed, cleaned


def parse_opening_hours(text: str) -> dict[int, tuple[tuple[int, int], ...]] | None:
    """营业时间原文 -> {星期(周一=0): ((起,止), ...)}；无法确定时 None。

    返回字典含全部 7 天：空元组 = 当天不开放（明确闭馆或未被开放段落覆盖
    且存在其他开放段落）；从未出现任何可解析段落时返回 None。
    """
    if not isinstance(text, str) or not text.strip():
        return None
    open_map: dict[int, list[tuple[int, int]]] = {}
    closed: set[int] = set()
    saw_segment = False
    for segment in re.split(r"[；;]", text):
        segment = segment.strip()
        if not segment:
            continue
        if any(name in segment for name in _HOLIDAY_NAMES):
            continue
        closed_days, segment = _extract_closed(segment)
        if closed_days:
            saw_segment = True
            closed.update(closed_days)
        ranges = []
        for h1, m1, h2, m2 in _RANGE_RE.findall(segment):
            start, end = _to_minutes(h1, m1), _to_minutes(h2, m2)
            if start is not None and end is not None and end > start:
                ranges.append((start, end))
        weekdays = _expand_weekdays(segment)
        if not ranges:
            continue
        saw_segment = True
        for day in (weekdays if weekdays is not None else range(7)):
            open_map.setdefault(day, []).extend(ranges)
    if not saw_segment or (not open_map and not closed):
        return None
    result: dict[int, tuple[tuple[int, int], ...]] = {}
    for day in range(7):
        if day in closed:
            result[day] = ()
        elif day in open_map:
            result[day] = tuple(sorted(set(open_map[day])))
        elif open_map:
            result[day] = ()
        else:
            return None
    return result


def _format_range(start: int, end: int) -> str:
    return f"{start // 60:02d}:{start % 60:02d}–{end // 60:02d}:{end % 60:02d}"


def opening_conflict(
    hours_text: str,
    date_iso: str | None,
    start_hhmm: str | None,
    duration_minutes: int | None,
) -> str | None:
    """活动时段与营业时间冲突时返回面向用户的说明；无数据/无冲突返回 None。"""
    if not date_iso or not start_hhmm:
        return None
    parsed = parse_opening_hours(hours_text or "")
    if parsed is None:
        return None
    try:
        day_date = date.fromisoformat(str(date_iso))
    except ValueError:
        return None
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", str(start_hhmm).strip())
    if not match:
        return None
    start = _to_minutes(match.group(1), match.group(2))
    if start is None:
        return None
    weekday_names = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
    weekday = day_date.weekday()
    ranges = parsed.get(weekday, ())
    label = f"{date_iso}（{weekday_names[weekday]}）"
    source_hint = f"地图资料显示的营业时间为：{(hours_text or '')[:120]}"
    if not ranges:
        return f"{label}该地点不开放（{source_hint}），请改到开放日或更换地点。"
    end = start + duration_minutes if isinstance(duration_minutes, int) and duration_minutes > 0 else None
    for open_start, open_end in ranges:
        if open_start <= start and (end is None or end <= open_end):
            return None
    ranges_text = "、".join(_format_range(s, e) for s, e in ranges)
    return (
        f"{label}该地点开放时段为 {ranges_text}，当前安排不在开放时段内"
        f"（{source_hint}），请调整到开放时段内。"
    )
