# -*- coding: utf-8 -*-
"""2026-12-20 报告产品细节与交通班次证据适用性回归。"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from Agent.orchestration.report.professional_report import (
    _destination_label,
    _naturalize_placeholders,
    render_professional_report_html,
)
from Agent.orchestration.report.simplified_report import (
    _dedupe_heritage_notes,
    _rag_heritage_notes,
    _smart_excerpt,
    build_report_days,
    build_report_meta,
    build_trip_facts,
    parse_commentary,
)
from shared.fact_policy import (
    UNVERIFIED_INHERITORS_PLACEHOLDER,
    UNVERIFIED_NUMBER_PLACEHOLDER,
)


def _sections():
    return parse_commentary(
        "## 总览\n概述\n### 第 1 天\n当日解说\n## 住宿\n住宿说明\n"
        "## 预算\n预算说明\n## 出发前清单\n- 证件\n## 出发前确认\n- 班次\n",
        required_days=1)


def _schedule_payload(basis="reference", service_date="2026-12-21"):
    return {
        "schema_version": 10, "requested_days": 1,
        "departure": {"place_id": "西安市", "name": "西安市"},
        "days": [{
            "day_index": 1, "plan_date": "2026-12-26",
            "items": [
                {"activity_id": "t1", "kind": "transport", "title": "西安 → 榆林（铁路）",
                 "mode": "rail", "origin": {"place_id": "西安", "name": "西安"},
                 "destination": {"place_id": "榆林", "name": "榆林"},
                 "start_time": "08:00", "duration_minutes": 280,
                 "schedule": {"service": "D180", "origin": "西安", "destination": "榆林",
                              "departure_time": "08:00", "arrival_time": "12:40",
                              "basis": basis, "service_date": service_date,
                              "record_id": "page1"},
                 "observation_ids": ["page1"], "route_record_id": None,
                 "provenance": {"source": "model"}},
                {"activity_id": "l1", "kind": "lodging", "title": "入住榆林市区",
                 "place": {"place_id": "榆林市区", "name": "榆林市区"},
                 "start_time": "16:40", "duration_minutes": 30,
                 "provenance": {"source": "model"}},
            ],
        }],
    }


def _page_record():
    return {
        "record_id": "page1", "tool_name": "fetch_webpage",
        "query": {"url": "https://trains.example.test/xian-yulin"},
        "result": {"url": "https://trains.example.test/xian-yulin",
                   "text": "西安-榆林单程 2026-12-21 共19车次 08:00西安4时40分D180 "
                           "12:40榆林 09:02西安4时41分C196 13:43榆林"},
    }


def test_schedule_reference_renders_structured_times_and_basis_not_route_estimate():
    payload = _schedule_payload()
    records = [_page_record()]
    facts = build_trip_facts(payload, records)
    days = build_report_days(payload, records, facts=facts)
    entry = days[0]["items"][0]
    assert entry["time"] == "08:00" and entry["end_time"] == "12:40"
    assert entry["time_label"] == "建议"
    assert "参考班次 D180" in entry["route"]
    assert "2026-12-21" in entry["route"] and "非出行日" in entry["route"]
    assert entry["schedule"]["basis"] == "reference"
    assert facts["route"]["status"] == "advisory_only"
    assert facts["route"]["scheduled_count"] == 1
    assert facts["route"]["schedule_issues"] == []
    meta = build_report_meta(payload, {}, facts=facts)
    assert "班次时刻来自查证资料" in meta
    html = render_professional_report_html(
        days, _sections(), title="榆林两日", meta=meta, assessment="complete",
        facts=facts)
    assert "08:00–12:40" in html and "16:08" not in html
    assert "参考班次 D180" in html
    assert "未纳入路线里程/耗时统计" in html


def test_schedule_target_date_requires_record_text_to_show_target_date():
    payload = _schedule_payload(basis="target_date", service_date="2026-12-26")
    facts = build_trip_facts(payload, [_page_record()])
    kinds = [row["kind"] for row in facts["route"]["schedule_issues"]]
    assert "schedule_date_not_in_evidence" in kinds
    days = build_report_days(payload, [_page_record()], facts=facts)
    entry = days[0]["items"][0]
    # 证据不足以证明目标日班次：不能当作已适用时刻渲染，且明确警示。
    assert entry["schedule"] is None
    assert entry["end_time"] == ""
    assert "未在依据资料中出现" in entry["warning"]
    assert "班次证据与行程日期或来源不符" in entry["route"]


def test_schedule_target_date_must_equal_plan_date():
    payload = _schedule_payload(basis="target_date", service_date="2026-12-21")
    facts = build_trip_facts(payload, [_page_record()])
    kinds = [row["kind"] for row in facts["route"]["schedule_issues"]]
    assert "schedule_date_mismatch" in kinds


def test_schedule_evidence_must_contain_service_and_times():
    payload = _schedule_payload(service_date="2026-12-26")
    payload["days"][0]["items"][0]["schedule"]["service"] = "D999"
    facts = build_trip_facts(payload, [_page_record()])
    kinds = [row["kind"] for row in facts["route"]["schedule_issues"]]
    assert "schedule_evidence_unmatched" in kinds


def test_heritage_notes_dedupe_after_trailing_ellipsis_and_small_prefix():
    notes = [
        {"label": "艺术与技艺特色",
         "text": "陕北剪纸以古朴稚拙为特色。一、阳剪为主：线条粗犷有力。"
                 "二、抓髻娃娃：生命崇拜符号。三、一纸成型。四、彩贴剪纸：多层叠加…"},
        {"label": "基本内容与特征",
         "text": "陕北剪纸以古朴稚拙为特色。一、阳剪为主：线条粗犷有力。"
                 "二、抓髻娃娃：生命崇拜符号。三、一纸成型。四、彩贴剪纸：多层…"},
    ]
    kept = _dedupe_heritage_notes(notes)
    assert len(kept) == 1 and kept[0]["label"] == "艺术与技艺特色"
    assert "彩贴剪纸：多层叠加" in kept[0]["text"]


def test_excerpt_strips_truncated_tail_and_never_ends_at_list_ordinal():
    raw = ("陕北信天游历史悠久，源远流长，在黄土高原传唱。1930年代开始搜集整理。"
           "2008年经国务院批准列入第二批国家级非")
    assert _smart_excerpt(raw, 170).endswith("。")
    assert "列入第二批国家级非" not in _smart_excerpt(raw, 170)
    long_list = "1. 名录保护：列入国家级名录。" + "2. 法治保障：条例施行。" * 8 + \
                "3. 传承人认定：名单很长。" + "4. 大型活动：持续举办。" * 6
    cut = _smart_excerpt(long_list, 120)
    assert not cut.endswith("3.…")
    assert not re_ordinal_tail(cut)


def re_ordinal_tail(text):
    import re
    return bool(re.search(r"\d+\.\s*…$", text))


def test_report_note_placeholder_display_is_natural_not_bracket_text():
    facts = {"heritage": [{
        "name": "陕北信天游", "category": "传统音乐", "level": "国家级",
        "batch": "国家级第二批（2008年）", "region": "榆林市",
        "notes": [
            {"label": "保护与传承",
             "text": "名录保护：2008年列入第二批国家级名录("
                     + UNVERIFIED_NUMBER_PLACEHOLDER + ")，申报地区榆林、延安。"},
            {"label": "历史渊源",
             "text": "传承谱系：" + UNVERIFIED_INHERITORS_PLACEHOLDER + "。"},
        ],
    }]}
    html = _naturalize_placeholders("".join(n["text"] for n in facts["heritage"][0]["notes"]))
    assert UNVERIFIED_NUMBER_PLACEHOLDER not in html
    assert "项目编号待官方名录核实" in html
    assert "代表性传承人名单待官方核实" in html
    # 模型正文若复述占位，也统一转成自然表达。
    sections = parse_commentary(
        "## 总览\n资料显示" + UNVERIFIED_NUMBER_PLACEHOLDER + "。\n### 第 1 天\n解说\n"
        "## 住宿\n住宿\n## 预算\n预算\n## 出发前清单\n- 证件\n## 出发前确认\n- 班次\n",
        required_days=1)
    rendered = render_professional_report_html(
        [{"day": 1, "date": "2026-12-26", "items": [], "inactive_items": []}],
        sections, title="标题", meta="", assessment="complete", facts={})
    assert UNVERIFIED_NUMBER_PLACEHOLDER not in rendered
    assert "项目编号待官方名录核实" in rendered


def test_open_hours_with_monday_closed_does_not_mark_sunday_closed():
    payload = {
        "schema_version": 10, "requested_days": 1, "departure": {"name": "西安市"},
        "days": [{"day_index": 1, "plan_date": "2026-12-27", "items": [{
            "activity_id": "h1", "kind": "heritage", "title": "陕北信天游（陕北民歌博物馆）",
            "place": {"place_id": "p1", "name": "陕北民歌博物馆"},
            "start_time": "09:00", "duration_minutes": 90,
            "heritage_id": "h1", "observation_ids": ["rg1"],
            "provenance": {"source": "model"}}]}],
    }
    records = [{
        "record_id": "rg1", "tool_name": "amap_maps_search_detail",
        "result": {"name": "陕北民歌博物馆",
                   "open_time": "周二至周日 09:00-17:00（16:30 停止入馆），周一闭馆，法定节假日除外。"},
    }]
    days = build_report_days(payload, records)
    entry = days[0]["items"][0]
    assert entry["schedule_state"] == "performance_unconfirmed"
    assert "演出场次未确认" in entry["schedule_note"]
    assert "可能闭馆" not in entry["schedule_note"]


def test_cover_destination_ignores_heritage_project_region():
    facts = {
        "places": {
            "陕北民歌博物馆": {"admin_region": "陕西省榆林市"},
            "榆林市非物质文化遗产展示馆": {"admin_region": "陕西省榆林市"},
        },
        "heritage": [
            {"name": "陕北信天游", "region": "榆林市"},
            {"name": "陕西剪纸", "region": "延安市"},
        ],
    }
    assert _destination_label(facts, {"departure_location": {"value": "西安市"}}) == "榆林"


def test_day_title_does_not_promote_optional_item_over_arrival_and_lodging():
    payload = {
        "schema_version": 10, "requested_days": 1,
        "departure": {"place_id": "西安市", "name": "西安市"},
        "days": [{"day_index": 1, "plan_date": "2026-12-26", "items": [
            {"activity_id": "t1", "kind": "transport", "title": "西安 → 榆林（公共交通）",
             "mode": "public_transit", "origin": {"place_id": "西安", "name": "西安"},
             "destination": {"place_id": "榆林", "name": "榆林"},
             "start_time": "08:00", "duration_minutes": 280,
             "provenance": {"source": "model"}},
            {"activity_id": "l1", "kind": "lodging", "title": "入住榆林市区，放行李休息",
             "place": {"place_id": "榆林市区", "name": "榆林市区"}, "start_time": "16:40",
             "duration_minutes": 30, "provenance": {"source": "model"}},
            {"activity_id": "d1", "kind": "dining", "title": "榆林市区晚餐",
             "place": {"place_id": "榆林市区", "name": "榆林市区"}, "start_time": "18:00",
             "duration_minutes": 60, "provenance": {"source": "model"}},
            {"activity_id": "o1", "kind": "optional", "title": "老城区晚间轻松散步",
             "place": {"place_id": "榆林老城区", "name": "榆林老城区"},
             "provenance": {"source": "model"}},
        ]}],
    }
    days = build_report_days(payload, [])
    assert days[0]["display_title"].startswith("抵达榆林 · 入住")
    assert "老城区晚间轻松散步" not in days[0]["display_title"]


def test_prepare_priority_does_not_include_unrelated_charter_copy():
    sections = _sections()
    days = [{"day": 1, "date": "2026-12-26", "items": [{
        "kind": "transport", "mode": "public_transit", "title": "西安 → 榆林"}],
        "inactive_items": []}]
    html = render_professional_report_html(
        days, sections, title="标题", meta="", assessment="complete")
    assert "包车或接送" not in html
    assert "往返车票/班次" in html


def test_save_tool_receipt_does_not_expose_report_version():
    from Agent.tools.report_preparation import build_simplified_report_tool

    class Service:
        def save_simplified(self, **kwargs):
            return {"saved": True, "report_version": 2, "operation_id": "op",
                    "assessment": "complete", "content_url": "/x",
                    "template_version": "v", "generator": "g", "trip_facts": {"a": 1}}

    resolver = lambda: SimpleNamespace(deps=SimpleNamespace(report_service=Service()))
    tool = build_simplified_report_tool(resolver)
    result = asyncio.run(tool.func(
        "op", "标题", "正文", actor_user_id="u", thread_id="t", run_id="r",
        execution_context={"_run_execution_token": "tok"}, is_cancelled=lambda: False))
    assert result["saved"] is True
    assert "report_version" not in result and "trip_facts" not in result
    assert "template_version" not in result and "generator" not in result
    assert "operation_id" in result and "content_url" in result


def test_route_evidence_purpose_distinguishes_regional_estimate_and_local_transfer():
    from Agent.domain.research.usability import record_evidence_text, route_evidence_purpose

    def route(precisions, mode="public_transport"):
        return {
            "tool_name": "lookup_travel_route",
            "query": {"origin": "西安", "destination": "榆林", "transport_mode": mode},
            "result": {"result": {
                "capability": {"state": "available"}, "duration_minutes": 488,
                "endpoints": {
                    "origin": {"name": "西安", "precision": precisions[0]},
                    "destination": {"name": "榆林", "precision": precisions[1]},
                },
            }},
        }

    assert route_evidence_purpose(route(["region", "region"])) == "regional_transit_estimate"
    assert route_evidence_purpose(route(["exact", "approximate"])) == "local_transfer_estimate"
    assert route_evidence_purpose(route(["exact", "region"])) == "regional_transit_estimate"
    assert route_evidence_purpose(route(["exact", "exact"], "self_driving")) == "driving_estimate"
    assert route_evidence_purpose({"tool_name": "lookup_travel_transit"}) == "not_applicable"
    page = {"result": {"text": "2026-12-21 08:00 D180 12:40 榆林",
                       "queried_at": "2026-12-19T00:00:00Z",
                       "note": "外部资料"}}
    assert "D180" in record_evidence_text(page)
    assert "queried_at" not in record_evidence_text(page)


def test_hands_on_experience_state_is_distinct_from_closed_or_performance():
    payload = {
        "schema_version": 10, "requested_days": 1, "departure": {"name": "西安市"},
        "days": [{"day_index": 1, "plan_date": "2026-12-26", "items": [{
            "activity_id": "o1", "kind": "poi", "title": "剪纸工坊亲手体验",
            "place": {"place_id": "p1", "name": "剪纸工坊"},
            "start_time": "10:00", "duration_minutes": 60,
            "provenance": {"source": "model"}}]}],
    }
    days = build_report_days(payload, [])
    entry = days[0]["items"][0]
    assert entry["schedule_state"] == "hands_on_unconfirmed"
    assert "亲手体验/工坊是否开放" in entry["schedule_note"]
    assert "可能闭馆" not in entry["schedule_note"]
    assert "演出场次未确认" not in entry["schedule_note"]
    assert entry["time_label"] == "建议"


def test_executable_report_missing_core_requirements_returns_actionable_guidance():
    from Agent.domain.plan_artifacts.report_operation import ReportGoal
    from Agent.infrastructure.persistence.report_store import MySqlReportStore
    from Agent.runtime import HarnessRuntimeError
    from Agent.tools.report_preparation import report_task_descriptor

    try:
        MySqlReportStore(None).begin(
            actor="u", thread_id="t", plan_id="p", request_key="k",
            source_revision_id="rev", requirements_version=1,
            expected_latest_report_id=None,
            goal=ReportGoal(purpose="executable", source_message_id="msg"),
            run_id="r", execution_token="tok")
    except HarnessRuntimeError as error:
        details = error.error.details or {}
        assert details.get("kind") == "report_core_requirements_required"
        next_step = str(details.get("next_step") or "")
        assert "core_requirements" in next_step
        assert "purpose=draft" in next_step
        assert "include_heritage" in next_step and "date" in next_step
    else:  # pragma: no cover - 空核心目标必须被拒绝
        raise AssertionError("executable 空 core_requirements 应被拒绝")

    description = report_task_descriptor().description
    assert "purpose=executable" in description and "不可为空" in description
    assert "不要反复原样提交空列表" in description


def test_date_in_evidence_respects_digit_and_year_boundaries():
    from Agent.domain.itinerary.route_timing import date_in_evidence

    assert date_in_evidence("2026-12-21 首班车 D180", "2026-12-21")
    assert date_in_evidence("出行日 2026年12月26日", "2026-12-26")
    assert date_in_evidence("12月26日 出发", "2026-12-26")
    assert not date_in_evidence("2026-11-20", "2026-01-02")
    assert not date_in_evidence("2026-12-26", "2026-12-02")
    assert not date_in_evidence("2026-10-15", "2026-10-01")
    assert not date_in_evidence("2025-12-26", "2026-12-26")
    assert not date_in_evidence("2025年12月26日", "2026-12-26")


def test_periodic_closed_weekdays_handles_listed_days_without_cross_sentence_leak():
    from Agent.orchestration.report.simplified_report import _closed_evidence

    assert _closed_evidence("某某博物馆周一、周二闭馆。", "2026-12-21",
                            "某某博物馆", "博物馆")
    assert _closed_evidence("某某博物馆周一、周二闭馆。", "2026-12-22",
                            "某某博物馆", "博物馆")
    assert not _closed_evidence("某某博物馆周二至周日开放，周一闭馆。", "2026-12-27",
                                "某某博物馆", "博物馆")
    assert not _closed_evidence("某某博物馆周二至周日开放（周一闭馆）。", "2026-12-27",
                                "某某博物馆", "博物馆")
    assert _closed_evidence("某某博物馆周二至周日开放（周一闭馆）。", "2026-12-21",
                            "某某博物馆", "博物馆")
    assert not _closed_evidence("某某博物馆周二至周日 09:00-17:00（周一闭馆）。",
                                "2026-12-27", "某某博物馆", "博物馆")
    assert _closed_evidence("某某博物馆周一至周三闭馆。", "2026-12-22",
                            "某某博物馆", "博物馆")
    assert not _closed_evidence("某某博物馆周一至周三闭馆。", "2026-12-24",
                                "某某博物馆", "博物馆")
    assert not _closed_evidence("某某博物馆每周一（法定节假日除外）闭馆。",
                                "2026-12-22", "某某博物馆", "博物馆")
    assert _closed_evidence("某某博物馆每周一（法定节假日除外）闭馆。",
                            "2026-12-21", "某某博物馆", "博物馆")
    assert _closed_evidence("某某博物馆周一（上午）至周三闭馆。", "2026-12-22",
                            "某某博物馆", "博物馆")
    assert not _closed_evidence("某某博物馆周一（上午）至周三闭馆。", "2026-12-24",
                                "某某博物馆", "博物馆")


def test_day_title_keeps_optional_experience_above_dining():
    from Agent.domain.itinerary.activity_plan import Day, day_display_title

    day = Day.model_validate_json(json.dumps({
        "day_index": 1, "plan_date": "2026-12-26", "theme": "旧主题",
        "items": [
            {"activity_id": "d1", "kind": "dining", "title": "午餐",
             "provenance": {"source": "model"}},
            {"activity_id": "o1", "kind": "optional", "title": "老城晚间散步",
             "provenance": {"source": "model"}},
        ]}, ensure_ascii=False))
    assert day_display_title(day) == "老城晚间散步"


def test_prepare_priority_omits_lodging_when_itinerary_has_no_lodging():
    sections = _sections()
    days = [{"day": 1, "date": "2026-12-26", "items": [{
        "kind": "transport", "mode": "public_transit", "title": "西安 → 榆林"}],
        "inactive_items": []}]
    html = render_professional_report_html(
        days, sections, title="标题", meta="", assessment="complete")
    priority = html.split('class="prepare-priority">', 1)[1].split("</p>", 1)[0]
    assert "往返车票/班次" in priority
    assert "住宿" not in priority


def test_invalid_schedule_on_public_transit_is_fail_closed_without_end_time():
    from Agent.domain.itinerary.activity_plan import ActivityPlan
    from Agent.orchestration.report.simplified_report import assess_report

    payload = _schedule_payload(basis="target_date", service_date="2026-12-26")
    payload["days"][0]["items"][0]["mode"] = "public_transit"
    records = [_page_record()]
    facts = build_trip_facts(payload, records)
    days = build_report_days(payload, records, facts=facts)
    entry = days[0]["items"][0]
    assert entry["schedule"] is None
    assert entry["end_time"] == ""
    assert entry["time_label"] == "建议"
    plan = ActivityPlan.from_payload(payload)
    assessment, details = assess_report(plan, days, goal=None, facts=facts)
    assert assessment == "needs_decision"
    assert details["reason"] == "schedule_evidence_invalid"


def test_legacy_schedule_without_endpoints_still_loads_for_history_reads():
    from Agent.domain.itinerary.activity_plan import ActivityPlan

    legacy = _schedule_payload()
    schedule = legacy["days"][0]["items"][0]["schedule"]
    schedule.pop("origin")
    schedule.pop("destination")
    plan = ActivityPlan.from_payload(legacy)
    item = plan.days[0].items[0]
    assert item.schedule is not None
    assert item.schedule.origin == "西安"
    assert item.schedule.destination == "榆林"


def test_schedule_stop_aliases_and_same_city_station_tokens_are_distinct():
    from Agent.domain.itinerary.activity_plan import _schedule_stop_compatible

    assert _schedule_stop_compatible("西安市", "西安站")
    assert _schedule_stop_compatible("西安北客站", "西安北站")
    assert _schedule_stop_compatible("西安咸阳国际机场", "咸阳机场")
    assert _schedule_stop_compatible("榆林榆阳机场", "榆林机场")
    assert not _schedule_stop_compatible("西安站", "西安北站")
    assert not _schedule_stop_compatible("西安老街", "西安站")

    payload = _schedule_payload()
    item = payload["days"][0]["items"][0]
    item["schedule"].update({"origin": "西安站", "destination": "榆林站"})
    record = {"record_id": "page1", "tool_name": "fetch_webpage",
              "result": {"text": "D180 08:00 西安北站 12:40 榆林站 2026-12-21"}}
    facts = build_trip_facts(payload, [record])
    kinds = [row["kind"] for row in facts["route"]["schedule_issues"]]
    assert "schedule_evidence_unmatched" in kinds

    bare = {"record_id": "page1", "tool_name": "fetch_webpage",
            "result": {"text": "D180 08:00 西安 12:40 榆林 2026-12-21"}}
    bare_facts = build_trip_facts(payload, [bare])
    assert bare_facts["route"]["schedule_issues"] == []
