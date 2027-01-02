# -*- coding: utf-8 -*-
"""营业时间原文解析与排程冲突判断（地图详情实测形态，零网络）。"""

from Agent.domain.itinerary.opening_hours import opening_conflict, parse_opening_hours
from Agent.infrastructure.travel.amap_mcp_adapter import AmapMcpPoiAdapter

MONDAY_CLOSED = (
    "全年 周二–周日 09:00–17:00开放 最晚进入17:00；"
    "全年 周一 全天不开放；"
    "元旦节,春节,清明节,劳动节,端午节,中秋节,国庆节 09:00–17:00开放 最晚进入17:00"
)
NOON_SPLIT = "周一至周日 09:00-12:00,15:00-18:00"
PLAIN_RANGES = "09:00-12:00 15:00-18:00"


def test_monday_closed_weekday_expansion():
    parsed = parse_opening_hours(MONDAY_CLOSED)
    assert parsed is not None
    assert parsed[0] == ()  # 周一
    assert parsed[1] == ((9 * 60, 17 * 60),)  # 周二
    assert parsed[6] == ((9 * 60, 17 * 60),)  # 周日


def test_noon_split_and_plain_ranges():
    parsed = parse_opening_hours(NOON_SPLIT)
    assert parsed is not None
    assert parsed[2] == ((9 * 60, 12 * 60), (15 * 60, 18 * 60))
    plain = parse_opening_hours(PLAIN_RANGES)
    assert plain is not None
    assert plain[4] == ((9 * 60, 12 * 60), (15 * 60, 18 * 60))


def test_unparseable_is_unknown():
    assert parse_opening_hours("") is None
    assert parse_opening_hours("营业时间请电话咨询") is None
    assert opening_conflict("营业时间请电话咨询", "2026-12-14", "14:00", 60) is None


def test_monday_closed_visit_conflicts():
    # 2026-12-14 是周一
    conflict = opening_conflict(MONDAY_CLOSED, "2026-12-14", "14:00", 150)
    assert conflict is not None
    assert "不开放" in conflict


def test_crossing_noon_closure_conflicts_but_ending_at_close_ok():
    # 10:30 起 100 分钟跨过 12:00 午休 -> 冲突；结束恰在 12:00 不冲突。
    assert opening_conflict(NOON_SPLIT, "2026-12-15", "10:30", 100) is not None
    assert opening_conflict(NOON_SPLIT, "2026-12-15", "10:30", 90) is None
    # 结束恰在 17:00 闭馆边界不冲突；晚于闭馆冲突。
    assert opening_conflict(MONDAY_CLOSED, "2026-12-15", "14:25", 155) is None
    assert opening_conflict(MONDAY_CLOSED, "2026-12-15", "14:25", 156) is not None


def test_missing_date_or_start_skips():
    assert opening_conflict(MONDAY_CLOSED, None, "14:00", 60) is None
    assert opening_conflict(MONDAY_CLOSED, "2026-12-14", None, 60) is None


def test_comma_separated_open_and_closed_clauses():
    # 模型转述/提供方简写常见形态：同一段里开放与闭馆子句并列。
    parsed = parse_opening_hours("周二–周日 09:00–17:00，周一不开放")
    assert parsed is not None
    assert parsed[0] == ()
    assert parsed[1] == ((9 * 60, 17 * 60),)
    assert opening_conflict("周二–周日 09:00–17:00，周一不开放", "2026-12-15", "10:10", 120) is None
    assert opening_conflict("周二–周日 09:00–17:00，周一不开放", "2026-12-14", "10:10", 120) is not None


def test_detail_hit_carries_opening_hours_text():
    hit = AmapMcpPoiAdapter._detail_hit({
        "id": "B1", "name": "西安市鄠邑区农民画博物馆",
        "location": "108.5,34.1", "city": "西安市",
        "opentime2": NOON_SPLIT, "open_time": PLAIN_RANGES,
        "cost": "20", "rating": "4.5", "photo": "http://example.invalid/x.jpg",
    })
    assert hit is not None
    assert hit.opening_hours == NOON_SPLIT
    fallback = AmapMcpPoiAdapter._detail_hit({
        "id": "B2", "name": "某馆", "opentime2": "", "open_time": PLAIN_RANGES,
    })
    assert fallback is not None
    assert fallback.opening_hours == PLAIN_RANGES
