# -*- coding: utf-8 -*-
"""D-44 核心要求绑定必须和证明对象指向同一事实。

真实 v2 的形状：删除要求被绑定到一个**仍然存续**的活动 B，而删除证据指向
上一版的 A。旧实现因为绑定只允许当前稿活动，A 无法合法进入绑定，于是删除
要求只能"借"一个无关活动满足；审阅正确地把这判成同一要求指向两个对象。

本文件先红：绑定协议还没有变更对象域。
"""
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
    RequirementBinding,
    audit_requirement_bindings,
    build_report_document,
)
from Agent.domain.plan_artifacts.report_operation import CoreRequirement, ReportGoal
from Agent.orchestration.report_delivery import (
    _requirement_checks,
    assess_delivery,
    build_review_input,
)
from Agent.infrastructure.rendering.activity_report_renderer import render_activity_report

ACTOR = str(uuid4())
THREAD = str(uuid4())
A = "h-a"          # 被删除的活动
B = "h-b"          # 未变的活动
NEW = "h-new"      # 新增/替换后的活动
TRIP = "t-out"


def place(name):
    return {"place_id": name, "name": name}


def heritage(activity_id, title, heritage_id, time="14:00"):
    return {"activity_id": activity_id, "kind": "heritage", "title": title,
            "heritage_id": heritage_id, "place": place("宝鸡市"),
            "start_time": time, "duration_minutes": 90, "provenance": {"source": "model"}}


def rest(activity_id, title="自由休息"):
    return {"activity_id": activity_id, "kind": "rest", "title": title,
            "place": place("宝鸡市"), "start_time": "14:00", "duration_minutes": 60,
            "provenance": {"source": "model"}}


def _plan(*, items):
    return ActivityPlan.from_payload({
        "schema_version": 10, "requested_days": 1, "departure_date": "2026-11-01",
        "departure": place("西安市"),
        "days": [{"day_index": 1, "plan_date": "2026-11-01", "items": items}],
    })


def plan_v1():
    return _plan(items=[
        {"activity_id": TRIP, "kind": "transport", "title": "西安 → 宝鸡",
         "origin": place("西安市"), "destination": place("宝鸡市"), "mode": "driving",
         "start_time": "09:00", "duration_minutes": 120, "provenance": {"source": "model"}},
        heritage(A, "社火脸谱观摩", "heritage-a", time="14:00"),
        heritage(B, "凤翔木版年画", "heritage-b", time="16:00"),
    ])


def plan_v2(*, extra=(), without_a=True):
    items = [
        {"activity_id": TRIP, "kind": "transport", "title": "西安 → 宝鸡",
         "origin": place("西安市"), "destination": place("宝鸡市"), "mode": "driving",
         "start_time": "09:00", "duration_minutes": 120, "provenance": {"source": "model"}},
    ]
    if not without_a:
        items.append(heritage(A, "社火脸谱观摩", "heritage-a", time="14:00"))
    items.append(heritage(B, "凤翔木版年画", "heritage-b", time="16:00"))
    items.extend(extra)
    return _plan(items=items)


def baseline_removed_a():
    return {"available": True, "artifact_id": "art-v1", "source_revision_id": "rev-v1",
            "diff": {"removed": [{"activity_id": A, "day_index": 1, "title": "社火脸谱观摩",
                                  "kind": "heritage", "heritage_id": "heritage-a"}],
                     "added": [], "changed": [], "days": []},
            "counts": {"removed": 1, "added": 0, "changed": 0, "days": 0}}


def baseline_changed_a(field="kind"):
    return {"available": True, "artifact_id": "art-v1", "source_revision_id": "rev-v1",
            "diff": {"removed": [], "added": [],
                     "changed": [{"activity_id": A, "day_index": 1, "field": field,
                                  "before": "heritage" if field == "kind" else 1,
                                  "after": "rest" if field == "kind" else 2}],
                     "days": []},
            "counts": {"removed": 0, "added": 0, "changed": 1, "days": 0}}


def baseline_added(activity_id=NEW):
    return {"available": True, "artifact_id": "art-v1", "source_revision_id": "rev-v1",
            "diff": {"removed": [], "added": [{"activity_id": activity_id, "day_index": 1,
                                               "title": "新增体验", "kind": "heritage"}],
                     "changed": [], "days": []},
            "counts": {"removed": 0, "added": 1, "changed": 0, "days": 0}}


def baseline_replaced():
    base = baseline_removed_a()
    base["diff"]["added"] = [{"activity_id": NEW, "day_index": 1, "title": "新增体验",
                              "kind": "heritage"}]
    base["counts"] = {"removed": 1, "added": 1, "changed": 0, "days": 0}
    return base


def observation(activity_id="rec-b", heritage_id="heritage-b", intro="凤翔木版年画以套色印刷著称。"):
    return {activity_id: {"record_id": activity_id, "tool_name": "query_heritage",
                          "queried_at": "2026-10-28T10:00:00+00:00",
                          "query": {"heritage_id": heritage_id},
                          "result": {"ok": True, "count": 1,
                                     "items": [{"heritage_id": heritage_id, "name": intro[:4],
                                                "introduction": intro}]}}}


def _revision(plan):
    return PlanRevision(revision_id=str(uuid4()), plan_id=str(uuid4()), thread_id=THREAD,
                        status=RevisionStatus.WORKING, payload=plan.to_payload(),
                        created_by_user_id=ACTOR)


def goal(*, kind="other", statement="删除第 1 天的社火脸谱观摩", purpose="draft"):
    return ReportGoal(purpose=purpose, source_message_id="msg-run-u",
                      core_requirements=(CoreRequirement(statement=statement, kind=kind),))


def notes_v2(*, binding, change_claim=True, action=None, insight="套色印刷题材多为门神。"):
    claims = []
    if action is not None:
        claims.append(action)
    if change_claim:
        claims.append(ClaimSupport(core_index=0, activity_id=A, record_id="", quote="",
                                   claim="第 1 天的社火脸谱观摩已从行程中移除",
                                   proof="baseline", basis="activity_change", change="removed"))
    claims.append(ClaimSupport(core_index=0, activity_id=B, record_id="rec-b",
                               quote="套色印刷著称", claim="凤翔木版年画以套色印刷著称",
                               proof="quote", basis="heritage_identity"))
    return ReportNotes(title="西府非遗一日", overview="删除一项后的一日行程。",
                       activity_notes=(ActivityNote(activity_id=B, insight=insight, tips=""),),
                       core_evidence=tuple(claims),
                       requirement_bindings=(binding,))


def removal_binding(core_index=0, *, activity_ids=None, baseline_activity_id=A, change="removed"):
    return RequirementBinding(core_index=core_index,
                              activity_ids=tuple(activity_ids) if activity_ids is not None else (),
                              change=change, baseline_activity_id=baseline_activity_id)


def _document(*, plan=None, notes=None, baseline=None, observations=None, audit=None):
    plan = plan or plan_v2()
    notes = notes or notes_v2(binding=removal_binding())
    observations = observations if observations is not None else observation()
    if audit is None:
        from Agent.domain.plan_artifacts.report_document import audit_claims
        audit = audit_claims(plan, notes, observations, baseline=baseline, core_count=1)
    return build_report_document(_revision(plan), notes, observations=observations,
                                 today=date(2026, 10, 28), return_fact=plan.return_fact(),
                                 claim_audit=audit, core_count=1, baseline=baseline)


class TestRemovalObjectDomain:
    """真正删除：绑定对象是上一版的活动，不是当前稿里随便一个活动。"""

    def test_removal_bound_to_the_deleted_object_is_valid(self):
        document = _document(baseline=baseline_removed_a())
        evidence = [row for row in document["evidence"] if row["proof"] == "baseline"]
        assert evidence and evidence[0]["activity_id"] == A
        assert evidence[0]["detected_change"] == "removed"
        checks = _requirement_checks(plan_v2(), goal(), notes_v2(binding=removal_binding()),
                                    plan_v2().return_fact(),
                                    {"checks": document["evidence"], "summary": {}},
                                    baseline=baseline_removed_a())
        assert checks[0]["server_check"]["status"] == "satisfied"
        assert checks[0]["binding"]["change"] == "removed"
        assert checks[0]["binding"]["baseline_activity_id"] == A
        assert checks[0]["binding"]["current_activity_ids"] == []

    def test_removal_bound_to_a_surviving_activity_is_rejected(self):
        """真实 v2 的形状：证据指向被删除的 A，绑定却指向存续的 B。"""
        notes = notes_v2(binding=RequirementBinding(core_index=0, activity_ids=(B,)))
        with pytest.raises(ReportContentConflict) as error:
            _document(notes=notes, baseline=baseline_removed_a())
        details = error.value.details
        assert details["evidence_status"] == "binding_evidence_mismatch"
        assert details["activity_id"] == A
        assert "change=removed" in details["next_step"]

    def test_removal_claim_without_a_matching_binding_is_rejected(self):
        notes = notes_v2(binding=RequirementBinding(core_index=0, activity_ids=(B,)))
        audit = audit_requirement_bindings(plan_v2(), notes, baseline_removed_a())
        assert [row["status"] for row in audit["errors"]] == ["binding_evidence_mismatch"]

    def test_declared_removal_of_a_present_activity_is_rejected(self):
        notes = notes_v2(binding=removal_binding())
        with pytest.raises(ReportContentConflict) as error:
            _document(plan=plan_v2(without_a=False), notes=notes, baseline=baseline_removed_a())
        # 证据层先按「仍在当前稿」判矛盾；绑定层同样拒绝（binding_target_present）。
        assert error.value.details["evidence_status"] in {"change_mismatch",
                                                          "binding_target_present"}
        audit = audit_requirement_bindings(plan_v2(without_a=False), notes,
                                           baseline_removed_a())
        assert [row["status"] for row in audit["errors"]] == ["binding_target_present"]

    def test_removal_without_the_activity_in_the_baseline_is_rejected(self):
        empty = {"available": True, "artifact_id": "art-v1",
                 "diff": {"removed": [], "added": [], "changed": [], "days": []}}
        with pytest.raises(ReportContentConflict) as error:
            _document(baseline=empty)
        assert error.value.details["evidence_status"] in {"baseline_unproven", "binding_baseline_unproven"}

    def test_removal_with_unavailable_baseline_is_rejected(self):
        with pytest.raises(ReportContentConflict) as error:
            _document(baseline={"available": False, "artifact_id": "art-v1",
                                "reason": "baseline_artifact_not_owned"})
        assert error.value.details["evidence_status"] in {"baseline_unavailable", "binding_baseline_unavailable"}

    def test_in_place_rest_conversion_is_modified_not_removed(self):
        modified = RequirementBinding(core_index=0, activity_ids=(A,), change="modified",
                                      baseline_activity_id=A)
        notes = notes_v2(binding=modified, change_claim=False,
                        action=ClaimSupport(core_index=0, activity_id=A, record_id="", quote="",
                                            claim="第 1 天的社火脸谱观摩改成自由休息",
                                            proof="baseline", basis="activity_change",
                                            change="modified"))
        document = _document(plan=plan_v2(without_a=False), notes=notes,
                             baseline=baseline_changed_a("kind"))
        assert document["evidence"][0]["detected_change"] == "modified"

        wrong = RequirementBinding(core_index=0, activity_ids=(), change="removed",
                                   baseline_activity_id=A)
        with pytest.raises(ReportContentConflict):
            _document(plan=plan_v2(without_a=False),
                      notes=notes_v2(binding=wrong, change_claim=True), baseline=baseline_changed_a("kind"))


class TestOtherChangeKinds:
    def test_added_modification_move_and_replacement_bind_the_right_objects(self):
        added_plan = plan_v2(extra=[heritage(NEW, "新增体验", "heritage-new", time="18:00")])
        added_notes = notes_v2(binding=RequirementBinding(core_index=0, activity_ids=(NEW,),
                                                          change="added"),
                               change_claim=False,
                               action=ClaimSupport(core_index=0, activity_id=NEW, record_id="",
                                                   quote="", claim="新增一项体验",
                                                   proof="baseline", basis="activity_change",
                                                   change="added"))
        audit = audit_requirement_bindings(added_plan, added_notes, baseline_added())
        assert audit["errors"] == []
        assert audit["checks"][0]["current_activity_ids"] == [NEW]

        moved = RequirementBinding(core_index=0, activity_ids=(A,), change="moved",
                                   baseline_activity_id=A)
        moved_notes = notes_v2(binding=moved, change_claim=False,
                               action=ClaimSupport(core_index=0, activity_id=A, record_id="",
                                                   quote="", claim="移到第 2 天",
                                                   proof="baseline", basis="activity_change",
                                                   change="moved"))
        assert audit_requirement_bindings(plan_v2(without_a=False), moved_notes,
                                          baseline_changed_a("day_index"))["errors"] == []

        replaced = RequirementBinding(core_index=0, activity_ids=(), change="replaced",
                                      baseline_activity_id=A, related_activity_id=NEW)
        replaced_notes = notes_v2(binding=replaced, change_claim=False,
                                  action=ClaimSupport(core_index=0, activity_id=A, record_id="",
                                                      quote="", claim="换成新增体验",
                                                      proof="baseline", basis="activity_change",
                                                      change="replaced",
                                                      related_activity_id=NEW))
        replaced_plan = plan_v2(extra=[heritage(NEW, "新增体验", "heritage-new", time="18:00")])
        audit = audit_requirement_bindings(replaced_plan, replaced_notes, baseline_replaced())
        assert audit["errors"] == []
        assert audit["checks"][0]["current_activity_ids"] == [NEW]

    def test_change_kind_must_match_the_server_diff(self):
        moved_binding = RequirementBinding(core_index=0, activity_ids=(A,), change="moved",
                                           baseline_activity_id=A)
        notes = notes_v2(binding=moved_binding, change_claim=False,
                         action=ClaimSupport(core_index=0, activity_id=A, record_id="", quote="",
                                             claim="移到第 2 天", proof="baseline",
                                             basis="activity_change", change="moved"))
        audit = audit_requirement_bindings(plan_v2(without_a=False), notes,
                                           baseline_changed_a("kind"))
        assert [row["status"] for row in audit["errors"]] == ["binding_change_mismatch"]


class TestConsumersAgree:
    def test_assessment_requirement_checks_and_review_input_share_one_fact(self):
        plan, base = plan_v2(), baseline_removed_a()
        notes = notes_v2(binding=removal_binding())
        document = _document(plan=plan, notes=notes, baseline=base)
        audit = {"checks": document["evidence"], "summary": document["evidence_summary"]}
        assessment = assess_delivery(plan, goal(), notes, observation(),
                                     return_fact=plan.return_fact(), claim_audit=audit,
                                     baseline=base)
        assert assessment == "complete"
        checks = _requirement_checks(plan, goal(), notes, plan.return_fact(), audit,
                                     baseline=base)
        review = build_review_input(plan, goal(), notes, observation(), {}, "删除第 1 天的社火脸谱观摩",
                                    baseline=base, return_fact=plan.return_fact(),
                                    claim_audit=audit)
        assert checks[0]["binding"]["baseline_activity_id"] == A
        assert review["requirement_checks"][0]["binding"]["baseline_activity_id"] == A
        assert review["requirement_checks"][0]["server_check"]["status"] == "satisfied"
        claimed = [row for row in review["claim_audit"]["checks"] if row["proof"] == "baseline"]
        assert claimed and claimed[0]["activity_id"] == A
        html = render_activity_report(document, assessment=assessment)
        # 变更证据留在文档/审阅（上面已断言）；用户可见正文不再渲染证据区。
        assert "资料依据" not in html and "已移除" not in html

    def test_unbound_requirement_caps_assessment_instead_of_claiming_success(self):
        plan, base = plan_v2(), baseline_removed_a()
        notes = notes_v2(binding=removal_binding())
        notes = notes.model_copy(update={"requirement_bindings": ()})
        audit = audit_requirement_bindings(plan, notes, base)
        assert audit["errors"] == []
        assert assess_delivery(plan, goal(), notes, observation(),
                               return_fact=plan.return_fact(), baseline=base) == "needs_decision"


class TestOldFormatCompatibility:
    def test_v1_expression_without_change_fields_still_reads(self):
        raw = {"title": "旧报告", "requirement_bindings": [{"core_index": 0,
                                                            "activity_ids": [B]}]}
        parsed = ReportNotes.model_validate_json(__import__("json").dumps(raw))
        binding = parsed.requirement_bindings[0]
        assert binding.change is None
        assert binding.baseline_activity_id == ""
        assert binding.related_activity_id == ""

    def test_old_current_activity_binding_keeps_working(self):
        binding = RequirementBinding(core_index=0, activity_ids=(B,))
        notes = notes_v2(binding=binding, change_claim=False)
        audit = audit_requirement_bindings(plan_v2(), notes, None)
        assert audit["errors"] == []
        assert audit["checks"][0]["status"] == "ok"

    def test_change_binding_without_baseline_is_not_silently_accepted(self):
        notes = notes_v2(binding=removal_binding(), change_claim=False)
        audit = audit_requirement_bindings(plan_v2(), notes, None)
        assert "binding_baseline_unavailable" in {row["status"] for row in audit["errors"]}

    def test_malformed_binding_shape_is_rejected_at_schema(self):
        with pytest.raises(ValueError):
            RequirementBinding(core_index=0, activity_ids=(), change="removed")
        with pytest.raises(ValueError):
            RequirementBinding(core_index=0, activity_ids=(B,), change="replaced",
                               baseline_activity_id=A)
