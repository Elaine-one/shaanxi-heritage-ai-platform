# -*- coding: utf-8 -*-
"""D-41 审阅对象绑定与发布判定：矛盾不得被 insufficient/缺口/历史掩盖。

覆盖五组封闭边界：
1. review outcome 分类（矛盾优先、缺口只封顶、缺 kind 保守按矛盾）；
2. 历史诊断与当前成品分离（rebase 保留历史，但必须标记对象与解决状态）；
3. 更新审阅的服务端基线差异（删除真实活动不再被判成“从未存在”）；
4. 按工具类型的证据投影（query_heritage 列表型结果、空结果、引用未命中）；
5. 覆盖不足的具体位置与有界投影。
"""
from __future__ import annotations

import json

import pytest

from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.plan_artifacts.report_document import (
    ClaimSupport,
    ReportNotes,
    RequirementBinding,
)
from Agent.domain.plan_artifacts.report_operation import (
    CoreRequirement,
    ReportGoal,
    classify_review_outcome,
    review_repair_feedback,
)
from Agent.domain.plan_artifacts.report_document import ReportContentConflict
from Agent.orchestration.report_delivery import (
    _REVIEW_INPUT_BYTE_BUDGET,
    assess_delivery,
    build_review_input,
    derive_plan_diff,
    verify_goal_against_plan,
)
from Agent.core.contracts.immutable import compact_json


def _plan_payload(*, day2_title="社火脸谱：绘制技艺观摩", day2_kind="heritage",
                  day2_heritage_id="heritage-9", day2_start="14:00", day2_minutes=150):
    return dict(
        schema_version=10, requirements_version=1, requested_days=3, departure_date="2026-11-01",
        departure=dict(place_id="p-xian", name="西安"),
        days=[
            dict(day_index=1, plan_date="2026-11-01", items=[
                dict(activity_id="a1", kind="transport", title="西安 → 宝鸡",
                     origin=dict(place_id="p-xian", name="西安"),
                     destination=dict(place_id="p-baoji", name="宝鸡市"),
                     mode="driving", start_time="08:30", duration_minutes=150,
                     provenance={"source": "model"})]),
            dict(day_index=2, plan_date="2026-11-02", items=[
                dict(activity_id="a2", kind=day2_kind, title=day2_title,
                     heritage_id=day2_heritage_id,
                     place=dict(place_id="p-baoji", name="宝鸡市"),
                     start_time=day2_start, duration_minutes=day2_minutes,
                     provenance={"source": "model"})]),
            dict(day_index=3, plan_date="2026-11-03", items=[
                dict(activity_id="a3", kind="transport", title="宝鸡市 → 西安",
                     origin=dict(place_id="p-baoji", name="宝鸡市"),
                     destination=dict(place_id="p-xian", name="西安"),
                     mode="driving", start_time="09:00", duration_minutes=150,
                     provenance={"source": "model"})]),
        ])


def _plan(**changes):
    return ActivityPlan.from_payload(_plan_payload(**changes))


def _rest_plan():
    """v2：v1 第 2 天的社火脸谱被真实删除，改为自由休息。"""
    payload = _plan_payload()
    payload["days"][1]["items"] = [dict(
        activity_id="b2", kind="rest", title="午后自由休息",
        place=dict(place_id="p-baoji", name="宝鸡市"),
        start_time="14:00", duration_minutes=150, provenance={"source": "model"})]
    return ActivityPlan.from_payload(payload)


def _goal():
    return ReportGoal(purpose="executable", source_message_id="msg-run-u",
                      core_requirements=(CoreRequirement(statement="第 3 天返回西安", kind="return"),))


def _notes(quote="凤翔木版年画以套色印刷著称"):
    return ReportNotes(title="关中西府三日", overview="以手作为主线。",
        core_evidence=(ClaimSupport(core_index=0, activity_id="a2", record_id="rec-heritage",
            quote=quote),),
        requirement_bindings=(RequirementBinding(core_index=0, activity_ids=("a3",)),))


def _heritage_observation():
    return {"rec-heritage": {
        "tool_name": "query_heritage", "queried_at": "2026-10-27T10:00:00Z",
        "query": {"heritage_id": "heritage-9"},
        "result": {"ok": True, "count": 1, "items": [{
            "heritage_id": "heritage-9", "name": "社火脸谱绘制技艺",
            "category": "传统美术", "region": "宝鸡市凤翔区",
            "introduction": "社火脸谱以色彩浓烈著称；凤翔木版年画以套色印刷著称，同为西府民艺。"}]}}}


def _empty_observation():
    return {"rec-heritage": {
        "tool_name": "query_heritage", "queried_at": "2026-10-27T10:00:00Z",
        "query": {"heritage_id": "heritage-404"},
        "result": {"ok": True, "count": 0, "items": [],
                   "note": "资料库中没有匹配的项目"}}}


CONTRADICTION = {"kind": "contradiction", "aspect": "return",
                 "detail": "第 2 天已回到西安，与第 3 天返程目标冲突", "activity_id": "a2"}
GAP = {"kind": "gap", "aspect": "evidence",
       "detail": "引用原文未命中任何项目字段", "activity_id": "a2"}


class TestReviewOutcomeClassification:
    """发布判定只看服务端封闭分类，不采纳模型的总体 verdict。"""

    def test_insufficient_with_contradiction_is_a_conflict(self):
        decision = classify_review_outcome({
            "status": "insufficient", "conflicts": [CONTRADICTION],
            "core_support": []})
        assert decision["status"] == "conflict"
        assert decision["blocks_publish"] is True
        assert decision["contradictions"][0]["activity_id"] == "a2"

    def test_ok_with_contradiction_is_still_a_conflict(self):
        decision = classify_review_outcome({
            "status": "ok", "conflicts": [CONTRADICTION], "core_support": []})
        assert decision["status"] == "conflict" and decision["blocks_publish"] is True

    def test_conflict_without_detail_blocks_with_synthetic_diagnosis(self):
        decision = classify_review_outcome({"status": "conflict", "conflicts": []})
        assert decision["blocks_publish"] is True
        assert decision["contradictions"]
        assert decision["contradictions"][0]["aspect"] == "unknown"

    def test_item_without_explicit_kind_is_conservatively_a_contradiction(self):
        # 旧形状/合成调用不能借“没写 kind”变成可以保存的覆盖缺口。
        decision = classify_review_outcome({
            "status": "insufficient",
            "conflicts": [{"aspect": "schedule", "detail": "首日下午还有交通"}],
            "core_support": []})
        assert decision["blocks_publish"] is True
        assert decision["contradictions"]

    def test_missing_kind_on_coverage_is_a_gap_not_a_conflict(self):
        decision = classify_review_outcome({
            "status": "insufficient",
            "conflicts": [{"aspect": "coverage", "detail": "证据被截断"}],
            "core_support": []})
        assert decision["blocks_publish"] is False
        assert [item["kind"] for item in decision["gaps"]] == ["gap"]

    def test_gap_only_insufficient_caps_but_can_save(self):
        decision = classify_review_outcome({
            "status": "insufficient", "conflicts": [GAP], "core_support": []})
        assert decision["status"] == "insufficient"
        assert decision["blocks_publish"] is False
        assert len(decision["gaps"]) == 1

    def test_evidence_contradiction_is_downgraded_to_gap(self):
        """2026-11-01 产品裁定：证据类意见不再阻断发布。

        真机上一份正常攻略因两条"级别/批次无逐字原文支持"的意见耗尽
        修正机会，整份报告不保存。现在这类意见按覆盖缺口处理：报告照常
        保存，评估如实标注未逐条核实；**硬校验不放松**——引用必须逐字
        来自真实记录（compose 阶段仍拒绝 quote_unmatched / wrong_project）。
        """
        decision = classify_review_outcome({
            "status": "conflict",
            "conflicts": [{"kind": "contradiction", "aspect": "evidence",
                           "detail": "「省级非遗」无原文支持", "activity_id": "a1"}],
            "core_support": []})
        assert decision["blocks_publish"] is False
        assert decision["status"] == "insufficient"
        assert [item["aspect"] for item in decision["gaps"]] == ["evidence"]
        assert decision["gaps"][0]["declared_kind"] == "contradiction"
        assert decision["contradictions"] == []

    def test_non_evidence_contradiction_still_blocks(self):
        # 目标/日程/地点/交通/返程类矛盾仍阻断——只放宽证据表述类。
        for aspect in ("goal", "schedule", "place", "transport", "return"):
            decision = classify_review_outcome({
                "status": "conflict",
                "conflicts": [{"kind": "contradiction", "aspect": aspect,
                               "detail": "冲突"}], "core_support": []})
            assert decision["blocks_publish"] is True, aspect

    def test_consistent_with_gaps_is_insufficient_not_passing(self):
        decision = classify_review_outcome({
            "status": "ok", "conflicts": [GAP], "core_support": [
                {"core_index": 0, "supported": True}]})
        assert decision["status"] == "insufficient"
        assert decision["blocks_publish"] is False

    def test_unknown_status_is_unavailable_and_cannot_publish_complete(self):
        decision = classify_review_outcome({"status": "maybe", "conflicts": []})
        assert decision["status"] == "unavailable"
        assert decision["complete_allowed"] is False

    def test_conflict_never_allows_complete(self):
        for outcome in (
            {"status": "conflict", "conflicts": [CONTRADICTION]},
            {"status": "insufficient", "conflicts": [CONTRADICTION]},
            {"status": "unavailable", "reason": "review_output_invalid"},
        ):
            assert classify_review_outcome(outcome)["complete_allowed"] is False


class TestBaselineDiff:
    """更新基线来自服务端版本，删除真实活动必须可见。"""

    def test_removed_activity_from_server_baseline_is_visible(self):
        baseline = _plan()
        diff = derive_plan_diff(baseline, _rest_plan())
        removed = {item["activity_id"]: item for item in diff["diff"]["removed"]}
        assert "a2" in removed
        assert removed["a2"]["title"].startswith("社火脸谱")
        assert diff["counts"]["removed"] == 1
        assert any(item["activity_id"] == "b2" for item in diff["diff"]["added"])

    def test_review_input_contains_change_request_and_structured_diff(self):
        payload = build_review_input(_plan(), _goal(), _notes(), _heritage_observation(),
            {"requirements": {"travel_days": 3}}, "把第二天下午的社火脸谱取消，改为自由休息",
            baseline={"available": True, "artifact_id": "art-v1", "report_version": 1,
                      "source_revision_id": "rev-v1",
                      "diff": derive_plan_diff(_plan(), _rest_plan())["diff"],
                      "counts": derive_plan_diff(_plan(), _rest_plan())["counts"],
                      "diff_truncated": False})
        baseline = payload["baseline"]
        assert baseline["artifact_id"] == "art-v1"
        assert baseline["source_revision_id"] == "rev-v1"
        assert baseline["diff"]["removed"][0]["activity_id"] == "a2"
        assert payload["user_request"]["text"].startswith("把第二天下午")

    def test_baseline_unavailable_is_a_coverage_gap(self):
        payload = build_review_input(_plan(), _goal(), _notes(), _heritage_observation(),
            {}, "更新要求", baseline={"available": False, "reason": "baseline_artifact_missing"})
        assert payload["baseline"]["available"] is False
        assert payload["coverage"]["complete"] is False
        assert "baseline_unavailable" in payload["coverage"]["truncated"]


class TestEvidenceProjection:
    """证据按工具真实返回形状投影，不把列表型结果当成空文本。"""

    def test_heritage_items_expose_identity_and_matched_field(self):
        payload = build_review_input(_plan(), _goal(), _notes(), _heritage_observation(),
            {}, "看社火脸谱")
        cited = payload["cited_observations"][0]
        assert cited["kind"] == "heritage_items"
        assert cited["quote_matched"] is True
        assert cited["matched_item"]["heritage_id"] == "heritage-9"
        assert cited["matched_item"]["field"] == "introduction"
        assert "凤翔木版年画以套色印刷著称" in cited["matched_item"]["excerpt"]
        assert {item["heritage_id"] for item in cited["items"]} == {"heritage-9"}
        assert payload["evidence_summary"]["quote_matched"] == 1

    def test_empty_result_is_distinct_from_unmatched_quote(self):
        empty = build_review_input(_plan(), _goal(), _notes(), _empty_observation(), {}, "看社火脸谱")
        cited = empty["cited_observations"][0]
        assert cited["kind"] == "empty_result"
        assert cited["quote_matched"] is False
        assert empty["evidence_summary"]["empty_results"] == ["rec-heritage"]
        assert empty["evidence_summary"]["quote_unmatched"] == []

        unmatched = build_review_input(_plan(), _goal(), _notes(quote="原文根本没有这句话"),
            _heritage_observation(), {}, "看社火脸谱")
        row = unmatched["cited_observations"][0]
        assert row["kind"] == "heritage_items"
        assert row["quote_matched"] is False
        assert unmatched["evidence_summary"]["quote_unmatched"] == ["rec-heritage"]
        # 不据空摘录断言“没有查到”，只如实记录引用未命中。
        assert row["excerpt"] == ""

    def test_webpage_quote_window_and_external_marker_are_preserved(self):
        observation = {"rec-web": {"tool_name": "fetch_webpage",
            "queried_at": "2026-10-27T10:00:00Z", "query": {"url": "https://example.com/a"},
            "result": {"result": {"url": "https://example.com/a",
                       "text": "前言" * 400 + "2026年11月2日 社火脸谱 14:00 开馆" + "后记" * 400}}}}
        payload = build_review_input(_plan(), _goal(),
            ReportNotes(title="攻略", core_evidence=(ClaimSupport(core_index=0, activity_id="a2",
                record_id="rec-web", quote="2026年11月2日 社火脸谱 14:00 开馆"),)),
            observation, {}, "看演出")
        cited = payload["cited_observations"][0]
        assert cited["kind"] == "text"
        assert cited["quote_matched"] is True
        assert "〔外部资料〕" in cited["excerpt"]
        assert "2026年11月2日 社火脸谱 14:00 开馆" in cited["excerpt"]


class TestCoverageAndHistory:
    def test_field_compaction_is_located_without_claiming_core_facts_lost(self):
        goal = ReportGoal(purpose="draft", source_message_id="msg-run-u")
        payload = build_review_input(_plan(), goal, _notes(), _heritage_observation(),
            {"requirements": {"special_requests": "超" * 20000}}, "请求" * 500)
        # 只压缩了非核心需求快照：记录位置，但不把核心事实标成缺失。
        assert "requirements_snapshot" in payload["coverage"]["compacted"]
        assert "projection_truncated" not in payload
        assert payload["coverage"]["complete"] is True
        assert len(compact_json(payload).encode("utf-8")) <= _REVIEW_INPUT_BYTE_BUDGET

    def test_core_activity_days_survive_heavy_evidence(self):
        """7 天 × 7 活动 + 多条证据：先压缩冗余字段，不能先丢整天。"""
        days = [{"day_index": day, "plan_date": f"2026-11-{day:02d}", "items": [
            {"activity_id": f"a-{day}-{index}", "kind": "rest",
             "title": "很长的活动标题" * 8,
             "start_time": f"{9 + index:02d}:00", "duration_minutes": 30,
             "place": {"place_id": "西安市", "name": "西安市"},
             "observation_ids": [f"rec-{day}-{index}"],
             "provenance": {"source": "model"}}
            for index in range(7)]} for day in range(1, 8)]
        plan = ActivityPlan.from_payload({"schema_version": 10, "requirements_version": 1,
            "requested_days": 7, "departure": {"place_id": "西安市", "name": "西安市"},
            "days": days})
        observations = {}
        claims = []
        for index in range(9):
            record_id = f"rec-{index}"
            observations[record_id] = {"tool_name": "query_heritage",
                "queried_at": "2026-10-27T10:00:00Z",
                "query": {"heritage_id": f"heritage-{index}"},
                "result": {"ok": True, "count": 1, "items": [{
                    "heritage_id": f"heritage-{index}", "name": f"项目{index}",
                    "introduction": "资料原文" * 80}]}}
            claims.append(ClaimSupport(core_index=0, activity_id="a-1-1",
                record_id=record_id, quote="资料原文" * 10, claim="知识说明"))
        notes = ReportNotes(title="攻略", core_evidence=tuple(claims))
        goal = ReportGoal(purpose="draft", source_message_id="msg-run-u")
        payload = build_review_input(plan, goal, notes, observations, {}, "请求")
        assert len(payload["activity_facts"]["days"]) == 7
        assert all(len(day["items"]) == 7 for day in payload["activity_facts"]["days"])
        assert payload["coverage"]["complete"] is True
        assert "activity_fact_reference_fields" in payload["coverage"]["compacted"]
        assert len(compact_json(payload).encode("utf-8")) <= _REVIEW_INPUT_BYTE_BUDGET

    def test_old_revision_diagnosis_is_history_not_current_issue(self):
        operation = {
            "operation_id": "op", "thread_id": "thread", "status": "open", "goal_state": "formed",
            "goal": {"purpose": "draft", "core_requirements": []},
            "source_revision_id": "rev-v2", "requirements_version": 1, "expected_latest_report_id": None,
            "review_state": {
                "conflicts": 1,
                "history": [{"review_id": "rv-1", "source_revision_id": "rev-v1",
                             "expression_sha256": "sha-old", "resolution": "open",
                             "issues": [{"aspect": "return", "detail": "第 5 天提前返程",
                                         "activity_id": "a-old"}]}],
            },
        }
        feedback = review_repair_feedback(operation)
        assert feedback["conflicts_seen"] == 1
        assert feedback["diagnostics_apply_to_current_revision"] is False
        assert feedback["issues"] == []
        assert feedback["history"][0]["review_id"] == "rv-1"
        assert feedback["history"][0]["resolution"] == "open"

    def test_saved_operation_has_no_current_diagnostics(self):
        operation = {
            "operation_id": "op", "thread_id": "thread", "status": "saved",
            "goal": {"purpose": "draft", "core_requirements": []},
            "source_revision_id": "rev-v2", "requirements_version": 1,
            "review_state": {
                "conflicts": 1,
                "accepted": {"review_id": "rv-2", "status": "ok"},
                "history": [{"review_id": "rv-1", "source_revision_id": "rev-v2",
                             "expression_sha256": "sha-old",
                             "resolution": "reviewed_consistent",
                             "issues": [{"aspect": "return", "detail": "旧问题"}]}],
            },
        }
        feedback = review_repair_feedback(operation)
        assert feedback["issues"] == []
        assert feedback["diagnostics_apply_to_current_revision"] is False
        assert feedback["accepted"]["review_id"] == "rv-2"
        assert feedback["history"][0]["resolution"] == "reviewed_consistent"

    def test_legacy_review_state_without_history_still_reads(self):
        operation = {
            "operation_id": "op", "thread_id": "thread", "status": "open",
            "goal": {"purpose": "draft", "core_requirements": []},
            "source_revision_id": "rev-v1", "requirements_version": 1,
            "review_state": {"conflicts": 1, "source_revision_id": "rev-v1",
                             "expression_sha256": "sha-1",
                             "issues": [{"aspect": "schedule", "detail": "时间重叠"}]},
        }
        feedback = review_repair_feedback(operation, expression_sha256="sha-1")
        assert feedback["diagnostics_apply_to_current_revision"] is True
        assert feedback["issues"][0]["detail"] == "时间重叠"
        assert feedback["history"][0]["expression_sha256"] == "sha-1"


class TestDeclaredReturnDay:
    """用户明确的“第 N 天返回”必须可被服务端确定性核对，而非只靠审阅。"""

    @staticmethod
    def _goal(day_index):
        return ReportGoal(purpose="executable", source_message_id="msg-run-u",
            core_requirements=(CoreRequirement(statement="第 3 天返回西安",
                kind="return", day_index=day_index),))

    def test_matching_return_day_passes(self):
        verify_goal_against_plan(_plan(), self._goal(3))  # 第 3 天确为返程

    def test_early_return_is_actionable_and_blocks_before_review(self):
        with pytest.raises(ReportContentConflict) as error:
            verify_goal_against_plan(_plan(), self._goal(2))
        assert error.value.details["field"] == "activity_facts.return_day"
        assert "第 2 天返回" in str(error.value) and "第 3 天返回" in str(error.value)
        assert error.value.details["return_activity_id"] == "a3"
        assert error.value.details["required_day"] == 2
        assert error.value.details["return_day"] == 3
        assert "move" in error.value.details["next_step"]
        assert "a3" in error.value.details["next_step"]

    def test_missing_return_is_not_silently_accepted(self):
        payload = _plan_payload()
        payload["days"] = payload["days"][:2]  # 没有返程交通
        plan = ActivityPlan.from_payload(payload)
        with pytest.raises(ReportContentConflict) as error:
            verify_goal_against_plan(plan, self._goal(3))
        assert "尚未安排明确返程" in str(error.value)

    def test_requirement_without_declared_day_keeps_existing_behavior(self):
        goal = ReportGoal(purpose="draft", source_message_id="msg-run-u",
            core_requirements=(CoreRequirement(statement="第 3 天返回西安", kind="return"),))
        assert assess_delivery(_plan(), goal, ReportNotes(title="攻略"), {}) == "needs_decision"


def test_full_seven_day_plan_is_not_truncated_by_fixed_item_caps():
    """固定 6 条/天的裁剪会把真实 7 活动行程变成“覆盖不足”；只有超界才收紧。"""
    days = []
    for d in range(1, 8):
        days.append({"day_index": d, "items": [
            dict(activity_id="a%d_%d" % (d, i), kind="rest", title="休息 %d-%d" % (d, i),
                 provenance={"source": "model"}) for i in range(7)]})
    plan = ActivityPlan.from_payload({"schema_version": 10, "requirements_version": 1,
        "requested_days": 7, "departure": dict(place_id="西安市", name="西安市"), "days": days})
    payload = build_review_input(plan, _goal(), ReportNotes(title="攻略"), {}, {}, "请求")
    assert "projection_truncated" not in payload
    assert payload["coverage"]["complete"] is True
    assert [len(day["items"]) for day in payload["activity_facts"]["days"]] == [7] * 7
