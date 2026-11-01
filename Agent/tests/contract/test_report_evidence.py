# -*- coding: utf-8 -*-
"""D-42 证据引用闭环：研究记录 → 模型可读原文 → 提交引用 → 审阅 → 成品。"""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from uuid import uuid4

import pytest

from Agent.core.contracts import RevisionStatus, ToolDescriptor
from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.plan_artifacts.plan import PlanRevision
from Agent.domain.plan_artifacts.report_document import (
    ActivityNote,
    ClaimSupport,
    ReportContentConflict,
    ReportNotes,
    RequirementBinding,
    audit_claims,
    build_report_document,
)
from Agent.domain.plan_artifacts.report_operation import CoreRequirement, ReportGoal
from Agent.infrastructure.rendering.activity_report_renderer import render_activity_report
from Agent.orchestration.report_delivery import build_review_input, derive_plan_diff
from Agent.runtime.tools import AsyncTool, ToolCallRequest, ToolExecutor
from Agent.tools.heritage_tools import build_query_heritage_tool
from Agent.tools.research_records import build_research_reader, capture_research_tool

ACTOR = str(uuid4())
THREAD = str(uuid4())
RUN = str(uuid4())

LONG_INTRO = ("社火脸谱以色彩浓烈著称，绘制讲究对称与夸张。" * 6
              + "脸谱口诀讲究红忠白奸、黑直青勇，是西府社火的重要辨识依据。"
              + "这一句位于模型摘要截断之外。" * 8)
OTHER_INTRO = "凤翔木版年画以套色印刷著称，题材多为门神与吉庆故事。"


def place(name, place_id=None):
    return {"place_id": place_id or name, "name": name}


def _plan():
    return ActivityPlan.from_payload({
        "schema_version": 10, "requested_days": 2, "departure_date": "2026-11-01",
        "departure": place("西安市"),
        "days": [
            {"day_index": 1, "plan_date": "2026-11-01", "items": [
                {"activity_id": "t-out", "kind": "transport", "title": "西安 → 宝鸡",
                 "origin": place("西安市"), "destination": place("宝鸡市"),
                 "mode": "driving", "start_time": "09:00", "duration_minutes": 120,
                 "provenance": {"source": "model"}},
                {"activity_id": "h1", "kind": "heritage", "title": "社火脸谱观摩",
                 "heritage_id": "heritage-9", "place": place("宝鸡市"),
                 "start_time": "14:00", "duration_minutes": 150,
                 "provenance": {"source": "model"}}]},
            {"day_index": 2, "plan_date": "2026-11-02", "items": [
                {"activity_id": "t-return", "kind": "transport", "title": "返回西安",
                 "origin": place("宝鸡市"), "destination": place("西安市"),
                 "mode": "driving", "provenance": {"source": "model"}}]},
        ],
    })


def _revision(plan=None):
    plan = plan or _plan()
    return PlanRevision(revision_id=str(uuid4()), plan_id=str(uuid4()), thread_id=THREAD,
                        status=RevisionStatus.WORKING, payload=plan.to_payload(),
                        created_by_user_id=ACTOR)


def _goal():
    return ReportGoal(purpose="draft", source_message_id="msg-run-u",
        core_requirements=(CoreRequirement(statement="第 2 天返回西安", kind="return",
                                           day_index=2),))


def _observation(*, items=None, full_items=None, tool_name="query_heritage",
                 record_id="rec-h", text=None):
    explicit_items = items is not None
    if items is None:
        items = [{"heritage_id": "heritage-9", "name": "社火脸谱",
                  "category": "传统美术", "region": "宝鸡市凤翔区",
                  "introduction": LONG_INTRO[:160] + "…"}]
    if full_items is None:
        full_items = items if explicit_items else [{"heritage_id": "heritage-9",
                       "name": "社火脸谱", "category": "传统美术",
                       "region": "宝鸡市凤翔区", "introduction": LONG_INTRO}]
    payload = {"ok": True, "count": len(items), "items": items,
               "full_result": {"ok": True, "count": len(full_items), "items": full_items}}
    if text is not None:
        payload = {"result": {"url": "https://example.org/a", "text": text}}
    return {record_id: {"record_id": record_id, "tool_name": tool_name,
                        "queried_at": "2026-10-27T10:00:00+00:00",
                        "query": {"heritage_id": "heritage-9"}, "result": payload}}


def _notes(*, claim=None, insight="脸谱口诀讲究红忠白奸，是西府社火的辨识依据。",
           bindings=True):
    return ReportNotes(
        title="西府非遗二日",
        overview="以社火脸谱为主线的短途行程。",
        activity_notes=(ActivityNote(activity_id="h1", insight=insight,
                                     tips="建议提前确认当日是否有社火表演。"),),
        core_evidence=() if claim is None else (claim,),
        requirement_bindings=((RequirementBinding(core_index=0, activity_ids=("h1", "t-return")),)
                              if bindings else ()),
    )


def _claim(**changes):
    values = dict(core_index=0, activity_id="h1", record_id="rec-h",
                  quote="脸谱口诀讲究红忠白奸、黑直青勇",
                  claim="社火脸谱的口诀用于辨识角色",
                  proof="quote", basis="heritage_identity")
    values.update(changes)
    return ClaimSupport(**values)


def _document(notes, observations, *, baseline=None):
    plan = _plan()
    audit = audit_claims(plan, notes, observations, baseline=baseline, core_count=1)
    fact = plan.return_fact()
    return build_report_document(_revision(plan), notes, observations=observations,
                                 today=date(2026, 10, 27), return_fact=fact,
                                 claim_audit=audit, baseline=baseline)


def test_route_endpoint_alias_between_draft_and_report_is_same_place():
    """报告 compose 与工作稿共用同一个地点语义判定（真机 2026-11-01 死锁）。

    工作稿侧 `same_route_place` 允许「西安城墙」对上 provider 的
    「陕西省西安市碑林区城墙」；报告 compose 曾经逐字比较，于是编辑能通过
    的合法工作稿永远发不出报告。
    """
    payload = {
        "schema_version": 10, "requested_days": 1, "departure_date": "2026-11-01",
        "departure": place("西安城墙", "B0WALL"),
        "days": [{"day_index": 1, "plan_date": "2026-11-01", "items": [{
            "activity_id": "t1", "kind": "transport", "title": "城墙 → 博物院",
            "origin": place("西安城墙", "B0WALL"),
            "destination": place("西安关中民俗艺术博物院", "B0MUS"),
            "mode": "driving", "start_time": "09:00", "duration_minutes": 120,
            "route_record_id": "rec-route", "observation_ids": ["rec-route"],
            "provenance": {"source": "model"}}]}],
    }
    plan = ActivityPlan.from_payload(payload)
    observations = {"rec-route": {
        "record_id": "rec-route", "tool_name": "lookup_travel_route",
        "queried_at": "2026-10-27T10:00:00+00:00",
        "query": {"origin": "陕西省西安市碑林区城墙",
                  "destination": "西安关中民俗艺术博物院",
                  "transport_mode": "self_driving"},
        "result": {"result": {"distance_km": 10.5, "duration_minutes": 30,
                              "capability": {"state": "available"},
                              "information_status": "estimated"}}}}
    notes = ReportNotes(title="城墙半日", overview="城内慢走。")
    audit = audit_claims(plan, notes, observations, core_count=0)
    document = build_report_document(
        _revision(plan), notes, observations=observations, today=date(2026, 10, 27),
        return_fact=plan.return_fact(), claim_audit=audit)
    route = document["days"][0]["items"][0]["route"]
    assert route["record_id"] == "rec-route"
    assert route["distance_km"] == 10.5


class TestClaimAudit:
    def test_quote_beyond_model_summary_is_matched_from_full_record(self):
        notes = _notes(claim=_claim(quote="这一句位于模型摘要截断之外。"))
        audit = audit_claims(_plan(), notes, _observation(), core_count=1)
        check = audit["checks"][0]
        assert check["status"] == "matched"
        assert check["field"] == "introduction"
        assert "这一句位于模型摘要截断之外" in check["excerpt"]
        assert audit["summary"]["matched"] == 1

    def test_heritage_identity_renders_from_bound_record_without_model_claims(self):
        """2026-11-01 v3：身份不再要求模型写 quote，服务端按绑定记录渲染。

        旧规则要求每个非遗 insight 配逐字 quote（真机 quote_unmatched 主因）；
        现在活动绑定 heritage_id + observation_ids 即可，报告直接输出身份字段。
        """
        payload = _plan().to_payload()
        payload["days"][0]["items"][1]["observation_ids"] = ["rec-h"]
        plan = ActivityPlan.from_payload(payload)
        audit = audit_claims(plan, _notes(), _observation(), core_count=1)
        document = build_report_document(
            _revision(plan), _notes(), observations=_observation(),
            today=date(2026, 10, 27), return_fact=plan.return_fact(), claim_audit=audit)
        rows = [row for row in document["evidence"]
                if row["basis"] == "heritage_identity"]
        assert rows, document["evidence"]
        assert rows[0]["proof"] == "record" and rows[0]["record_id"] == "rec-h"
        assert "name=社火脸谱" in rows[0]["excerpt"]
        assert rows[0]["activity_id"] == "h1"

    def test_quote_not_in_record_is_rejected_with_actionable_ids(self):
        notes = _notes(claim=_claim(quote="原文里没有这句话"))
        with pytest.raises(ReportContentConflict) as error:
            _document(notes, _observation())
        details = error.value.details
        assert details["field"] == "core_evidence"
        assert details["claim_index"] == 0
        assert details["record_id"] == "rec-h"
        assert details["activity_id"] == "h1"
        assert details["evidence_status"] == "quote_unmatched"

    def test_quote_from_another_project_is_wrong_project(self):
        items = [{"heritage_id": "heritage-9", "name": "社火脸谱",
                  "introduction": LONG_INTRO},
                 {"heritage_id": "heritage-10", "name": "凤翔木版年画",
                  "introduction": OTHER_INTRO}]
        notes = _notes(claim=_claim(quote="凤翔木版年画以套色印刷著称"))
        with pytest.raises(ReportContentConflict) as error:
            _document(notes, _observation(items=items))
        assert error.value.details["evidence_status"] == "wrong_project"

    def test_empty_result_is_distinct_from_unmatched_quote(self):
        notes = _notes(claim=_claim())
        with pytest.raises(ReportContentConflict) as error:
            _document(notes, _observation(items=[], full_items=[]))
        assert error.value.details["evidence_status"] == "empty_result"

    def test_performance_claim_requires_date_and_title_in_quote(self):
        plan = _plan()
        notes = _notes(claim=_claim(
            basis="performance",
            quote="社火脸谱观摩 14:00"), insight="演出安排已确认。")
        with pytest.raises(ReportContentConflict) as error:
            _document(notes, _observation(
                full_items=[{"heritage_id": "heritage-9", "name": "社火脸谱",
                             "introduction": "社火脸谱观摩 14:00"}]))
        assert error.value.details["evidence_status"] == "date_mismatch"

        text = "2026年11月1日 社火脸谱观摩 14:00 开场"
        notes = _notes(claim=_claim(basis="performance", quote=text),
                       insight="演出安排已确认。")
        document = _document(notes, _observation(text=text, tool_name="fetch_webpage"))
        assert document["evidence"][0]["status"] == "matched"

    def test_baseline_claim_is_proven_by_server_diff(self):
        # 删除的对象必须真的不在当前稿：仍在当前稿的「删除」是自相矛盾的声明。
        removed = {"available": True, "artifact_id": "art-v1",
                   "diff": {"removed": [{"activity_id": "h-old", "day_index": 1,
                                         "title": "上一版社火脸谱观摩", "kind": "heritage"}],
                            "added": [], "changed": [], "days": []}}
        claim = _claim(proof="baseline", basis="activity_change", activity_id="h-old",
                       record_id="", quote="", change="removed",
                       claim="上一版的社火脸谱活动已取消")
        notes = _notes(insight="", claim=claim, bindings=False)
        notes = notes.model_copy(update={"requirement_bindings": (
            RequirementBinding(core_index=0, change="removed",
                               baseline_activity_id="h-old"),)})
        document = _document(notes, _observation(), baseline=removed)
        assert document["evidence"][0]["status"] == "ok_structured"

        with pytest.raises(ReportContentConflict) as error:
            _document(notes, _observation(), baseline=None)
        assert error.value.details["evidence_status"] == "baseline_unavailable"

        empty = {"available": True, "artifact_id": "art-v1",
                 "diff": {"removed": [], "added": [], "changed": [], "days": []}}
        with pytest.raises(ReportContentConflict) as error:
            _document(notes, _observation(), baseline=empty)
        assert error.value.details["evidence_status"] == "baseline_unproven"

    def test_removal_claim_for_a_present_activity_is_contradictory(self):
        removed = {"available": True, "artifact_id": "art-v1",
                   "diff": {"removed": [{"activity_id": "h1", "day_index": 1,
                                         "title": "社火脸谱观摩", "kind": "heritage"}],
                            "added": [], "changed": [], "days": []}}
        claim = _claim(proof="baseline", basis="activity_change", record_id="", quote="",
                       change="removed", claim="该活动已删除")
        notes = _notes(insight="", claim=claim, bindings=False)
        notes = notes.model_copy(update={"requirement_bindings": (
            RequirementBinding(core_index=0, change="removed", baseline_activity_id="h1"),)})
        with pytest.raises(ReportContentConflict) as error:
            _document(notes, _observation(), baseline=removed)
        assert error.value.details["evidence_status"] == "change_mismatch"

    def test_activity_fact_claim_needs_no_external_quote(self):
        notes = _notes(claim=_claim(proof="activity_fact", basis="plan_schedule",
                                    record_id="", quote="",
                                    claim="第 1 天安排社火脸谱观摩"),
                       insight="")
        document = _document(notes, {})
        assert document["evidence"][0]["status"] == "ok_structured"
        assert document["evidence"][0]["scope"] == "plan"

    def test_suggestion_only_note_does_not_require_quote(self):
        notes = _notes(claim=None, insight="", bindings=True)
        document = _document(notes, {})
        assert document["evidence"] == []


class TestReviewInputEvidence:
    def test_policy_and_requirement_checks_distinguish_structured_proof(self):
        notes = _notes(claim=_claim())
        observations = _observation()
        plan = _plan()
        audit = audit_claims(plan, notes, observations, core_count=1)
        fact = plan.return_fact()
        payload = build_review_input(plan, _goal(), notes, observations, {}, "生成攻略",
                                     return_fact=fact, claim_audit=audit)
        assert payload["evidence_policy"]["baseline_proves_change"] is True
        assert "return" in payload["evidence_policy"]["structured_proof"]
        checks = payload["requirement_checks"]
        assert checks[0]["proof"] == "structured"
        assert checks[0]["server_check"]["status"] == "satisfied"
        assert payload["activity_facts"]["return_fact"]["day_index"] == 2
        assert payload["claim_audit"]["summary"]["matched"] == 1
        assert payload["evidence_summary"]["claims"]["matched"] == 1

    def test_truncation_records_dropped_observation_ids_and_keeps_claims(self):
        observations = {}
        for index in range(12):
            record_id = f"rec-{index}"
            observations.update(_observation(record_id=record_id))
        notes = _notes(claim=_claim())
        plan = _plan()
        audit = audit_claims(plan, notes, observations, core_count=1)
        for row in observations.values():
            row["query"] = {**row["query"], "padding": "超" * 3000}
        payload = build_review_input(plan, _goal(), notes, observations,
                                     {"requirements": {"special_requests": "超" * 20000}},
                                     "请求" * 2000, return_fact=plan.return_fact(),
                                     claim_audit=audit)
        assert payload["projection_truncated"] is True
        assert payload["coverage"]["complete"] is False
        assert payload["claim_audit"]["checks"]
        assert len(payload["cited_observations"]) < len(observations)
        assert payload["coverage"]["dropped"].get("observations")


class TestFinalReportCitations:
    def test_html_keeps_suggestions_but_hides_internal_evidence(self):
        """用户可见报告只留行程与建议；内部证据不进正文（模板 v3 起）。"""
        quote = "脸谱口诀讲究红忠白奸、黑直青勇"
        notes = _notes(claim=_claim(quote=quote))
        document = _document(notes, _observation())
        # 证据仍由域层产出（可追溯），只是渲染层不再展示。
        assert document["evidence"]
        html = render_activity_report(document, assessment="partial")
        assert "资料依据" not in html
        assert "黑直青勇" not in html      # 引文独有片段不再进正文
        assert "rec-h" not in html
        assert "记录：" not in html and "结论类型：" not in html
        assert "模板 activity-report" not in html   # 内部模板号不进正文
        assert document["source_revision_id"] not in html
        assert "以上内容由 AI 生成，仅供参考" in html
        # 正常用户内容（活动看点/建议）仍在。
        assert "建议" in html and "看点" in html
        assert "脸谱口诀讲究红忠白奸" in html
        assert "返程" in html and "第 2 天" in html

    def test_html_escapes_untrusted_text_in_visible_fields(self):
        """引文不再渲染后，XSS 风险面收缩到正文仍渲染的字段（看点/建议）。"""
        notes = _notes(insight="<script>alert(2)</script>",
                       claim=_claim(quote="<script>alert(1)</script>"))
        document = _document(notes, _observation(
            full_items=[{"heritage_id": "heritage-9", "name": "社火脸谱",
                         "introduction": "资料 <script>alert(1)</script> 结束"}]))
        html = render_activity_report(document, assessment="partial")
        assert "<script>" not in html
        assert "&lt;script&gt;" in html


class FakeResearchStore:
    def __init__(self):
        self.rows = []

    def record(self, *, thread_id, actor_user_id, run_id, tool_name, query, result):
        from datetime import datetime, timezone
        record_id = str(uuid4())
        self.rows.append({"record_id": record_id, "thread_id": thread_id,
                          "owner": actor_user_id, "run_id": run_id,
                          "tool_name": tool_name,
                          "queried_at": datetime.now(timezone.utc).isoformat(),
                          "query": query, "result": result})
        return record_id

    def list_for_thread(self, *, thread_id, actor_user_id, limit=5, tool_name=None,
                        record_ids=None, query_text=None, target_date=None,
                        targets=(), offset=0):
        rows = [row for row in self.rows
                if row["thread_id"] == thread_id and row["owner"] == actor_user_id]
        if tool_name:
            rows = [row for row in rows if row["tool_name"] == tool_name]
        if record_ids:
            rows = [row for row in rows if row["record_id"] in set(record_ids)]
        return [{"record_id": row["record_id"], "run_id": row["run_id"],
                 "source": row["tool_name"], "queried_at": row["queried_at"],
                 "query": row["query"], "result": row["result"]}
                for row in rows[offset:offset + limit]][::-1]


class FakeHeritageReader:
    async def query_profiles(self, spec):
        from Agent.domain.itinerary.travel_planning import HeritageProjectProfile
        return (HeritageProjectProfile(heritage_id="heritage-9", name="社火脸谱",
                                       category="传统美术", region="宝鸡市凤翔区",
                                       introduction=LONG_INTRO),)


def test_query_heritage_full_text_survives_persistence_and_readback():
    import asyncio

    async def run():
        await _query_heritage_chain()

    asyncio.run(run())


async def _query_heritage_chain():
    research = FakeResearchStore()
    composition = SimpleNamespace(persistence=SimpleNamespace(research_store=research))
    resolver = lambda: composition
    tool = capture_research_tool(build_query_heritage_tool(lambda: FakeHeritageReader()), resolver)
    executor = ToolExecutor([tool, build_research_reader(resolver)], default_timeout_seconds=3)
    result = await executor.execute_one(ToolCallRequest(
        tool_call_id="call-1", name="query_heritage",
        arguments={"heritage_id": "heritage-9"}),
        actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN)
    assert result.ok
    content = result.content
    assert "_full_result" not in content
    record_id = content["research_record_status"]["record_id"]
    assert research.rows[0]["result"]["full_result"]["items"][0]["introduction"] == LONG_INTRO
    assert content["observation_binding"]["quote_hint"]

    read = await executor.execute_one(ToolCallRequest(
        tool_call_id="call-2", name="read_thread_research",
        arguments={"record_ids": [record_id], "view": "text"}),
        actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN)
    assert read.ok
    serialized = str(read.content)
    assert "这一句位于模型摘要截断之外" in serialized
    assert "脸谱口诀讲究红忠白奸" in serialized
