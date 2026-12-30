# -*- coding: utf-8 -*-
"""工作台与报告单一评估服务的一致性契约。

同一行程事实下：
- ``Assessment.for_workspace()`` 与 ``for_report()`` 的判定档位与
  issue counts 必须一致（不允许出现两处分叉）；
- 报告层研究记录发现的开放时间冲突/班次证据问题必须同时出现在工作台
  findings 与 pending 计数（避免报告 needs_decision 而工作台
  findings=[] / pending=0）；
- 严重度只加严不放宽：补充证据与预测保守下限都不允许降档。
"""
from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.itinerary.working_plan import delivery_status, working_view
from Agent.domain.itinerary.workspace_assessment import (
    STATE_SEVERITY,
    assess_workspace,
    report_workspace_facts,
    working_workspace_facts,
)
from Agent.domain.plan_artifacts.report_operation import CoreRequirement, ReportGoal
from Agent.domain.planning_draft.planning import (
    PlanningDraft, PlanningDraftStatus, PlanningRequirements,
)
from Agent.orchestration.report.report_delivery import _report_issue_counts
from Agent.orchestration.report.report_readiness import predict_report_readiness
from Agent.orchestration.report.simplified_report import (
    assess_report, build_report_days, build_trip_facts, route_coverage_summary,
)

THREAD = "thread-assessment"
ACTOR = "u-assessment"


def _requirements(**fields):
    requirements = PlanningRequirements()
    for name, value in fields.items():
        requirements = requirements.with_update(name, value, "user_input")
    return requirements


def _draft(version=1):
    return PlanningDraft(
        draft_id=str(uuid4()), thread_id=THREAD, actor_user_id=ACTOR,
        status=PlanningDraftStatus.COLLECTING,
        requirements=_requirements(
            departure_location="西安", travel_days=1, travel_mode="public_transport"),
        manual_preferences=(), favorite_preferences=(), version=version,
        created_at="2026-09-28T00:00:00+00:00", updated_at="2026-09-28T00:00:00+00:00",
    )


def _payload(day_items, *, requested_days=1, plan_date="2026-12-14",
             requirements_version=1, round_trip_required=False):
    return {
        "schema_version": 10,
        "requirements_version": requirements_version,
        "requested_days": requested_days,
        "departure": {"place_id": "西安", "name": "西安"},
        "round_trip_required": round_trip_required,
        "days": [{"day_index": 1, "plan_date": plan_date, "items": day_items}],
    }


def _plan_and_revision(payload):
    plan = ActivityPlan.from_payload(payload)
    revision = SimpleNamespace(revision_id="rev-assess", payload=payload)
    return plan, revision


def test_snapshot_checks_limited_hours_and_excluded_services_in_both_views():
    from Agent.domain.itinerary.visit_scope import VisitScope
    for fields, duration, kind, state in [
        ({"time_windows": ["2@10:00-11:00"]}, 60, "poi", "needs_decision"),
        ({"time_windows": ["1@10:00-11:00"]}, 61, "poi", "needs_decision"),
        ({"time_windows": ["1@10:00-11:00"]}, 60, "poi", "complete"),
        ({"time_windows": ["1@10:00-11:00"]}, None, "poi", "partial"),
        ({"time_windows": ["1@10:00-11:00", "1@14:00-15:00"]}, 60, "poi", "partial"),
        ({"self_arranged": ["餐饮"]}, 60, "dining", "needs_decision"),
    ]:
        payload = _payload([{"kind": kind, "title": "活动", "activity_id": "a",
                             "place": {"name": "广场", "place_id": "p"},
                             "start_time": "10:00", "duration_minutes": duration,
                             "provenance": {"source": "model"}}])
        VisitScope.from_requirements(_requirements(**fields)).apply(payload)
        plan, revision = _plan_and_revision(payload)
        assert delivery_status(_draft(), revision, plan)["report_readiness"] == state
        assert predict_report_readiness(payload, [])["readiness"] == state
        VisitScope.from_requirements(PlanningRequirements()).apply(payload)
        assert "visit_scope" not in payload


def _museum_hours_records(name="社火博物馆"):
    return [{
        "record_id": "r-hours", "source": "amap_maps_search_detail",
        "result": {"name": name, "open_time": "14:00-18:00"},
    }]


def test_probe_opening_hours_conflict_no_longer_forks_between_engines():
    """营业时间只在研究记录中时（行程 09:00 早于 14:00 开馆），两层判定一致。

    报告判 needs_decision 时，工作台 findings 与 pending_count 必须同样
    反映该冲突（不能只覆盖 readiness 而 findings=[]、pending=0），且两
    投影计数一致。
    """
    payload = _payload([{
        "activity_id": "a1", "kind": "poi", "title": "参观博物馆",
        "place": {"place_id": "p1", "name": "社火博物馆"},
        "start_time": "09:00", "duration_minutes": 120,
        "provenance": {"source": "model"},
    }])
    plan, revision = _plan_and_revision(payload)
    draft = _draft()
    records = _museum_hours_records()

    prediction = predict_report_readiness(payload, records)
    assert prediction["readiness"] == "needs_decision"

    view = working_view(draft, SimpleNamespace(plan_id="p1", latest_report_id=None),
                        revision, plan, report_prediction=prediction)
    assert view["delivery"]["report_readiness"] == "needs_decision"
    conflict_rows = [row for row in view["findings"]
                     if row.get("code") == "opening_hours_conflict"]
    assert [row.get("activity_id") for row in conflict_rows] == ["a1"]
    assert view["delivery"]["issue_counts"] == {
        "pending_count": 1, "route_unmeasured_count": 0, "verification_count": 0}

    facts = build_trip_facts(payload, records)
    days = build_report_days(payload, records, facts)
    report_state, details = assess_report(plan, days, goal=None, facts=facts)
    assert report_state == "needs_decision"
    assert details["reason"] == "frozen_itinerary_conflict"
    report_counts = _report_issue_counts(plan, facts, days)
    assert report_counts == view["delivery"]["issue_counts"]


def test_place_hours_conflict_is_counted_once_across_engines():
    """place.opening_hours 已在结构 findings 与报告 days 各产生一行冲突：
    合并后同一活动只计一次（历史报告计数会把同一冲突计两次）。"""
    payload = _payload([{
        "activity_id": "a1", "kind": "poi", "title": "参观博物馆",
        "place": {"place_id": "p1", "name": "社火博物馆",
                  "opening_hours": "周一至周日 09:00-12:00,15:00-18:00"},
        "start_time": "13:30", "duration_minutes": 120,
        "provenance": {"source": "model"},
    }])
    plan, revision = _plan_and_revision(payload)
    draft = _draft()
    status = delivery_status(draft, revision, plan)
    assert status["report_readiness"] == "needs_decision"
    assert status["issue_counts"]["pending_count"] == 1

    facts = build_trip_facts(payload, [])
    days = build_report_days(payload, [], facts)
    counts = _report_issue_counts(plan, facts, days)
    assert counts == status["issue_counts"]
    assert assess_report(plan, days, facts=facts)[0] == "needs_decision"


def test_booking_restricted_counts_once_and_real_opening_conflict_still_counts():
    """闭馆/名额受限等纯场次状态：decision 发现统一由
    core_experience_unverified 承载（pending=1，不再与
    opening_hours_conflict 行重复）；真实开放时段冲突仍按
    opening_hours_conflict 单独计数。"""
    payload = _payload([{
        "activity_id": "a1", "kind": "poi", "title": "观看演出",
        "place": {"place_id": "p1", "name": "甲剧场"},
        "start_time": "14:00", "duration_minutes": 90,
        "provenance": {"source": "model"},
    }])
    plan, revision = _plan_and_revision(payload)
    draft = _draft()
    note = "对应场次有名额或接待限制，不能保证入场。"
    days = [{"day": 1, "items": [{
        "activity_id": "a1", "kind": "poi", "title": "观看演出",
        "opening_warning": "", "warning": "",
        "schedule_note": note, "schedule_state": "booking_restricted",
        "optional": False}], "inactive_items": []}]
    counts = _report_issue_counts(plan, {}, days)
    assert counts["pending_count"] == 1
    state, details = assess_report(plan, days)
    assert state == "needs_decision"
    assert details["reason"] == "frozen_itinerary_conflict"

    # 工作台侧：预测携带同一场次状态时同样只出一行 decision finding。
    prediction = {
        "readiness": "needs_decision", "reason": "frozen_itinerary_conflict",
        "performance_unverified": [{
            "day": 1, "activity_id": "a1", "title": "观看演出",
            "schedule_note": note, "schedule_state": "booking_restricted"}],
    }
    view = working_view(draft, SimpleNamespace(plan_id="p1", latest_report_id=None),
                        revision, plan, report_prediction=prediction)
    decision_rows = [row for row in view["findings"] if row.get("category") == "decision"]
    assert [(row.get("code"), row.get("activity_id")) for row in decision_rows] == [
        ("core_experience_unverified", "a1")]
    assert view["delivery"]["issue_counts"]["pending_count"] == 1
    assert view["delivery"]["report_readiness"] == "needs_decision"

    # 真实开放时段冲突与场次状态并存：两行各计（opening + experience）。
    days_with_opening = [{"day": 1, "items": [{
        **days[0]["items"][0],
        "opening_warning": "开放时间冲突：当前行程排 14:00–15:30，未在开放时段内",
        "warning": "开放时间冲突"}], "inactive_items": []}]
    counts_both = _report_issue_counts(plan, {}, days_with_opening)
    assert counts_both["pending_count"] == 2


def test_schedule_evidence_issue_reaches_workspace_findings_and_counts():
    """班次证据不成立（日期/来源不适用）在报告是 needs_decision，工作台
    findings/pending 同步反映同一问题。"""
    payload = _payload([
        {
            "activity_id": "a1", "kind": "poi", "title": "华阴景点",
            "place": {"place_id": "华阴", "name": "华阴"},
            "start_time": "10:00", "duration_minutes": 60,
            "provenance": {"source": "model"},
        },
        {
            "activity_id": "t1", "kind": "transport", "title": "高铁返程",
            "origin": {"place_id": "华阴", "name": "华阴"},
            "destination": {"place_id": "西安", "name": "西安"},
            "mode": "rail", "start_time": "18:00", "duration_minutes": 90,
            "schedule": {"service": "G001", "origin": "华阴", "destination": "西安",
                         "departure_time": "18:00", "arrival_time": "19:30",
                         "basis": "reference", "service_date": "2026-12-13",
                         "record_id": "r-missing"},
            "route_record_id": None, "observation_ids": ["r-missing"],
            "provenance": {"source": "model"},
        },
    ])
    plan, revision = _plan_and_revision(payload)
    draft = _draft()
    records = []
    prediction = predict_report_readiness(payload, records)
    assert prediction["readiness"] == "needs_decision"
    view = working_view(draft, SimpleNamespace(plan_id="p1", latest_report_id=None),
                        revision, plan, report_prediction=prediction)
    assert view["delivery"]["report_readiness"] == "needs_decision"
    issue_rows = [row for row in view["findings"]
                  if row.get("code") == "schedule_evidence_invalid"]
    assert [row.get("activity_id") for row in issue_rows] == ["t1"]
    assert view["delivery"]["issue_counts"]["pending_count"] >= 1
    facts = build_trip_facts(payload, records)
    days = build_report_days(payload, records, facts)
    assert assess_report(plan, days, facts=facts)[0] == "needs_decision"
    assert _report_issue_counts(plan, facts, days) == view["delivery"]["issue_counts"]


def test_for_workspace_and_for_report_agree_on_state_and_counts():
    """直接对齐两个投影：同一 WorkspaceFacts 下 state 与 counts 一致。"""
    payload = _payload([
        {
            "activity_id": "t1", "kind": "transport", "title": "公交去华阴",
            "origin": {"place_id": "西安", "name": "西安"},
            "destination": {"place_id": "华阴", "name": "华阴"},
            "mode": "public_transit", "start_time": "09:00",
            "provenance": {"source": "model"},
        },
        {
            "activity_id": "a1", "kind": "poi", "title": "华山景点",
            "place": {"place_id": "p1", "name": "华山景区"},
            "start_time": "11:00", "duration_minutes": 120,
            "provenance": {"source": "model"},
        },
    ])
    plan = ActivityPlan.from_payload(payload)
    facts_dict = build_trip_facts(payload, [])
    days = build_report_days(payload, [], facts_dict)
    facts = report_workspace_facts(plan, days, facts=facts_dict)
    assessment = assess_workspace(facts)
    state, details = assessment.for_report()
    workspace = assessment.for_workspace()
    assert state == assessment.state == workspace["report_readiness"]
    assert workspace["issue_counts"] == assessment.issue_counts
    assert details["reason"] == assessment.reason
    # 与两个历史消费入口的结果一致（报告计数函数、工作台 delivery）。
    assert _report_issue_counts(plan, facts_dict, days) == assessment.issue_counts
    status = delivery_status(_draft(), SimpleNamespace(revision_id="r", payload=payload), plan)
    assert status["issue_counts"] == assessment.issue_counts


def test_route_unmeasured_count_is_single_sourced():
    """路线未测量数：coverage 汇总、报告计数、工作台 delivery 三处同值。"""
    payload = _payload([
        {
            "activity_id": "t1", "kind": "transport", "title": "公交：西安 → 华阴",
            "origin": {"place_id": "西安", "name": "西安"},
            "destination": {"place_id": "华阴", "name": "华阴"},
            "mode": "public_transit", "start_time": "09:00",
            "provenance": {"source": "model"},
        },
        {
            "activity_id": "t2", "kind": "transport", "title": "打车：华阴 → 华山",
            "origin": {"place_id": "华阴", "name": "华阴"},
            "destination": {"place_id": "华山", "name": "华山"},
            "mode": "driving", "start_time": "10:00", "route_record_id": "r2",
            "observation_ids": ["r2"], "provenance": {"source": "model"},
        },
    ])
    records = [{
        "record_id": "r2", "source": "lookup_travel_route", "provider_verified": True,
        "query": {"origin": "华阴", "destination": "华山", "transport_mode": "self_driving"},
        "result": {"result": {"distance_km": None, "duration_minutes": None,
                              "capability": {"state": "available", "provider": "amap"},
                              "endpoints": {"origin": {"precision": "exact"},
                                            "destination": {"precision": "exact"}}}},
    }]
    plan, revision = _plan_and_revision(payload)
    draft = _draft()
    facts_dict = build_trip_facts(payload, records)
    days = build_report_days(payload, records, facts_dict)
    coverage = route_coverage_summary(facts_dict)
    assert coverage["route_unmeasured_count"] == 2

    prediction = predict_report_readiness(payload, records)
    view = working_view(draft, SimpleNamespace(plan_id="p1", latest_report_id=None),
                        revision, plan, report_prediction=prediction)
    counts = _report_issue_counts(plan, facts_dict, days)
    assert view["delivery"]["issue_counts"]["route_unmeasured_count"] == 2
    assert counts["route_unmeasured_count"] == coverage["route_unmeasured_count"] == 2

    assessment = assess_workspace(report_workspace_facts(
        plan, days, facts=facts_dict))
    assert assessment.issue_counts == counts


def _workspace_facts_for(payload, plan, **overrides):
    base = dict(
        return_fact=plan.return_fact(),
        item_kinds={item.activity_id: item.kind
                    for day in plan.days for item in day.items},
        requested_days=(1,), planned_days=(1,), missing_days=(),
        requested_days_known=True,
        itinerary_state="ready", activity_count=1, readiness_ready=True,
        has_revision=True, revision_id="r", requirements_version=1,
        blockers=(), missing_requirement_labels=(),
        delivery_gaps=(), optional_dependencies=(), lodging={},
        important_implicit_moves=(), meal_gap_days=(),
    )
    base.update(overrides)
    return working_workspace_facts(
        plan, [item.model_dump() for item in plan.findings()], **base)


def test_additional_evidence_never_lowers_severity_and_prediction_never_upgrades():
    """severity 不降属性：补充证据（开放时间冲突/班次问题/体验未确认）
    不允许降低档位；预测保守下限只加严——complete 不把 partial/
    needs_decision 放宽，needs_decision 只加严不降档。"""
    from dataclasses import replace

    payload = _payload([{
        "activity_id": "a1", "kind": "poi", "title": "参观景点",
        "place": {"place_id": "p1", "name": "景点"},
        "start_time": "10:00", "duration_minutes": 60,
        "provenance": {"source": "model"},
    }])
    plan = ActivityPlan.from_payload(payload)
    base_facts = _workspace_facts_for(payload, plan)
    base_state = assess_workspace(base_facts).state

    with_conflict = replace(base_facts, opening_conflicts=(
        {"day": 1, "activity_id": "a1", "title": "参观景点",
         "warning": "开放时间冲突：当前行程排 10:00–11:00，未在开放时段内",
         "optional": False},))
    assert STATE_SEVERITY[assess_workspace(with_conflict).state] > STATE_SEVERITY[base_state]

    with_schedule = replace(base_facts, schedule_issues=(
        {"day_index": 1, "activity_id": "a1", "message": "班次证据不适用"},))
    assert STATE_SEVERITY[assess_workspace(with_schedule).state] > STATE_SEVERITY[base_state]

    # partial 基线：预测 complete 不放宽（不升回 complete）。
    partial_facts = replace(base_facts, delivery_gaps=(
        {"day": 1, "title": "参观景点", "missing": ["place", "start_time"]},))
    assert assess_workspace(partial_facts).state == "partial"
    assert assess_workspace(replace(
        partial_facts, predicted_state="complete")).state == "partial"

    # needs_decision 基线：预测 complete 不降档，needs_decision 只加严。
    needs_facts = with_conflict
    assert assess_workspace(needs_facts).state == "needs_decision"
    assert assess_workspace(replace(
        needs_facts, predicted_state="complete")).state == "needs_decision"
    upgraded = assess_workspace(replace(
        base_facts, predicted_state="needs_decision",
        predicted_reason="frozen_itinerary_conflict"))
    assert upgraded.state == "needs_decision"
    assert upgraded.reason == "frozen_itinerary_conflict"
    assert upgraded.for_workspace().get("report_readiness_reason") == \
        "frozen_itinerary_conflict"


def test_goal_rules_never_lower_severity_and_can_upgrade_partial_rules():
    """goal 单调性：同一事实下有 goal 的档位不低于无 goal；goal 未满足
    核心要求可把 route_status=partial 加严为 needs_decision。"""
    from dataclasses import replace

    payload = _payload([{
        "activity_id": "a1", "kind": "poi", "title": "参观景点",
        "place": {"place_id": "p1", "name": "景点"},
        "start_time": "10:00", "duration_minutes": 60,
        "provenance": {"source": "model"},
    }])
    plan = ActivityPlan.from_payload(payload)
    base_facts = _workspace_facts_for(payload, plan)
    unmet_return = ReportGoal(
        purpose="executable", source_message_id="msg-u",
        core_requirements=(CoreRequirement(
            statement="第 2 天返回西安", kind="return", day_index=2),))
    advisory_goal = ReportGoal(
        purpose="draft", source_message_id="msg-u",
        core_requirements=(CoreRequirement(statement="轻松节奏", kind="other"),))

    without_goal = assess_workspace(replace(base_facts, goal=None))
    with_unmet = assess_workspace(replace(base_facts, goal=unmet_return))
    with_advisory = assess_workspace(replace(base_facts, goal=advisory_goal))
    assert STATE_SEVERITY[with_unmet.state] >= STATE_SEVERITY[without_goal.state]
    assert STATE_SEVERITY[with_advisory.state] == STATE_SEVERITY[without_goal.state]
    assert with_unmet.state == "needs_decision"
    assert with_unmet.reason == "core_return_unmet"

    # route_status=partial + goal 未满足返程：取更高档 needs_decision。
    combo = assess_workspace(replace(base_facts, route_status="partial",
                                     goal=unmet_return))
    assert combo.state == "needs_decision"
    assert combo.reason == "core_return_unmet"


def test_report_side_unknown_requested_days_is_partial():
    """报告侧 requested_days 未知的行程不再判 complete（与工作台
    "未定天数不得声称完整"同一口径）。"""
    payload = {
        "schema_version": 10, "requirements_version": 1,
        "departure": {"place_id": "西安", "name": "西安"},
        "days": [{"day_index": 1, "plan_date": "2026-12-14", "items": [{
            "activity_id": "a1", "kind": "poi", "title": "参观景点",
            "place": {"place_id": "p1", "name": "景点"},
            "start_time": "10:00", "duration_minutes": 60,
            "provenance": {"source": "model"},
        }]}],
    }
    assert "requested_days" not in payload
    plan = ActivityPlan.from_payload(payload)
    state, details = assess_report(plan, build_report_days(payload, []))
    assert state == "partial"
    assert details["reason"] == "requested_days_unknown"


def test_unified_findings_merge_is_idempotent():
    """同一输入重复合并得到同一结果（工作台视图与 delivery 各合并一次）。"""
    payload = _payload([{
        "activity_id": "a1", "kind": "poi", "title": "参观博物馆",
        "place": {"place_id": "p1", "name": "社火博物馆"},
        "start_time": "09:00", "duration_minutes": 120,
        "provenance": {"source": "model"},
    }])
    plan = ActivityPlan.from_payload(payload)
    report_view = {
        "route_unverified": [],
        "route_time_conflicts": [],
        "schedule_issues": [],
        "opening_conflicts": [{"day": 1, "activity_id": "a1", "title": "参观博物馆",
                               "message": "开放时间冲突", "optional": False}],
        "experience_states": [],
        "supplementary_conflicts": [],
    }
    structural = [item.model_dump() for item in plan.findings()]
    from Agent.domain.itinerary.workspace_assessment import unified_findings
    once = unified_findings(structural, plan=plan, report=report_view)
    twice = unified_findings(once, plan=plan, report=report_view)
    assert once == twice
    codes = sorted(row["code"] for row in once)
    assert codes.count("opening_hours_conflict") == 1


def test_report_side_empty_day_not_counted_as_planned():
    """报告与工作台同口径：items 为空的白天不算已安排，不得判 complete。"""
    payload = {
        "schema_version": 10, "requirements_version": 1, "requested_days": 2,
        "departure": {"place_id": "西安", "name": "西安"},
        "days": [
            {"day_index": 1, "plan_date": "2026-12-14", "items": [{
                "activity_id": "a1", "kind": "poi", "title": "参观景点",
                "place": {"place_id": "p1", "name": "景点"},
                "start_time": "10:00", "duration_minutes": 60,
                "provenance": {"source": "model"},
            }]},
            {"day_index": 2, "plan_date": "2026-12-15", "items": []},
        ],
    }
    plan = ActivityPlan.from_payload(payload)
    days = build_report_days(payload, [])
    state, details = assess_report(plan, days)
    assert state == "partial"
    facts = report_workspace_facts(plan, days)
    assert list(facts.missing_day_indices) == [2]
