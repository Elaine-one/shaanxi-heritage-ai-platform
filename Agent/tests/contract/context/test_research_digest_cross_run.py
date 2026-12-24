from __future__ import annotations

from Agent.runtime.session.research_digest import build_research_digest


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


def test_digest_identifies_detail_and_graph_records_by_human_names():
    """详情按 POI 名称显示（不是 {"id": ...} 原样 JSON）；图谱区域查询显示
    subject 而非 limit；同一天只在头部标一次日期。"""
    class _Store:
        def list_for_thread(self, **kwargs):
            return [
                {"record_id": "detail-1", "source": "amap_maps_search_detail",
                 "queried_at": "2026-12-18T10:00:00",
                 "query": {"id": "B0FFHXAK9J"},
                 "result": {"id": "B0FFHXAK9J", "name": "西府老街"}},
                {"record_id": "graph-region", "source": "query_heritage_graph",
                 "queried_at": "2026-12-18T09:00:00",
                 "query": {"mode": "region", "subject": "宝鸡", "limit": 20},
                 "result": {"result": {"count": 4, "items": [{}] * 4}}},
                {"record_id": "knowledge-1", "source": "search_heritage_knowledge",
                 "queried_at": "2026-12-18T08:00:00",
                 "query": {"query": "西府社火", "top_k": 6},
                 "result": {"count": 2, "status": "fresh"}},
            ]

    text = build_research_digest(_Store(), "t-1", "u-1")
    assert text is not None
    assert "[详情] 西府老街 ⇢ detail-1" in text
    assert '{"id"' not in text and "B0FFHXAK9J" not in text
    assert "[图谱] 宝鸡" in text
    assert "[图谱] 20" not in text
    # 同一日期只出现一次（头部），不逐条重复
    assert text.count("2026-12-18") == 1
    assert "fresh" not in text


def test_digest_keeps_all_distinct_queries_of_a_realistic_long_thread():
    """真实 38 条/30 个不同查询的会话：紧凑格式下 30 个查询都应保留，
    包括最早的非遗项目图谱记录（不能因预算只留下 POI 详情）。"""
    rows = []
    for index in range(30):
        source = "query_heritage_graph" if index == 29 else "amap_maps_search_detail"
        query = ({"mode": "projects", "name": "宝鸡社火脸谱"} if index == 29
                 else {"id": f"B0{index:08d}"})
        result = ({"result": {"count": 1}}
                  if index == 29 else {"id": f"B0{index:08d}", "name": f"地点{index}"})
        rows.append({"record_id": f"record-{index:02d}", "source": source,
                     "queried_at": "2026-12-18T10:00:00",
                     "query": query, "result": result})

    class _Store:
        def list_for_thread(self, **kwargs):
            offset = kwargs.get("offset", 0)
            limit = kwargs.get("limit", 20)
            return rows[offset:offset + limit]

    text = build_research_digest(_Store(), "t-1", "u-1")
    assert text is not None
    assert "30 条、30 个不同查询" in text
    assert "[图谱] 宝鸡社火脸谱" in text and "record-29" in text
    assert "[详情] 地点0" in text


def test_digest_shows_weather_window_dates_and_route_mode():
    """改日期/改交通方式后模型能据摘要区分新旧记录，不误复用。"""
    class _Store:
        def list_for_thread(self, **kwargs):
            return [
                {"record_id": "w1", "source": "lookup_travel_weather",
                 "queried_at": "2026-12-18T10:00:00",
                 "query": {"place": "西安", "date_start": "2026-12-20",
                           "date_end": "2026-12-22"},
                 "result": {"result": {"summary": "晴"}}},
                {"record_id": "r1", "source": "lookup_travel_route",
                 "queried_at": "2026-12-18T09:00:00",
                 "query": {"origin": "西安", "destination": "宝鸡",
                           "transport_mode": "self_driving"},
                 "result": {"result": {"capability": {"state": "available"}}}},
                {"record_id": "r2", "source": "lookup_travel_route",
                 "queried_at": "2026-12-18T08:00:00",
                 "query": {"origin": "西安", "destination": "宝鸡",
                           "transport_mode": "public_transport"},
                 "result": {"result": {"capability": {"state": "available"}}}},
            ]

    text = build_research_digest(_Store(), "t-1", "u-1")
    assert text is not None
    assert "西安 2026-12-20~2026-12-22" in text
    assert "西安→宝鸡（自驾）" in text and "西安→宝鸡（公交）" in text

def test_record_citation_formats_webpage_url_without_raw_json():
    from Agent.runtime.session.research_digest import record_citation
    citation = record_citation({
        "record_id": "eeeeeeee-5555", "source": "fetch_webpage",
        "query": {"url": "https://example.com/heritage"},
        "queried_at": "2026-12-19T04:21:00+00:00",
    })
    assert citation["source"] == "网页"
    assert citation["query"] == "https://example.com/heritage"
    assert "{" not in citation["query"] and "record_id" not in citation["query"]
    assert citation["queried_at"] == "2026-12-19 12:21"
