# -*- coding: utf-8 -*-
"""编辑回执领域语义单测。

覆盖编辑失败消解语义：目标提取、失败分类、
未消解失败的目标级覆盖消解（整日 replace 最宽、多日部分拆分、无效
update_activity 降级工具级）、需求版本推进的 stale 标记与读写快照对齐。
"""
from __future__ import annotations

from Agent.domain.planning_draft.edit_outcome import (
    EditErrorCode,
    build_round_fact,
    call_targets,
    classify_failure,
    failure_targets,
    reduce_round,
)

EDIT_TOOLS = frozenset({
    "replace_itinerary_days", "add_activities", "update_activity",
    "remove_activities", "reorder_activities", "move_activity"})
PLANNING_TOOLS = frozenset({"start_planning", "update_draft"})
READ_TOOL = "read_working_draft"


def _fact(tool, *, ok=True, arguments=None, content=None, error_text="",
          details=None, receipt=None, call_id="c1"):
    return build_round_fact(
        call_id=call_id, tool=tool, ok=ok,
        arguments=arguments or {}, content=content or {},
        error_text=error_text, details=details, structured_receipt=receipt)


def _reduce(receipts, facts):
    return reduce_round(receipts, facts, edit_tools=EDIT_TOOLS,
                        planning_tools=PLANNING_TOOLS, read_tool=READ_TOOL)


class TestCallTargets:
    def test_replace_days_targets_each_declared_day(self):
        targets = call_targets("replace_itinerary_days", {"days": [
            {"day_index": 2, "items": []}, {"day_index": 1, "items": []}]})
        assert targets == ("day:1", "day:2")

    def test_add_activities_targets_top_level_and_item_days(self):
        targets = call_targets("add_activities", {
            "day_index": 2,
            "activities": [{"kind": "rest", "title": "x", "day_index": 3}]})
        assert targets == ("day:2", "day:3")

    def test_activity_tools_keep_day_and_activity_targets(self):
        assert call_targets("update_activity", {
            "activity_id": "a1", "day_index": 2}) == ("activity:a1", "day:2")
        assert call_targets("remove_activities", {
            "activity_ids": ["a1", "a2"]}) == ("activity:a1", "activity:a2")
        assert call_targets("move_activity", {
            "activity_id": "a1", "day_index": 1, "target_day_index": 3}) == (
            "activity:a1", "day:1", "day:3")
        assert call_targets("reorder_activities", {
            "day_index": 1, "activity_ids": ["a1"]}) == ("activity:a1", "day:1")

    def test_no_targets_falls_back_to_tool_level(self):
        assert call_targets("update_activity", {"title": "x"}) == (
            "tool:update_activity",)
        # days 不是数组（字符串）时同样回落工具级。
        assert call_targets("replace_itinerary_days", {"days": "不是数组"}) == (
            "tool:replace_itinerary_days",)


class TestClassifyFailure:
    def test_invalid_update_activity_target_is_tool_level(self):
        code = classify_failure({"kind": "activity_target_not_found"})
        assert code is EditErrorCode.ACTIVITY_TARGET_NOT_FOUND
        assert failure_targets(code, "update_activity", ("activity:ghost",)) == (
            "tool:update_activity",)

    def test_ambiguous_target_is_not_downgraded(self):
        assert classify_failure({"kind": "activity_ambiguous"}) is (
            EditErrorCode.ACTIVITY_TARGET_AMBIGUOUS)

    def test_generic_rejection_maps_to_edit_rejected(self):
        assert classify_failure({"kind": "activity_validation"}) is (
            EditErrorCode.EDIT_REJECTED)
        assert failure_targets(EditErrorCode.EDIT_REJECTED, "add_activities",
                               ("day:2",)) == ("day:2",)

    def test_structured_receipt_error_code_wins_over_text(self):
        fact = _fact("update_activity", ok=False, error_text="目标活动不存在",
                     receipt={"error_code": "revision_conflict", "targets": ["activity:x"]})
        assert fact.error_code == EditErrorCode.REVISION_CONFLICT.value
        assert fact.failure_targets == ("activity:x",)

    def test_untyped_failure_text_cannot_erase_an_activity_target(self):
        fact = _fact("update_activity", ok=False, arguments={"activity_id": "a"},
                     error_text="目标活动不存在")
        assert fact.error_code == EditErrorCode.EDIT_REJECTED.value
        assert fact.failure_targets == ("activity:a",)


class TestReduceEditRound:
    def test_initial_gaps_are_advisory_only_when_identity_and_requirements_match(self):
        from Agent.runtime.loop.policies.notes import _planning_gaps_nudge_text

        gap = {"day": 1, "activity_id": "a", "title": "同名", "missing": ["place"]}

        def snapshot(tool, rev, gaps, version=1):
            return _fact(tool, content={
                "working_revision_id": rev, "requirements_version": version,
                "delivery": {"revision_id": rev, "requirements_version": version,
                             "arrangement_gaps": gaps}})

        def nudge(rows, version=1, initial=None):
            read = snapshot(READ_TOOL, "original", initial or [gap])
            edit = snapshot("update_activity", "written", rows, version)
            reread = snapshot(READ_TOOL, "written", rows, version)
            receipts = _reduce({}, [read, edit, reread])
            assert receipts["delivery"]["arrangement_gaps"] == rows
            return _planning_gaps_nudge_text(dict(working_receipts=receipts, planning_active=True,
                                                  planning_has_revision=True))

        assert not nudge([gap])
        assert not nudge([gap], initial=[dict(gap, missing=["place", "start_time"])])
        assert nudge([dict(gap, activity_id="b")])
        assert nudge([dict(gap, day=2)])
        assert nudge([dict(gap, missing=["place", "start_time"])])
        assert nudge([gap], version=2)
        assert nudge([gap], initial=[gap] * 20)

    def test_failed_edit_enters_unresolved_with_target_and_version(self):
        fact = _fact("update_activity", ok=False,
                     arguments={"activity_id": "bad", "day_index": 2},
                     error_text="活动引用不存在")
        receipts = _reduce({"read": {"revision_id": "rev-1", "requirements_version": 1}},
                           [fact])
        assert receipts["write_status"] == "failed"
        assert receipts["edit_attempts"] == 1 and receipts["edit_failures"] == 1
        assert receipts["unresolved_edit_failures"] == [
            {"tool": "update_activity", "targets": ["activity:bad", "day:2"],
             "error": "活动引用不存在", "requirements_version": 1}]

    def test_invalid_target_failure_is_tracked_at_tool_level(self):
        fact = _fact("update_activity", ok=False,
                     arguments={"activity_id": "ghost"},
                     error_text="无法定位", details={"kind": "activity_target_not_found"})
        receipts = _reduce({}, [fact])
        assert receipts["unresolved_edit_failures"][0]["targets"] == [
            "tool:update_activity"]

    def test_same_target_success_resolves_failed_edit(self):
        failed = _fact("update_activity", ok=False,
                       arguments={"activity_id": "a1"},
                       error_text="参数不合法", call_id="bad")
        ok = _fact("update_activity", ok=True, arguments={"activity_id": "a1"},
                   content={"working_revision_id": "rev-2",
                            "requirements_version": 1}, call_id="fix")
        receipts = _reduce({}, [failed, ok])
        assert receipts["write_status"] == "ok"
        assert "unresolved_edit_failures" not in receipts
        assert receipts["edit_successes"] == 1

    def test_unrelated_success_does_not_resolve_failed_target(self):
        failed = _fact("update_activity", ok=False,
                       arguments={"activity_id": "bad"},
                       error_text="活动引用不存在", call_id="bad")
        ok = _fact("update_activity", ok=True, arguments={"activity_id": "other"},
                   content={"working_revision_id": "rev-2"}, call_id="ok")
        receipts = _reduce({}, [failed, ok])
        assert receipts["unresolved_edit_failures"] == [
            {"tool": "update_activity", "targets": ["activity:bad"],
             "error": "活动引用不存在"}]

    def test_replace_day_resolves_failed_activity_edits_on_that_day(self):
        failed = _fact("remove_activities", ok=False,
                       arguments={"activity_id": "a1", "day_index": 2},
                       error_text="位置链冲突", call_id="bad")
        ok = _fact("replace_itinerary_days", ok=True,
                   arguments={"days": [{"day_index": 2, "items": []}]},
                   content={"working_revision_id": "rev-2",
                            "requirements_version": 1}, call_id="fix")
        receipts = _reduce({}, [failed, ok])
        assert "unresolved_edit_failures" not in receipts

    def test_replace_keeps_failures_on_other_days_unresolved(self):
        failed = _fact("remove_activities", ok=False,
                       arguments={"activity_id": "a1", "day_index": 2},
                       error_text="位置链冲突", call_id="bad2")
        failed_other = _fact("update_activity", ok=False,
                             arguments={"activity_id": "b1", "day_index": 3},
                             error_text="活动时间重叠", call_id="bad3")
        ok = _fact("replace_itinerary_days", ok=True,
                   arguments={"days": [{"day_index": 2, "items": []}]},
                   content={"working_revision_id": "rev-2"}, call_id="fix")
        receipts = _reduce({}, [failed, failed_other, ok])
        failures = receipts["unresolved_edit_failures"]
        assert len(failures) == 1
        assert set(failures[0]["targets"]) == {"activity:b1", "day:3"}

    def test_failed_replace_only_resolved_by_successful_replace(self):
        failed = _fact("replace_itinerary_days", ok=False,
                       arguments={"days": [{"day_index": 2, "items": []}]},
                       error_text="时间重叠", call_id="bad")
        narrow = _fact("update_activity", ok=True,
                       arguments={"activity_id": "a1", "day_index": 2},
                       content={"working_revision_id": "rev-2"}, call_id="narrow")
        receipts = _reduce({}, [failed, narrow])
        failures = receipts["unresolved_edit_failures"]
        assert len(failures) == 1 and failures[0]["tool"] == "replace_itinerary_days"
        assert failures[0]["targets"] == ["day:2"]

    def test_tool_level_replace_failure_resolved_by_same_tool_success(self):
        failed = _fact("replace_itinerary_days", ok=False,
                       arguments={"days": "不是数组"},
                       error_text="参数不合法", call_id="bad")
        ok = _fact("replace_itinerary_days", ok=True,
                   arguments={"days": [{"day_index": 2, "items": []}]},
                   content={"working_revision_id": "rev-2"}, call_id="fix")
        receipts = _reduce({}, [failed, ok])
        assert "unresolved_edit_failures" not in receipts

    def test_multi_day_replace_failure_splits_by_sequential_day_replaces(self):
        failed = _fact("replace_itinerary_days", ok=False,
                       arguments={"days": [{"day_index": 1}, {"day_index": 2}]},
                       error_text="第2天时间重叠", call_id="bad")
        fix1 = _fact("replace_itinerary_days", ok=True,
                     arguments={"days": [{"day_index": 1, "items": []}]},
                     content={"working_revision_id": "rev-2"}, call_id="fix1")
        fix2 = _fact("replace_itinerary_days", ok=True,
                     arguments={"days": [{"day_index": 2, "items": []}]},
                     content={"working_revision_id": "rev-3"}, call_id="fix2")
        after_first = _reduce({}, [failed, fix1])
        failures = after_first["unresolved_edit_failures"]
        assert len(failures) == 1 and failures[0]["targets"] == ["day:2"]
        after_second = _reduce(after_first, [fix2])
        assert "unresolved_edit_failures" not in after_second

    def test_structured_receipt_targets_override_argument_derivation(self):
        fact = _fact("replace_itinerary_days", ok=True,
                     arguments={"days": [{"day_index": 9}]},
                     content={"working_revision_id": "rev-2"},
                     receipt={"targets": ["day:2"], "covers_targets": ["day:2"],
                              "requirement_version": 3})
        failed = _fact("remove_activities", ok=False,
                       arguments={"activity_id": "a1", "day_index": 2},
                       error_text="位置链冲突", call_id="bad")
        receipts = _reduce({}, [failed, fact])
        assert "unresolved_edit_failures" not in receipts

    def test_successful_edit_without_revision_counts_as_failure(self):
        fact = _fact("update_activity", ok=True, arguments={"activity_id": "a1"},
                     content={})
        receipts = _reduce({}, [fact])
        assert receipts["write_status"] == "failed"
        assert receipts["edit_failures"] == 1

    def test_successful_edit_clears_requirements_review(self):
        fact = _fact("update_activity", ok=True, arguments={"activity_id": "a1"},
                     content={"working_revision_id": "rev-2",
                              "requirements_version": 2})
        receipts = _reduce({"requirements_review": {"review_fields": ["plan_date"]}},
                           [fact])
        assert "requirements_review" not in receipts
        assert receipts["write"]["requirements_version"] == 2

    def test_edit_failure_snapshots_basis_requirements_version(self):
        fact = _fact("add_activities", ok=False, arguments={"day_index": 2},
                     error_text="活动时间重叠")
        receipts = _reduce({"basis": {"revision_id": "rev-1",
                                      "requirements_version": 4}}, [fact])
        entry = receipts["unresolved_edit_failures"][0]
        assert entry["requirements_version"] == 4

    def test_delivery_captured_from_ok_edit_and_read_receipts(self):
        delivery = {"can_generate_report": True}
        edit = _fact("update_activity", ok=True, arguments={"activity_id": "a1"},
                     content={"working_revision_id": "rev-2", "delivery": delivery})
        receipts = _reduce({}, [edit])
        assert receipts["delivery"] == delivery
        read = _fact(READ_TOOL, ok=True,
                     content={"working_revision_id": "rev-2",
                              "requirements_version": 1, "delivery": {"other": 1}})
        receipts = _reduce(receipts, [read])
        assert receipts["delivery"] == {"other": 1}
        assert receipts["read"] == {"revision_id": "rev-2", "requirements_version": 1}
        assert receipts["basis"] == receipts["read"]

    def test_read_snapshot_with_empty_revision_is_valid(self):
        read = _fact(READ_TOOL, ok=True,
                     content={"working_revision_id": None, "requirements_version": 1})
        receipts = _reduce({}, [read])
        assert receipts["read"] == {"revision_id": None, "requirements_version": 1}

    def test_non_participant_tools_are_ignored(self):
        fact = _fact("weather", ok=True, content={"working_revision_id": "x"})
        assert _reduce({}, [fact]) == {}


class TestPlanningToolReduce:
    def test_latest_basis_does_not_relabel_saved_or_read_evidence(self):
        saved = _fact("replace_itinerary_days", content={
            "working_revision_id": "r2", "requirements_version": 2})
        read = _fact(READ_TOOL, content={
            "working_revision_id": "r2", "requirements_version": 2})
        prior = _reduce({}, [saved, read])
        result = _reduce(prior, [_fact("update_draft", content={
            "version": 3, "working_plan_sync": {"status": "needs_itinerary_review"}})])
        assert result["basis"] == {"revision_id": "r2", "requirements_version": 3}
        assert result["write"]["requirements_version"] == 2
        assert result["read"]["requirements_version"] == 2
        assert prior["basis"]["requirements_version"] == 2

    def test_incremental_reviews_accumulate_until_confirmed(self):
        def change(version, kind, fields, action):
            return _fact("update_draft", content={
                "version": version, "working_plan_sync": {
                    "status": "needs_itinerary_review", "review_kind": kind,
                    "review_fields": fields, "changed_fields": fields, "next_step": action}})

        first = change(3, "structural", ["travel_days", "special_requests"], "核对日期并保存")
        second = change(4, "soft", ["budget_range"], "可直接确认")
        prior = _reduce({}, [first])
        prior["requirements_review"]["nudged"] = True
        merged = _reduce(prior, [second, second])
        review = merged["requirements_review"]
        assert review["review_fields"] == ["travel_days", "special_requests", "budget_range"]
        assert review["changed_fields"] == review["review_fields"]
        assert review["requirements_version"] == 4 and not review.get("nudged")
        assert review["review_kind"] == "structural" and review["next_step"] == "核对日期并保存"
        assert len(prior["requirements_review"]["review_fields"]) == 2
        unchanged = _reduce(merged, [_fact("update_draft", content={
            "version": 4, "working_plan_sync": {"status": "no_change"}})])
        assert unchanged["requirements_review"] == review
        for status in ("reconciled", "not_applicable"):
            resolved = _reduce(unchanged, [_fact("update_draft", content={
                "version": 4, "working_plan_sync": {"status": status}})])
            assert "requirements_review" not in resolved

    def test_version_advance_marks_old_failures_stale(self):
        failed = _fact("update_activity", ok=False,
                       arguments={"activity_id": "a1", "day_index": 1},
                       error_text="活动引用不存在", call_id="bad")
        updated = _fact("update_draft", ok=True,
                        content={"version": 2}, call_id="req")
        receipts = _reduce({}, [failed, updated])
        failures = receipts["unresolved_edit_failures"]
        assert failures and all(item.get("stale") is True for item in failures)
        assert receipts["basis"] == {"revision_id": None, "requirements_version": 2}
        assert receipts["read"]["requirements_version"] == 2

    def test_same_version_advance_does_not_stale_failures(self):
        failed = _fact("update_activity", ok=False,
                       arguments={"activity_id": "a1", "day_index": 1},
                       error_text="活动引用不存在", call_id="bad")
        updated = _fact("update_draft", ok=True,
                        content={"version": 1}, call_id="req")
        receipts = _reduce({"basis": {"revision_id": "rev-1",
                                      "requirements_version": 1}},
                           [failed, updated])
        assert all(not item.get("stale") for item in receipts["unresolved_edit_failures"])

    def test_needs_itinerary_review_sets_review_and_reconciled_clears(self):
        sync = {"status": "needs_itinerary_review", "review_fields": ["plan_date"],
                "changed_fields": ["plan_date"], "next_step": "核对行程",
                "review_kind": "date_change"}
        updated = _fact("update_draft", ok=True,
                        content={"version": 2, "working_plan_sync": sync})
        receipts = _reduce({}, [updated])
        assert receipts["requirements_review"] == {
            "review_fields": ["plan_date"], "changed_fields": ["plan_date"],
            "next_step": "核对行程", "requirements_version": 2,
            "review_kind": "date_change"}
        cleared = _fact("update_draft", ok=True,
                        content={"version": 2,
                                 "working_plan_sync": {"status": "reconciled"}})
        receipts = _reduce(receipts, [cleared])
        assert "requirements_review" not in receipts

    def test_edit_success_after_version_review_clears_review(self):
        sync = {"status": "needs_itinerary_review", "review_fields": ["plan_date"],
                "changed_fields": [], "next_step": "核对"}
        receipts = _reduce({}, [_fact("update_draft", ok=True,
                                       content={"version": 2,
                                                "working_plan_sync": sync})])
        saved = _fact("replace_itinerary_days", ok=True,
                      arguments={"days": [{"day_index": 1}]},
                      content={"working_revision_id": "rev-9",
                               "requirements_version": 2})
        receipts = _reduce(receipts, [saved])
        assert "requirements_review" not in receipts

    def test_failed_planning_tool_does_not_change_receipts(self):
        fact = _fact("update_draft", ok=False, error_text="校验失败",
                     content={"version": 9})
        assert _reduce({}, [fact]) == {}
