# -*- coding: utf-8 -*-
"""简化融合版报告核心的契约测试。"""
from __future__ import annotations

import pytest

from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.plan_artifacts.report_operation import CoreRequirement, ReportGoal
from Agent.orchestration.simplified_report import (
    assess_report, build_report_days, parse_commentary, render_report_html,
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


def test_parse_commentary_requires_overview_and_all_days():
    with pytest.raises(ValueError, match="总览"):
        parse_commentary("### 第 1 天\n内容", required_days=1)
    with pytest.raises(ValueError, match="第 2 天"):
        parse_commentary("## 总览\n概述\n### 第 1 天\n内容", required_days=2)
    sections = parse_commentary(
        "## 总览\n概述\n### 第 1 天\n第一天\n## 住宿与预算\n预算\n"
        "## 出发前清单\n清单\n## 待核实\n待核实", required_days=1)
    assert sections.overview == "概述"
    assert sections.day_notes[1] == "第一天"
    assert sections.budget == "预算"


def test_render_escapes_model_html_and_fills_template():
    payload = _payload(start="14:00", duration=30)
    days = build_report_days(payload, _records())
    sections = parse_commentary(
        "## 总览\n<script>alert(1)</script>概述\n### 第 1 天\n内容",
        required_days=1)
    html = render_report_html(days, sections, title="<b>标题</b>",
                              meta="副标题", assessment="complete")
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert "{{" not in html
    assert "已保存" in html
    assert 'class="day"' in html


def test_save_simplified_does_not_report_success_when_publish_is_superseded():
    from types import SimpleNamespace

    from Agent.core.contracts import ErrorCode
    from Agent.orchestration.report_delivery import ReportDeliveryService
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
    from Agent.orchestration.report_delivery import ReportDeliveryService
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


@pytest.mark.parametrize("text,expected", [
    ("第 1 天的午餐预算再省一点，其他安排保持不变", True),
    ("把第2天住宿换成便宜一点的酒店", True),
    ("把总览写得更简洁，不要改行程", False),
    ("把第4天说明写详细一点", False),
    ("重新生成一版攻略，行程不变", False),
])
def test_itinerary_change_intent_is_narrow(text, expected):
    from Agent.orchestration.report_delivery import itinerary_change_requested
    assert itinerary_change_requested(text) is expected


def test_save_rejects_itinerary_change_when_source_revision_is_unchanged():
    from types import SimpleNamespace

    from Agent.core.contracts import ErrorCode
    from Agent.orchestration.report_delivery import ReportDeliveryService
    from Agent.runtime import HarnessRuntimeError

    payload = _payload(start="14:00", duration=30)
    goal = _goal(kind="include_heritage").model_dump(mode="json")
    operation = {
        "operation_id": "op-1", "thread_id": "t-1", "plan_id": "p-1",
        "source_revision_id": "rev-1", "requirements_version": 1,
        "goal_state": "formed", "status": "open", "run_id": "run-1",
        "execution_token": "tok", "owner_user_id": "u-1", "goal": goal,
        "expected_latest_report_id": "art-1",
        "requirements_snapshot": {"requirements": {}},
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
        research_store=SimpleNamespace(list_for_thread=lambda **kwargs: []),
        artifact_store=SimpleNamespace(
            get=lambda artifact_id, actor: SimpleNamespace(
                metadata={"source_revision_id": "rev-1"})),
        event_store=SimpleNamespace())
    service = ReportDeliveryService(persistence)
    with pytest.raises(HarnessRuntimeError) as error:
        service.save_simplified(
            operation_id="op-1", actor="u-1", thread_id="t-1", run_id="run-1",
            execution_token="tok", title="标题",
            content="## 总览\n概述\n### 第 1 天\n内容",
            is_cancelled=lambda: False,
            user_input="第 1 天的午餐预算再省一点，其他安排保持不变")
    assert error.value.error.code is ErrorCode.VALIDATION_ERROR
    assert error.value.error.details["kind"] == "report_requires_work_draft_update"
    assert published == []
