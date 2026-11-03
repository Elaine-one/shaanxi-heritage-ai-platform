from datetime import date
from uuid import uuid4

import pytest
from pydantic import ValidationError

from Agent.core.contracts import RevisionStatus
from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.plan_artifacts.plan import PlanRevision
from Agent.domain.plan_artifacts.report_document import ReportNotes, build_report_document
from Agent.infrastructure.rendering.activity_report_renderer import render_activity_report
from test_activity_plan import activity, parse, place, transport


def revision(items, *, departure_date=None):
    return PlanRevision(revision_id=str(uuid4()), plan_id=str(uuid4()), thread_id=str(uuid4()),
        status=RevisionStatus.WORKING, created_by_user_id="test-owner",
        payload=parse([dict(day_index=1, items=items)], departure=place("甲城"), departure_date=departure_date).to_payload())


def test_report_fact_times_are_not_rewritten_and_untrusted_prose_is_escaped():
    source = revision([transport("甲城", "乙城", start_time="09:30", duration_minutes=87),
                       activity("poi", "体验", place=place("乙城"), start_time="10:57", duration_minutes=60)])
    notes = ReportNotes(title="<script>alert(1)</script>", overview="体会传统文化")
    document = build_report_document(source, notes, observations={}, today=date(2026, 10, 24))
    html = render_activity_report(document, assessment="partial")
    assert "09:30—10:57" in html and "10:57—11:57" in html
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "http://" not in html and "https://" not in html
    assert document["source_revision_id"] == source.revision_id


@pytest.mark.parametrize("overview", ["09:30—11:00观演", "改成14：30出发"])
def test_expression_cannot_introduce_another_clock(overview):
    with pytest.raises(ValidationError):
        ReportNotes(title="攻略", overview=overview)


def test_unknown_activity_reference_is_rejected():
    source = revision([activity()])
    notes = ReportNotes.model_validate_json('{"title":"攻略","activity_notes":[{"activity_id":"unknown","tips":"建议"}]}')
    with pytest.raises(ValueError, match="不存在"):
        build_report_document(source, notes, observations={}, today=date(2026, 10, 24))


def test_clock_in_activity_expression_identifies_the_field_and_activity_to_repair():
    source = revision([activity()])
    activity_id = ActivityPlan.from_payload(source.payload).days[0].items[0].activity_id
    notes = ReportNotes.model_validate_json(__import__("json").dumps({
        "title": "攻略", "activity_notes": [{"activity_id": activity_id, "tips": "建议09:30出发"}]}))
    with pytest.raises(ValueError) as caught:
        build_report_document(source, notes, observations={}, today=date(2026, 10, 24))
    issue = caught.value.details
    assert issue["field"] == "activity_notes.0.tips"
    assert issue["activity_id"] == activity_id
    # 2026-11-03：报告阶段不能改稿，next_step 不再教 edit，只要求把时刻移出表达。
    assert "具体时刻由活动字段承载" in issue["next_step"]
    assert "建议09:30出发" not in str(issue), "诊断不复制输入全文"


def test_provider_route_time_conflict_is_rejected_even_without_planned_duration():
    key = str(uuid4())
    source = revision([transport("甲城", "乙城", start_time="09:30", route_record_id=key, observation_ids=[key]),
                       activity("poi", place=place("乙城"), start_time="10:00", duration_minutes=60)])
    observations = {key: dict(tool_name="lookup_travel_route", query=dict(origin="甲城", destination="乙城"),
        queried_at="2026-10-24T00:00:00Z", result={"result": {"duration_minutes": 87, "distance_km": 120}})}
    with pytest.raises(ValueError, match="重叠"):
        build_report_document(source, ReportNotes(title="攻略"), observations=observations, today=date(2026, 10, 24))


@pytest.mark.parametrize("departure,expected", [("2026-10-25", "2026-10-24"), ("2026-11-03", "2026-10-27"), ("2027-01-02", "2026-12-26")])
def test_checklist_deadline_is_executable_and_channel_is_not_truncated(departure, expected):
    source = revision([activity()], departure_date=departure)
    channel = "请通过官方文化馆公众号查询最新活动通知，若无排期公告请联系主办单位确认；尚未确认前不要推断演出场次。"
    notes = ReportNotes.model_validate_json(__import__("json").dumps(dict(title="攻略", checklist=[dict(action="核对排期", channel=channel, days_before=7)])))
    document = build_report_document(source, notes, observations={}, today=date(2026, 10, 24))
    assert document["checklist"][0]["due_date"] == expected
    assert document["checklist"][0]["channel"] == channel
    assert channel in render_activity_report(document, assessment="partial")
