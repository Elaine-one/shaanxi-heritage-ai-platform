from __future__ import annotations

from Agent.runtime.research_digest import build_research_digest


def _route_row(record_id, queried_at, origin="西安", destination="华阴", state="available"):
    return {
        "record_id": record_id,
        "run_id": "run-1",
        "source": "lookup_travel_route",
        "queried_at": queried_at,
        "query": {"origin": origin, "destination": destination,
                  "transport_mode": "self_driving"},
        "result": {"result": {"capability": {"state": state},
                              "duration_minutes": 120}},
    }


def test_cross_run_repeated_query_is_collapsed_with_repeat_count():
    class _Store:
        def list_for_thread(self, **kwargs):
            offset = kwargs.get("offset", 0)
            limit = kwargs.get("limit", 20)
            rows = [
                _route_row("cccccccc-1111", "2026-12-17T10:00:00"),
                _route_row("bbbbbbbb-2222", "2026-12-16T10:00:00"),
                {"record_id": "aaaaaaaa-3333", "run_id": "run-0",
                 "source": "query_heritage", "queried_at": "2026-12-15T10:00:00",
                 "query": "社火脸谱", "result": {"result": {"count": 3}}},
            ]
            return rows[offset:offset + limit]

    text = build_research_digest(_Store(), "t-1", "u-1")
    assert text is not None
    assert "3 条、2 个不同查询" in text
    assert "西安→华阴" in text
    assert "×2轮" in text
    assert "cccccccc" in text
    assert "社火脸谱" in text
    assert "aaaaaaaa" in text


def test_cross_run_unusable_route_stays_marked():
    class _Store:
        def list_for_thread(self, **kwargs):
            return [
                _route_row("dddddddd-4444", "2026-12-17T10:00:00",
                           origin="西安", destination="宝鸡", state="needs_clarification"),
            ]

    text = build_research_digest(_Store(), "t-1", "u-1")
    assert text is not None
    assert "〔不可用〕" in text
    assert "dddddddd" in text


def test_cross_run_digest_scans_beyond_single_page():
    class _Store:
        def list_for_thread(self, **kwargs):
            offset = kwargs.get("offset", 0)
            limit = kwargs.get("limit", 20)
            rows = [
                {"record_id": f"r{i:08d}", "run_id": "run-1",
                 "source": "query_heritage", "queried_at": "2026-12-17T10:00:00",
                 "query": f"主题{i}", "result": {"result": {"count": 1}}}
                for i in range(25)
            ]
            return rows[offset:offset + limit]

    text = build_research_digest(_Store(), "t-1", "u-1")
    assert text is not None
    assert "25 条" in text
    assert "25 个不同查询" in text


def test_cross_run_digest_failure_returns_none():
    class _Store:
        def list_for_thread(self, **kwargs):
            raise RuntimeError("db down")

    assert build_research_digest(_Store(), "t-1", "u-1") is None


def test_cross_run_digest_empty_returns_none():
    class _Store:
        def list_for_thread(self, **kwargs):
            return []

    assert build_research_digest(_Store(), "t-1", "u-1") is None


def test_cross_run_digest_preserves_queried_time():
    class _Store:
        def list_for_thread(self, **kwargs):
            return [_route_row("eeeeeeee-5555", "2026-12-16T08:30:00")]

    text = build_research_digest(_Store(), "t-1", "u-1")
    assert text is not None
    assert "@2026-12-16" in text


def test_digest_preserves_full_record_id():
    rid = "12345678-1234-1234-1234-123456789abc"
    class _Store:
        def list_for_thread(self, **kwargs):
            return [{"record_id": rid, "run_id": "run-1", "source": "query_heritage",
                     "queried_at": "2026-12-17T10:00:00", "query": "测试",
                     "result": {"result": {"count": 1}}}]

    text = build_research_digest(_Store(), "t-1", "u-1")
    assert text is not None
    assert rid in text


def test_digest_does_not_merge_distinct_route_modes():
    class _Store:
        def list_for_thread(self, **kwargs):
            return [
                {"record_id": "r1", "run_id": "run-1", "source": "lookup_travel_route",
                 "queried_at": "2026-12-17T10:00:00",
                 "query": {"origin": "西安", "destination": "华阴", "transport_mode": "self_driving"},
                 "result": {"result": {"capability": {"state": "available"}}}},
                {"record_id": "r2", "run_id": "run-1", "source": "lookup_travel_route",
                 "queried_at": "2026-12-17T10:00:00",
                 "query": {"origin": "西安", "destination": "华阴", "transport_mode": "transit"},
                 "result": {"result": {"capability": {"state": "available"}}}},
            ]

    text = build_research_digest(_Store(), "t-1", "u-1")
    assert text is not None
    assert "2 个不同查询" in text