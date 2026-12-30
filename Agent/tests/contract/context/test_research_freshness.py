# -*- coding: utf-8 -*-
"""研究记录新鲜度判据（freshness）与两处读取面的接入契约。

覆盖：
- TTL 判据：fresh/stale/unknown、不同工具类别（天气 24h、路线/公交/步行
  骑行 7 天、其余不标）、时区缺失按 UTC、``Z`` 后缀、非法/缺失时间戳、
  明显异常（未来时间）；
- ``read_thread_research`` 投影（``project_record``）：所有视图一致携带
  freshness 元数据，非 TTL 类别不携带；
- 摘要（``build_research_digest``）：过期条目标注〔过期/需重查〕、头部
  提示不能当最新事实，record_id 仍保留供回读。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from Agent.domain.research.freshness import FRESHNESS_TTL_HOURS, record_freshness
from Agent.domain.research.projection import project_record
from Agent.runtime.session.research_digest import build_research_digest


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _row(tool, queried_at, result=None, record_id="record-1"):
    return {"record_id": record_id, "run_id": "run-1", "source": tool,
            "queried_at": queried_at, "query": {"place": "西安"},
            "result": result if result is not None else {"ok": True}}


def _iso(dt: datetime) -> str:
    return dt.isoformat()


# ── 判据本体 ─────────────────────────────────────────────────────────────


def test_weather_within_24h_is_fresh():
    row = _row("lookup_travel_weather", _iso(_utc_now() - timedelta(hours=2)))
    freshness = record_freshness(row)
    assert freshness["state"] == "fresh"
    assert freshness["ttl_hours"] == 24
    assert 1.0 <= freshness["age_hours"] <= 3.0


def test_weather_beyond_24h_is_stale():
    row = _row("lookup_travel_weather", _iso(_utc_now() - timedelta(hours=30)))
    freshness = record_freshness(row)
    assert freshness["state"] == "stale"
    assert freshness["ttl_hours"] == 24
    assert freshness["age_hours"] >= 30
    assert "重新查询" in freshness["note"]


def test_route_and_transit_use_seven_day_window():
    assert FRESHNESS_TTL_HOURS["lookup_travel_route"] == 24 * 7
    assert FRESHNESS_TTL_HOURS["lookup_travel_transit"] == 24 * 7
    six_days = _row("lookup_travel_route",
                    _iso(_utc_now() - timedelta(days=6)))
    assert record_freshness(six_days)["state"] == "fresh"
    eight_days = _row("lookup_travel_transit",
                      _iso(_utc_now() - timedelta(days=8, hours=1)))
    stale = record_freshness(eight_days)
    assert stale["state"] == "stale"
    assert stale["ttl_hours"] == 24 * 7


def test_direction_tools_use_seven_day_window():
    for tool in ("amap_maps_direction_walking", "amap_maps_direction_bicycling"):
        row = _row(tool, _iso(_utc_now() - timedelta(days=8)))
        assert record_freshness(row)["state"] == "stale"
        assert record_freshness(row)["ttl_hours"] == 24 * 7


def test_tools_without_time_sensitive_semantics_are_not_marked():
    for tool in ("query_heritage_graph", "search_heritage_knowledge",
                 "internet_search", "fetch_webpage", "amap_maps_text_search",
                 "amap_maps_search_detail", "load_skill", "get_favorites"):
        old = _row(tool, "2020-01-01T00:00:00+00:00")
        assert record_freshness(old) is None


def test_naive_timestamp_is_interpreted_as_utc():
    row = _row("lookup_travel_weather", (_utc_now() - timedelta(hours=3))
               .replace(tzinfo=None).isoformat())
    freshness = record_freshness(row)
    assert freshness["state"] == "fresh"


def test_z_suffix_timestamp_is_parsed():
    row = _row("lookup_travel_weather",
               (_utc_now() - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert record_freshness(row)["state"] == "fresh"


def test_missing_or_invalid_timestamp_is_unknown_not_stale():
    missing = _row("lookup_travel_weather", None)
    freshness = record_freshness(missing)
    assert freshness["state"] == "unknown"
    assert "age_hours" not in freshness
    garbage = _row("lookup_travel_weather", "not-a-timestamp")
    assert record_freshness(garbage)["state"] == "unknown"
    non_string = {"source": "lookup_travel_weather", "queried_at": 12345}
    assert record_freshness(non_string)["state"] == "unknown"


def test_future_timestamp_beyond_tolerance_is_unknown():
    row = _row("lookup_travel_weather",
               _iso(_utc_now() + timedelta(hours=48)))
    assert record_freshness(row)["state"] == "unknown"


def test_injected_now_keeps_judgement_deterministic():
    row = _row("lookup_travel_weather", "2026-01-01T00:00:00+00:00")
    now = datetime(2026, 1, 2, 1, 0, tzinfo=timezone.utc)
    freshness = record_freshness(row, now=now)
    assert freshness == {"state": "stale", "age_hours": 25.0, "ttl_hours": 24,
                         "note": freshness["note"]}


def test_display_rounding_does_not_extend_route_lifetime():
    now = _utc_now()
    cutoff = now - timedelta(days=7)
    exact = _row("lookup_travel_route", _iso(cutoff))
    older = _row("lookup_travel_route", _iso(cutoff - timedelta(seconds=1)))
    assert record_freshness(exact, now=now)["state"] == "fresh"
    assert record_freshness(older, now=now)["state"] == "stale"


def test_non_mapping_row_is_ignored():
    assert record_freshness(None) is None
    assert record_freshness("not-a-row") is None


# ── read_thread_research 投影接入 ────────────────────────────────────────


def test_projection_carries_freshness_in_every_view():
    raw = _row("lookup_travel_weather",
               _iso(_utc_now() - timedelta(hours=48)),
               result={"result": {"windows": [{"summary": "晴"}]}})
    for view in ("index", "summary", "text", "fields"):
        projected = project_record(raw, view=view)
        assert projected["freshness"]["state"] == "stale"
        assert projected["freshness"]["ttl_hours"] == 24


def test_projection_without_ttl_tool_has_no_freshness_key():
    raw = _row("fetch_webpage", _iso(_utc_now() - timedelta(days=365)),
               result={"text": "正文", "url": "https://example.org"})
    projected = project_record(raw)
    assert "freshness" not in projected
    # 原样等式保持：无 TTL 记录的视图不新增键
    assert project_record(raw) == raw


def test_projection_freshness_unknown_for_missing_timestamp():
    raw = _row("lookup_travel_route", None)
    projected = project_record(raw, view="index")
    assert projected["freshness"]["state"] == "unknown"


# ── 摘要接入 ─────────────────────────────────────────────────────────────


class _Store:
    def __init__(self, rows):
        self._rows = rows

    def list_for_thread(self, **kwargs):
        offset = kwargs.get("offset", 0)
        limit = kwargs.get("limit", 20)
        return self._rows[offset:offset + limit]


def test_digest_marks_stale_weather_and_head_note_keeps_record_id():
    stale = _row("lookup_travel_weather",
                 _iso(_utc_now() - timedelta(hours=48)),
                 result={"result": {"summary": "晴"}}, record_id="w-stale-0001")
    text = build_research_digest(_Store([stale]), "t-1", "u-1")
    assert text is not None
    assert "〔过期/需重查〕" in text
    assert "不能当最新事实" in text
    assert "重新查询" in text
    assert "w-stale-0001" in text  # record_id 保留，仍可回读原文


def test_digest_fresh_record_is_not_marked():
    fresh = _row("lookup_travel_weather",
                 _iso(_utc_now() - timedelta(hours=1)),
                 result={"result": {"summary": "晴"}}, record_id="w-fresh-0001")
    text = build_research_digest(_Store([fresh]), "t-1", "u-1")
    assert text is not None
    assert "〔过期/需重查〕" not in text
    assert "w-fresh-0001" in text


def test_digest_repeated_query_with_fresh_record_is_not_marked():
    """存储按 queried_at 倒序返回：同查询重复组的代表记录是最新一条，
    存在新鲜记录时该组不当过期处理（×N轮 提示优先用最新记录）。"""
    rows = [
        _row("lookup_travel_weather", _iso(_utc_now() - timedelta(hours=1)),
             result={"result": {"summary": "晴"}}, record_id="w-new-1"),
        _row("lookup_travel_weather", _iso(_utc_now() - timedelta(hours=48)),
             result={"result": {"summary": "雨"}}, record_id="w-old-1"),
    ]
    text = build_research_digest(_Store(rows), "t-1", "u-1")
    assert text is not None
    assert "〔过期/需重查〕" not in text
    assert "不能当最新事实" not in text
    assert "×2轮" in text


def test_digest_marks_repeated_query_when_all_records_stale():
    rows = [
        _row("lookup_travel_weather", _iso(_utc_now() - timedelta(hours=48)),
             result={"result": {"summary": "阴"}}, record_id="w-old-1"),
        _row("lookup_travel_weather", _iso(_utc_now() - timedelta(hours=72)),
             result={"result": {"summary": "雨"}}, record_id="w-old-2"),
    ]
    text = build_research_digest(_Store(rows), "t-1", "u-1")
    assert text is not None
    assert "〔过期/需重查〕西安" in text
    assert "×2轮" in text
    # 头部提示只出现一次（"不能当最新事实"仅在头部提示中）
    assert text.count("不能当最新事实") == 1
    assert "w-old-1" in text


def test_digest_unparsable_timestamp_is_not_marked_stale():
    row = _row("lookup_travel_weather", "garbage-timestamp",
               record_id="w-bad-time-1")
    text = build_research_digest(_Store([row]), "t-1", "u-1")
    assert text is not None
    assert "〔过期/需重查〕" not in text
