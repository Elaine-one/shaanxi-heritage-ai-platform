# -*- coding: utf-8 -*-
"""D-43 更新保留：未变内容默认继承，受影响内容失效，删除须说明理由。"""
from __future__ import annotations

from datetime import date
from uuid import uuid4

import pytest

from Agent.core.contracts import RevisionStatus
from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.plan_artifacts.plan import PlanRevision
from Agent.domain.plan_artifacts.report_document import (
    ActivityNote,
    ClaimSupport,
    ReportContentConflict,
    ReportNotes,
    RetiredNote,
    audit_update_preservation,
    build_report_document,
)
from Agent.orchestration.report_delivery import previous_report_projection

ACTOR = str(uuid4())
THREAD = str(uuid4())


def test_record_channel_evidence_counts_as_preserved():
    """2026-11-01 v3：改用 record 通道（天气/身份）的更新不得被判“证据被丢弃”。

    旧实现只认 `proof=="quote"`；证据换成服务端核验的 record 后计数归零，
    更新报告会直接 `unchanged_evidence_dropped` 拒绝保存（对抗审核 P0-2）。
    """
    baseline = _baseline_notes()
    # 同一活动把身份证据从 quote 改为 record（服务端核验），说明文本未变。
    claims = tuple(
        ClaimSupport(core_index=0, activity_id=key, record_id=f"rec-{key}",
                     claim=f"{title}的工艺特征",
                     proof="record", basis="heritage_identity")
        for key, title in (("h1", "社火脸谱"), ("h2", "凤翔木版年画"), ("h3", "西秦刺绣")))
    notes = _new_notes(notes=[
        ActivityNote(activity_id="h1", insight="脸谱口诀讲究红忠白奸。", tips="提前到场。"),
        ActivityNote(activity_id="h2", insight="套色印刷题材多为门神。", tips="带相机。"),
        ActivityNote(activity_id="h3", insight="西秦刺绣以平绣与锁绣见长。", tips="可预约体验。"),
    ], claims=claims)
    result = audit_update_preservation(
        baseline, notes, _current_plan(), _diff(), is_update=True)
    assert result["errors"] == [], result["errors"]
    assert len(result["preserved_evidence"]) == 3


def test_previous_report_projection_reports_partial_field_truncation():
    notes = ReportNotes(title="攻略", activity_notes=tuple(
        ActivityNote(activity_id=f"a{i}", tips="提示" * 340) for i in range(8)))
    projected = previous_report_projection("artifact", {}, notes)
    assert projected["available"] is True
    assert projected["truncated"] is True
    assert len(projected["expression"]["activity_notes"]) == 8
    assert len(projected["expression"]["activity_notes"][0]["tips"]) == 200


def place(name):
    return {"place_id": name, "name": name}


def _plan(*, items):
    return ActivityPlan.from_payload({
        "schema_version": 10, "requested_days": 3, "departure_date": "2026-11-01",
        "departure": place("西安市"),
        "days": [
            {"day_index": 1, "plan_date": "2026-11-01", "items": items["day1"]},
            {"day_index": 2, "plan_date": "2026-11-02", "items": items["day2"]},
            {"day_index": 3, "plan_date": "2026-11-03", "items": items["day3"]},
        ],
    })


def _heritage(activity_id, title, heritage_id, day_place="西安市", time="10:00"):
    return {"activity_id": activity_id, "kind": "heritage", "title": title,
            "heritage_id": heritage_id, "place": place(day_place),
            "start_time": time, "duration_minutes": 90, "provenance": {"source": "model"}}


def _rest(activity_id, title="自由休息", time="14:00"):
    return {"activity_id": activity_id, "kind": "rest", "title": title,
            "place": place("西安市"), "start_time": time, "duration_minutes": 60,
            "provenance": {"source": "model"}}


DAY1 = [_heritage("h1", "社火脸谱观摩", "heritage-9")]
DAY2 = [_heritage("h2", "凤翔木版年画", "heritage-10", time="10:00")]
DAY3 = [_heritage("h3", "西秦刺绣", "heritage-11", time="10:00")]


def _current_plan(day2=None):
    return _plan(items={"day1": DAY1, "day2": day2 or DAY2, "day3": DAY3})


def _baseline_plan():
    return _plan(items={"day1": DAY1, "day2": DAY2, "day3": DAY3})


def _diff(*, removed=(), added=(), changed=()):
    return {"available": True, "artifact_id": "art-v1",
            "diff": {"removed": list(removed), "added": list(added),
                     "changed": list(changed), "days": []},
            "counts": {"removed": len(removed), "added": len(added),
                       "changed": len(changed), "days": 0}}


def _revision(plan):
    return PlanRevision(revision_id=str(uuid4()), plan_id=str(uuid4()), thread_id=THREAD,
                        status=RevisionStatus.WORKING, payload=plan.to_payload(),
                        created_by_user_id=ACTOR)


def _baseline_notes():
    claims = tuple(
        ClaimSupport(core_index=0, activity_id=key, record_id=f"rec-{key}",
                     quote=f"{title}的工艺特征", claim=f"{title}的工艺特征",
                     proof="quote", basis="heritage_identity")
        for key, title in (("h1", "社火脸谱"), ("h2", "凤翔木版年画"), ("h3", "西秦刺绣")))
    return ReportNotes(
        title="西府非遗三日", overview="以三项非遗为主线的三日行程。",
        activity_notes=(
            ActivityNote(activity_id="h1", insight="脸谱口诀讲究红忠白奸。", tips="提前到场。"),
            ActivityNote(activity_id="h2", insight="套色印刷题材多为门神。", tips="带相机。"),
            ActivityNote(activity_id="h3", insight="西秦刺绣以平绣与锁绣见长。", tips="可预约体验。"),
        ),
        checklist=(),
        core_evidence=claims,
    )


def _new_notes(*, notes=(), claims=(), retired=(), overview="以三项非遗为主线的三日行程。"):
    return ReportNotes(title="西府非遗三日", overview=overview,
                       activity_notes=tuple(notes), retired=tuple(retired),
                       core_evidence=tuple(claims))


def _observations(*keys):
    rows = {}
    for key in keys:
        title = {"h1": "社火脸谱", "h2": "凤翔木版年画", "h3": "西秦刺绣"}[key]
        rows[f"rec-{key}"] = {
            "record_id": f"rec-{key}", "tool_name": "query_heritage",
            "queried_at": "2026-10-28T10:00:00+00:00", "query": {"heritage_id": key},
            "result": {"ok": True, "count": 1,
                       "items": [{"heritage_id": {"h1": "heritage-9", "h2": "heritage-10",
                                                 "h3": "heritage-11"}[key],
                                  "name": title, "introduction": f"{title}的工艺特征与传承。"}]}}
    return rows


def _preservation(new_notes, *, plan=None, diff=None):
    plan = plan or _current_plan()
    return audit_update_preservation(_baseline_notes(), new_notes, plan,
                                     diff if diff is not None else _diff(),
                                     is_update=True)


def _document(new_notes, *, plan=None, diff=None):
    plan = plan or _current_plan()
    diff = diff if diff is not None else _diff()
    preservation = _preservation(new_notes, plan=plan, diff=diff)
    return build_report_document(_revision(plan), new_notes,
                                 observations=_observations("h1", "h2", "h3"),
                                 today=date(2026, 10, 28), return_fact=plan.return_fact(),
                                 preservation=preservation)


class TestUnchangedContentPreserved:
    def test_carrying_every_note_forward_is_enforced_only_for_unchanged(self):
        baseline = _baseline_notes()
        result = _preservation(baseline)
        assert result["errors"] == []
        assert result["preservation"] == "enforced"
        assert {(row["activity_id"], row["field"]) for row in result["preserved"]} == {
            ("h1", "insight"), ("h1", "tips"), ("h2", "insight"), ("h2", "tips"),
            ("h3", "insight"), ("h3", "tips")}
        assert result["preserved_evidence"] == ["h1", "h2", "h3"]

    def test_clearing_unchanged_notes_is_rejected_with_the_lost_text(self):
        new = _new_notes(notes=(ActivityNote(activity_id="h1", insight="脸谱口诀讲究红忠白奸。",
                                            tips="提前到场。"),))
        result = _preservation(new)
        statuses = {row["status"] for row in result["errors"]}
        assert "unchanged_content_dropped" in statuses
        dropped = [row for row in result["errors"]
                   if row["status"] == "unchanged_content_dropped"]
        assert {row["activity_id"] for row in dropped} == {"h2", "h3"}
        assert any("套色印刷" in (row.get("before") or "") for row in dropped)
        assert all(row["reason_hint"] for row in dropped)

    def test_rejection_is_actionable_at_compose_time(self):
        new = _new_notes(notes=(), claims=())
        with pytest.raises(ReportContentConflict) as error:
            _document(new)
        details = error.value.details
        assert details["field"] == "activity_notes"
        assert details["evidence_status"] == "unchanged_content_dropped"
        assert "retired" in details["next_step"]

    def test_retiring_with_a_reason_is_accepted_and_recorded(self):
        new = _new_notes(
            notes=(ActivityNote(activity_id="h1", insight="脸谱口诀讲究红忠白奸。", tips="提前到场。"),),
            claims=(ClaimSupport(core_index=0, activity_id="h1", record_id="rec-h1",
                                 quote="社火脸谱的工艺特征", claim="社火脸谱工艺",
                                 proof="quote", basis="heritage_identity"),),
            retired=(RetiredNote(activity_id="h2", field="insight", reason="原文提到该技艺已停展"),
                     RetiredNote(activity_id="h2", field="tips", reason="同日已无可预约场次"),
                     RetiredNote(activity_id="h2", field="evidence", reason="来源说明已不再适用"),
                     RetiredNote(activity_id="h3", field="insight", reason="原文未覆盖该项细节"),
                     RetiredNote(activity_id="h3", field="tips", reason="当日无体验安排"),
                     RetiredNote(activity_id="h3", field="evidence", reason="对应原文已失效")))
        result = _preservation(new)
        assert result["errors"] == []
        assert {row["activity_id"] for row in result["retired"]} == {"h2", "h3"}

    def test_retired_must_actually_be_dropped(self):
        new = _new_notes(notes=(ActivityNote(activity_id="h1", insight="保留", tips="保留"),
                                ActivityNote(activity_id="h2", insight="套色印刷题材多为门神。",
                                             tips="带相机。")),
                         retired=(RetiredNote(activity_id="h1", field="insight",
                                              reason="只是想列出"),))
        result = _preservation(new)
        assert "retired_not_dropped" in {row["status"] for row in result["errors"]}

    def test_unchanged_evidence_must_be_kept_with_its_note(self):
        new = _new_notes(notes=(ActivityNote(activity_id="h1", insight="脸谱口诀讲究红忠白奸。",
                                            tips="提前到场。"),
                                ActivityNote(activity_id="h2", insight="套色印刷题材多为门神。",
                                             tips="带相机。"),
                                ActivityNote(activity_id="h3", insight="西秦刺绣以平绣与锁绣见长。",
                                             tips="可预约体验。")),
                         claims=(ClaimSupport(core_index=0, activity_id="h1", record_id="rec-h1",
                                              quote="社火脸谱的工艺特征", claim="社火脸谱工艺",
                                              proof="quote", basis="heritage_identity"),))
        result = _preservation(new)
        statuses = [row["status"] for row in result["errors"]]
        assert "unchanged_evidence_dropped" in statuses

    def test_affected_activity_may_change_or_drop_content(self):
        plan = _current_plan(day2=[_rest("h2")])
        diff = _diff(changed=({"activity_id": "h2", "day_index": 2, "field": "kind",
                               "before": "heritage", "after": "rest"},))
        new = _new_notes(
            notes=(ActivityNote(activity_id="h1", insight="脸谱口诀讲究红忠白奸。", tips="提前到场。"),
                   ActivityNote(activity_id="h3", insight="西秦刺绣以平绣与锁绣见长。", tips="可预约体验。")),
            claims=(ClaimSupport(core_index=0, activity_id="h1", record_id="rec-h1",
                                 quote="社火脸谱的工艺特征", claim="社火脸谱工艺",
                                 proof="quote", basis="heritage_identity"),
                    ClaimSupport(core_index=0, activity_id="h3", record_id="rec-h3",
                                 quote="西秦刺绣的工艺特征", claim="西秦刺绣工艺",
                                 proof="quote", basis="heritage_identity")))
        result = _preservation(new, plan=plan, diff=diff)
        assert result["errors"] == []

    def test_heritage_to_rest_must_not_inherit_the_old_insight(self):
        plan = _current_plan(day2=[_rest("h2")])
        diff = _diff(changed=({"activity_id": "h2", "day_index": 2, "field": "kind",
                               "before": "heritage", "after": "rest"},))
        new = _new_notes(
            notes=(ActivityNote(activity_id="h2", insight="套色印刷题材多为门神。", tips="带相机。"),))
        result = _preservation(new, plan=plan, diff=diff)
        statuses = {row["status"] for row in result["errors"]}
        assert "stale_content_inherited" in statuses

    def test_deleted_activity_note_disappears_without_error(self):
        plan = _plan(items={"day1": DAY1, "day2": [], "day3": DAY3})
        diff = _diff(removed=({"activity_id": "h2", "day_index": 2,
                               "title": "凤翔木版年画", "kind": "heritage"},))
        new = _new_notes(
            notes=(ActivityNote(activity_id="h1", insight="脸谱口诀讲究红忠白奸。", tips="提前到场。"),
                   ActivityNote(activity_id="h3", insight="西秦刺绣以平绣与锁绣见长。", tips="可预约体验。")),
            claims=(ClaimSupport(core_index=0, activity_id="h1", record_id="rec-h1",
                                 quote="社火脸谱的工艺特征", claim="社火脸谱工艺",
                                 proof="quote", basis="heritage_identity"),
                    ClaimSupport(core_index=0, activity_id="h3", record_id="rec-h3",
                                 quote="西秦刺绣的工艺特征", claim="西秦刺绣工艺",
                                 proof="quote", basis="heritage_identity")))
        result = _preservation(new, plan=plan, diff=diff)
        assert result["errors"] == []


class TestUnavailableBaselineExpression:
    def test_missing_previous_expression_is_reported_not_faked(self):
        result = audit_update_preservation(None, _new_notes(notes=()), _current_plan(),
                                           _diff(), is_update=True)
        assert result["preservation"] == "unavailable"
        assert result["errors"] == []
        assert result["preserved"] == []

    def test_first_generation_is_not_an_update(self):
        result = audit_update_preservation(None, _new_notes(notes=()), _current_plan(), None)
        assert result["preservation"] == "not_update"
        assert result["errors"] == []


class TestRetiredOnRemovedActivity:
    """本次真正删除的活动：说明随对象消失，显式声明停用是合法的。"""

    def test_retiring_content_of_a_deleted_activity_is_accepted(self):
        plan = _plan(items={"day1": DAY1, "day2": [], "day3": DAY3})
        diff = _diff(removed=({"activity_id": "h2", "day_index": 2,
                               "title": "凤翔木版年画", "kind": "heritage"},))
        new = _new_notes(
            notes=(ActivityNote(activity_id="h1", insight="脸谱口诀讲究红忠白奸。", tips="提前到场。"),
                   ActivityNote(activity_id="h3", insight="西秦刺绣以平绣与锁绣见长。", tips="可预约体验。")),
            claims=(ClaimSupport(core_index=0, activity_id="h1", record_id="rec-h1",
                                 quote="社火脸谱的工艺特征", claim="社火脸谱工艺",
                                 proof="quote", basis="heritage_identity"),
                    ClaimSupport(core_index=0, activity_id="h3", record_id="rec-h3",
                                 quote="西秦刺绣的工艺特征", claim="西秦刺绣工艺",
                                 proof="quote", basis="heritage_identity")),
            retired=(RetiredNote(activity_id="h2", field="insight",
                                 reason="该活动已按用户要求删除"),
                     RetiredNote(activity_id="h2", field="evidence",
                                 reason="活动删除后原文依据不再适用")))
        result = _preservation(new, plan=plan, diff=diff)
        assert result["errors"] == []
        assert {row["activity_id"] for row in result["retired"]} == {"h2"}

    def test_retiring_a_truly_unknown_activity_is_still_rejected(self):
        new = _new_notes(
            notes=(ActivityNote(activity_id="h1", insight="脸谱口诀讲究红忠白奸。", tips="提前到场。"),
                   ActivityNote(activity_id="h2", insight="套色印刷题材多为门神。", tips="带相机。"),
                   ActivityNote(activity_id="h3", insight="西秦刺绣以平绣与锁绣见长。", tips="可预约体验。")),
            claims=(ClaimSupport(core_index=0, activity_id="h1", record_id="rec-h1",
                                 quote="社火脸谱的工艺特征", claim="社火脸谱工艺",
                                 proof="quote", basis="heritage_identity"),
                    ClaimSupport(core_index=0, activity_id="h2", record_id="rec-h2",
                                 quote="凤翔木版年画的工艺特征", claim="凤翔年画工艺",
                                 proof="quote", basis="heritage_identity"),
                    ClaimSupport(core_index=0, activity_id="h3", record_id="rec-h3",
                                 quote="西秦刺绣的工艺特征", claim="西秦刺绣工艺",
                                 proof="quote", basis="heritage_identity")),
            retired=(RetiredNote(activity_id="never-existed", field="insight",
                                 reason="随手写的"),))
        result = _preservation(new)
        assert "retired_unknown_activity" in {row["status"] for row in result["errors"]}


class TestActionableContinuityFeedback:
    """未变活动的引用被删时，反馈必须给出上一版逐字原文，供直接沿用。"""

    def _poi_plan(self):
        return _plan(items={
            "day1": [{"activity_id": "p1", "kind": "poi", "title": "城市公园",
                      "place": place("西安市"), "start_time": "10:00",
                      "duration_minutes": 60, "provenance": {"source": "model"}}],
            "day2": [_rest("r2")], "day3": [_rest("r3")]})

    def _poi_baseline_notes(self):
        return ReportNotes(
            title="旧版", overview="城市漫步。",
            activity_notes=(ActivityNote(activity_id="p1", insight="公园以古槐著称。",
                                         tips="早上人少。"),),
            core_evidence=(ClaimSupport(core_index=0, activity_id="p1", record_id="rec-p1",
                                        quote="公园以古槐著称", claim="公园以古槐著称",
                                        proof="quote", basis="heritage_identity"),))

    def test_dropped_evidence_error_carries_the_previous_quote(self):
        plan = self._poi_plan()
        baseline = self._poi_baseline_notes()
        new = ReportNotes(title="新版", overview="城市漫步。",
                          activity_notes=(ActivityNote(activity_id="p1", insight="公园以古槐著称。",
                                                       tips="早上人少。"),))
        preservation = audit_update_preservation(baseline, new, plan, _diff(), is_update=True)
        assert [row["status"] for row in preservation["errors"]] == ["unchanged_evidence_dropped"]
        assert preservation["errors"][0]["before_quotes"][0]["quote"] == "公园以古槐著称"
        observations = {"rec-p1": {"record_id": "rec-p1", "tool_name": "query_heritage",
                                   "queried_at": "2026-10-28T10:00:00+00:00",
                                   "query": {"heritage_id": "p1"},
                                   "result": {"ok": True, "count": 1, "items": [
                                       {"heritage_id": "p1", "name": "城市公园",
                                        "introduction": "公园以古槐著称。"}]}}}
        with pytest.raises(ReportContentConflict) as error:
            build_report_document(_revision(plan), new, observations=observations,
                                  today=date(2026, 10, 28), return_fact=plan.return_fact(),
                                  preservation=preservation, baseline=_diff())
        details = error.value.details
        assert details["evidence_status"] == "unchanged_evidence_dropped"
        assert details["lost_quotes"] and details["lost_quotes"][0]["quote"] == "公园以古槐著称"

    def test_wrong_project_error_names_the_actual_project(self):
        """同一次查询里的另一个项目被误用：错误要说出它原本属于谁。"""
        from Agent.domain.plan_artifacts.report_document import audit_claims
        plan = _plan(items={"day1": [{"activity_id": "h2", "kind": "heritage",
                                      "title": "凤翔木版年画", "heritage_id": "heritage-10",
                                      "place": place("西安市"), "start_time": "10:00",
                                      "duration_minutes": 60, "provenance": {"source": "model"}}],
                            "day2": [_rest("r2")], "day3": [_rest("r3")]})
        record = {"rec-c": {"record_id": "rec-c", "tool_name": "query_heritage",
                            "queried_at": "2026-10-28T10:00:00+00:00",
                            "query": {"region": "铜川"},
                            "result": {"ok": True, "count": 2, "items": [
                                {"heritage_id": "heritage-28", "name": "耀州雪花糖",
                                 "introduction": "耀州雪花糖是铜川的传统糕点。"},
                                {"heritage_id": "heritage-10", "name": "凤翔木版年画",
                                 "introduction": "凤翔木版年画以套色印刷著称。"}]}}}
        notes = ReportNotes(title="新版", overview="年画。",
                            core_evidence=(ClaimSupport(core_index=0, activity_id="h2",
                                                        record_id="rec-c",
                                                        quote="耀州雪花糖是铜川的传统糕点",
                                                        claim="年画以套色印刷著称",
                                                        proof="quote",
                                                        basis="heritage_identity"),))
        check = audit_claims(plan, notes, record, core_count=1)["checks"][0]
        assert check["status"] == "wrong_project"
        assert check.get("matched_heritage_id") == "heritage-28"
