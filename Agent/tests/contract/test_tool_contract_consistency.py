# -*- coding: utf-8 -*-
"""工具输出契约 ↔ 消费方读取字段的一致性（2026-11-01 对账修复回归）。

背景：2026-11-01 的契约对账查出 4 处「工具产出的键 ≠ 消费方读取的键」的静默
不一致（用户举的证据验证器问题只是其中一类）。这里逐条锁住修复：

- P1 图谱行身份键是 ``id``，报告/审阅侧按 ``heritage_id`` 读 → 工具出口标准化；
- P2 超 200KB 结果在持久化处被替换为 ``{"truncated_at_source": True}`` 标记，
  消费方曾把它当"完整原文"读（身份/天气/quote/正文续读全部静默落空）；
- P3 路线两端在 ``endpoints`` 下，审阅投影曾只读顶层 → route 证据永远缺起终点；
- P7 ``query_nearby`` 的 items 与 ``query_heritage`` 同形（都含 heritage_id），
  曾被按"项目身份绑定"语义拒绝（project_unbound）。
"""

from __future__ import annotations

import asyncio


from Agent.domain.plan_artifacts.report_document import _match_quote, unwrapped_result
from Agent.domain.research.projection import project_record
from Agent.orchestration.report_delivery import _project_observation
from Agent.tools.knowledge_tools import build_graph_tool


def test_truncated_record_reports_truncation_not_missing_quote():
    """超限记录里的引用失败要归因为"没保存全文"，不是"原文里没有"。"""
    record = {"record_id": "rec-big2", "tool_name": "fetch_webpage",
              "result": {"truncated_at_source": True, "original_characters": 250000}}
    item = type("Item", (), {"heritage_id": None, "kind": "poi"})()
    outcome = _match_quote(record, "任意一句话", item)
    assert outcome["status"] == "record_truncated"
    assert "更窄" in outcome["reason"]


class _GraphReader:
    """最小图谱 reader：只回答一次查询（工具层的驱动边界替身）。"""

    def query(self, *, mode, subject="", heritage_id=None, relation="", limit=10):
        return [{"id": 12, "name": "西安鼓乐", "dynasty": "唐代",
                 "relation": "related_by_category"}]


def test_graph_rows_expose_heritage_id_for_consumers():
    tool = build_graph_tool(_GraphReader())
    result = asyncio.run(tool.func(mode="timeline", subject="唐"))
    assert result["items"][0]["heritage_id"] == "heritage-12"
    assert result["items"][0]["id"] == 12   # 原始键保留，不破坏既有消费方


def test_oversized_result_marker_is_not_treated_as_content():
    record = {"record_id": "rec-big", "tool_name": "fetch_webpage",
              "queried_at": "2026-11-01T00:00:00Z", "query": {"url": "https://example.invalid"},
              "result": {"truncated_at_source": True, "original_characters": 250000,
                         "full_result": {"truncated_at_source": True,
                                          "original_characters": 250000}}}
    assert unwrapped_result(record) == {}
    view = project_record(record, view="text")
    assert view["projection"]["source_truncated"] is True
    assert "full_result" not in (view.get("result") or {})
    assert "truncated_at_source" not in str(view.get("result"))


def test_route_evidence_reads_endpoints_block():
    row = {"record_id": "rec-route", "tool_name": "lookup_travel_route",
           "queried_at": "2026-11-01T00:00:00Z",
           "query": {"origin": "永兴坊", "destination": "关中民俗艺术博物院",
                     "transport_mode": "self_driving"},
           "result": {"capability": "route", "transport_mode": "self_driving",
                      "distance_km": 33.584, "duration_minutes": 48,
                      "information_status": "verified",
                      "endpoints": {"origin": "西安市新城区永兴坊",
                                    "destination": "西安市长安区关中民俗艺术博物院"}}}
    projected = _project_observation(row, "", ("claim-1",), proofs=("activity_fact",))
    assert projected["kind"] == "route"
    assert projected["route"]["origin"]
    assert projected["route"]["destination"]
    assert projected["route"]["distance_km"] == 33.584


def test_nearby_items_are_not_treated_as_project_identity_binding():
    """query_nearby 的 items 同形但语义是"附近候选"，不得判 project_unbound。"""
    row = {"record_id": "rec-near", "tool_name": "query_nearby",
           "result": {"ok": True, "count": 1,
                      "items": [{"heritage_id": "heritage-7", "name": "安塞腰鼓",
                                 "category": "传统舞蹈", "region": "延安市",
                                 "distance_km": 1.2}]}}
    item = type("Item", (), {"heritage_id": None, "kind": "poi"})()
    outcome = _match_quote(row, "延安市", item)
    assert outcome["status"] != "project_unbound"
    assert outcome["status"] in {"matched", "quote_unmatched"}


def test_nearby_without_quote_is_still_not_identity_error():
    row = {"record_id": "rec-near2", "tool_name": "query_nearby",
           "result": {"ok": True, "count": 1,
                      "items": [{"heritage_id": "heritage-7", "name": "安塞腰鼓"}]}}
    item = type("Item", (), {"heritage_id": None, "kind": "rest"})()
    outcome = _match_quote(row, "", item)
    assert outcome["status"] != "project_unbound"
