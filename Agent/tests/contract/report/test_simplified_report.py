# -*- coding: utf-8 -*-
"""简化融合版报告核心的契约测试。"""
from __future__ import annotations

import json

import pytest

from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.plan_artifacts.report_operation import CoreRequirement, ReportGoal
from Agent.orchestration.report.professional_report import (
    PROFESSIONAL_REPORT_SCRIPT,
    PROFESSIONAL_TEMPLATE_PATH,
    PROFESSIONAL_TEMPLATE_VERSION,
    professional_report_script_csp_source,
    render_professional_report_html,
)
from Agent.orchestration.report.simplified_report import (
    assess_report, build_report_days, build_trip_facts, parse_commentary,
)


def _payload(*, requested_days=1, heritage=True, start="14:00", duration=30):
    return {
        "schema_version": 10,
        "requested_days": requested_days,
        "departure": {"place_id": "西安市", "name": "西安市"},
        "days": [{
            "day_index": 1, "plan_date": "2026-11-04", "theme": "手作",
            "items": [{
                "activity_id": "a1",
                "kind": "heritage" if heritage else "poi",
                "title": "年画体验",
                "start_time": start, "duration_minutes": duration,
                "place": {"name": "社火博物馆", "place_id": "p1"},
                "provenance": {"source": "model"},
                "heritage_id": "h1" if heritage else None,
                "observation_ids": [], "route_record_id": None,
                "origin": None, "destination": None, "mode": None,
            }],
        }],
    }


def _records():
    return [{
        "record_id": "r1", "source": "amap_maps_search_detail",
        "result": {"name": "社火博物馆",
                   "open_time": "08:30-12:00 14:00-18:00"},
    }]


def _goal(*, kind="return", day_index=None):
    return ReportGoal(purpose="executable", source_message_id="msg-u",
                      core_requirements=(CoreRequirement(
                          statement="核心要求", kind=kind, day_index=day_index),))


def test_conflict_marks_needs_decision_and_keeps_frozen_time():
    payload = _payload(start="13:00", duration=75)
    plan = ActivityPlan.from_payload(payload)
    days = build_report_days(payload, _records())
    assert days[0]["items"][0]["time"] == "13:00"
    assert "开放时间冲突" in days[0]["items"][0]["warning"]
    assessment, details = assess_report(plan, days)
    assert assessment == "needs_decision"
    assert details["reason"] == "frozen_itinerary_conflict"


def test_auxiliary_unknown_does_not_downgrade_complete():
    payload = _payload(start="14:00", duration=30)
    plan = ActivityPlan.from_payload(payload)
    days = build_report_days(payload, _records())
    assert assess_report(plan, days)[0] == "complete"


def test_missing_requested_day_is_partial():
    payload = _payload(requested_days=2, start="14:00", duration=30)
    plan = ActivityPlan.from_payload(payload)
    days = build_report_days(payload, _records())
    assert assess_report(plan, days)[0] == "partial"


def test_core_return_and_heritage_are_enforced():
    payload = _payload(start="14:00", duration=30)
    plan = ActivityPlan.from_payload(payload)
    days = build_report_days(payload, _records())
    assert assess_report(plan, days, _goal(kind="return", day_index=2))[0] == "needs_decision"
    assert assess_report(plan, days, _goal(kind="include_heritage"))[0] == "complete"
    payload_no_heritage = _payload(start="14:00", duration=30, heritage=False)
    plan_no_heritage = ActivityPlan.from_payload(payload_no_heritage)
    assert assess_report(plan_no_heritage,
                         build_report_days(payload_no_heritage, _records()),
                         _goal(kind="include_heritage"))[0] == "needs_decision"


def test_core_visit_and_date_are_enforced_by_day():
    payload = _payload(start="14:00", duration=30)
    plan = ActivityPlan.from_payload(payload)
    days = build_report_days(payload, _records())
    # visit：指定日须有可参观活动（heritage/poi），缺日或无参观项 → 待确认
    assert assess_report(plan, days, _goal(kind="visit", day_index=1))[0] == "complete"
    assessment, details = assess_report(plan, days, _goal(kind="visit", day_index=2))
    assert assessment == "needs_decision" and details["reason"] == "core_visit_unmet"
    # date：指定日须存在于行程
    assert assess_report(plan, days, _goal(kind="date", day_index=1))[0] == "complete"
    assessment, details = assess_report(plan, days, _goal(kind="date", day_index=2))
    assert assessment == "needs_decision" and details["reason"] == "core_date_unmet"


def test_parse_commentary_requires_overview_and_all_days():
    with pytest.raises(ValueError, match="总览"):
        parse_commentary("### 第 1 天\n内容", required_days=1)
    with pytest.raises(ValueError, match="第 2 天"):
        parse_commentary("## 总览\n概述\n### 第 1 天\n内容", required_days=2)
    sections = parse_commentary(
        "## 总览\n概述\n### 第 1 天\n第一天\n## 住宿与预算\n预算\n"
        "## 出发前清单\n清单\n## 出发前确认\n出发前确认", required_days=1)
    assert sections.overview == "概述"
    assert sections.day_notes[1] == "第一天"
    assert sections.budget == "预算"
    assert sections.uncertain == "出发前确认"


def test_commentary_subheadings_keep_their_section_and_day_boundaries():
    sections = parse_commentary(
        "## 总览\n### 旅行思路\n概述\n"
        "### 第 1 天\n#### 上午\n参观画展\n#### 下午\n休息\n"
        "### 第 2 天\n#### 上午\n返程\n"
        "## 实用信息\n### 场馆接待\n开放规则\n"
        "## 预算\n### 餐饮分配\n简餐\n", required_days=2)
    assert "旅行思路" in sections.overview and "概述" in sections.overview
    assert sections.day_notes[1] == "#### 上午\n参观画展\n#### 下午\n休息"
    assert sections.day_notes[2] == "#### 上午\n返程"
    assert "场馆接待" in sections.practical and "开放规则" in sections.practical
    assert "餐饮分配" in sections.budget and "简餐" in sections.budget
    assert "返程" not in sections.day_notes[1]


def test_render_escapes_model_html_and_fills_template():
    payload = _payload(start="14:00", duration=30)
    days = build_report_days(payload, _records())
    sections = parse_commentary(
        "## 总览\n<script>alert(1)</script>概述\n### 第 1 天\n内容",
        required_days=1)
    html = render_professional_report_html(days, sections, title="<b>标题</b>",
                                           meta="副标题", assessment="complete")
    assert "<script>alert" not in html
    assert "&lt;script&gt;" in html
    assert "{{" not in html
    assert "已保存" in html
    assert 'class="day"' in html


def test_performance_opening_hours_are_not_presented_as_showtime():
    payload = _payload(start="14:00", duration=120, heritage=False)
    item = payload["days"][0]["items"][0]
    item["kind"] = "heritage"
    item["heritage_id"] = "h1"
    item["title"] = "易俗大剧院看秦腔演出"
    item["place"] = {"name": "易俗大剧院", "place_id": "p2"}
    records = [{
        "record_id": "r1", "run_id": "run-provider-1",
        "source": "amap_maps_search_detail",
        "result": {"name": "易俗大剧院", "open_time": "10:30-23:00"},
    }]
    days = build_report_days(payload, records)
    shown = days[0]["items"][0]
    assert shown["warning"] == ""
    assert shown["time_label"] == "建议"
    assert "演出场次未确认" in shown["schedule_note"]
    assert "营业时间" in shown["schedule_note"]
    sections = parse_commentary("## 总览\n概述\n### 第 1 天\n内容", required_days=1)
    html = render_professional_report_html(days, sections, title="标题", meta="", assessment="complete")
    assert "建议 14:00–16:00" in html
    assert "演出场次未确认" in html


def test_performance_with_explicit_schedule_is_not_downgraded():
    payload = _payload(start="14:00", duration=120, heritage=False)
    item = payload["days"][0]["items"][0]
    item["kind"] = "heritage"
    item["heritage_id"] = "h1"
    item["title"] = "易俗大剧院看秦腔演出"
    item["place"] = {"name": "易俗大剧院", "place_id": "p2"}
    records = [{
        "record_id": "r1", "run_id": "run-provider-1",
        "source": "internet_search",
        "result": {"name": "易俗大剧院", "content": "11 月 4 日演出场次 14:00 开演"},
    }]
    days = build_report_days(payload, records)
    assert days[0]["items"][0]["time_label"] == ""
    assert days[0]["items"][0]["schedule_note"] == ""


def test_generic_schedule_mention_is_still_a_suggestion():
    payload = _payload(start="14:00", duration=120, heritage=False)
    item = payload["days"][0]["items"][0]
    item["kind"] = "heritage"
    item["heritage_id"] = "h1"
    item["title"] = "易俗大剧院看秦腔演出"
    item["place"] = {"name": "易俗大剧院", "place_id": "p2"}
    records = [{
        "record_id": "r1", "run_id": "run-provider-1",
        "source": "internet_search",
        "result": {"name": "易俗大剧院", "content": "近期有演出，具体场次以现场为准"},
    }]
    days = build_report_days(payload, records)
    assert days[0]["items"][0]["time_label"] == "建议"
    assert "演出场次未确认" in days[0]["items"][0]["schedule_note"]


def test_schedule_for_a_different_date_is_still_a_suggestion():
    payload = _payload(start="14:00", duration=120, heritage=False)
    item = payload["days"][0]["items"][0]
    item["kind"] = "heritage"
    item["heritage_id"] = "h1"
    item["title"] = "易俗大剧院看秦腔演出"
    item["place"] = {"name": "易俗大剧院", "place_id": "p2"}
    records = [{
        "record_id": "r1", "run_id": "run-provider-1",
        "source": "internet_search",
        "result": {"name": "易俗大剧院", "content": "11 月 5 日演出场次 14:00 开演"},
    }]
    days = build_report_days(payload, records)
    assert days[0]["items"][0]["time_label"] == "建议"
    assert "演出场次未确认" in days[0]["items"][0]["schedule_note"]


def test_opening_range_on_the_same_date_is_not_a_showtime():
    payload = _payload(start="14:00", duration=120, heritage=False)
    item = payload["days"][0]["items"][0]
    item["kind"] = "heritage"
    item["heritage_id"] = "h1"
    item["title"] = "易俗大剧院看秦腔演出"
    item["place"] = {"name": "易俗大剧院", "place_id": "p2"}
    records = [{
        "record_id": "r1", "run_id": "run-provider-1",
        "source": "internet_search",
        "result": {"name": "易俗大剧院", "content": "11 月 4 日开放 10:30-23:00"},
    }]
    days = build_report_days(payload, records)
    assert days[0]["items"][0]["time_label"] == "建议"
    assert "演出场次未确认" in days[0]["items"][0]["schedule_note"]


def test_optional_performance_without_showtime_moves_to_alternatives():
    payload = _payload(start="14:00", duration=120, heritage=False)
    item = payload["days"][0]["items"][0]
    item["kind"] = "optional"
    item["title"] = "陕西省戏曲研究院剧场看秦腔"
    item["place"] = {"name": "陕西省戏曲研究院剧场", "place_id": "p3"}
    records = [{
        "record_id": "r1", "run_id": "run-provider-1",
        "source": "amap_maps_search_detail",
        "result": {"name": "陕西省戏曲研究院剧场", "open_time": "09:00-22:00"},
    }]
    days = build_report_days(payload, records)
    assert days[0]["items"] == []
    assert days[0]["inactive_items"][0]["time_label"] == "建议"
    assert "演出场次未确认" in days[0]["inactive_items"][0]["schedule_note"]


def test_dining_branch_named_after_venue_is_not_a_performance_suggestion():
    payload = _payload(start="14:45", duration=60, heritage=False)
    item = payload["days"][0]["items"][0]
    item["kind"] = "dining"
    item["title"] = "午餐：白云章·饺子馆（易俗社店）"
    item["place"] = {"name": "白云章·饺子馆(易俗社店)", "place_id": "p2"}
    records = [{
        "record_id": "r1", "run_id": "run-provider-1",
        "source": "amap_maps_search_detail",
        "result": {"name": "白云章·饺子馆(易俗社店)", "open_time": "10:30-21:30"},
    }]
    days = build_report_days(payload, records)
    assert days[0]["items"][0]["time_label"] == ""
    assert days[0]["items"][0]["schedule_note"] == ""


def test_museum_with_listening_wording_is_not_treated_as_performance():
    payload = _payload(start="14:00", duration=120, heritage=False)
    item = payload["days"][0]["items"][0]
    item["title"] = "中国秦腔艺术博物馆：先看懂秦腔再听戏"
    item["place"] = {"name": "中国秦腔艺术博物馆", "place_id": "p4"}
    records = [{
        "record_id": "r1", "run_id": "run-provider-1",
        "source": "amap_maps_search_detail",
        "result": {"name": "中国秦腔艺术博物馆", "open_time": "10:00-18:00"},
    }]
    days = build_report_days(payload, records)
    assert days[0]["items"][0]["time_label"] == "建议"
    # 展馆里“听戏”叙述不是演出场次：给展陈提示，不冒充演出排期。
    assert "场馆以展陈为主" in days[0]["items"][0]["schedule_note"]
    assert "演出场次未确认" not in days[0]["items"][0]["schedule_note"]


@pytest.mark.parametrize("subject", ["腰鼓", "民歌", "秧歌", "说书"])
def test_exhibition_wording_with_performance_keyword_is_not_showtime_note(subject):
    from Agent.orchestration.report.simplified_report import build_report_days
    payload = _payload(start="09:30", duration=90, heritage=False)
    item = payload["days"][0]["items"][0]
    item["title"] = f"安塞区文化文物馆（{subject}展陈）"
    item["place"] = {"name": "安塞区文化文物馆", "place_id": "p5"}
    days = build_report_days(payload, [])
    entry = days[0]["items"][0]
    assert "场馆以展陈为主" in entry["schedule_note"]
    assert "演出场次未确认" not in entry["schedule_note"]
    assert entry["time_label"] == "建议"
    # 同样是场馆名称，明确写“表演/演出”时不能被展陈豁免吞掉场次提示。
    item["title"] = f"安塞区文化文物馆（{subject}表演）"
    days = build_report_days(payload, [])
    entry = days[0]["items"][0]
    assert "场次未确认" in entry["schedule_note"]
    assert entry["time_label"] == "建议"


@pytest.mark.parametrize("text,expected", [
    ("甲剧场11月4日营业时间14:00–18:00，晚间有演出", "performance_unconfirmed"),
    ("甲剧场11月4日19:00开演", "performance_unconfirmed"),
    ("甲剧场11月4日休息室开放，11月5日14:00开演", "performance_unconfirmed"),
    ("乙剧场11月4日停演", "performance_unconfirmed"),
    ("甲剧场11月3日停演", "performance_unconfirmed"),
    ("甲剧场11月4日14:00开演，须提前预约", "reservation_required"),
    ("甲剧场11月4日14:00开演，已售罄", "booking_restricted"),
    ("甲剧场11月4日14:00开演。需提前预约。", "reservation_required"),
    ("乙剧场11月4日14:00观看演出", "performance_unconfirmed"),
    ("甲剧场11月4日14:00开演，无需预约", ""),
    ("甲剧场11月4日14:00开演。乙剧场11月4日停演", ""),
])
def test_session_must_match_place_day_clock_and_booking(text, expected):
    payload = _payload()
    item = payload["days"][0]["items"][0]
    item.update(title="观看演出", place={"name": "甲剧场", "place_id": "p"})
    records = [{"record_id": "r", "source": "fetch_webpage",
                "result": {"result": {"text": text}}}]
    days = build_report_days(payload, records)
    entry = days[0]["items"][0]
    assert entry["schedule_state"] == expected
    assert entry["time_label"] == ("建议" if expected else "")
    if expected in {"booking_restricted", "reservation_required"}:
        assert assess_report(ActivityPlan.from_payload(payload), days)[0] == (
            "needs_decision" if expected == "booking_restricted" else "partial")


@pytest.mark.parametrize("title", ["只看展", "看展陈", "年画体验"])
def test_dated_venue_closure_requires_review_regardless_of_activity(title):
    from Agent.orchestration.report.report_readiness import predict_report_readiness
    from Agent.orchestration.report.simplified_report import supplementary_conflicts

    payload = _payload(heritage=False)
    item = payload["days"][0]["items"][0]
    item.update(title=title, place={"place_id": "p1", "name": "西府年画园"})
    page = {"record_id": "notice", "tool_name": "fetch_webpage",
            "result": {"text": "参观公告。西府年画园于2026年11月04日全天闭馆。"}}
    days = build_report_days(payload, [page])
    assert "闭馆" in days[0]["items"][0]["opening_warning"]
    assert assess_report(ActivityPlan.from_payload(payload), days)[0] == "needs_decision"
    assert predict_report_readiness(payload, [page])["readiness"] == "needs_decision"
    assert len(supplementary_conflicts(payload, [], [page])) == 1
    assert not supplementary_conflicts(payload, [page], [page])


@pytest.mark.parametrize("text", [
    "西府年画园2026年11月5日闭馆。", "西府年画园分馆2026年11月4日闭馆。",
    "西府年画园2026年11月4日不闭馆。", "西府年画园2026年11月4日停止演出。",
    "西府年画园2026年11月4日东厅暂停开放。", "西府年画园2026年11月4日闭馆？",
    "西府年画园2026年11月4日。其他场馆闭馆。",
])
def test_plain_visit_does_not_inherit_unrelated_closures(text):
    payload = _payload(heritage=False)
    payload["days"][0]["items"][0].update(
        title="只看展", place={"place_id": "p1", "name": "西府年画园"})
    page = {"record_id": "notice", "tool_name": "fetch_webpage", "result": {"text": text}}
    days = build_report_days(payload, [page])
    assert not days[0]["items"][0]["opening_warning"]
    assert assess_report(ActivityPlan.from_payload(payload), days)[0] == "complete"


@pytest.mark.parametrize("source, fields", [
    ("internet_search", {}), ("fetch_webpage", {"truncated": True}),
    ("fetch_webpage", {"place_id": "other"}),
])
def test_closure_cannot_be_inferred_from_a_lead_or_mismatched_page(source, fields):
    payload = _payload(heritage=False)
    payload["days"][0]["items"][0].update(
        title="参观", place={"place_id": "p1", "name": "西府年画园"})
    page = {"record_id": "r", "source": source,
            "result": {"text": "2026-11-04西府年画园闭馆。", **fields}}
    assert not build_report_days(payload, [page])[0]["items"][0]["opening_warning"]


def test_closure_on_optional_visit_does_not_block_the_required_visit():
    payload = _payload(heritage=False)
    items = payload["days"][0]["items"]
    items[0].update(title="散步", place={"place_id": "park", "name": "公园"})
    items.append(dict(items[0], activity_id="backup", kind="optional", title="参观",
                      start_time="15:00", place={"place_id": "p1", "name": "西府年画园"}))
    page = {"record_id": "r", "source": "fetch_webpage",
            "result": {"text": "2026-11-04西府年画园闭馆。"}}
    days = build_report_days(payload, [page])
    assert not days[0]["items"][0]["opening_warning"]
    assert "可跳过" in days[0]["inactive_items"][0]["opening_warning"]
    assert assess_report(ActivityPlan.from_payload(payload), days)[0] != "needs_decision"


def test_participation_is_distinct_from_exhibition_and_project_background():
    payload = _payload()
    item = payload["days"][0]["items"][0]
    item["title"] = "亲手制作年画"
    text = "社火博物馆11月4日14:00体验课"
    record = {"record_id": "r", "source": "fetch_webpage", "result": {"text": text}}
    for source, expected in [("fetch_webpage", "workshop_listed"),
                             ("lookup_travel_location", "hands_on_unconfirmed"),
                             ("knowledge_search", "hands_on_unconfirmed")]:
        days = build_report_days(payload, [{**record, "source": source}])
        entry = days[0]["items"][0]
        assert entry["schedule_state"] == expected and entry["time_label"] == "建议"
        assert assess_report(ActivityPlan.from_payload(payload), days)[0] == "partial"


def test_performance_schedule_kind_distinguishes_evidence_states():
    from Agent.orchestration.report.simplified_report import (
        _performance_schedule_kind, _performance_schedule_state,
    )
    date = "2026-12-20"
    exhibition = {"kind": "heritage", "title": "安塞民间艺术馆：民间艺术展陈",
                  "place": {"name": "安塞民间艺术馆"}}
    show = {"kind": "heritage", "title": "易俗大剧院看秦腔演出",
            "place": {"name": "易俗大剧院"}}

    kind, confirmed = _performance_schedule_kind(exhibition, {}, date)
    assert (kind, confirmed) == ("exhibition_only", False)
    note, _ = _performance_schedule_state(exhibition, {}, date)
    assert "场馆以展陈为主" in note
    assert "演出场次未确认" not in note

    opening = {"r1": {"result": {"name": "易俗大剧院", "open_time": "10:30-23:00"}}}
    kind, confirmed = _performance_schedule_kind(show, opening, date)
    assert (kind, confirmed) == ("performance_unconfirmed", False)

    specific = {"r1": {"result": {"name": "易俗大剧院",
                                  "content": "12 月 20 日演出场次 14:00 开演"}}}
    kind, confirmed = _performance_schedule_kind(show, specific, date)
    assert (kind, confirmed) == ("", True)

    stopped = {"r1": {"result": {"name": "易俗大剧院",
                                 "content": "12 月 20 日易俗大剧院停演"}}}
    kind, confirmed = _performance_schedule_kind(show, stopped, date)
    assert (kind, confirmed) == ("closed_or_stopped", False)
    note, _ = _performance_schedule_state(show, stopped, date)
    assert "可能闭馆或无演出" in note
    assert "可考虑同城其他展陈或活动作为备选" in note

    # 闭馆措辞与日期/场馆不同段时不得据此判定停演。
    unrelated = {"r1": {"result": {"content": "12 月 20 日正常开放。附近停车场暂停使用。"}}}
    assert _performance_schedule_kind(show, unrelated, date)[0] == "performance_unconfirmed"

    # 周期性闭馆说明只有与计划日期星期匹配才算当天停业。
    weekly = {"r1": {"result": {"content": "陕西历史博物馆每周一闭馆（法定节假日除外）。"}}}
    museum = {"kind": "heritage", "title": "陕西历史博物馆",
              "place": {"name": "陕西历史博物馆"}}
    assert _performance_schedule_kind(museum, weekly, "2026-12-22")[0] == "exhibition_only"
    assert _performance_schedule_kind(museum, weekly, "2026-12-21")[0] == "closed_or_stopped"

    reservation = {"r1": {"result": {"content": "12 月 20 日演出安排，需预约"}}}
    note, _ = _performance_schedule_state(show, reservation, date)
    assert "预约方式待确认" in note

    # 无证据不得编造：非演出/展陈活动保持无 note。
    kind, confirmed = _performance_schedule_kind(
        {"kind": "rest", "title": "休息"}, {}, date)
    assert (kind, confirmed) == ("", False)


def test_report_issue_counts_includes_opening_and_supplementary_conflicts():
    from Agent.domain.itinerary.activity_plan import ActivityPlan
    from Agent.orchestration.report.report_delivery import _report_issue_counts
    payload = _payload(start="09:30", duration=90, heritage=False)
    plan = ActivityPlan.from_payload(payload)
    item_id = payload["days"][0]["items"][0]["activity_id"]
    days = [{
        "day": 1,
        "items": [{
            "activity_id": item_id, "kind": "poi",
            "opening_warning": "预计到达时场馆已闭馆",
        }],
        "inactive_items": [],
    }]
    counts = _report_issue_counts(
        plan, {"_place_scope": {}, "route": {}}, days,
        [{"day": 1, "activity_id": item_id, "message": "补充研究冲突"}])
    assert counts["pending_count"] >= 2


def test_save_simplified_does_not_report_success_when_publish_is_superseded():
    from types import SimpleNamespace

    from Agent.core.contracts import ErrorCode
    from Agent.orchestration.report.report_delivery import ReportDeliveryService
    from Agent.runtime import HarnessRuntimeError

    payload = _payload(start="14:00", duration=30)
    goal = _goal(kind="include_heritage").model_dump(mode="json")
    operation = {
        "operation_id": "op-1", "thread_id": "t-1", "plan_id": "p-1",
        "source_revision_id": "rev-1", "requirements_version": 1,
        "goal_state": "formed", "status": "open", "run_id": "run-1",
        "execution_token": "tok", "owner_user_id": "u-1", "goal": goal,
        "requirements_snapshot": {"requirements": {}},
    }
    published = []

    class _Ops:
        def get(self, operation_id, actor):
            return operation

        def publish(self, **kwargs):
            published.append(kwargs)
            return {"status": "superseded", "reason_code": "source_changed"}

    persistence = SimpleNamespace(
        report_store=_Ops(),
        plan_store=SimpleNamespace(get_revision=lambda revision_id, actor: SimpleNamespace(payload=payload)),
        research_store=SimpleNamespace(list_for_thread=lambda **kwargs: []),
        artifact_store=SimpleNamespace(), event_store=SimpleNamespace())
    service = ReportDeliveryService(persistence)
    content = "## 总览\n概述\n### 第 1 天\n内容"
    with pytest.raises(HarnessRuntimeError) as error:
        service.save_simplified(
            operation_id="op-1", actor="u-1", thread_id="t-1", run_id="run-1",
            execution_token="tok", title="标题", content=content,
            is_cancelled=lambda: False)
    assert error.value.error.code is ErrorCode.PLAN_REVISION_CONFLICT
    assert "报告未保存" in str(error.value)
    assert len(published) == 1


def test_save_simplified_rejects_empty_content_before_publish():
    from types import SimpleNamespace

    from Agent.core.contracts import ErrorCode
    from Agent.orchestration.report.report_delivery import ReportDeliveryService
    from Agent.runtime import HarnessRuntimeError

    published = []

    class _Ops:
        def get(self, operation_id, actor):
            return {"operation_id": "op-1", "thread_id": "t-1", "status": "open",
                    "goal_state": "formed", "run_id": "run-1",
                    "execution_token": "tok"}

        def publish(self, **kwargs):
            published.append(kwargs)
            return {"status": "saved"}

    service = ReportDeliveryService(SimpleNamespace(report_store=_Ops()))
    with pytest.raises(HarnessRuntimeError) as error:
        service.save_simplified(
            operation_id="op-1", actor="u-1", thread_id="t-1", run_id="run-1",
            execution_token="tok", title="标题", content="   ",
            is_cancelled=lambda: False)
    assert error.value.error.code is ErrorCode.VALIDATION_ERROR
    assert published == []


def test_report_guard_is_receipt_driven_not_user_text_based():
    """报告前置条件只看本 Run 真实失败回执的目标覆盖，不再从用户措辞猜意图。"""
    from Agent.core.contracts import ErrorCode
    from Agent.orchestration.report.report_delivery import ensure_no_unresolved_edits
    from Agent.runtime import HarnessRuntimeError

    # 部分成功（一个目标失败未被覆盖）→ 拒绝
    partial = {
        "edit_attempts": 2, "edit_successes": 1, "edit_failures": 1,
        "write_status": "ok",
        "unresolved_edit_failures": [
            {"tool": "update_activity", "targets": ["activity:a2"],
             "error": "活动引用不存在"}],
    }
    with pytest.raises(HarnessRuntimeError) as error:
        ensure_no_unresolved_edits(partial)
    assert error.value.error.code is ErrorCode.VALIDATION_ERROR
    assert error.value.error.details["kind"] == "report_unresolved_edits"
    assert error.value.error.details["failed_targets"] == ["activity:a2"]

    # 全部失败 → 拒绝
    failed = {"write_status": "failed", "unresolved_edit_failures": [
        {"tool": "replace_itinerary_days", "targets": ["day:2"], "error": "校验失败"}]}
    with pytest.raises(HarnessRuntimeError):
        ensure_no_unresolved_edits(failed)

    # 无关编辑成功但有未解决失败 → 仍拒绝（不能凭任意一次成功编辑放行）
    unrelated = {"write_status": "ok", "unresolved_edit_failures": [
        {"tool": "update_activity", "targets": ["activity:a2"], "error": "x"}]}
    with pytest.raises(HarnessRuntimeError):
        ensure_no_unresolved_edits(unrelated)

    # 无未解决失败 → 放行（含 Ask 恢复后 state 里保留的成功回执）
    ensure_no_unresolved_edits({"write_status": "ok", "edit_attempts": 1,
                                "edit_successes": 1})
    ensure_no_unresolved_edits({})


def test_optional_opening_conflict_moves_to_alternatives_not_timeline():
    payload = _payload(start="13:00", duration=75, heritage=False)
    payload["days"][0]["items"][0]["kind"] = "optional"
    plan = ActivityPlan.from_payload(payload)
    days = build_report_days(payload, _records())
    assert days[0]["items"] == []
    inactive = days[0]["inactive_items"]
    assert len(inactive) == 1
    assert inactive[0]["optional"] is True
    assert "可选项目" in inactive[0]["warning"]
    sections = parse_commentary("## 总览\n概述\n### 第 1 天\n内容", required_days=1)
    html = render_professional_report_html(days, sections, title="标题", meta="", assessment="complete")
    assert "备选建议" in html
    assert "不排入正式时间线" in html
    assert "不执行" not in html
    assessment, details = assess_report(plan, days)
    assert assessment == "complete"
    assert details["optional_conflicts"]
    assert details["reason"] == "core_requirements_satisfied"


def test_unstructured_other_core_requirement_is_advisory_not_blocking():
    payload = _payload(start="14:00", duration=30)
    plan = ActivityPlan.from_payload(payload)
    days = build_report_days(payload, _records())
    goal = ReportGoal(purpose="draft", source_message_id="msg-u",
                      core_requirements=(CoreRequirement(
                          statement="4 人同行、住宿从简", kind="other"),))
    assessment, details = assess_report(plan, days, goal)
    assert assessment == "complete"
    assert details["advisories"] == ["4 人同行、住宿从简"]


def _trip_payload(*, reverse_day4=False, lodging=False):
    pairs = [("咸阳市", "宝鸡市凤翔区"), ("宝鸡市凤翔区", "宝鸡市陈仓区"),
             ("宝鸡市陈仓区", "宝鸡市陇县"), ("宝鸡市陇县", "宝鸡市陈仓区"),
             ("宝鸡市陈仓区", "咸阳市")]
    distances = [100, 50, 50, 50, 100]
    days, records = [], []
    for index, (origin, destination) in enumerate(pairs, 1):
        route_id = "r3" if reverse_day4 and index == 4 else f"r{index}"
        items = [{
            "activity_id": f"a{index}", "kind": "transport",
            "title": f"{origin}→{destination}", "provenance": {"source": "model"},
            "start_time": "09:00",
            "duration_minutes": 60 if index in (1, 5) else 30,
            "origin": {"name": origin, "place_id": origin},
            "destination": {"name": destination, "place_id": destination},
            "mode": "driving", "route_record_id": route_id,
            "observation_ids": [route_id], "place": None, "heritage_id": None,
        }]
        if lodging and index <= 4:
            items.append({
                "activity_id": f"l{index}", "kind": "lodging", "title": "住宿",
                "provenance": {"source": "model"}, "start_time": "20:00",
                "place": {"name": destination, "place_id": destination},
                "observation_ids": [], "route_record_id": None, "heritage_id": None,
            })
        days.append({"day_index": index, "plan_date": f"2026-11-0{index}", "items": items})
        records.append({
            "record_id": f"r{index}", "run_id": "run-provider-1",
            "provider_verified": True,
            "source": "lookup_travel_route",
            "query": {"origin": origin, "destination": destination,
                      "transport_mode": "self_driving"},
            "result": {"result": {"capability": {"state": "available"},
                                  "distance_km": distances[index - 1],
                                  "duration_minutes": 60 if index in (1, 5) else 30,
                                  "transport_mode": "self_driving",
                                  "information_status": "estimated"}},
        })
    return {"schema_version": 10, "requested_days": 5,
            "departure": {"name": "咸阳市", "place_id": "咸阳市"},
            "days": days}, records


def _complete_area_lodging(payload: dict) -> dict:
    """给多日测试行程补齐每晚区域住宿（沿用当日终点，不制造位置链冲突）。"""
    for day in payload["days"][:-1]:
        transports = [item for item in day["items"] if item.get("kind") == "transport"]
        destination = (transports[-1].get("destination") if transports else None) \
            or {"name": "住宿区域", "place_id": "lodging-area"}
        day["items"].append({
            "activity_id": f"l{day['day_index']}", "kind": "lodging",
            "title": "住宿区域", "provenance": {"source": "model"},
            "place": {"name": destination["name"], "place_id": destination["place_id"]},
        })
    return payload


def test_trip_facts_distinguishes_estimated_nights_and_unconfirmed_lodging():
    from Agent.orchestration.report.simplified_report import build_trip_facts, build_report_meta
    payload, records = _trip_payload()
    facts = build_trip_facts(payload, records)
    assert facts["nights"] == {"value": 4, "status": "estimated_from_return"}
    assert facts["lodging"]["status"] == "unconfirmed"
    assert facts["lodging"]["by_city"] == []
    assert facts["route"]["status"] == "complete"
    assert facts["route"]["verified_total_km"] == 350.0
    meta = build_report_meta(payload, {}, facts)
    assert "预计 4 晚" in meta
    assert "路线估算（全程交通段）" in meta
    assert "5 段有里程，合计约 350 公里" in meta
    assert "5 段有耗时，合计约 210 分钟" in meta


def test_trip_facts_excludes_reversed_route_from_verified_total():
    from Agent.orchestration.report.simplified_report import build_trip_facts, build_report_meta
    payload, records = _trip_payload(reverse_day4=True)
    facts = build_trip_facts(payload, records)
    assert facts["route"]["status"] == "partial"
    assert facts["route"]["verified_total_km"] == 300.0
    assert facts["route"]["unverified"][0]["reason"] == "route_record_direction_mismatch"
    meta = build_report_meta(payload, {}, facts)
    assert "已获取地图路线 4 段" in meta and "1 段待核实" in meta
    assert "4 段有里程，约 300 公里" in meta
    assert "路线约 350 公里" not in meta


def _partial_route_payload_and_records():
    def transport(activity_id, title, start, duration, origin, destination, mode, route_id):
        return {
            "activity_id": activity_id, "kind": "transport", "title": title,
            "start_time": start, "duration_minutes": duration,
            "origin": {"name": origin, "place_id": origin},
            "destination": {"name": destination, "place_id": destination},
            "mode": mode, "route_record_id": route_id,
            "observation_ids": [route_id], "provenance": {"source": "model"},
        }
    payload = {
        "schema_version": 10, "requested_days": 2,
        "departure": {"name": "西安北站", "place_id": "西安北站"},
        "days": [
            {"day_index": 1, "plan_date": "2026-12-20", "items": [
                transport("t1", "高铁：西安北站 → 延安站", "08:00", 220,
                          "西安北站", "延安站", "rail", "rail1"),
                transport("t2", "公交：延安站 → 金延安", "13:00", 76,
                          "延安站", "金延安", "public_transit", "pt1"),
            ]},
            {"day_index": 2, "plan_date": "2026-12-21", "items": [
                transport("t3", "打车：金延安 → 安塞大舞台", "09:00", 40,
                          "金延安", "安塞大舞台", "driving", "dr1"),
                transport("t4", "打车：安塞大舞台 → 延安曲艺馆", "13:30", 42,
                          "安塞大舞台", "延安曲艺馆", "driving", "dr2"),
                transport("t5", "公交：延安曲艺馆 → 延安站", "16:30", 63,
                          "延安曲艺馆", "延安站", "public_transit", "pt2"),
                transport("t6", "高铁：延安站 → 西安北站", "18:00", 276,
                          "延安站", "西安北站", "rail", "rail2"),
            ]},
        ],
    }
    def record(record_id, mode, duration, distance, origin, destination):
        return {
            "record_id": record_id, "source": "lookup_travel_route",
            "run_id": "run-provider-1", "provider_verified": True,
            "query": {"origin": origin, "destination": destination,
                      "transport_mode": mode},
            "result": {"result": {
                "distance_km": distance, "duration_minutes": duration,
                "capability": {"state": "available", "provider": "amap"},
                "information_status": "estimated",
                "endpoints": {"origin": {"precision": "exact"},
                              "destination": {"precision": "exact"}},
            }},
        }
    records = [
        record("rail1", "public_transport", 219, None, "西安北站", "延安站"),
        record("pt1", "public_transport", 76, None, "延安站", "金延安"),
        record("dr1", "self_driving", 40, 29.353, "金延安", "安塞大舞台"),
        record("dr2", "self_driving", 42, 35.171, "安塞大舞台", "延安曲艺馆"),
        record("pt2", "public_transport", 63, None, "延安曲艺馆", "延安站"),
        record("rail2", "public_transport", 276, None, "延安站", "西安北站"),
    ]
    return payload, records


def _route_coverage_payload_and_records():
    """1 段缺记录 + 1 段有记录但缺测量 + 1 段铁路（只进 advisory）。"""
    def t(activity_id, title, start, origin, destination, mode, route_id):
        return {
            "activity_id": activity_id, "kind": "transport", "title": title,
            "start_time": start, "duration_minutes": 30,
            "origin": {"name": origin, "place_id": origin},
            "destination": {"name": destination, "place_id": destination},
            "mode": mode, "route_record_id": route_id,
            "observation_ids": [route_id] if route_id else [],
            "provenance": {"source": "model"},
        }
    payload = {
        "schema_version": 10, "requested_days": 1,
        "departure": {"name": "西安", "place_id": "西安"},
        "days": [{"day_index": 1, "plan_date": "2026-12-20", "items": [
            t("t1", "公交：西安 → 华阴", "09:00", "西安", "华阴", "public_transit", None),
            t("t2", "打车：华阴 → 华山", "10:00", "华阴", "华山", "driving", "r2"),
            t("t3", "高铁：华山 → 西安北", "18:00", "华山", "西安北", "rail", "rail1"),
        ]}],
    }
    records = [{
        "record_id": "r2", "source": "lookup_travel_route",
        "run_id": "run-provider-1", "provider_verified": True,
        "query": {"origin": "华阴", "destination": "华山",
                  "transport_mode": "self_driving"},
        "result": {"result": {
            "distance_km": None, "duration_minutes": None,
            "capability": {"state": "available", "provider": "amap"},
            "endpoints": {"origin": {"precision": "exact"},
                          "destination": {"precision": "exact"}},
        }},
    }]
    return payload, records


def test_workbench_and_report_share_route_unmeasured_count():
    from types import SimpleNamespace

    from Agent.domain.itinerary.activity_plan import ActivityPlan
    from Agent.domain.itinerary.working_plan import working_view
    from Agent.orchestration.report.professional_report import _route_summary
    from Agent.orchestration.report.report_delivery import _report_issue_counts
    from Agent.orchestration.report.report_readiness import predict_report_readiness
    from Agent.orchestration.report.simplified_report import route_coverage_summary

    payload, records = _route_coverage_payload_and_records()
    facts = build_trip_facts(payload, records)
    coverage = route_coverage_summary(facts)
    assert coverage["route_unmeasured_count"] == 2
    assert coverage["route_record_missing_count"] == 1
    assert coverage["route_measurement_missing_count"] == 1
    assert coverage["rail_advisory_count"] == 1
    assert coverage["advisory_count"] == 1

    prediction = predict_report_readiness(payload, records)
    assert prediction["route_coverage"]["route_unmeasured_count"] == 2

    summary = _route_summary(facts)
    assert "2 段路线未测量（1 段缺路线记录，1 段有记录但缺有效测量）" in summary
    assert "铁路 1 段以 12306 为准，未纳入统计" in summary
    assert "路线待核实" not in summary

    days = build_report_days(payload, records, facts=facts)
    report_counts = _report_issue_counts(
        ActivityPlan.from_payload(payload), facts, days)
    assert report_counts["route_unmeasured_count"] == 2

    draft = SimpleNamespace(
        draft_id="d", version=1, manual_preferences=[], favorite_preferences=[],
        requirements=SimpleNamespace(
            entries={}, deferred=frozenset(),
            value_of=lambda key: "西安" if key == "departure_location" else None))
    plan = SimpleNamespace(plan_id="p1", latest_report_id=None)
    revision = SimpleNamespace(revision_id="rev-route", payload=payload)
    view = working_view(draft, plan, revision, ActivityPlan.from_payload(payload),
                        report_prediction=prediction)
    workbench_count = view["delivery"]["issue_counts"]["route_unmeasured_count"]
    assert workbench_count == report_counts["route_unmeasured_count"] == 2
    route_findings = [item for item in view["findings"]
                      if item["code"] == "route_unmeasured"]
    assert len(route_findings) == 2
    assert len({item["activity_id"] for item in route_findings}) == 2
    assert all("第 1 天" in item["message"] for item in route_findings)
    # 铁路只进 advisory，不计入未测量。
    assert not any(item.get("activity_id") == "t3" for item in route_findings)


def test_route_stats_never_present_partial_segments_as_full_total():
    from Agent.orchestration.report.professional_report import render_professional_report_html
    from Agent.orchestration.report.simplified_report import (
        build_report_days, build_report_meta, build_trip_facts,
    )
    payload, records = _partial_route_payload_and_records()
    facts = build_trip_facts(payload, records)
    route = facts["route"]
    assert route["status"] == "complete"
    assert route["transport_count"] == 6
    assert route["verified_count"] == 4
    assert route["distance_count"] == 2 and route["duration_count"] == 4
    assert route["verified_total_km"] == 64.5
    # 铁路 219/276 不纳入耗时合计（否则会变成 716 分钟）。
    assert route["verified_total_minutes"] == 221.0
    assert route["advisory_count"] == 2 and route["rail_advisory_count"] == 2
    meta = build_report_meta(payload, {}, facts)
    assert "2 段有里程，合计约 64.5 公里" in meta
    assert "4 段有耗时，合计约 221 分钟" in meta
    assert "非全程合计" in meta
    assert "铁路 2 段以 12306 为准" in meta
    assert "716" not in meta and "路线约 64 公里" not in meta
    days = build_report_days(payload, records, facts=facts)
    sections = parse_commentary(
        "## 总览\n概述\n### 第 1 天\n内容\n### 第 2 天\n内容", required_days=2)
    html = render_professional_report_html(
        days, sections, title="标题", meta=meta, assessment="complete",
        purpose="draft", facts=facts)
    assert "地图路线估算 4 段" in html
    assert "2 段有里程，合计约 64.5 公里" in html
    assert "4 段有耗时，合计约 221 分钟" in html
    assert "不代表全程合计" in html
    assert "另有 2 段未纳入统计（铁路 2 段以 12306 为准）" in html
    assert "716" not in html and "路线约 64 公里" not in html
    rail_routes = [item["route"] for day in days for item in day["items"]
                   if item.get("mode") == "rail"]
    assert rail_routes and all("12306" in text for text in rail_routes)
    assert all("219" not in text and "276" not in text for text in rail_routes)
    assert "意向预览 · 内容已保存" in html
    assert "完整攻略" not in html and "最终攻略" not in html


def test_mixed_provenance_route_uses_measured_totals_and_discloses_sources():
    from Agent.orchestration.report.professional_report import render_professional_report_html
    from Agent.orchestration.report.report_task_policy import _trip_facts_text
    from Agent.orchestration.report.simplified_report import (
        build_report_days, build_report_meta, build_trip_facts,
    )
    payload, records = _partial_route_payload_and_records()
    for record in records:
        if record["record_id"] == "dr2":
            record["provider_verified"] = False
    facts = build_trip_facts(payload, records)
    route = facts["route"]
    assert route["status"] == "mixed_provenance"
    assert route["verified_count"] == 4 and route["provider_verified_count"] == 3
    assert route["unknown_count"] == 1
    assert route["distance_count"] == 2 and route["verified_total_km"] == 64.5
    meta = build_report_meta(payload, {}, facts)
    assert "已测量 4 段（地图服务 3 段，来源未核实 1 段）" in meta
    assert "2 段有里程，约 64.5 公里" in meta
    assert "29.4" not in meta
    days = build_report_days(payload, records, facts=facts)
    sections = parse_commentary(
        "## 总览\n概述\n### 第 1 天\n内容\n### 第 2 天\n内容", required_days=2)
    html = render_professional_report_html(
        days, sections, title="标题", meta=meta, assessment="partial",
        purpose="draft", facts=facts)
    assert "已测量 4 段（地图服务 3 段，来源未核实 1 段）" in html
    assert "2 段有里程，合计约 64.5 公里" in html
    assert "合计约 29.4" not in html
    policy_text = _trip_facts_text(facts)
    assert "已测量 4 段（地图服务 3 段，来源未核实 1 段）" in policy_text
    assert "64.5 公里" in policy_text and "29.4" not in policy_text


def test_rail_duration_does_not_render_estimated_end_time():
    from Agent.orchestration.report.simplified_report import build_report_days, build_trip_facts
    payload, records = _partial_route_payload_and_records()
    facts = build_trip_facts(payload, records)
    days = build_report_days(payload, records, facts=facts)
    rails = [item for day in days for item in day["items"] if item.get("mode") == "rail"]
    assert rails and all(item["end_time"] == "" for item in rails)
    assert all(item["time_label"] == "建议" for item in rails)
    assert [item["time"] for item in rails] == ["08:00", "18:00"]


def test_bound_route_duration_drives_end_time_and_conflict_assessment():
    from Agent.orchestration.report.simplified_report import (
        assess_report, build_report_days, build_trip_facts,
    )
    payload = {
        "schema_version": 10, "requested_days": 1,
        "departure": {"name": "西安", "place_id": "西安"},
        "days": [{
            "day_index": 1, "plan_date": "2026-12-21",
            "items": [
                {
                    "activity_id": "t1", "kind": "transport",
                    "title": "交通：甲 → 乙", "start_time": "15:45",
                    "duration_minutes": None,
                    "origin": {"name": "西安", "place_id": "西安"},
                    "destination": {"name": "华阴", "place_id": "华阴"},
                    "mode": "driving", "route_record_id": "r1",
                    "observation_ids": ["r1"], "provenance": {"source": "model"},
                },
                {
                    "activity_id": "d1", "kind": "dining", "title": "晚餐",
                    "start_time": "16:45", "duration_minutes": 40,
                    "place": {"name": "华阴", "place_id": "华阴"},
                    "provenance": {"source": "model"},
                },
            ],
        }],
    }
    records = [{
        "record_id": "r1", "run_id": "run-provider-1", "provider_verified": True,
        "source": "lookup_travel_route",
        "query": {"origin": "西安", "destination": "华阴",
                  "transport_mode": "self_driving"},
        "result": {"result": {
            "capability": {"state": "available", "provider": "amap"},
            "distance_km": 120, "duration_minutes": 65,
            "information_status": "estimated",
        }},
    }]
    facts = build_trip_facts(payload, records)
    issues = facts["route"]["route_time_conflicts"]
    assert facts["route"]["route_time_conflict_count"] == 1
    assert issues[0]["kind"] == "route_time_conflict"
    assert issues[0]["route_duration_minutes"] == 65
    assert issues[0]["estimated_arrival"] == "16:50"
    assert issues[0]["next_start"] == "16:45"
    days = build_report_days(payload, records, facts=facts)
    transport = days[0]["items"][0]
    assert transport["end_time"] == "16:50"
    assert "16:50" in transport["warning"] and "16:45" in transport["warning"]
    plan = ActivityPlan.from_payload(payload)
    assessment, details = assess_report(plan, days, facts=facts)
    assert assessment == "needs_decision"
    assert details["reason"] == "route_time_conflict"
    from Agent.orchestration.report.report_readiness import predict_report_readiness
    prediction = predict_report_readiness(payload, records)
    assert prediction["readiness"] == "needs_decision"
    assert prediction["reason"] == "route_time_conflict"
    assert prediction["route_time_conflicts"][0]["estimated_arrival"] == "16:50"

    # 后续活动移到路线到达时刻之后：同一路线证据不再构成冲突，结束时刻仍来自路线耗时。
    payload["days"][0]["items"][1]["start_time"] = "16:50"
    facts = build_trip_facts(payload, records)
    assert facts["route"]["route_time_conflicts"] == []
    days = build_report_days(payload, records, facts=facts)
    assert days[0]["items"][0]["end_time"] == "16:50"
    assert days[0]["items"][0]["warning"] == ""
    assert assess_report(ActivityPlan.from_payload(payload), days, facts=facts)[1]["reason"] != "route_time_conflict"


def test_route_duration_mismatch_with_activity_duration_is_reported():
    from Agent.orchestration.report.simplified_report import build_trip_facts
    payload, records = _partial_route_payload_and_records()
    # dr1 路线 40 分钟，把活动时长改成 20 分钟应被识别为不一致。
    day2 = payload["days"][1]["items"]
    day2[0]["duration_minutes"] = 20
    facts = build_trip_facts(payload, records)
    kinds = [row["kind"] for row in facts["route"]["route_time_conflicts"]]
    assert "route_duration_mismatch" in kinds


def test_route_arrival_at_or_past_midnight_is_overflow():
    from Agent.orchestration.report.simplified_report import build_trip_facts
    payload = {
        "schema_version": 10, "requested_days": 1,
        "departure": {"name": "西安", "place_id": "西安"},
        "days": [{
            "day_index": 1, "plan_date": "2026-12-20", "items": [{
                "activity_id": "t1", "kind": "transport", "title": "夜车",
                "start_time": "23:00", "duration_minutes": 60,
                "origin": {"name": "西安", "place_id": "西安"},
                "destination": {"name": "延安", "place_id": "延安"},
                "mode": "driving", "route_record_id": "r1",
                "observation_ids": ["r1"], "provenance": {"source": "model"},
            }],
        }],
    }
    records = [{
        "record_id": "r1", "source": "lookup_travel_route",
        "run_id": "run-provider-1", "provider_verified": True,
        "query": {"origin": "西安", "destination": "延安",
                  "transport_mode": "self_driving"},
        "result": {"result": {
            "capability": {"state": "available", "provider": "amap"},
            "distance_km": 300, "duration_minutes": 60,
            "information_status": "estimated",
            "endpoints": {"origin": {"precision": "exact"},
                          "destination": {"precision": "exact"}},
        }},
    }]
    facts = build_trip_facts(payload, records)
    kinds = [row["kind"] for row in facts["route"]["route_time_conflicts"]]
    assert "route_time_overflow" in kinds


def test_destination_label_excludes_departure_and_strips_ethnic_suffix():
    from Agent.orchestration.report.professional_report import _city_from_region, _destination_label
    assert _city_from_region("甘肃省临夏回族自治州") == "临夏"
    assert _city_from_region("吉林省延边朝鲜族自治州") == "延边"
    facts = {
        "departure": "西安",
        "places": {
            "a": {"admin_region": "陕西省西安市"},
            "b": {"admin_region": "陕西省延安市"},
        },
        "heritage": [],
    }
    assert _destination_label(facts, {}) == "延安"
    assert _destination_label({"places": {"a": {"admin_region": "甘肃省临夏回族自治州"}},
                              "heritage": []}, {}) == "临夏"


def test_report_title_normalizes_whitespace_without_rewriting_content():
    from Agent.orchestration.report.report_delivery import _clean_report_title
    assert _clean_report_title("  延安两日  ") == "延安两日"
    assert _clean_report_title("延安两日\n（意向预览）") == "延安两日（意向预览）"
    assert _clean_report_title("延安两日   行程") == "延安两日 行程"
    assert _clean_report_title("延安两日") == "延安两日"
    assert _clean_report_title("   ") == "旅行攻略"
    assert len(_clean_report_title("长" * 200)) == 120


def test_heritage_facts_merge_all_thread_records_and_prefer_full_result():
    from Agent.orchestration.report.professional_report import render_professional_report_html
    from Agent.orchestration.report.simplified_report import build_trip_facts
    payload = {
        "schema_version": 10, "requested_days": 1,
        "departure": {"name": "西安", "place_id": "西安"},
        "days": [{"day_index": 1, "plan_date": "2026-12-21", "items": [{
            "activity_id": "h1", "kind": "heritage", "title": "陕北说书",
            "start_time": "14:30", "duration_minutes": 90,
            "place": {"name": "延安曲艺馆", "place_id": "P1"},
            "heritage_id": "heritage-99", "observation_ids": ["region-rec"],
            "provenance": {"source": "model"},
        }]}],
    }
    clipped = "短摘要"
    records = [
        {"record_id": "region-rec", "source": "query_heritage_graph",
         "result": {"items": [{"heritage_id": "heritage-99", "name": "陕北说书",
                               "level": "国家级", "category": "曲艺", "region": "延安市"}]}},
        {"record_id": "detail-rec", "source": "query_heritage_graph",
         "result": {"items": [{"heritage_id": "heritage-99", "name": "陕北说书",
                               "features": clipped}],
                    "full_result": {"items": [{
                        "heritage_id": "heritage-99", "name": "陕北说书",
                        "level": "国家级", "batch": "第一批", "category": "曲艺",
                        "region": "陕西省延安市", "protection_unit": "延安市曲艺馆",
                        "history": "陕北说书是流行于陕北的说唱艺术，历史渊源悠久。",
                        "features": "表演以三弦伴奏、说唱结合为特色，节奏鲜明。",
                        "value": "具有重要的民间文化价值。",
                        "protection": "已列入国家级非遗名录并有保护传承措施。",
                        "inheritors": "有国家级代表性传承人。",
                    }]}}},
        {"record_id": "rag-rec", "source": "search_heritage_knowledge",
         "result": {"match_status": "matched", "evidence": [{
             "heritage_id": "heritage-99", "source_type": "vector",
             "provenance": {"title": "陕北说书"},
             "content": "《陕北说书》\n级别：国家级｜类别：曲艺｜地区：陕西省延安市｜批次：第一批\n【历史渊源】陕北说书流行于延安、榆林一带。",
         }]}},
    ]
    facts = build_trip_facts(payload, records)
    row = facts["heritage"][0]
    assert row["name"] == "陕北说书" and row["protection_unit"] == "延安市曲艺馆"
    assert row["batch"] == "第一批"
    labels = [note["label"] for note in row["notes"]]
    assert "项目简介" not in labels  # 没有简介字段时不编造
    assert "历史渊源" in labels and "艺术与技艺特色" in labels
    assert "文化价值" in labels and "保护与传承" in labels
    inheritors = next(note for note in row["notes"]
                      if note["label"] == "代表性传承人")
    assert "有国家级代表性传承人" in inheritors["text"]
    assert "短摘要" not in [note["text"] for note in row["notes"]]
    assert len(row["notes"]) <= 6
    assert "knowledge_graph" in row["source"] and "rag_evidence" in row["source"]
    days = build_report_days(payload, records, facts=facts)
    sections = parse_commentary("## 总览\n概述\n### 第 1 天\n内容", required_days=1)
    html = render_professional_report_html(
        days, sections, title="标题", meta="", assessment="complete",
        purpose="draft", facts=facts)
    for snippet in ("陕北说书是流行于陕北的说唱艺术", "表演以三弦伴奏"):
        assert any(snippet in note["text"] for note in row["notes"])
    assert "heritage-caveat" not in html


def test_heritage_facts_include_projects_mentioned_in_poi_activities():
    from Agent.orchestration.report.simplified_report import build_trip_facts
    payload = {
        "schema_version": 10, "requested_days": 1,
        "departure": {"name": "西安", "place_id": "西安"},
        "days": [{"day_index": 1, "plan_date": "2026-12-21", "items": [{
            "activity_id": "p1", "kind": "poi", "title": "延安曲艺馆 · 陕北说书",
            "start_time": "14:30", "duration_minutes": 90,
            "place": {"name": "延安曲艺馆", "place_id": "P1"},
            "heritage_id": None, "observation_ids": [],
            "provenance": {"source": "model"},
        }]}],
    }
    records = [
        {"record_id": "g1", "source": "query_heritage_graph",
         "result": {"items": [{"heritage_id": "heritage-99", "name": "陕北说书",
                               "level": "国家级", "batch": "第一批",
                               "category": "曲艺", "region": "延安市",
                               "protection_unit": "延安市曲艺馆"}]}},
        {"record_id": "g2", "source": "query_heritage_graph",
         "result": {"items": [{"heritage_id": "heritage-1", "name": "安塞腰鼓",
                               "level": "国家级", "category": "传统舞蹈"}]}},
    ]
    facts = build_trip_facts(payload, records)
    assert [row["name"] for row in facts["heritage"]] == ["陕北说书"]
    assert facts["heritage"][0]["protection_unit"] == "延安市曲艺馆"


def test_heritage_facts_do_not_add_unmentioned_or_duplicate_projects():
    from Agent.orchestration.report.simplified_report import build_trip_facts
    payload = {
        "schema_version": 10, "requested_days": 1,
        "departure": {"name": "西安", "place_id": "西安"},
        "days": [{"day_index": 1, "plan_date": "2026-12-21", "items": [{
            "activity_id": "h1", "kind": "heritage", "title": "陕北说书体验",
            "start_time": "14:30", "duration_minutes": 90,
            "place": {"name": "延安曲艺馆", "place_id": "P1"},
            "heritage_id": "heritage-99", "observation_ids": ["g1"],
            "provenance": {"source": "model"},
        }]}],
    }
    records = [
        {"record_id": "g1", "source": "query_heritage_graph",
         "result": {"items": [{"heritage_id": "heritage-99", "name": "陕北说书",
                               "level": "国家级"}]}},
        {"record_id": "g2", "source": "query_heritage_graph",
         "result": {"items": [{"heritage_id": "heritage-1", "name": "安塞腰鼓",
                               "level": "国家级"}]}},
    ]
    facts = build_trip_facts(payload, records)
    assert [row["heritage_id"] for row in facts["heritage"]] == ["heritage-99"]


def test_test_like_run_id_does_not_bypass_provider_verification():
    from Agent.orchestration.report.simplified_report import (
        assess_report, build_report_days, build_report_meta, build_trip_facts,
    )
    payload, records = _trip_payload()
    for record in records:
        record["run_id"] = "seed"
        record.pop("provider_verified", None)
    plan = ActivityPlan.from_payload(payload)
    facts = build_trip_facts(payload, records)
    assert facts["route"]["status"] == "unverified_source"
    assert facts["route"]["provider_verified_count"] == 0
    assert "synthetic_count" not in facts["route"]
    meta = build_report_meta(payload, {}, facts)
    assert "路线来源未核实" in meta and "测试构造" not in meta
    assert "已验证" not in meta
    days = build_report_days(payload, records, facts=facts)
    assert "来源未核实" in days[0]["items"][0]["route"]
    assessment, details = assess_report(plan, days, facts=facts)
    assert assessment == "partial"
    assert details["reason"] == "route_facts_unverified_source"


def test_plain_run_id_without_execution_evidence_is_not_provider():
    from Agent.orchestration.report.simplified_report import build_trip_facts, build_report_meta
    payload, records = _trip_payload()
    for record in records:
        record["run_id"] = "6a1b2c3d-4e5f-4a6b-8c9d-0e1f2a3b4c5d"
        record.pop("provider_verified", None)
    facts = build_trip_facts(payload, records)
    assert facts["route"]["status"] == "unverified_source"
    assert facts["route"]["provider_verified_count"] == 0
    assert "路线来源未核实" in build_report_meta(payload, {}, facts)
    days = build_report_days(payload, records, facts=facts)
    assert "来源未核实" in days[0]["items"][0]["route"]


def test_execution_events_can_verify_research_provider_source():
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from Agent.core.contracts import EventType
    from Agent.orchestration.report.report_delivery import ReportDeliveryService

    base = datetime(2026, 11, 4, 8, 0, tzinfo=timezone.utc)

    def event(kind, payload, offset):
        return SimpleNamespace(type=kind, payload=payload, timestamp=base + timedelta(seconds=offset))

    service = ReportDeliveryService(SimpleNamespace(report_store=SimpleNamespace(),
        event_store=SimpleNamespace(list_events=lambda run_id: [
            event(EventType.TOOL_CALL, {"name": "lookup_travel_route"}, 0.005),
            event(EventType.TOOL_RESULT, {"name": "lookup_travel_route", "ok": True,
                                          "tool_call_id": "call-1"}, 0.010),
        ])))
    records = [
        {"run_id": "run-1", "source": "lookup_travel_route",
         "queried_at": base.isoformat()},
        {"run_id": "run-1", "source": "amap_maps_search_detail",
         "queried_at": base.isoformat()},
    ]
    from Agent.orchestration.report.report_readiness import verify_provider_records
    verify_provider_records(records, service.persistence.event_store)
    assert records[0]["provider_verified"] is True
    assert records[0]["provider_tool_call_id"] == "call-1"
    assert records[1]["provider_verified"] is False
    assert records[1]["provider_tool_call_id"] is None


def test_same_tool_records_pair_to_distinct_tool_call_ids():
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from Agent.core.contracts import EventType
    from Agent.orchestration.report.report_delivery import ReportDeliveryService

    base = datetime(2026, 11, 4, 8, 0, tzinfo=timezone.utc)

    def result(call_id, offset):
        return SimpleNamespace(
            type=EventType.TOOL_RESULT,
            payload={"name": "lookup_travel_route", "ok": True,
                     "tool_call_id": call_id},
            timestamp=base + timedelta(seconds=offset),
        )

    service = ReportDeliveryService(SimpleNamespace(report_store=SimpleNamespace(),
        event_store=SimpleNamespace(list_events=lambda run_id: [
            result("call-1", 0.003), result("call-2", 0.015),
        ])))
    records = [
        {"run_id": "run-1", "source": "lookup_travel_route",
         "queried_at": base.isoformat()},
        {"run_id": "run-1", "source": "lookup_travel_route",
         "queried_at": (base + timedelta(seconds=0.01)).isoformat()},
    ]
    from Agent.orchestration.report.report_readiness import verify_provider_records
    verify_provider_records(records, service.persistence.event_store)
    assert [row["provider_tool_call_id"] for row in records] == ["call-1", "call-2"]


def test_ambiguous_same_tool_events_are_not_claimed_as_verified():
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from Agent.core.contracts import EventType
    from Agent.orchestration.report.report_delivery import ReportDeliveryService

    base = datetime(2026, 11, 4, 8, 0, tzinfo=timezone.utc)
    event = SimpleNamespace(
        type=EventType.TOOL_RESULT,
        payload={"name": "lookup_travel_route", "ok": True, "tool_call_id": "call-x"},
        timestamp=base + timedelta(seconds=0.01),
    )
    service = ReportDeliveryService(SimpleNamespace(report_store=SimpleNamespace(),
        event_store=SimpleNamespace(list_events=lambda run_id: [event, event])))
    records = [{"run_id": "run-1", "source": "lookup_travel_route",
                "queried_at": base.isoformat()}]
    from Agent.orchestration.report.report_readiness import verify_provider_records
    verify_provider_records(records, service.persistence.event_store)
    assert records[0]["provider_verified"] is False
    assert records[0]["provider_tool_call_id"] is None


def test_trip_facts_confirms_lodging_only_from_explicit_lodging_activities():
    from Agent.orchestration.report.simplified_report import build_trip_facts
    payload, records = _trip_payload(lodging=True)
    facts = build_trip_facts(payload, records)
    assert facts["lodging"]["status"] == "confirmed"
    assert facts["lodging"]["confirmed_nights"] == 4
    assert facts["lodging"]["area_only"] is True
    assert {row["city"]: row["nights"] for row in facts["lodging"]["by_city"]} == {
        "宝鸡市凤翔区": 1, "宝鸡市陈仓区": 2, "宝鸡市陇县": 1}
    from Agent.orchestration.report.report_task_policy import _trip_facts_text
    facts_text = _trip_facts_text(facts)
    assert "住宿仅锁定区域与晚数" in facts_text
    assert "已确认酒店" in facts_text and "不要写成已确认酒店" in facts_text


def test_unplaced_lodging_is_partial_and_never_renders_unknown():
    from Agent.orchestration.report.professional_report import render_professional_report_html
    from Agent.orchestration.report.report_task_policy import _trip_facts_text
    from Agent.orchestration.report.simplified_report import build_trip_facts
    payload = {
        "schema_version": 10, "requested_days": 3,
        "departure": {"name": "西安", "place_id": "西安"},
        "days": [
            {"day_index": 1, "plan_date": "2026-12-17", "items": [{
                "activity_id": "t0", "kind": "transport", "title": "西安 → 渭南",
                "provenance": {"source": "model"},
                "origin": {"name": "西安", "place_id": "西安"},
                "destination": {"name": "渭南市华州区", "place_id": "渭南市华州区"},
                "mode": "rail",
            }, {
                "activity_id": "l1", "kind": "lodging", "title": "住宿（地点待核实）",
                "provenance": {"source": "model"}, "place": None,
            }]},
            {"day_index": 2, "plan_date": "2026-12-18", "items": [{
                "activity_id": "l2", "kind": "lodging", "title": "住宿（地点待核实）",
                "provenance": {"source": "model"}, "place": None,
            }]},
            {"day_index": 3, "plan_date": "2026-12-19", "items": [{
                "activity_id": "t1", "kind": "transport", "title": "渭南 → 西安",
                "provenance": {"source": "model"},
                "origin": {"name": "渭南市华州区", "place_id": "渭南市华州区"},
                "destination": {"name": "西安", "place_id": "西安"}, "mode": "rail",
            }]},
        ],
    }
    facts = build_trip_facts(payload, [])
    assert facts["nights"] == {"value": 2, "status": "estimated_from_return"}
    assert facts["lodging"]["status"] == "partial"
    assert facts["lodging"]["confirmed_nights"] == 0
    assert facts["lodging"]["unassigned_nights"] == 2
    assert facts["lodging"]["by_city"] == []
    days = build_report_days(payload, [], facts=facts)
    sections = parse_commentary(
        "## 总览\n概述\n### 第 1 天\n内容\n### 第 2 天\n内容\n### 第 3 天\n内容",
        required_days=3)
    html = render_professional_report_html(
        days, sections, title="标题", meta="", assessment="partial", facts=facts)
    assert "unknown" not in html.lower()
    assert "2 晚还没有确定住宿地点" in html
    facts_text = _trip_facts_text(facts)
    assert "unknown" not in facts_text.lower()
    assert "2 晚尚未确定地点" in facts_text


def test_budget_unspecified_is_not_rendered_as_approximate_amount():
    from Agent.orchestration.report.simplified_report import build_report_meta
    payload = _payload(start="14:00", duration=30)
    meta = build_report_meta(payload, {"budget_range": {"value": "暂不确定"}})
    assert "预算暂不确定" in meta and "暂不确定 左右" not in meta
    meta_fixed = build_report_meta(payload, {"budget_range": {"value": "3000 元以内"}})
    assert "预算 3000 元以内" in meta_fixed and "左右" not in meta_fixed
    meta_plain = build_report_meta(payload, {"budget_range": {"value": "3000 元"}})
    assert "预算 3000 元" in meta_plain and "左右" not in meta_plain


def test_core_schedule_gaps_make_report_partial_but_keep_preview_usable():
    payload = _payload(start=None, duration=30)
    payload["days"][0]["items"][0].pop("place")
    plan = ActivityPlan.from_payload(payload)
    days = build_report_days(payload, _records())
    shown = days[0]["items"][0]
    assert shown["time"] == "时间待补"
    assert shown["time_status"] == "missing"
    assert "缺少具体地点" in shown["warning"]
    # 时间缺失只由 time_status 与 readiness gaps 体现，warning 不再重复。
    assert "建议时间未定" not in shown["warning"]
    assert "时间未定" not in shown["warning"]
    assert plan.delivery_gaps()[0]["missing"] == ["place", "start_time"]
    assessment, details = assess_report(plan, days)
    assert assessment == "partial"
    assert details["reason"] == "core_arrangements_incomplete"
    assert details["gap_count"] == 1
    facts = build_trip_facts(payload, _records())
    assert facts["structure"]["gap_count"] == 1


def test_optional_candidate_without_place_does_not_downgrade_complete():
    payload = _payload(start="14:00", duration=30)
    payload["days"][0]["items"].append({
        "activity_id": "opt1", "kind": "optional", "title": "晚间演出（场次待核实）",
        "provenance": {"source": "model"},
    })
    plan = ActivityPlan.from_payload(payload)
    assert plan.delivery_gaps() == ()
    days = build_report_days(payload, _records())
    assessment, details = assess_report(plan, days)
    assert assessment == "complete"
    assert details["reason"] == "core_requirements_satisfied"


def test_area_lodging_is_not_rendered_as_confirmed_hotel_booking():
    from Agent.orchestration.report.professional_report import render_professional_report_html
    from Agent.orchestration.report.simplified_report import build_report_meta
    payload = {
        "schema_version": 10, "requested_days": 2,
        "departure": {"name": "西安", "place_id": "西安"},
        "days": [
            {"day_index": 1, "plan_date": "2026-12-18", "items": [{
                "activity_id": "t0", "kind": "transport", "title": "西安 → 渭南市",
                "start_time": "09:00", "duration_minutes": 60,
                "provenance": {"source": "model"},
                "origin": {"name": "西安", "place_id": "西安"},
                "destination": {"name": "渭南市", "place_id": "渭南市"},
                "mode": "rail",
            }, {
                "activity_id": "l1", "kind": "lodging", "title": "住宿（华州区）",
                "provenance": {"source": "model"},
                "place": {"name": "华州区", "place_id": "华州区"},
            }]},
            {"day_index": 2, "plan_date": "2026-12-19", "items": [{
                "activity_id": "t1", "kind": "transport", "title": "华州区 → 西安",
                "start_time": "18:00", "duration_minutes": 60,
                "provenance": {"source": "model"},
                "origin": {"name": "华州区", "place_id": "华州区"},
                "destination": {"name": "西安", "place_id": "西安"},
                "mode": "rail",
            }]},
        ],
    }
    facts = build_trip_facts(payload, [])
    assert facts["lodging"]["status"] == "confirmed"
    assert facts["lodging"]["area_only"] is True
    days = build_report_days(payload, [], facts=facts)
    sections = parse_commentary(
        "## 总览" + chr(10) + "概述" + chr(10) + "### 第 1 天" + chr(10) + "内容"
        + chr(10) + "### 第 2 天" + chr(10) + "内容", required_days=2)
    html = render_professional_report_html(
        days, sections, title="标题", meta="", assessment="complete", facts=facts)
    assert "行程已列入住宿区域：华州区1晚" in html
    assert "具体酒店未定；预订状态以订单为准" in html
    assert "未预订" not in html
    assert "住宿已确认" not in html and "已确认 2 晚" not in html
    assert "已确认" not in build_report_meta(payload, {}, facts)


def test_optional_activity_dependency_is_surfaced_and_prevents_complete():
    from Agent.orchestration.report.report_task_policy import _trip_facts_text
    from Agent.orchestration.report.simplified_report import build_report_meta
    payload = {
        "schema_version": 10, "requested_days": 1,
        "departure": {"name": "西安市", "place_id": "西安市"},
        "days": [{"day_index": 1, "plan_date": "2026-12-20", "items": [
            {"activity_id": "m1", "kind": "poi", "title": "中国秦腔艺术博物馆",
             "start_time": "13:30", "duration_minutes": 90,
             "place": {"name": "中国秦腔艺术博物馆", "place_id": "M"},
             "provenance": {"source": "model"}},
            {"activity_id": "o1", "kind": "optional", "title": "秦风源剧场（场次待核实）",
             "place": {"name": "秦风源非遗剧场", "place_id": "T"},
             "provenance": {"source": "model"}},
            {"activity_id": "w1", "kind": "transport", "title": "易俗社步行前往永宁门",
             "start_time": "18:30", "mode": "walking",
             "origin": {"name": "秦风源非遗剧场", "place_id": "T"},
             "destination": {"name": "西安城墙永宁门", "place_id": "W"},
             "provenance": {"source": "model"}},
        ]}],
    }
    plan = ActivityPlan.from_payload(payload)
    dependencies = plan.optional_dependencies()
    assert len(dependencies) == 1
    assert dependencies[0]["activity_id"] == "w1"
    assert dependencies[0]["optional_title"] == "秦风源剧场（场次待核实）"
    facts = build_trip_facts(payload, [])
    assert facts["route"]["status"] == "advisory_only"
    assert facts["structure"]["gap_count"] == 0
    assert len(facts["structure"]["optional_dependencies"]) == 1
    days = build_report_days(payload, [], facts=facts)
    walking = next(item for item in days[0]["items"] if item["kind"] == "transport")
    assert any("起点依赖备选活动" in gap for gap in walking["structure_gaps"])
    assert "起点依赖备选活动" in walking["warning"]
    assessment, details = assess_report(plan, days, facts=facts)
    assert assessment == "partial"
    assert details["reason"] == "optional_activity_dependency"
    assert "备选依赖" in _trip_facts_text(facts)
    assert "已核验" not in build_report_meta(payload, {}, facts)


def test_heritage_facts_and_practical_coverage_are_grounded_in_records():
    from Agent.orchestration.report.report_task_policy import _trip_facts_text
    payload = {
        "schema_version": 10, "requested_days": 2,
        "departure": {"name": "西安市", "place_id": "西安市"},
        "days": [
            {"day_index": 1, "plan_date": "2026-12-18", "items": [{
                "activity_id": "h1", "kind": "heritage", "title": "华州皮影文化园",
                "start_time": "13:30", "duration_minutes": 150,
                "place": {"name": "华州皮影文化园", "place_id": "P1"},
                "heritage_id": "heritage-22", "observation_ids": ["rec-h"],
                "provenance": {"source": "model"},
            }]},
            {"day_index": 2, "plan_date": "2026-12-19", "items": [{
                "activity_id": "r1", "kind": "rest", "title": "休整",
                "provenance": {"source": "model"},
            }]},
        ],
    }
    records = [{
        "record_id": "rec-h", "source": "query_heritage_graph",
        "result": {"items": [{
            "heritage_id": "heritage-22", "name": "陕西皮影戏",
            "level": "国家级", "batch": "国家级第一批（2006年）",
            "category": "传统戏剧", "region": "渭南市",
        }]},
    }]
    facts = build_trip_facts(payload, records)
    assert facts["heritage"] == [{
        "heritage_id": "heritage-22", "name": "陕西皮影戏",
        "level": "国家级", "batch": "国家级第一批（2006年）",
        "category": "传统戏剧", "region": "渭南市",
        "protection_unit": "",
        "source": "knowledge_graph", "notes": [],
    }]
    assert facts["coverage"] == {
        "dining_days": [], "meal_gap_days": [1, 2], "meal_uncovered": True}
    facts["budget"] = {"value": "暂不确定"}
    text = _trip_facts_text(facts)
    assert "陕西皮影戏" in text and "项目存在不代表当天有演出" in text
    assert "国家级第一批" not in text and "heritage-22" not in text
    assert "餐饮安排" in text and "未安排餐饮锚点" in text
    assert "预算未定" in text


def test_heritage_facts_consume_rag_evidence_without_fabricating_missing_fields():
    payload = {
        "schema_version": 10, "requested_days": 1,
        "departure": {"name": "西安市", "place_id": "西安市"},
        "days": [{"day_index": 1, "plan_date": "2026-12-18", "items": [{
            "activity_id": "h1", "kind": "heritage", "title": "东湖非遗体验",
            "start_time": "09:00", "duration_minutes": 90,
            "place": {"name": "东湖", "place_id": "P1"},
            "heritage_id": "heritage-22", "observation_ids": ["rec-rag"],
            "provenance": {"source": "model"},
        }]}],
    }
    records = [{
        "record_id": "rec-rag", "source": "search_heritage_knowledge",
        "result": {"match_status": "matched", "status": "fresh", "count": 1, "evidence": [{
            "heritage_id": "heritage-22", "source_type": "vector",
            "provenance": {"title": "陕西皮影戏"},
            "content": "《陕西皮影戏》 级别：国家级｜类别：传统戏剧｜地区：渭南市｜批次：国家级第一批（2006年） 正文内容",
        }]},
    }]
    facts = build_trip_facts(payload, records)
    assert facts["heritage"] == [{
        "heritage_id": "heritage-22", "name": "陕西皮影戏",
        "level": "国家级", "category": "传统戏剧", "region": "渭南市",
        "batch": "国家级第一批（2006年）", "protection_unit": "",
        "source": "rag_evidence",
        "notes": [{"label": "资料摘要",
                   "text": "《陕西皮影戏》 级别：国家级｜类别：传统戏剧｜地区：渭南市｜批次：国家级第一批（2006年） 正文内容"}],
    }]
    # 缺少结构化字段时保持空串，不猜测/拼接。
    payload2 = json.loads(json.dumps(payload))
    records2 = [{
        "record_id": "rec-rag", "source": "search_heritage_knowledge",
        "result": {"match_status": "matched", "evidence": [{
            "heritage_id": "heritage-22", "content": "《陕西皮影戏》正文",
            "provenance": {"title": "陕西皮影戏"},
        }]},
    }]
    fact2 = build_trip_facts(payload2, records2)["heritage"][0]
    assert fact2["name"] == "陕西皮影戏"
    assert fact2["level"] == "" and fact2["batch"] == ""


def test_route_verification_failure_makes_report_partial_not_needs_decision():
    from Agent.orchestration.report.simplified_report import (
        assess_report, build_report_days, build_trip_facts,
    )
    payload, records = _trip_payload(reverse_day4=True)
    plan = ActivityPlan.from_payload(payload)
    facts = build_trip_facts(payload, records)
    days = build_report_days(payload, records, facts=facts)
    # 路线未核实是可执行性提示，不再把必须乘坐的交通标成不可执行/不执行。
    assert days[3]["items"][0]["executable"] is True
    assert "路线记录的起终点与行程不一致" in days[3]["items"][0]["warning"]
    assert "需重绑" not in days[3]["items"][0]["warning"]
    assessment, details = assess_report(plan, days, facts=facts)
    assert assessment == "partial"
    assert details["reason"] == "route_facts_incomplete"


def test_missing_route_measurement_is_not_marked_unexecutable():
    from Agent.orchestration.report.simplified_report import (
        assess_report, build_report_days, build_trip_facts,
    )
    payload, records = _trip_payload()
    records = [record for record in records if record["record_id"] != "r1"]
    plan = ActivityPlan.from_payload(payload)
    facts = build_trip_facts(payload, records)
    days = build_report_days(payload, records, facts=facts)
    assert days[0]["items"][0]["executable"] is True
    assert "路线尚未测量" in days[0]["items"][0]["route"]
    assert days[0]["items"][0]["warning"] == ""
    assessment, details = assess_report(plan, days, facts=facts)
    assert assessment == "partial"
    assert details["reason"] == "route_facts_incomplete"


def test_verification_uses_filtered_tool_result_reader_when_available():
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from Agent.core.contracts import EventType
    from Agent.orchestration.report.report_readiness import verify_provider_records
    base = datetime(2026, 11, 4, 8, 0, tzinfo=timezone.utc)
    event = SimpleNamespace(
        type=EventType.TOOL_RESULT,
        payload={"name": "lookup_travel_route", "ok": True,
                 "tool_call_id": "call-1"},
        timestamp=(base + timedelta(seconds=0.2)).isoformat())

    class _Store:
        def __init__(self):
            self.calls = []

        def list_tool_results(self, run_id):
            self.calls.append(run_id)
            return [event]

        def list_events(self, run_id):
            raise AssertionError("全量事件扫描不应被调用")

    store = _Store()
    records = [{"run_id": "run-1", "source": "lookup_travel_route",
                "queried_at": base.isoformat()}]
    verified = verify_provider_records(records, store)
    assert verified[0]["provider_verified"] is True
    assert store.calls == ["run-1"]


def test_provider_receipt_survives_parallel_completion_and_excludes_cache():
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from Agent.orchestration.report.report_readiness import verify_provider_records
    from Agent.runtime.loop.agent_kernel.execution import record_tool_result
    from Agent.runtime.tooling.tools import ToolResult

    base = datetime.now(timezone.utc)
    events = []

    def emit(**fields):
        delay = 10 if fields["correlation_id"] == "slow" else 0
        events.append(SimpleNamespace(**fields, timestamp=base + timedelta(seconds=delay)))

    ctx = SimpleNamespace(run_id="run", thread_id="thread",
                          rt=SimpleNamespace(projector=SimpleNamespace(emit=emit)))
    emitted = set()
    for call, key in [("fast", "b"), ("slow", "a"), ("cached", "c")]:
        result = ToolResult(name="lookup_travel_route", tool_call_id=call, ok=True,
                            content={"cache_hit": call == "cached",
                                     "research_record_status": {"status": "persisted", "record_id": key}})
        record_tool_result(ctx, result, round_index=1, emitted=emitted)
    rows = [{"record_id": key, "queried_at": base.isoformat(), "tool_name": "lookup_travel_route",
             "run_id": "run"} for key in "abcd"]
    store = SimpleNamespace(list_tool_results=lambda _: events)
    verify_provider_records(rows, store)
    assert [row["provider_tool_call_id"] for row in rows] == ["slow", "fast", None, None]
    events[:] = events[-1:]
    missing = ToolResult(name="lookup_travel_route", tool_call_id="lost", ok=True,
                         content={"research_record_status": {"status": "not_persisted"}})
    record_tool_result(ctx, missing, round_index=1, emitted=emitted)
    assert events[-1].payload["research_record_id"] is None
    verify_provider_records(rows, store)
    assert not any(row["provider_verified"] for row in rows)


def test_expired_measurement_is_excluded_from_facts_even_with_provider_receipt():
    from datetime import datetime, timedelta, timezone

    payload, records = _trip_payload()
    records[0]["queried_at"] = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    route = build_trip_facts(payload, records)["route"]
    assert route["status"] == "partial"
    assert route["provider_verified_count"] == route["verified_count"] == len(records) - 1
    assert route["unverified"][0]["reason"] == "route_record_stale"


def test_readiness_prediction_verifies_provider_records_from_tool_events():
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from Agent.core.contracts import EventType
    from Agent.orchestration.report.report_readiness import (
        predict_thread_report_readiness, verify_provider_records,
    )
    payload, records = _trip_payload()
    _complete_area_lodging(payload)
    base = datetime.now(timezone.utc) - timedelta(hours=1)
    raw = []
    events = []
    for index, record in enumerate(records):
        at = base + timedelta(seconds=index)
        item = {key: value for key, value in record.items()
                if key not in {"provider_verified", "provider_tool_call_id"}}
        item["run_id"] = "run-provider-1"
        item["queried_at"] = at.isoformat()
        raw.append(item)
        events.append(SimpleNamespace(
            type=EventType.TOOL_RESULT,
            payload={"ok": True, "tool_call_id": f"call-{index}",
                     "name": "lookup_travel_route"},
            timestamp=(at + timedelta(seconds=0.2)).isoformat()))

    class _EventStore:
        def list_events(self, run_id):
            return events if run_id == "run-provider-1" else []

    class _ResearchStore:
        def list_for_thread(self, *, thread_id, actor_user_id, limit=20, offset=0):
            return raw if offset == 0 else []

    # 原始持久化记录没有来源核验标记：未验证前不能算 provider 核验
    unverified = build_trip_facts(payload, [dict(item) for item in raw])
    assert unverified["route"]["status"] == "unverified_source"
    verified = verify_provider_records([dict(item) for item in raw], _EventStore())
    assert all(row["provider_verified"] is True for row in verified)
    assert build_trip_facts(payload, verified)["route"]["status"] == "complete"
    prediction = predict_thread_report_readiness(
        _ResearchStore(), "thread-1", "actor-1", payload,
        event_store=_EventStore())
    assert prediction["readiness"] == "complete"


def test_public_transit_duration_only_route_is_verified_without_zero_km_claim():
    from Agent.orchestration.report.simplified_report import build_report_meta
    payload, records = _trip_payload()
    payload["days"] = payload["days"][:1]
    payload["requested_days"] = 1
    item = payload["days"][0]["items"][0]
    item["mode"] = "public_transit"
    item["route_record_id"] = "r1"
    item["observation_ids"] = ["r1"]
    records = [records[0]]
    records[0]["query"]["transport_mode"] = "public_transport"
    records[0]["result"]["result"].update({
        "distance_km": None, "duration_minutes": 35,
        "transport_mode": "public_transport",
    })
    facts = build_trip_facts(payload, records)
    assert facts["route"]["status"] == "complete"
    assert facts["route"]["rows"][0]["distance_km"] is None
    days = build_report_days(payload, records, facts=facts)
    route = days[0]["items"][0]["route"]
    assert "35 分钟" in route and "公里" not in route and "None" not in route
    meta = build_report_meta(
        payload, {"budget_range": {"value": "2500–4000 元"}}, facts)
    assert "路线耗时已估算" in meta and "已核验" not in meta and "0 公里" not in meta
    assert "2500–4000 元" in meta and "左右" not in meta


def test_region_level_duration_route_is_labelled_estimate_not_verified():
    from Agent.orchestration.report.professional_report import render_professional_report_html
    from Agent.orchestration.report.report_task_policy import _trip_facts_text
    from Agent.orchestration.report.simplified_report import build_report_meta
    payload, records = _trip_payload()
    payload["days"] = payload["days"][:1]
    payload["requested_days"] = 1
    item = payload["days"][0]["items"][0]
    item["mode"] = "public_transit"
    item["route_record_id"] = "r1"
    item["observation_ids"] = ["r1"]
    records = [records[0]]
    records[0]["query"]["transport_mode"] = "public_transport"
    records[0]["result"]["result"].update({
        "distance_km": None, "duration_minutes": 102,
        "endpoints": {
            "origin": {"name": "陕西省咸阳市", "precision": "region"},
            "destination": {"name": "陕西省宝鸡市凤翔区", "precision": "region"},
        },
    })
    facts = build_trip_facts(payload, records)
    assert facts["route"]["status"] == "complete"
    assert facts["route"]["region_level_only"] is True
    meta = build_report_meta(payload, {}, facts)
    assert "路线耗时已估算（区域级）" in meta and "已核验" not in meta
    days = build_report_days(payload, records, facts=facts)
    sections = parse_commentary("## 总览\n概述\n### 第 1 天\n内容", required_days=1)
    html = render_professional_report_html(
        days, sections, title="标题", meta=meta, assessment="complete", facts=facts)
    assert "地图路线估算 1 段" in html
    assert "区域级估算" in html and "站点" in html
    assert "全程路线已核验" not in html
    facts_text = _trip_facts_text(facts)
    assert "区域级估算" in facts_text and "站点交通已核验" in facts_text
    assert "0 公里" not in facts_text and "0.0 公里" not in facts_text


def test_rail_activity_does_not_treat_public_transport_estimate_as_rail_measurement():
    """综合公交/自驾估算不能绑定到铁路；旧绑定残留也只作为 advisory，不计入统计。"""
    payload, records = _trip_payload()
    payload["days"] = payload["days"][:1]
    payload["requested_days"] = 1
    item = payload["days"][0]["items"][0]
    item["mode"] = "rail"
    records = [records[0]]
    records[0]["query"]["transport_mode"] = "public_transport"
    records[0]["result"]["result"].update({
        "distance_km": None, "duration_minutes": 715,
        "transport_mode": "public_transport",
    })
    facts = build_trip_facts(payload, records)
    assert facts["route"]["status"] == "advisory_only"
    assert facts["route"]["verified_count"] == 0
    assert facts["route"]["duration_count"] == 0
    assert facts["route"]["rows"] == []
    assert facts["route"]["unverified"] == []
    assert facts["route"]["advisory"][0]["reason"] == "rail_schedule_unverified"
    assert facts["route"]["advisory"][0]["reason"] != "route_record_missing"
    days = build_report_days(payload, records, facts=facts)
    route = days[0]["items"][0]["route"]
    assert "12306" in route and "715" not in route and "公里" not in route
    assert "路线估算" not in route


def test_missing_rail_route_is_advisory_not_silently_skipped_or_permanent_partial():
    payload, _records_unused = _trip_payload()
    payload["days"] = payload["days"][:1]
    payload["requested_days"] = 1
    item = payload["days"][0]["items"][0]
    item["mode"] = "rail"
    item["route_record_id"] = None
    item["observation_ids"] = []
    facts = build_trip_facts(payload, [])
    assert facts["route"]["status"] == "advisory_only"
    assert facts["route"]["unverified"] == []
    assert facts["route"]["advisory"][0]["reason"] == "rail_schedule_unverified"
    days = build_report_days(payload, [], facts=facts)
    shown = days[0]["items"][0]
    assert shown["executable"] is True
    assert "12306" in shown["route"]
    assert shown["warning"] == ""
    plan = ActivityPlan.from_payload(payload)
    assert assess_report(plan, days, facts=facts)[0] == "complete"


@pytest.mark.parametrize("mode", ["walking", "bicycling", "flight"])
def test_non_measurable_transport_without_route_is_advisory(mode):
    payload, _records_unused = _trip_payload()
    payload["days"] = payload["days"][:1]
    payload["requested_days"] = 1
    item = payload["days"][0]["items"][0]
    item["mode"] = mode
    item["route_record_id"] = None
    item["observation_ids"] = []
    facts = build_trip_facts(payload, [])
    assert facts["route"]["status"] == "advisory_only"
    assert facts["route"]["unverified"] == []
    assert facts["route"]["advisory_count"] == 1
    days = build_report_days(payload, [], facts=facts)
    assert days[0]["items"][0]["executable"] is True
    assert "路线尚未测量" in days[0]["items"][0]["route"]
    assert assess_report(ActivityPlan.from_payload(payload), days, facts=facts)[0] == "complete"


def test_missing_rail_on_other_measured_days_does_not_make_report_partial():
    payload, records = _trip_payload()
    _complete_area_lodging(payload)
    payload["days"][0]["items"][0].update({
        "mode": "rail", "route_record_id": None, "observation_ids": []})
    facts = build_trip_facts(payload, records)
    assert facts["route"]["status"] == "complete"
    assert facts["route"]["verified_count"] == 4
    assert facts["route"]["advisory_count"] == 1
    days = build_report_days(payload, records, facts=facts)
    assert "12306" in days[0]["items"][0]["route"]
    assert "路线估算" not in days[0]["items"][0]["route"]
    assert "路线" in days[1]["items"][0]["route"]
    plan = ActivityPlan.from_payload(payload)
    assert assess_report(plan, days, facts=facts)[0] == "complete"


def test_qinqiang_venue_gets_suggestion_label_and_museum_is_not_a_performance():
    payload = _payload(start="19:00", duration=120)
    item = payload["days"][0]["items"][0]
    item["kind"] = "heritage"
    item["title"] = "秦腔 · 西安易俗社"
    item["place"] = {"name": "西安易俗社", "place_id": "p2"}
    records = [{
        "record_id": "r1", "run_id": "run-provider-1",
        "source": "amap_maps_search_detail",
        "result": {"name": "西安易俗社", "open_time": "10:30-21:30"},
    }]
    days = build_report_days(payload, records)
    assert days[0]["items"][0]["time_label"] == "建议"
    assert "演出场次未确认" in days[0]["items"][0]["schedule_note"]

    museum_payload = _payload(start="14:00", duration=90)
    museum_item = museum_payload["days"][0]["items"][0]
    museum_item["title"] = "中国秦腔艺术博物馆：先看懂秦腔再听戏"
    museum_item["place"] = {"name": "中国秦腔艺术博物馆", "place_id": "p4"}
    museum_records = [{
        "record_id": "r2", "run_id": "run-provider-1",
        "source": "amap_maps_search_detail",
        "result": {"name": "中国秦腔艺术博物馆", "open_time": "10:00-18:00"},
    }]
    museum_days = build_report_days(museum_payload, museum_records)
    assert museum_days[0]["items"][0]["time_label"] == "建议"
    assert "场馆以展陈为主" in museum_days[0]["items"][0]["schedule_note"]
    assert "演出场次未确认" not in museum_days[0]["items"][0]["schedule_note"]


def test_report_css_wraps_long_evidence_text_on_mobile():
    """移动端 390px：长链接/无空格证据文本不得把页面撑出横向滚动。"""
    from pathlib import Path

    template = (Path(__file__).resolve().parents[3]
                / "infrastructure" / "rendering" / "templates" / "professional_report.html"
                ).read_text(encoding="utf-8")
    assert ".practical-evidence{" in template
    assert "overflow-wrap:anywhere" in template.split(".practical-evidence{", 1)[1].split("}", 1)[0]
    assert "overflow-wrap:anywhere" in template.split(".budget-detail{", 1)[1].split("}", 1)[0]


def test_professional_without_precise_coordinates_uses_text_movement_not_svg():
    """精确坐标不足时不再画装饰性路线 SVG，改为文本动线列表。"""
    from Agent.orchestration.report.professional_report import render_professional_report_html
    days = [{
        "day": 1, "date": "2026-12-18",
        "display_title": "西安出发 · 抵达华州区 · 休整",
        "culture_theme_should_not_override": "old",
        "items": [{"kind": "poi", "kind_cn": "地点", "title": "渭南市华州区明清皮影博物馆",
                   "place": "渭南市华州区明清皮影博物馆", "time": "09:30", "time_label": "",
                   "time_status": "scheduled",
                   "end_time": "", "route": "", "warning": "", "schedule_note": "",
                   "optional": False, "executable": True}],
        "inactive_items": [],
    }]
    sections = parse_commentary("## 总览" + chr(10) + "概述" + chr(10) + "### 第 1 天" + chr(10) + "内容",
                                required_days=1)
    html = render_professional_report_html(days, sections, title="标题", meta="",
                                           assessment="complete")
    assert "<svg" not in html
    assert "movement-list" in html
    assert "渭南市华州区明清皮影博物馆" in html
    assert "坐标/位置待核实，出发前用地图确认" in html


def test_route_map_labels_stay_inside_viewbox_and_wrap_naturally():
    from Agent.orchestration.report.professional_report import _route_map_svg, _svg_label
    long_theme = ("西安出发经过咸阳机场换乘前往宝鸡凤翔六营村体验泥塑手作然后返回西安老城"
                  "并品尝西府臊子面再顺路看看城墙夜景和回民街最后在钟楼附近轻松散步收尾")
    lines, raw = _svg_label({"day": 1, "theme": long_theme, "items": []})
    assert raw == long_theme
    assert len(lines) >= 6
    assert max(len(line) for line in lines) <= 13
    assert all(len(line) > 1 for line in lines)
    svg = _route_map_svg([
        {"day": 1, "theme": long_theme, "items": []},
        {"day": 2, "theme": "六营村凤翔泥塑手作体验 + 凤翔区博物馆", "items": []},
    ])
    import re
    view = re.search(r'viewBox="0 0 (\d+) (\d+)"', svg)
    height = int(view.group(2))
    ys = [float(y) for y in re.findall(r'<tspan x="[0-9.]+" y="(-?[0-9.]+)">', svg)]
    assert ys and min(ys) >= 14 and max(ys) <= height - 6
    lines2, _ = _svg_label({"day": 2, "theme": "六营村凤翔泥塑手作体验 + 凤翔区博物馆", "items": []})
    assert lines2 == ["六营村凤翔泥塑手作体验", "凤翔区博物馆"]
    assert all(len(line) > 1 for line in lines)
    # 9 字单段整行保留；13 字地名也整行保留（左右 pad 同步加宽）
    lines3, _ = _svg_label({"day": 3, "theme": "凤翔老城与民俗人文", "items": []})
    assert lines3 == ["凤翔老城与民俗人文"]
    lines4, _ = _svg_label({"day": 4, "theme": "渭南市华州区明清皮影博物馆", "items": []})
    assert lines4 == ["渭南市华州区明清皮影博物馆"]


def test_professional_template_maps_dynamic_days_facts_and_status():
    payload, records = _trip_payload(reverse_day4=True)
    for record in records:
        record["provider_verified"] = True
    facts = build_trip_facts(payload, records)
    days = build_report_days(payload, records, facts=facts)
    sections = parse_commentary(
        "## 总览\n这是五天行程。\n### 第 1 天\n第一天\n### 第 2 天\n第二天\n"
        "### 第 3 天\n第三天\n### 第 4 天\n第四天\n### 第 5 天\n第五天\n"
        "## 住宿与预算\n住宿待定。\n## 出发前清单\n检查证件。\n"
        "## 出发前确认\n确认路线。", required_days=5)
    html = render_professional_report_html(
        days, sections, title="<b>五天路线</b>", meta="5 天 · 2 人 · 自驾",
        assessment="partial", facts=facts,
        requirements={"travel_mode": {"value": "self_driving"},
                      "companion_count": {"value": 2}})
    assert "{{" not in html
    assert "&lt;b&gt;" in html
    assert "最终" not in html
    assert "预览 · 部分安排待补齐" in html
    assert "已获取地图路线估算 4 段" in html
    assert "另有 1 段路线未测量（0 段缺路线记录，1 段有记录但缺有效测量）" in html
    assert "路线为编辑示意" in html
    assert "DAY 05" in html and "DAY 01" in html
    assert "第 5 天" not in html
    assert "尚未选定具体酒店" in html
    assert "固定行前动作" in html
    assert "再确认：影响成行的事项" in html
    assert "路线记录的起终点与行程不一致" in html
    assert "路线估算" in html
    assert "<script>alert" not in html
    assert "http://" not in html and "https://" not in html


def test_professional_template_keeps_alternative_and_schedule_status():
    payload = _payload(start="13:00", duration=75, heritage=False)
    payload["days"][0]["items"][0]["kind"] = "optional"
    records = _records()
    days = build_report_days(payload, records)
    sections = parse_commentary("## 总览\n概述\n### 第 1 天\n内容", required_days=1)
    html = render_professional_report_html(
        days, sections, title="标题", meta="", assessment="needs_decision")
    assert "备选建议" in html
    assert "不排入正式时间线" in html
    assert "预览 · 需要先确认" in html


def test_professional_template_is_self_contained_and_retired_template_is_gone():
    assert PROFESSIONAL_TEMPLATE_PATH.exists()
    assert PROFESSIONAL_TEMPLATE_VERSION == "professional-handbook-6"
    template = PROFESSIONAL_TEMPLATE_PATH.read_text(encoding="utf-8")
    assert "http://" not in template and "https://" not in template
    assert "{{script}}" in template
    assert "a{color:inherit;text-decoration:none;overflow-wrap:anywhere}" in template
    assert "</script" not in PROFESSIONAL_REPORT_SCRIPT
    assert professional_report_script_csp_source().startswith("'sha256-")
    assert not (PROFESSIONAL_TEMPLATE_PATH.parent / "simplified_report.html").exists()


def test_lodging_and_budget_are_parsed_and_placed_separately():
    payload = _payload(requested_days=1)
    days = build_report_days(payload, _records())
    sections = parse_commentary(
        "## 总览\n概述\n### 第 1 天\n内容\n## 住宿\n建议住钟楼一带，未预订。\n"
        "## 预算\n预算框架 1000 元，不含住宿。", required_days=1)
    assert sections.lodging == "建议住钟楼一带，未预订。"
    assert "1000 元" in sections.budget and "钟楼" not in sections.budget
    html = render_professional_report_html(
        days, sections, title="标题", meta="", assessment="complete")
    practical = html[html.index('id="practical"'):html.index('id="budget"')]
    budget = html[html.index('id="budget"'):html.index('id="prepare"')]
    assert "建议住钟楼一带" in practical
    assert "建议住钟楼一带" not in budget
    assert "1000 元" in budget


def test_report_summaries_do_not_claim_verified_route_or_all_lodging():
    payload = _payload(requested_days=1)
    days = build_report_days(payload, _records())
    sections = parse_commentary("## 总览\n概述\n### 第 1 天\n内容", required_days=1)
    facts = {
        "route": {"status": "unavailable", "provider_verified_count": 0,
                  "unverified": [{"day": 1, "title": "前往党家村"}]},
        "lodging": {"status": "partial"},
    }
    html = render_professional_report_html(
        days, sections, title="标题", meta="", assessment="partial", facts=facts)
    assert "路线尚未核验" in html
    assert "已核验路线 0 段" not in html
    assert "以下为区域建议" in html


def test_lodging_coverage_counts_unplaced_and_missing_nights():
    from Agent.orchestration.report.professional_report import _lodging_summary
    from Agent.orchestration.report.report_task_policy import _trip_facts_text
    from Agent.orchestration.report.simplified_report import build_trip_facts
    payload, records = _trip_payload()
    payload["days"][0]["items"].append({
        "activity_id": "l1", "kind": "lodging", "title": "住宿（地点待核实）",
        "provenance": {"source": "model"}, "place": None,
    })
    for record in records:
        record["provider_verified"] = True
    facts = build_trip_facts(payload, records)
    lodging = facts["lodging"]
    assert lodging["expected_nights"] == 4
    assert lodging["unassigned_nights"] == 1
    assert lodging["missing_nights"] == 3
    assert lodging["unresolved_nights"] == 4
    assert [slot["status"] for slot in lodging["night_slots"]] == [
        "unplaced", "missing", "missing", "missing"]
    summary = _lodging_summary(facts)
    assert "1 晚还没有确定住宿地点" in summary
    assert "3 晚未安排住宿" in summary
    assert "未预订" not in summary
    text = _trip_facts_text(facts)
    assert "住宿覆盖 4 晚" in text and "1 晚尚未确定地点" in text and "3 晚未安排住宿" in text
    days = build_report_days(payload, records, facts=facts)
    assessment, details = assess_report(ActivityPlan.from_payload(payload), days, facts=facts)
    assert assessment == "partial"
    assert details["reason"] in {"core_arrangements_incomplete",
                                 "lodging_coverage_incomplete"}


def test_lodging_coverage_distinguishes_hotel_area_and_self_arranged_nights():
    from Agent.orchestration.report.professional_report import _lodging_summary
    from Agent.orchestration.report.simplified_report import build_trip_facts
    payload = {
        "schema_version": 10, "requested_days": 3,
        "departure": {"name": "西安市", "place_id": "西安市"},
        "days": [
            {"day_index": 1, "plan_date": "2026-12-18", "items": [{
                "activity_id": "l1", "kind": "lodging", "title": "入住东湖酒店",
                "lodging_arrangement": "hotel",
                "place": {"name": "东湖酒店", "place_id": "H1"},
                "provenance": {"source": "model"},
            }]},
            {"day_index": 2, "plan_date": "2026-12-19", "items": [{
                "activity_id": "l2", "kind": "lodging", "title": "自行解决住宿",
                "lodging_arrangement": "self_arranged",
                "provenance": {"source": "model"},
            }]},
            {"day_index": 3, "plan_date": "2026-12-20", "items": [{
                "activity_id": "t1", "kind": "transport", "title": "返回西安",
                "origin": {"name": "东湖酒店", "place_id": "H1"},
                "destination": {"name": "西安市", "place_id": "西安市"},
                "mode": "public_transit", "provenance": {"source": "model"},
            }]},
        ],
    }
    facts = build_trip_facts(payload, [])
    lodging = facts["lodging"]
    assert lodging["expected_nights"] == 2
    assert lodging["hotel_nights"] == 1
    assert lodging["self_arranged_nights"] == 1
    assert lodging["missing_nights"] == 0 and lodging["unassigned_nights"] == 0
    assert lodging["area_only"] is False
    assert lodging["status"] == "arranged"
    summary = _lodging_summary(facts)
    assert "东湖酒店1晚" in summary and "自行安排 1 晚" in summary
    assert "未预订" not in summary
    assert "以实际订单为准" in summary


def test_lodging_no_items_is_missing_and_does_not_claim_hotel_or_booking():
    from Agent.orchestration.report.simplified_report import build_trip_facts
    payload, records = _trip_payload()
    for record in records:
        record["provider_verified"] = True
    facts = build_trip_facts(payload, records)
    assert facts["lodging"]["expected_nights"] == 4
    assert facts["lodging"]["missing_nights"] == 4
    assert facts["lodging"]["status"] == "unconfirmed"
    days = build_report_days(payload, records, facts=facts)
    assert assess_report(ActivityPlan.from_payload(payload), days, facts=facts)[1]["reason"] == "lodging_coverage_incomplete"


def test_report_day_titles_and_maps_follow_current_items_not_stale_theme():
    from Agent.orchestration.report.magazine_report import render_magazine_report_html
    payload = {
        "schema_version": 10, "requested_days": 1,
        "departure": {"name": "西安市", "place_id": "西安市"},
        "days": [{
            "day_index": 1, "plan_date": "2026-12-19",
            "theme": "六营村凤翔泥塑手作体验 + 凤翔区博物馆",
            "items": [
                {"activity_id": "a1", "kind": "poi", "title": "六营村泥塑体验（接待方式待核实）",
                 "place": {"name": "泥塑村", "place_id": "B0FFJQSNIL"},
                 "start_time": "09:40", "duration_minutes": 150,
                 "provenance": {"source": "model"}, "observation_ids": []},
                {"activity_id": "a2", "kind": "rest", "title": "午间休息与用餐",
                 "start_time": "12:20", "duration_minutes": 80,
                 "provenance": {"source": "model"}, "observation_ids": []},
                {"activity_id": "a3", "kind": "poi", "title": "东湖公园轻松散步",
                 "place": {"name": "东湖", "place_id": "B039500B78"},
                 "start_time": "14:30", "duration_minutes": 90,
                 "provenance": {"source": "model"}, "observation_ids": []},
            ],
        }],
    }
    days = build_report_days(payload, [])
    assert "博物馆" not in days[0]["display_title"]
    assert "东湖公园轻松散步" in days[0]["display_title"]
    sections = parse_commentary(
        "## 总览\n概述\n### 第 1 天\n内容", required_days=1)
    professional = render_professional_report_html(
        days, sections, title="标题", meta="", assessment="partial")
    magazine = render_magazine_report_html(
        days, sections, title="标题", meta="", assessment="partial")
    for html in (professional, magazine):
        assert "凤翔区博物馆" not in html
        assert "东湖公园轻松散步" in html
        assert "六营村泥塑体验" in html


def test_magazine_renderer_keeps_alternatives_and_schedule_note():
    from Agent.orchestration.report.magazine_report import render_magazine_report_html

    days = [{
        "day": 1, "date": "2026-11-06", "theme": "古城慢逛",
        "items": [{"kind": "poi", "kind_cn": "地点", "title": "古城慢逛",
                   "place": "韩城古城", "time": "灵活", "time_label": "",
                   "end_time": "", "route": "", "warning": "",
                   "schedule_note": "", "optional": False, "executable": True}],
        "inactive_items": [],
    }, {
        "day": 2, "date": "2026-11-07", "theme": "党家村与司马迁祠",
        "items": [],
        "inactive_items": [{"kind": "optional", "kind_cn": "可选",
                            "title": "木偶戏若前一天未看成",
                            "place": "合阳县", "time": "灵活", "time_label": "建议",
                            "end_time": "", "route": "路线尚未测量",
                            "warning": "", "optional": True, "executable": False,
                            "schedule_note": "演出场次未确认：以剧场官方排期为准"}],
    }]
    sections = parse_commentary(
        "## 总览\n概述\n### 第 1 天\n内容\n### 第 2 天\n内容\n"
        "## 住宿\n住宿待定。\n## 预算\n预算框架。\n## 出发前清单\n检查证件。\n"
        "## 出发前确认\n确认场次。", required_days=2)
    html = render_magazine_report_html(
        days, sections, title="标题", meta="", assessment="partial")
    assert "如果计划变了" in html
    assert "木偶戏若前一天未看成" in html
    assert "演出场次未确认" in html
    assert "路线尚未测量" in html
    assert "备选" in html


def test_magazine_renderer_uses_generic_copy_and_full_schedule():
    from Agent.orchestration.report.magazine_report import render_magazine_report_html

    days = [{
        "day": 1, "date": "2026-11-06", "theme": "首日主题",
        "items": [{"kind": "heritage", "kind_cn": "非遗体验", "title": "体验",
                   "place": "博物馆", "time": "09:00", "time_label": "建议",
                   "end_time": "11:30", "route": "", "warning": "",
                   "schedule_note": "", "optional": False, "executable": True}],
        "inactive_items": [],
    }]
    sections = parse_commentary(
        "## 总览\n第一段导语。\n\n- 路线取舍\n\n> 引用说明\n### 第 1 天\n内容\n"
        "## 住宿\n住宿。\n## 预算\n预算。\n## 出发前清单\n清单。\n"
        "## 出发前确认\n确认。", required_days=1)
    html = render_magazine_report_html(
        days, sections, title="标题", meta="", assessment="partial")
    assert "建议 09:00–11:30" in html
    assert "路线取舍" in html and "<ul>" in html
    assert "引用说明" in html and "<blockquote>" in html
    for sample in ("渭南东北角", "一路向东", "ISSUE 04", "AUTUMN 2026",
                   "SHAANXI FIELD NOTES", "四个"):
        assert sample not in html


def test_magazine_overview_split_preserves_non_paragraph_blocks():
    from Agent.orchestration.report.magazine_report import _split_overview

    first, rest = _split_overview("第一段导语。\n\n- 路线取舍\n\n> 引用说明")
    assert "第一段导语" in first
    assert "<ul>" in rest and "路线取舍" in rest
    assert "<blockquote>" in rest and "引用说明" in rest


def test_save_simplified_uses_magazine_renderer_and_records_style():
    from types import SimpleNamespace

    from Agent.orchestration.report.report_delivery import ReportDeliveryService

    payload = _payload(start="14:00", duration=30)
    goal = ReportGoal(purpose="executable", source_message_id="msg-u",
                      core_requirements=(CoreRequirement(statement="核心要求",
                                                         kind="include_heritage"),),
                      style="travel-magazine").model_dump(mode="json")
    operation = {
        "operation_id": "op-1", "thread_id": "t-1", "plan_id": "p-1",
        "source_revision_id": "rev-1", "requirements_version": 1,
        "goal_state": "formed", "status": "open", "run_id": "run-1",
        "execution_token": "tok", "owner_user_id": "u-1", "goal": goal,
        "requirements_snapshot": {"requirements": {}},
    }
    published = []

    class _Ops:
        def get(self, operation_id, actor):
            return operation

        def publish(self, **kwargs):
            published.append(kwargs)
            raise RuntimeError("stop-before-projection")

    persistence = SimpleNamespace(
        report_store=_Ops(),
        plan_store=SimpleNamespace(get_revision=lambda revision_id, actor: SimpleNamespace(payload=payload)),
        research_store=SimpleNamespace(list_for_thread=lambda **kwargs: []),
        artifact_store=SimpleNamespace(), event_store=SimpleNamespace())
    service = ReportDeliveryService(persistence)
    with pytest.raises(RuntimeError, match="stop-before-projection"):
        service.save_simplified(
            operation_id="op-1", actor="u-1", thread_id="t-1", run_id="run-1",
            execution_token="tok", title="标题",
            content="## 总览\n概述\n### 第 1 天\n内容",
            is_cancelled=lambda: False)
    assert published[0]["metadata"]["style"] == "travel-magazine"
    assert published[0]["metadata"]["template_version"] == "travel-magazine-1"


def test_report_goal_style_defaults_to_professional_handbook():
    assert ReportGoal(purpose="draft", source_message_id="msg-u").style == "professional-handbook"


def test_begin_report_task_descriptor_exposes_style():
    from Agent.tools.report_preparation import report_task_descriptor

    properties = report_task_descriptor().input_schema["properties"]
    assert set(properties["style"].get("enum") or ()) == {
        "professional-handbook", "travel-magazine"}


def test_public_operation_projects_style():
    from Agent.domain.plan_artifacts.report_operation import public_operation

    record = {
        "operation_id": "op-1", "thread_id": "t-1", "plan_id": "p-1",
        "source_revision_id": "rev-1", "requirements_version": 1,
        "status": "saved", "assessment": "partial", "result_artifact_id": "art-1",
        "reason_code": None, "run_id": "run-1", "created_at": "now",
        "updated_at": "now", "goal": {"style": "travel-magazine"},
    }
    assert public_operation(record)["style"] == "travel-magazine"


@pytest.mark.parametrize("style", ["professional", "magazine"])
def test_public_practical_facts_and_source_notes_survive_parsing_and_rendering(style):
    from Agent.orchestration.report.magazine_report import render_magazine_report_html
    text = ("## 总览\n行程概述\n### 第 1 天\n参观与体验\n"
            "## 实用信息\n场馆通常周二至周日开放，预约通过官方页面办理。\n\n"
            "> 来源：[场馆接待公告](https://example.org/official)；查询：2026-12-05；临时闭馆以公告为准。\n"
            "## 出发前确认\n需电话确认家庭作坊是否接待散客。")
    sections = parse_commentary(text, required_days=1)
    assert "通常周二" in sections.practical
    assert "通常周二" not in sections.uncertain
    assert "是否接待散客" in sections.uncertain
    renderer = render_professional_report_html if style == "professional" else render_magazine_report_html
    html = renderer(build_report_days(_payload(), _records()), sections,
                    title="非遗体验", meta="", assessment="partial")
    assert 'class="practical-evidence"' in html
    assert "场馆通常周二至周日开放" in html
    assert 'href="https://example.org/official"' in html
    assert '<blockquote>' in html and 'font-size:12px' in html


def test_query_metadata_and_unrelated_date_are_not_performance_schedule_evidence():
    payload = _payload(start="19:00", duration=120, heritage=False)
    item = payload["days"][0]["items"][0]
    item["kind"] = "heritage"
    item["heritage_id"] = "h1"
    item["title"] = "易俗大剧院看秦腔演出"
    item["place"] = {"name": "易俗大剧院", "place_id": "p2"}
    records = [{
        "record_id": "r1", "run_id": "run-provider-1", "source": "internet_search",
        "result": {
            "query": {"query": "易俗大剧院 2026-11-04 演出"},
            "queried_at": "2026-11-04T03:00:00+00:00",
            "results": [{"title": "易俗大剧院近期演出盘点", "snippet": (
                "2026年7月30日至31日，每晚7:30开演。"  # 其他日期，不是行程当天
            )}],
        },
    }]
    days = build_report_days(payload, records)
    assert days[0]["items"][0]["time_label"] == "建议"
    assert "演出场次未确认" in days[0]["items"][0]["schedule_note"]


def test_matching_date_in_search_snippet_is_performance_schedule_evidence():
    payload = _payload(start="19:00", duration=120, heritage=False)
    item = payload["days"][0]["items"][0]
    item["kind"] = "heritage"
    item["heritage_id"] = "h1"
    item["title"] = "易俗大剧院看秦腔演出"
    item["place"] = {"name": "易俗大剧院", "place_id": "p2"}
    records = [{
        "record_id": "r1", "run_id": "run-provider-1", "source": "internet_search",
        "result": {
            "queried_at": "2026-11-04T03:00:00+00:00",
            "results": [{"title": "易俗大剧院 11 月 4 日演出",
                         "snippet": "11 月 4 日 19:00 开演秦腔专场。"}],
        },
    }]
    days = build_report_days(payload, records)
    assert days[0]["items"][0]["time_label"] == ""
    assert days[0]["items"][0]["schedule_note"] == ""


def _report_service_with_operation(published, operation=None):
    from types import SimpleNamespace
    from Agent.orchestration.report.report_delivery import ReportDeliveryService
    payload = _payload(start="14:00", duration=30)
    operation = operation or {
        "operation_id": "op-1", "thread_id": "t-1", "plan_id": "p-1",
        "source_revision_id": "rev-1", "requirements_version": 1,
        "goal_state": "formed", "status": "open", "run_id": "run-1",
        "execution_token": "tok", "owner_user_id": "u-1",
        "goal": {"purpose": "draft", "source_message_id": "msg-u",
                 "core_requirements": [], "style": "professional-handbook"},
        "requirements_snapshot": {"requirements": {}},
        "expected_latest_report_id": None,
    }

    class _Ops:
        def get(self, operation_id, actor):
            return operation

        def publish(self, **kwargs):
            published.append(kwargs)
            return {"status": "saved"}

    persistence = SimpleNamespace(
        report_store=_Ops(),
        plan_store=SimpleNamespace(get_revision=lambda revision_id, actor: SimpleNamespace(payload=payload)),
        research_store=SimpleNamespace(list_for_thread=lambda **kwargs: []),
        artifact_store=SimpleNamespace(),
        event_store=SimpleNamespace())
    service = ReportDeliveryService(persistence)
    service._project_saved = lambda result: None
    service.result = lambda operation: {"assessment": "partial", "saved": True}
    return service, operation


def test_save_simplified_blocks_unresolved_edit_failure():
    """保存报告：有未解决失败修改时拒绝且不发布；不能把未保存改动写进报告。"""
    from Agent.core.contracts import ErrorCode
    from Agent.runtime import HarnessRuntimeError

    published = []
    service, _op = _report_service_with_operation(published)
    receipts = {
        "edit_attempts": 2, "edit_successes": 1, "edit_failures": 1,
        "write_status": "ok",
        "unresolved_edit_failures": [
            {"tool": "update_activity", "targets": ["activity:a2"],
             "error": "活动引用不存在"}],
    }
    with pytest.raises(HarnessRuntimeError) as error:
        service.save_simplified(
            operation_id="op-1", actor="u-1", thread_id="t-1", run_id="run-1",
            execution_token="tok", title="标题",
            content="## 总览\n概述\n### 第 1 天\n内容",
            is_cancelled=lambda: False, working_receipts=receipts)
    assert error.value.error.code is ErrorCode.VALIDATION_ERROR
    assert error.value.error.details["kind"] == "report_unresolved_edits"
    assert published == []


def test_save_simplified_proceeds_without_unresolved_failures():
    """无未解决失败回执（含 Ask 恢复后成功回执）时可以保存。"""
    published = []
    service, _op = _report_service_with_operation(published)
    result = service.save_simplified(
        operation_id="op-1", actor="u-1", thread_id="t-1", run_id="run-1",
        execution_token="tok", title="标题",
        content="## 总览\n概述\n### 第 1 天\n内容",
        is_cancelled=lambda: False,
        working_receipts={"edit_attempts": 1, "edit_successes": 1,
                          "write_status": "ok"})
    assert result["saved"] is True
    assert len(published) == 1


class _FakeResearchStore:
    """按查询时间倒序的最小研究库替身（支持 record_ids 过滤与分页）。"""

    def __init__(self, rows):
        self.rows = sorted(rows, key=lambda row: str(row.get("queried_at") or ""),
                           reverse=True)

    def list_for_thread(self, *, thread_id, actor_user_id, record_ids=None,
                        limit=20, offset=0, **kwargs):
        if record_ids is not None:
            wanted = set(record_ids)
            return [dict(row) for row in self.rows
                    if row.get("record_id") in wanted][:limit]
        return [dict(row) for row in self.rows[offset:offset + limit]]


def _report_service_with_research(rows, *, created_at="2026-12-19T09:00:00+00:00"):
    from types import SimpleNamespace
    from Agent.orchestration.report.report_delivery import ReportDeliveryService

    payload = _payload(start="14:00", duration=30)
    operation = {
        "operation_id": "op-1", "thread_id": "t-1", "plan_id": "p-1",
        "source_revision_id": "rev-1", "requirements_version": 1,
        "goal_state": "formed", "status": "open", "run_id": "run-1",
        "execution_token": "tok", "owner_user_id": "u-1", "created_at": created_at,
        "goal": {"purpose": "draft", "source_message_id": "msg-u",
                 "core_requirements": [], "style": "professional-handbook"},
        "requirements_snapshot": {"requirements": {}},
        "expected_latest_report_id": None,
    }
    published = []

    class _Ops:
        def get(self, operation_id, actor):
            return operation

        def publish(self, **kwargs):
            published.append(kwargs)
            return {"status": "saved"}

    persistence = SimpleNamespace(
        report_store=_Ops(),
        plan_store=SimpleNamespace(get_revision=lambda revision_id, actor: SimpleNamespace(payload=payload)),
        research_store=_FakeResearchStore(rows),
        artifact_store=SimpleNamespace(),
        event_store=SimpleNamespace())
    service = ReportDeliveryService(persistence)
    service._project_saved = lambda result: None
    service.result = lambda operation: {"assessment": "partial", "saved": True}
    return service, published


def _frozen_record():
    return {"record_id": "r1", "source": "amap_maps_search_detail",
            "queried_at": "2026-12-18T10:00:00+00:00", "run_id": "run-0",
            "query": {"id": "p1"},
            "result": {"name": "社火博物馆",
                       "open_time": "08:30-12:00 14:00-18:00"}}


def _supplementary_record():
    return {"record_id": "r2", "source": "amap_maps_search_detail",
            "queried_at": "2026-12-19T09:30:00+00:00", "run_id": "run-1",
            "query": {"id": "p1"},
            "result": {"name": "社火博物馆", "open_time": "09:00-12:00"}}


@pytest.mark.parametrize("poi_id,name,expected", [
    ("p1", "社火博物馆", True), ("p2", "社火博物馆", False),
    (None, "社火博物馆停车场", False), (None, "社火博物馆", True),
])
def test_supplementary_hours_check_same_venue_with_saved_hours(poi_id, name, expected):
    from Agent.orchestration.report.simplified_report import supplementary_conflicts

    payload = _payload()
    place = payload["days"][0]["items"][0]["place"]
    place["opening_hours"] = "08:30-18:00"
    update = _supplementary_record()
    update["query"]["id"] = poi_id
    update["result"]["name"] = name
    conflicts = supplementary_conflicts(payload, [_frozen_record()], [update])
    assert bool(conflicts) is expected
    assert place["opening_hours"] == "08:30-18:00"


def test_opening_hours_do_not_choose_between_same_name_branches():
    payload = _payload()
    place = payload["days"][0]["items"][0]["place"]
    place["place_id"] = place["name"]
    record = {"record_id": "r", "source": "amap_maps_text_search", "result": {"pois": [
        {"name": place["name"], "id": "east", "open_time": "09:00-12:00"},
        {"name": place["name"], "id": "west", "open_time": "13:00-18:00"},
    ]}}
    assert not build_report_days(payload, [record])[0]["items"][0]["warning"]
    place["place_id"] = "east"
    assert "开放时间冲突" in build_report_days(payload, [record])[0]["items"][0]["warning"]


def test_supplementary_research_conflict_is_traceable_and_keeps_frozen_facts():
    """报告阶段补查与冻结安排冲突：冻结时间不变、状态降为待确认、来源/时间/版本归档。"""
    from Agent.orchestration.report.simplified_report import supplementary_conflicts

    payload = _payload(start="14:00", duration=30)
    conflict_rows = supplementary_conflicts(
        payload, [_frozen_record()], [_supplementary_record()])
    assert len(conflict_rows) == 1
    assert conflict_rows[0]["kind"] == "opening_hours"
    assert conflict_rows[0]["optional"] is False
    assert "09:00-12:00" in conflict_rows[0]["message"]

    service, published = _report_service_with_research(
        [_frozen_record(), _supplementary_record()])
    result = service.save_simplified(
        operation_id="op-1", actor="u-1", thread_id="t-1", run_id="run-1",
        execution_token="tok", title="标题",
        content="## 总览\n概述\n### 第 1 天\n内容",
        is_cancelled=lambda: False)
    assert result["saved"] is True
    assert result["supplementary_research_count"] == 1
    assert len(published) == 1
    published_call = published[0]
    assert published_call["assessment"] == "needs_decision"
    metadata = published_call["metadata"]
    assert metadata["frozen_research_cutoff"] == "2026-12-19T09:00:00+00:00"
    assert metadata["supplementary_conflict_count"] == 1
    assert metadata["supplementary_research"] == [{
        "record_id": "r2", "source": "amap_maps_search_detail",
        "queried_at": "2026-12-19T09:30:00+00:00", "run_id": "run-1",
        "provider_verified": False}]
    html = published_call["content"]
    # 冻结事实（14:00 开始）未被改写，冲突与补查来源/查询时间明确可见。
    assert "本版补查发现的冲突" in html and "本版补查记录" in html
    assert "09:00-12:00" in html
    assert "2026-12-19 17:30" in html
    assert "14:00" in html
    assert "&lt;script" not in html


def test_report_without_supplementary_research_renders_no_supplement_section():
    service, published = _report_service_with_research([_frozen_record()])
    service.save_simplified(
        operation_id="op-1", actor="u-1", thread_id="t-1", run_id="run-1",
        execution_token="tok", title="标题",
        content="## 总览\n概述\n### 第 1 天\n内容",
        is_cancelled=lambda: False)
    metadata = published[0]["metadata"]
    assert metadata["supplementary_research"] == []
    assert metadata["supplementary_conflict_count"] == 0
    assert published[0]["assessment"] == "complete"
    assert "本版补查记录" not in published[0]["content"]


def test_load_supplementary_research_records_only_after_cutoff():
    from Agent.orchestration.report.report_readiness import (
        load_supplementary_research_records,
    )
    store = _FakeResearchStore([_frozen_record(), _supplementary_record()])
    rows = load_supplementary_research_records(
        store, "t-1", "u-1", cutoff="2026-12-19T09:00:00+00:00")
    assert [row["record_id"] for row in rows] == ["r2"]
    # cutoff 缺失/非法无法证明补查范围 → 返回空
    assert load_supplementary_research_records(store, "t-1", "u-1", cutoff=None) == []
    assert load_supplementary_research_records(store, "t-1", "u-1", cutoff="bad") == []


def test_legacy_goal_with_edit_outcome_still_loads():
    """存量操作 goal 中携带的 edit_outcome 字段仍可正常读取，不做破坏性改写。"""
    from Agent.domain.plan_artifacts.report_operation import ReportGoal

    goal = ReportGoal.model_validate_json(
        '{"purpose":"draft","source_message_id":"msg-u","core_requirements":[],'
        '"style":"professional-handbook","edit_outcome":"applied"}')
    assert goal.purpose == "draft"
    assert goal.edit_outcome == "applied"


def test_meal_coverage_is_per_day_and_free_dining_is_not_a_place_gap():
    from Agent.orchestration.report.report_task_policy import _trip_facts_text
    from Agent.orchestration.report.simplified_report import build_trip_facts
    payload = {
        "schema_version": 10, "requested_days": 3,
        "departure": {"name": "西安市", "place_id": "西安市"},
        "days": [
            {"day_index": 1, "plan_date": "2026-12-18", "items": [
                {"activity_id": "p1", "kind": "poi", "title": "东湖散步",
                 "place": {"name": "东湖", "place_id": "E1"},
                 "provenance": {"source": "model"}},
                {"activity_id": "l1", "kind": "lodging", "title": "住宿",
                 "place": {"name": "东湖", "place_id": "E1"},
                 "provenance": {"source": "model"}},
            ]},
            {"day_index": 2, "plan_date": "2026-12-19", "items": [
                {"activity_id": "d1", "kind": "dining", "title": "午餐：自由用餐/区域候选",
                 "provenance": {"source": "model"}},
                {"activity_id": "r1", "kind": "rest", "title": "午间休息与用餐",
                 "provenance": {"source": "model"}},
                {"activity_id": "l2", "kind": "lodging", "title": "住宿",
                 "place": {"name": "东湖", "place_id": "E1"},
                 "provenance": {"source": "model"}},
            ]},
            {"day_index": 3, "plan_date": "2026-12-20", "items": [
                {"activity_id": "t1", "kind": "transport", "title": "返回西安",
                 "origin": {"name": "东湖", "place_id": "E1"},
                 "destination": {"name": "西安市", "place_id": "西安市"},
                 "mode": "public_transit", "provenance": {"source": "model"}},
            ]},
        ],
    }
    facts = build_trip_facts(payload, [])
    assert facts["coverage"] == {
        "dining_days": [2], "meal_gap_days": [1, 3], "meal_uncovered": True,
    }
    # dining 无具体 POI 不再作为核心地点缺口；rest 的标题不算餐饮锚点。
    plan = ActivityPlan.from_payload(payload)
    assert not any(gap["kind"] == "dining" for gap in plan.delivery_gaps())
    text = _trip_facts_text(facts)
    assert "第 1、3 天" in text and "餐饮锚点" in text


def test_cross_city_implicit_move_enters_delivery_assessment():
    from Agent.orchestration.report.report_task_policy import _trip_facts_text
    from Agent.orchestration.report.simplified_report import build_trip_facts
    payload = {
        "schema_version": 10, "requested_days": 2,
        "departure": {"name": "西安市", "place_id": "西安市"},
        "days": [
            {"day_index": 1, "plan_date": "2026-12-18", "items": [
                {"activity_id": "t1", "kind": "transport", "title": "西安→宝鸡",
                 "origin": {"name": "西安市", "place_id": "西安市"},
                 "destination": {"name": "宝鸡市", "place_id": "宝鸡市"},
                 "mode": "public_transit", "route_record_id": "route-xb",
                 "observation_ids": ["route-xb"], "start_time": "08:00",
                 "duration_minutes": 90, "provenance": {"source": "model"}},
                {"activity_id": "p1", "kind": "poi", "title": "宝鸡青铜器博物院",
                 "place": {"name": "宝鸡市", "place_id": "宝鸡市"},
                 "start_time": "10:30", "duration_minutes": 90,
                 "provenance": {"source": "model"}},
                {"activity_id": "r1", "kind": "rest", "title": "休息",
                 "start_time": "12:30", "duration_minutes": 60,
                 "provenance": {"source": "model"}},
                {"activity_id": "l1", "kind": "lodging", "title": "住宿",
                 "place": {"name": "宝鸡市", "place_id": "宝鸡市"},
                 "provenance": {"source": "model"}},
            ]},
            {"day_index": 2, "plan_date": "2026-12-19", "items": [
                {"activity_id": "p2", "kind": "poi", "title": "西安城墙",
                 "place": {"name": "西安市", "place_id": "西安市"},
                 "start_time": "10:00", "duration_minutes": 90,
                 "provenance": {"source": "model"}},
            ]},
        ],
    }
    records = [
        {"record_id": "route-xb", "run_id": "run-1", "provider_verified": True,
         "source": "lookup_travel_route",
         "query": {"origin": "西安市", "destination": "宝鸡市",
                   "transport_mode": "public_transport"},
         "result": {"result": {"capability": {"state": "available"},
                               "duration_minutes": 90,
                               "transport_mode": "public_transport"}}},
        {"record_id": "loc-xa", "source": "lookup_travel_location",
         "query": {"place": "西安市"},
         "result": {"result": {"location": {"name": "陕西省西安市", "raw_text": "西安市",
                                            "source": "provider", "admin_region": "陕西省西安市"}}}},
        {"record_id": "loc-bj", "source": "lookup_travel_location",
         "query": {"place": "宝鸡市"},
         "result": {"result": {"location": {"name": "陕西省宝鸡市", "raw_text": "宝鸡市",
                                            "source": "provider", "admin_region": "陕西省宝鸡市"}}}},
    ]
    facts = build_trip_facts(payload, records)
    moves = facts["structure"]["important_implicit_moves"]
    assert [(m["day_index"], m["from_city"], m["to_city"]) for m in moves] == [
        (2, "宝鸡市", "西安市")]
    days = build_report_days(payload, records, facts=facts)
    assessment, details = assess_report(ActivityPlan.from_payload(payload), days, facts=facts)
    assert assessment == "partial"
    assert details["reason"] == "cross_city_implicit_move"
    assert "跨城/跨行政区隐式移动" in _trip_facts_text(facts)


def _coordinate_route_payload(records):
    """单日单段交通 + 给定研究记录（含坐标路线与其 POI 证据）。"""
    payload, _ = _trip_payload()
    payload["days"] = payload["days"][:1]
    payload["requested_days"] = 1
    item = payload["days"][0]["items"][0]
    item["route_record_id"] = "r1"
    item["observation_ids"] = ["r1"]
    return payload, records


def _coordinate_route_record(origin, destination):
    return {"record_id": "r1", "run_id": "run-provider-1", "provider_verified": True,
            "source": "lookup_travel_route",
            "query": {"origin": origin, "destination": destination,
                      "transport_mode": "self_driving"},
            "result": {"result": {"capability": {"state": "available"},
                                  "distance_km": 100, "duration_minutes": 60,
                                  "transport_mode": "self_driving",
                                  "information_status": "estimated",
                                  "endpoints": {"origin": {"name": origin, "admin_region": ""},
                                                "destination": {"name": destination,
                                                                "admin_region": ""}}}}}


def test_trip_facts_binds_coordinate_route_to_verified_places():
    """POI 详情坐标 → 路线端点坐标 → 报告事实：同名关联可核验该段路线。"""
    from Agent.orchestration.report.simplified_report import build_trip_facts
    payload, _ = _coordinate_route_payload([
        _coordinate_route_record("108.939645,34.343207", "107.195212,34.347405"),
        {"record_id": "d1", "source": "amap_maps_search_detail",
         "query": {"id": "XY"}, "result": {"name": "咸阳市",
                                          "location": "108.939645,34.343207"}},
        {"record_id": "d2", "source": "amap_maps_search_detail",
         "query": {"id": "FX"}, "result": {"name": "宝鸡市凤翔区",
                                          "location": "107.195212,34.347405"}},
    ])
    facts = build_trip_facts(payload, _)
    assert facts["route"]["status"] == "complete"
    assert facts["route"]["rows"][0]["distance_km"] == 100


def test_trip_facts_rejects_coordinate_route_for_unverified_place():
    """端点坐标没有对应的 POI 证据时，报告不得采信该段路线测量。"""
    from Agent.orchestration.report.simplified_report import build_trip_facts
    payload, records = _coordinate_route_payload([
        _coordinate_route_record("108.939645,34.343207", "107.195212,34.347405"),
        {"record_id": "d1", "source": "amap_maps_search_detail",
         "query": {"id": "XY"}, "result": {"name": "咸阳市",
                                          "location": "108.939645,34.343207"}},
    ])
    facts = build_trip_facts(payload, records)
    assert facts["route"]["status"] == "unavailable"
    assert facts["route"]["unverified"][0]["reason"] == "route_record_direction_mismatch"


def test_trip_facts_rejects_route_after_mode_change():
    """出行方式改变后旧路线证据在报告侧同样失效。"""
    from Agent.orchestration.report.simplified_report import build_trip_facts
    record = _coordinate_route_record("咸阳市", "宝鸡市凤翔区")
    record["query"]["transport_mode"] = "public_transport"
    record["result"]["result"]["transport_mode"] = "public_transport"
    payload, records = _coordinate_route_payload([record])
    facts = build_trip_facts(payload, records)
    assert facts["route"]["status"] == "unavailable"
    assert facts["route"]["unverified"][0]["reason"] == "route_record_mode_mismatch"


class _WindowStore:
    """模拟研究存储的 newest-first 分页与过滤（单页上限 20）。"""

    def __init__(self, rows):
        self.rows = sorted(rows, key=lambda row: str(row.get("queried_at") or ""),
                           reverse=True)
        self.calls = []

    def list_for_thread(self, *, thread_id, actor_user_id, limit=20, offset=0,
                        tool_name=None, record_ids=None, query_text=None, targets=(),
                        target_date=None):
        self.calls.append({"limit": limit, "offset": offset, "tool_name": tool_name,
                           "record_ids": list(record_ids or ()), "query_text": query_text})
        rows = list(self.rows)
        if tool_name:
            rows = [row for row in rows
                    if (row.get("source") or row.get("tool_name")) == tool_name]
        if record_ids:
            wanted = set(record_ids)
            rows = [row for row in rows if row.get("record_id") in wanted]
        if query_text:
            rows = [row for row in rows if query_text in json.dumps(
                [row.get("query"), row.get("result")], ensure_ascii=False, default=str)]
        return rows[offset:offset + limit]


def _window_payload():
    from datetime import datetime, timedelta, timezone

    # 窗口和冻结时点的对照使用同一天的新鲜测量。
    day = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
    payload, records = _trip_payload()
    payload["days"] = payload["days"][:1]
    payload["requested_days"] = 1
    item = payload["days"][0]["items"][0]
    item["route_record_id"] = "r1"
    item["observation_ids"] = ["r1"]
    route = records[0]
    route["queried_at"] = f"{day}T08:00:00+00:00"
    route["query"].update({"origin": "108.939645,34.343207",
                           "destination": "107.195212,34.347405"})
    route["result"]["result"]["endpoints"] = {
        "origin": {"name": "108.939645,34.343207", "admin_region": ""},
        "destination": {"name": "107.195212,34.347405", "admin_region": ""}}
    evidence = [
        {"record_id": "d1", "source": "amap_maps_search_detail",
         "queried_at": f"{day}T07:00:00+00:00", "query": {"id": "XY"},
         "result": {"name": "咸阳市", "location": "108.939645,34.343207"}},
        {"record_id": "d2", "source": "amap_maps_search_detail",
         "queried_at": f"{day}T07:01:00+00:00", "query": {"id": "FX"},
         "result": {"name": "宝鸡市凤翔区", "location": "107.195212,34.347405"}},
    ]
    return payload, route, evidence, day


def test_report_records_keep_referenced_evidence_beyond_window():
    """已冻结工作稿引用的路线与其坐标证据不在最新 200 条内，也必须取回。"""
    from Agent.orchestration.report.report_readiness import (
        load_report_research_records, load_thread_research_records)

    payload, route, evidence, day = _window_payload()
    decoys = [{"record_id": f"x{index}", "source": "amap_maps_text_search",
               "queried_at": f"{day}T09:{index // 60:02d}:{index % 60:02d}+00:00",
               "query": {"keywords": f"无关{index}"}, "result": {"pois": []}}
              for index in range(220)]
    store = _WindowStore([route, *evidence, *decoys])
    newest = load_thread_research_records(store, "thread-1", "actor-1")
    assert "r1" not in {row["record_id"] for row in newest}
    frozen = load_report_research_records(store, "thread-1", "actor-1", payload)
    ids = {row["record_id"] for row in frozen}
    assert {"r1", "d1", "d2"} <= ids
    facts = build_trip_facts(payload, frozen)
    assert facts["route"]["rows"][0]["distance_km"] == 100


def test_report_records_exclude_post_freeze_research():
    """冻结之后新增的同名异地记录不得改变已冻结报告的事实依据。"""
    from Agent.orchestration.report.report_readiness import load_report_research_records

    payload, route, evidence, day = _window_payload()
    conflict = {"record_id": "d3", "source": "amap_maps_search_detail",
                "queried_at": f"{day}T09:00:00+00:00", "query": {"id": "LY"},
                "result": {"name": "咸阳市", "location": "112.454000,34.619000"}}
    store = _WindowStore([route, *evidence, conflict])
    frozen = load_report_research_records(
        store, "thread-1", "actor-1", payload, cutoff=f"{day}T08:30:00+00:00")
    assert "d3" not in {row["record_id"] for row in frozen}
    assert build_trip_facts(payload, frozen)["route"]["rows"][0]["distance_km"] == 100
    unfrozen = load_report_research_records(store, "thread-1", "actor-1", payload)
    assert "d3" in {row["record_id"] for row in unfrozen}
    assert build_trip_facts(payload, unfrozen)["route"]["unverified"][0]["reason"] == (
        "route_record_direction_mismatch")


def test_report_records_supplement_scan_is_bounded():
    """冻结时点过滤不得退化为无界扫描：原始读取量有上限。"""
    from Agent.orchestration.report.report_readiness import load_report_research_records

    payload = _payload()
    rows = [{"record_id": f"x{index}", "source": "amap_maps_text_search",
             "queried_at": f"2026-12-18T10:{index // 60 % 60:02d}:{index % 60:02d}+00:00",
             "query": {"keywords": f"无关{index}"}, "result": {"pois": []}}
            for index in range(1000)]
    store = _WindowStore(rows)
    records = load_report_research_records(
        store, "thread-1", "actor-1", payload, cutoff="2026-12-01T00:00:00+00:00")
    assert records == []
    assert len(store.calls) == 20  # 400 条原始记录上限 / 每页 20
    plain = _WindowStore(rows)
    assert len(load_report_research_records(plain, "thread-1", "actor-1", payload)) == 200
    assert len(plain.calls) == 10


def test_report_records_cutoff_fails_closed_on_missing_timestamps():
    """冻结时点过滤：缺失/非法 queried_at 无法证明早于冻结点 → 不纳入。"""
    from Agent.orchestration.report.report_readiness import load_report_research_records

    payload = _payload()
    rows = [
        {"record_id": "no-time", "source": "amap_maps_text_search",
         "query": {"keywords": "无时间"}, "result": {"pois": []}},
        {"record_id": "bad-time", "source": "amap_maps_text_search",
         "queried_at": "not-a-time", "query": {"keywords": "坏时间"},
         "result": {"pois": []}},
        {"record_id": "ok", "source": "amap_maps_text_search",
         "queried_at": "2026-12-18T07:00:00+00:00",
         "query": {"keywords": "正常"}, "result": {"pois": []}},
    ]
    records = load_report_research_records(
        _WindowStore(rows), "thread-1", "actor-1", payload,
        cutoff="2026-12-18T08:30:00+00:00")
    assert [row["record_id"] for row in records] == ["ok"]
    # cutoff 自身非法也 fail-closed：不能因解析失败退化为不过滤。
    assert load_report_research_records(
        _WindowStore(rows), "thread-1", "actor-1", payload,
        cutoff="not-a-valid-cutoff") == []


def test_route_record_without_explicit_mode_defaults_to_self_driving():
    """路线记录省略 transport_mode 时编辑/自动绑定与报告都按 self_driving。"""
    payload, records = _trip_payload()
    payload["days"] = payload["days"][:1]
    payload["requested_days"] = 1
    records = [records[0]]
    records[0]["query"].pop("transport_mode", None)
    facts = build_trip_facts(payload, records)
    assert facts["route"]["status"] == "complete"
    assert facts["route"]["rows"][0]["distance_km"] == 100


def test_trip_facts_accept_canonical_route_query_mode():
    """查询工具持久化的 canonical driving 与研究记录/报告口径一致，不误判为不匹配。"""
    payload, records = _trip_payload()
    for record in records:
        record["query"]["transport_mode"] = "driving"
    facts = build_trip_facts(payload, records)
    assert facts["route"]["status"] == "complete"
    assert facts["route"]["rows"][0]["distance_km"] == 100


def test_coordinate_evidence_names_are_bidirectional():
    """工作稿坐标/路线地名与反向组合都定向取回坐标证据。"""
    from Agent.orchestration.report.report_readiness import _coordinate_evidence_names

    payload, records = _trip_payload()
    payload["days"] = payload["days"][:1]
    payload["requested_days"] = 1
    item = payload["days"][0]["items"][0]
    route = records[0]
    item["origin"] = {"name": "108.939645,34.343207",
                      "place_id": "108.939645,34.343207"}
    payload["departure"] = {"name": "108.939645,34.343207",
                            "place_id": "108.939645,34.343207"}
    route["query"]["origin"] = "咸阳市"
    route["result"]["result"]["endpoints"] = {
        "origin": {"name": "咸阳市"}, "destination": {"name": "宝鸡市凤翔区"}}
    assert _coordinate_evidence_names(payload, [route]) == ["咸阳市"]
    item["origin"] = {"name": "咸阳市", "place_id": "咸阳市"}
    payload["departure"] = {"name": "咸阳市", "place_id": "咸阳市"}
    route["query"]["origin"] = "108.939645,34.343207"
    route["result"]["result"]["endpoints"] = {
        "origin": {"name": "108.939645,34.343207"},
        "destination": {"name": "宝鸡市凤翔区"}}
    assert _coordinate_evidence_names(payload, [route]) == ["咸阳市"]


@pytest.mark.parametrize("mode", ["walking", "bicycling", "flight"])
def test_non_measurable_transport_does_not_use_stale_driving_measurement(mode):
    """历史残留绑定：步行/骑行/航班不得把自驾测量当自身耗时计入报告。"""
    payload, records = _trip_payload()
    payload["days"] = payload["days"][:1]
    payload["requested_days"] = 1
    item = payload["days"][0]["items"][0]
    item["mode"] = mode
    facts = build_trip_facts(payload, records)
    assert facts["route"]["rows"] == []
    assert facts["route"]["verified_count"] == 0
    assert facts["route"]["status"] == "advisory_only"
    days = build_report_days(payload, records, facts=facts)
    assert "路线尚未测量" in days[0]["items"][0]["route"]
    assert assess_report(ActivityPlan.from_payload(payload), days, facts=facts)[0] == "complete"


def test_single_day_explicit_lodging_is_not_reported_as_not_needed():
    """单日行程含显式住宿活动时不得写“本行程无需住宿”。"""
    from Agent.orchestration.report.professional_report import render_professional_report_html
    from Agent.orchestration.report.simplified_report import build_report_meta

    payload = _payload()
    payload["days"][0]["items"].append({
        "activity_id": "l1", "kind": "lodging", "title": "住宿区域",
        "start_time": "20:00", "duration_minutes": 30,
        "place": {"name": "西安钟楼附近", "place_id": "lodging-1"},
        "lodging_arrangement": "area", "provenance": {"source": "model"},
    })
    facts = build_trip_facts(payload, [])
    assert facts["lodging"]["status"] != "not_needed"
    meta = build_report_meta(payload, {}, facts)
    days = build_report_days(payload, [], facts=facts)
    sections = parse_commentary("## 总览\n概述\n### 第 1 天\n内容", required_days=1)
    html = render_professional_report_html(
        days, sections, title="标题", meta=meta, assessment="complete", facts=facts)
    assert "本行程无需住宿" not in html


def test_cover_requirement_enums_and_trip_end_note_are_readable():
    from Agent.orchestration.report.simplified_report import _human_value
    assert _human_value("companion_group", "couple") == "情侣/夫妻"
    assert _human_value("travel_mode", "public_transport") == "公共交通"
    payload = {
        "schema_version": 10, "requested_days": 1,
        "departure": {"name": "西安", "place_id": "西安"},
        "days": [{"day_index": 1, "plan_date": "2026-12-21", "items": [{
            "activity_id": "end", "kind": "lodging", "title": "返抵西安，行程结束",
            "start_time": "20:00", "duration_minutes": None,
            "place": None, "lodging_arrangement": "none",
            "provenance": {"source": "model"},
        }]}],
    }
    days = build_report_days(payload, [])
    entry = days[0]["items"][0]
    assert entry["kind_cn"] == "行程说明"
    assert entry["structure_gaps"] == []
    assert entry["warning"] == ""

    from Agent.orchestration.report.professional_report import _cover_meta
    default_cover = _cover_meta(
        {"plan_date": {"value": "2026-12-21", "source": "default"}}, days)
    assert "建议日期" in default_cover
    explicit_cover = _cover_meta(
        {"plan_date": {"value": "2026-12-21", "source": "user_input"}}, days)
    assert "建议日期" not in explicit_cover


def test_cover_meta_marks_inferred_values_as_not_user_confirmed():
    """封面推测值（source=inferred）必须标注“系统推测，尚未确认”，
    不能被当成用户确认；magazine 复用同一 _cover_meta 口径。"""
    from Agent.orchestration.report.magazine_report import render_magazine_report_html
    from Agent.orchestration.report.professional_report import _cover_meta
    days = build_report_days(_payload(), [])
    inferred = {
        "plan_date": {"value": "2026-12-21", "source": "inferred"},
        "companion_count": {"value": 2, "source": "inferred"},
        "travel_mode": {"value": "self_driving", "source": "inferred"},
        "budget_range": {"value": "2000 元", "source": "inferred"},
    }
    cover = _cover_meta(inferred, days)
    # 同行/交通/预算加“系统推测，尚未确认”；日期用“建议日期”口径连
    # 来源一起说清。
    assert cover.count("（系统推测，尚未确认）") == 3
    assert "建议日期，系统推测，尚未确认，可调整" in cover
    explicit = {
        "plan_date": {"value": "2026-12-21", "source": "user_input"},
        "companion_count": {"value": 2, "source": "user_input"},
        "travel_mode": {"value": "self_driving", "source": "user_input"},
        "budget_range": {"value": "2000 元", "source": "user_input"},
    }
    user_cover = _cover_meta(explicit, days)
    assert "系统推测" not in user_cover
    assert "建议日期" not in user_cover
    sections = parse_commentary(
        "## 总览\n概述\n### 第 1 天\n内容", required_days=1)
    magazine = render_magazine_report_html(
        days, sections, title="杂志", meta="", assessment="complete",
        requirements=inferred)
    assert magazine.count("（系统推测，尚未确认）") == 3
    assert "建议日期，系统推测，尚未确认，可调整" in magazine


def test_no_lodging_section_does_not_repeat_the_same_sentence():
    from Agent.orchestration.report.professional_report import render_professional_report_html
    from Agent.orchestration.report.simplified_report import build_report_meta

    payload = _payload()
    facts = build_trip_facts(payload, [])
    assert facts["lodging"]["status"] == "not_needed"
    days = build_report_days(payload, [], facts=facts)
    sections = parse_commentary(
        "## 总览\n概述\n### 第 1 天\n内容\n## 住宿\n无需住宿。", required_days=1)
    html = render_professional_report_html(
        days, sections, title="标题", meta=build_report_meta(payload, {}, facts),
        assessment="complete", facts=facts)
    assert html.count("无需住宿") == 1


def test_heritage_binding_stays_in_facts_without_a_project_profile_in_the_handbook():
    """项目资料保留在事实层，出行手册只展示已安排的活动。"""
    from Agent.orchestration.report.professional_report import render_professional_report_html
    from Agent.orchestration.report.simplified_report import build_report_meta

    payload = _payload()
    payload["days"][0]["items"][0]["observation_ids"] = ["h1"]
    records = [{
        "record_id": "h1", "source": "query_heritage_graph",
        "query": {"mode": "projects", "heritage_id": "h1"},
        "result": {"result": {"items": [{
            "heritage_id": "h1", "name": "凤翔木版年画", "level": "国家级",
            "batch": "第一批", "category": "传统美术", "region": "宝鸡市凤翔区"}]}},
    }]
    facts = build_trip_facts(payload, records)
    assert facts["heritage"][0]["name"] == "凤翔木版年画"
    meta = build_report_meta(payload, {}, facts)
    days = build_report_days(payload, records, facts=facts)
    sections = parse_commentary("## 总览\n概述\n### 第 1 天\n内容", required_days=1)
    html = render_professional_report_html(
        days, sections, title="标题", meta=meta, assessment="complete", facts=facts)
    assert facts["heritage"][0]["level"] == "国家级"
    assert "年画体验" in html and "社火博物馆" in html
    assert "非遗项目资料" not in html and "国家级" not in html


def test_report_map_links_and_atlas_follow_verified_coordinates():
    """地图跳转与示意图只用已核实坐标；无坐标不给假链接或伪造点位。"""
    from Agent.orchestration.report.professional_report import (
        _amap_marker_url, _amap_navigation_url, _cover_route_board_html,
        _map_atlas_html,
    )

    place = {"name": "测试馆", "longitude": "107.240000",
             "latitude": "34.360000", "precision": "exact", "navigation": True, "coordinate_system": "GCJ-02"}
    marker = _amap_marker_url(place)
    assert marker.startswith("https://uri.amap.com/marker?position=107.240000,34.360000")
    assert "coordinate=gaode" in marker
    assert _amap_marker_url({**place, "precision": "region"}) == ""
    origin = {"name": "西安", "longitude": "108.94", "latitude": "34.26", "precision": "exact", "navigation": True, "coordinate_system": "GCJ-02"}
    destination = {"name": "宝鸡", "longitude": "107.24", "latitude": "34.36", "precision": "exact", "navigation": True, "coordinate_system": "GCJ-02"}
    assert "mode=car" in _amap_navigation_url(origin, destination, "driving")
    assert "mode=bus" in _amap_navigation_url(origin, destination, "public_transit")
    assert "mode=walk" in _amap_navigation_url(origin, destination, "walking")
    assert _amap_navigation_url(origin, {"name": "无坐标"}, "driving") == ""

    days = [{
        "day": 1, "date": "2026-12-19",
        "items": [
            {"kind": "heritage", "title": "测试馆", "place": "测试馆"},
            {"kind": "transport", "title": "前往测试公园",
             "route": "路线估算：29.4 公里 · 40 分钟"},
            {"kind": "poi", "title": "测试公园", "place": "测试公园"},
            {"kind": "dining", "title": "午餐", "place": ""},
            {"kind": "poi", "title": "未定位点", "place": "未定位点"},
        ],
    }]
    facts = {"places": {
        "测试馆": {**place},
        "测试公园": {**place, "name": "测试公园", "longitude": "107.26",
                     "latitude": "34.38", "precision": "exact"},
    }}
    atlas = _map_atlas_html(days, facts)
    assert "atlas-pin" in atlas and "uri.amap.com/marker" in atlas
    assert "atlas-pin-label" in atlas and "测试馆" in atlas
    assert "路程 29.4 公里 · 40 分钟" in atlas
    assert "未定位：未定位点" in atlas
    assert "未定位餐馆" not in atlas
    assert "位置示意" in atlas and "地图应用" in atlas
    assert "uri.amap.com/navigation" not in atlas
    # 没有两个以上已知坐标时不画伪位置图。
    assert _map_atlas_html(days, {"places": {"测试馆": {**place}}}) == ""
    board = _cover_route_board_html(days)
    assert "cover-board" in board and "DAY 01" in board and "<svg" not in board
    from Agent.orchestration.report.professional_report import _day_stops
    assert _day_stops(days[0]) == ["测试馆", "测试公园", "未定位点"]
    ordered = {"items": [
        {"kind": "heritage", "title": "展馆", "place": "展馆"},
        {"kind": "dining", "title": "午餐", "place": "面馆"},
        {"kind": "poi", "title": "夜市", "place": "夜市"},
    ]}
    assert _day_stops(ordered) == ["展馆", "夜市"]
    meal_only = {"items": [
        {"kind": "dining", "title": "午餐", "place": "面馆"},
        {"kind": "lodging", "title": "住宿", "place": "酒店"},
    ]}
    assert _day_stops(meal_only) == ["面馆", "酒店"]


def test_rag_heritage_notes_are_structured_and_not_truncated_mid_sentence():
    from Agent.orchestration.report.simplified_report import _rag_heritage_notes

    content = ("特征】西府社火以“万人空巷”为特色。一、12种形式；二、全民参与。"
               "【重要价值】西府社火是北方社火民俗核心代表。承载三千余年传统。"
               "【存续状况】存续状况相对稳定。宝鸡各县区保有活跃社火队。")
    notes = _rag_heritage_notes(content)
    assert [note["label"] for note in notes] == ["特征", "重要价值", "存续状况"]
    assert notes[0]["text"].startswith("西府社火以“万人空巷”为特色")
    assert "特征】" not in notes[0]["text"]
    long_text = _rag_heritage_notes("【特色】" + "很长的介绍。" * 40)[0]["text"]
    assert long_text.endswith("…") and "。…" in long_text


def test_supplementary_html_escapes_injection():
    from Agent.orchestration.report.professional_report import _supplementary_html

    html = _supplementary_html({
        "conflicts": [{
            "day": 1, "activity_title": "<script>alert(1)</script>",
            "message": "开放时间冲突：当前行程排 14:00，<img src=x onerror=alert(1)>",
            "optional": False,
        }],
        "records": [{
            "source": "<b>来源</b>", "query": "\"<script>x</script>",
            "queried_at": "2026-12-19 17:30",
        }],
    })
    assert "<script>" not in html and "<img" not in html and "<b>" not in html
    assert "&lt;script&gt;" in html and "&lt;img" in html
    assert "当前行程排 14:00" in html



def test_place_coordinates_drop_same_name_ambiguity_and_administrative_labels():
    from Agent.orchestration.report.simplified_report import (
        build_report_days, build_report_meta, build_trip_facts, parse_commentary,
    )
    from Agent.orchestration.report.professional_report import render_professional_report_html

    payload, _ = _coordinate_route_payload([
        _coordinate_route_record("108.939645,34.343207", "107.195212,34.347405"),
        {"record_id": "d1", "run_id": "run-provider-1", "provider_verified": True,
         "source": "amap_maps_search_detail", "query": {"id": "XY"},
         "result": {"name": "咸阳市", "location": "108.939645,34.343207"}},
        {"record_id": "d2", "run_id": "run-provider-1", "provider_verified": True,
         "source": "amap_maps_search_detail", "query": {"id": "FX"},
         "result": {"name": "宝鸡市凤翔区", "location": "107.195212,34.347405"}},
        {"record_id": "z1", "run_id": "run-provider-1", "provider_verified": True,
         "source": "amap_maps_text_search", "query": {"keywords": "钟楼"},
         "result": {"pois": [{"name": "钟楼", "location": "108.94,34.26", "city": "西安市"}]}},
        {"record_id": "z2", "run_id": "run-provider-1", "provider_verified": True,
         "source": "amap_maps_text_search", "query": {"keywords": "钟楼"},
         "result": {"pois": [{"name": "钟楼", "location": "107.24,34.36", "city": "宝鸡市"}]}},
    ])
    payload["days"][0]["items"].append({
        "activity_id": "p-clock", "kind": "poi", "title": "钟楼",
        "start_time": "14:00", "duration_minutes": 60,
        "place": {"name": "钟楼", "place_id": "钟楼"},
        "provenance": {"source": "model"},
    })
    payload["days"][0]["items"].append({
        "activity_id": "p-city", "kind": "poi", "title": "咸阳市区",
        "start_time": "15:30", "duration_minutes": 30,
        "place": {"name": "咸阳市", "place_id": "咸阳市"},
        "provenance": {"source": "model"},
    })
    facts = build_trip_facts(payload, _)
    # 同名地点出现相距较远的两个坐标：不猜、不生成链接。
    assert "钟楼" not in facts["places"]
    assert "咸阳市" not in facts["places"]
    assert "宝鸡市凤翔区" not in facts["places"]
    days = build_report_days(payload, _, facts=facts)
    sections = parse_commentary(
        "## 总览" + chr(10) + "概述" + chr(10) + "### 第 1 天" + chr(10) + "内容",
        required_days=1)
    html = render_professional_report_html(
        days, sections, title="标题", meta=build_report_meta(payload, {}, facts),
        assessment="complete", facts=facts)
    assert "uri.amap.com/navigation" not in html
    assert "uri.amap.com/marker" not in html


def test_complete_label_and_distance_rounding_do_not_overclaim():
    from Agent.domain.plan_artifacts.report_operation import (
        _ASSESSMENT_LABELS, assessment_label,
    )
    from Agent.orchestration.report.simplified_report import _format_distance
    assert _ASSESSMENT_LABELS["complete"] == "行程攻略 · 内容已保存"
    assert "最终" not in _ASSESSMENT_LABELS["complete"]
    assert assessment_label("complete", "draft") == "意向预览 · 内容已保存"
    assert "完整攻略" not in assessment_label("complete", "draft")
    assert "最终" not in assessment_label("complete", "draft")
    assert assessment_label("partial", "draft") == "意向预览 · 部分安排待补齐"
    assert assessment_label("needs_decision", "draft") == "意向预览 · 需要先确认"
    assert assessment_label("complete", "executable") == "出行攻略 · 内容已保存"
    assert assessment_label("partial", "executable") == "出行攻略 · 部分安排待补齐"
    assert _format_distance(29.353) == "29.4"
    assert _format_distance(35.171) == "35.2"
    assert _format_distance(6.0) == "6"
    assert _format_distance(None) == "—"


def test_cover_meta_companion_count_unit_and_solo_dedup():
    from Agent.orchestration.report.professional_report import _cover_meta
    from Agent.orchestration.report.magazine_report import render_magazine_report_html
    days = build_report_days(_payload(), [])
    requirements = {
        "companion_count": {"value": 1, "source": "user_input"},
        "companion_group": {"value": "solo", "source": "user_input"},
    }
    cover = _cover_meta(requirements, days)
    assert "1 · 一个人" not in cover
    assert "<strong>1 人</strong>" in cover
    requirements["companion_count"] = {"value": 2, "source": "user_input"}
    requirements["companion_group"] = {"value": "friends", "source": "user_input"}
    cover2 = _cover_meta(requirements, days)
    assert "2 人 · 朋友结伴" in cover2
    sections = parse_commentary("## 总览\n概述\n### 第 1 天\n内容", required_days=1)
    magazine = render_magazine_report_html(
        days, sections, title="同行", meta="", assessment="complete",
        requirements=requirements)
    assert "2 人 · 朋友结伴" in magazine
