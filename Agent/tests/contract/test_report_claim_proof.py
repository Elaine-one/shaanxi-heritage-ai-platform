# -*- coding: utf-8 -*-
"""D-43 主张类型 × 证明来源 × 对象版本的封闭契约。

三类证明各自只证明自己的对象域：
- ``activity_fact`` 只证明工作稿里的计划事实（日期/时刻/安排/交通/返程），
  不证明外部现实；
- ``baseline`` 只证明服务端记录的版本变更，对象可以是**已从当前稿删除**的活动；
- ``quote`` 只证明同项目原文能支持的外部事实。
"""
from __future__ import annotations

from datetime import date
from uuid import uuid4

import pytest
from pydantic import ValidationError

from Agent.core.contracts import RevisionStatus
from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.plan_artifacts.plan import PlanRevision
from Agent.domain.plan_artifacts.report_document import (
    ActivityNote,
    ClaimSupport,
    ReportContentConflict,
    ReportNotes,
    audit_claims,
    build_report_document,
)
from Agent.infrastructure.rendering.activity_report_renderer import render_activity_report

ACTOR = str(uuid4())
THREAD = str(uuid4())

INTRO = "社火脸谱以色彩浓烈著称，绘制讲究对称与夸张。"


def place(name, place_id=None):
    return {"place_id": place_id or name, "name": name}


def _plan(*, include_h1=True, h1_kind="heritage", h1_time="14:00"):
    items = [
        {"activity_id": "t-out", "kind": "transport", "title": "西安 → 宝鸡",
         "origin": place("西安市"), "destination": place("宝鸡市"),
         "mode": "driving", "start_time": "09:00", "duration_minutes": 120,
         "provenance": {"source": "model"}},
    ]
    if include_h1:
        h1 = {"activity_id": "h1", "kind": h1_kind, "title": "社火脸谱观摩",
              "provenance": {"source": "model"}}
        if h1_time:
            h1["start_time"] = h1_time
            h1["duration_minutes"] = 150
        if h1_kind == "heritage":
            h1.update(heritage_id="heritage-9", place=place("宝鸡市"))
        elif h1_kind == "rest":
            h1.update(place=place("宝鸡市"))
        items.append(h1)
    items.append({"activity_id": "t-return", "kind": "transport", "title": "返回西安",
                  "origin": place("宝鸡市"), "destination": place("西安市"),
                  "mode": "driving", "provenance": {"source": "model"}})
    return ActivityPlan.from_payload({
        "schema_version": 10, "requested_days": 1, "departure_date": "2026-11-01",
        "departure": place("西安市"),
        "days": [{"day_index": 1, "plan_date": "2026-11-01", "items": items}],
    })


def _plan_replaced():
    plan = _plan(include_h1=False)
    payload = plan.to_payload()
    payload["days"][0]["items"].insert(1, {
        "activity_id": "h2", "kind": "rest", "title": "街边闲逛",
        "place": place("宝鸡市"), "start_time": "14:00", "duration_minutes": 90,
        "provenance": {"source": "model"}})
    return ActivityPlan.from_payload(payload)


def _revision(plan):
    return PlanRevision(revision_id=str(uuid4()), plan_id=str(uuid4()), thread_id=THREAD,
                        status=RevisionStatus.WORKING, payload=plan.to_payload(),
                        created_by_user_id=ACTOR)


def _heritage_record():
    return {"rec-h": {"record_id": "rec-h", "tool_name": "query_heritage",
                      "queried_at": "2026-10-28T10:00:00+00:00",
                      "query": {"heritage_id": "heritage-9"},
                      "result": {"ok": True, "count": 1,
                                 "items": [{"heritage_id": "heritage-9", "name": "社火脸谱",
                                            "introduction": INTRO},
                                           {"heritage_id": "heritage-8", "name": "凤翔年画",
                                            "introduction": "凤翔木版年画以套色印刷著称。"}]}}}


def _web_record(text, *, record_id="rec-h", tool_name="fetch_webpage"):
    return {record_id: {"record_id": record_id, "tool_name": tool_name,
                        "queried_at": "2026-10-28T10:00:00+00:00",
                        "query": {"url": "https://example.org/a"},
                        "result": {"result": {"url": "https://example.org/a", "text": text}}}}


def _claim(**changes):
    values = dict(core_index=0, activity_id="h1", record_id="rec-h",
                  quote="色彩浓烈著称", claim="社火脸谱色彩浓烈",
                  proof="quote", basis="heritage_identity")
    values.update(changes)
    return ClaimSupport(**values)


def _notes(claim=None, *, insight="脸谱色彩浓烈，绘制讲对称。", tips="提前确认场次。",
           retired=()):
    return ReportNotes(
        title="西府非遗一日",
        overview="以社火脸谱为主线的短途行程。",
        activity_notes=(ActivityNote(activity_id="h1", insight=insight, tips=tips),),
        core_evidence=() if claim is None else (claim,),
        retired=tuple(retired),
    )


def _audit(notes, observations=None, *, plan=None, baseline=None, return_fact=None):
    plan = plan or _plan()
    return audit_claims(plan, notes, observations if observations is not None else _heritage_record(),
                        baseline=baseline, core_count=1, return_fact=return_fact)


def _document(notes, observations=None, *, plan=None, baseline=None):
    plan = plan or _plan()
    observations = observations if observations is not None else _heritage_record()
    audit = _audit(notes, observations, plan=plan, baseline=baseline)
    return build_report_document(_revision(plan), notes, observations=observations,
                                 today=date(2026, 10, 28), return_fact=plan.return_fact(),
                                 claim_audit=audit)


class TestStructuredRecordChannel:
    """2026-11-01 v3：天气/非遗身份由服务端按记录字段核验（proof=record）。

    真机背景：天气是 `{date_start, summary}` 两个并列字段，非遗身份是独立
    字段；要求模型逐字复述必然漂移（quote_unmatched 主因），且跨字段主张
    不可能成为任何单字段子串。
    """

    @staticmethod
    def _weather_record(*, start="2026-11-01", end="2026-11-01",
                        summary="小雨，最高 18.2°C，最低 6.8°C",
                        status="available", record_id="rec-w"):
        return {record_id: {"record_id": record_id, "tool_name": "lookup_travel_weather",
                            "queried_at": "2026-10-28T10:00:00+00:00",
                            "query": {"place": "宝鸡市"},
                            "result": {"result": {
                                "capability": {"state": "available"},
                                "windows": [{"date_start": start, "date_end": end,
                                             "summary": summary,
                                             "information_status": status}],
                                "location": {"name": "宝鸡市"}}}}}

    def test_weather_window_covering_plan_date_passes_without_quote(self):
        claim = _claim(proof="record", basis="weather", quote="", record_id="rec-w",
                       claim="第一天有小雨")
        audit = _audit(_notes(claim, insight="雨天路滑，放慢节奏。"),
                       self._weather_record())
        assert audit["errors"] == []
        check = audit["checks"][0]
        assert check["status"] == "ok_structured"
        assert check["proof"] == "record"
        assert any(item.startswith("weather:2026-11-01") for item in check["verified"])
        assert "小雨" in check["excerpt"]

    def test_uncertain_weather_written_as_fact_is_rejected(self):
        """预报期外的天气不能在 insight/tips 里写成已知事实（真机 2026-11-01）。"""
        claim = _claim(proof="record", basis="weather", quote="", record_id="rec-w",
                       claim="第一天有小雨")
        notes = _notes(claim, insight="当天有毛毛雨，带把伞、穿防滑的鞋。")
        with pytest.raises(ReportContentConflict) as error:
            _document(notes, self._weather_record(status="needs_confirmation",
                                                 summary="小雨"))
        assert "超出可靠预报期" in str(error.value)

    def test_uncertain_weather_conditional_wording_is_allowed(self):
        claim = _claim(proof="record", basis="weather", quote="", record_id="rec-w",
                       claim="第一天可能下雨")
        notes = _notes(claim, insight="若遇雨改室内，出发前再确认天气。")
        document = _document(notes, self._weather_record(
            status="needs_confirmation", summary="小雨"))
        assert document["days"]

    def test_weather_check_does_not_fire_on_place_names_or_climate(self):
        """地名/气候常识不是"当天天气事实"（审核 2026-11-01 P1 误杀）。"""
        claim = _claim(proof="record", basis="weather", quote="", record_id="rec-w",
                       claim="第一天天气待确认")
        for insight in ("雨岔大峡谷的峡谷地貌独特，值得慢慢走。",
                        "关中秋季多雨，带件外套更稳妥。",
                        "晴天适合户外拍照，阴天光线更柔和。",
                        "雨天路滑，放慢节奏。"):
            notes = _notes(claim, insight=insight)
            document = _document(notes, self._weather_record(
                status="needs_confirmation", summary="小雨"))
            assert document["days"], insight

    def test_weather_window_not_covering_plan_date_is_rejected(self):
        claim = _claim(proof="record", basis="weather", quote="", record_id="rec-w",
                       claim="第一天有小雨")
        audit = _audit(_notes(claim, insight="雨天路滑。"),
                       self._weather_record(start="2026-11-05", end="2026-11-05"))
        assert audit["errors"] and audit["errors"][0]["status"] == "weather_window_missing"

    def test_weather_beyond_forecast_is_marked_needs_confirmation(self):
        claim = _claim(proof="record", basis="weather", quote="", record_id="rec-w",
                       claim="第一天晴")
        audit = _audit(_notes(claim, insight="天气不错。"),
                       self._weather_record(summary="", status="needs_confirmation"))
        # needs_confirmation 且无摘要 → 不可用，不能当作已核实事实
        assert audit["errors"] and audit["errors"][0]["status"] == "weather_unavailable"

    def test_heritage_identity_from_record_fields_passes(self):
        claim = _claim(proof="record", basis="heritage_identity", quote="",
                       record_id="rec-h", claim="社火脸谱是国家级非遗")
        observations = {"rec-h": {"record_id": "rec-h", "tool_name": "query_heritage",
                                  "queried_at": "2026-10-28T10:00:00+00:00",
                                  "query": {"heritage_id": "heritage-9"},
                                  "result": {"items": [{
                                      "heritage_id": "heritage-9", "name": "社火脸谱",
                                      "level": "国家级", "batch": "第一批",
                                      "category": "传统美术", "region": "宝鸡市"}]}}}
        audit = _audit(_notes(claim), observations)
        assert audit["errors"] == []
        check = audit["checks"][0]
        assert check["status"] == "ok_structured"
        assert any("level=国家级" in item for item in check["verified"])
        assert "国家级" in check["excerpt"]

    def test_record_proof_for_free_text_basis_is_rejected_by_schema(self):
        with pytest.raises(ValidationError):
            _claim(proof="record", basis="knowledge", quote="", record_id="rec-h")


class TestApproximateQuoteLocator:
    """B 通道：自由文本归一化/近似定位（不是裸子串）。"""

    def test_whitespace_and_fullwidth_differences_still_match(self):
        claim = _claim(quote="11月1日有小雨", claim="当天有雨")
        observations = _web_record("11 月 1 日 有小雨，气温 18℃。",
                                   tool_name="fetch_webpage")
        audit = _audit(_notes(claim, insight="当天可能下雨。"), observations)
        assert audit["errors"] == []

    def test_long_common_fragment_matches_but_tiny_fragment_does_not(self):
        from Agent.domain.plan_artifacts.report_document import _approx_quote
        text = "《长恨歌》每晚 20:10 开演，演出时长约 70 分钟。"
        # 词序/助词变化但公共片段够长 → 近似命中
        assert _approx_quote(text, "长恨歌每晚20:10开演")
        # 与原文不连续、公共片段只有 3 字 → 不通过（防"两字片段绕过"）
        assert _approx_quote(text, "长恨歌开演时长") == ""


class TestClosedProofMatrix:
    """schema 层：主张类型与证明来源的合法组合是封闭表，不存在 other 逃逸。"""

    @pytest.mark.parametrize("basis", ["opening", "performance", "knowledge",
                                       "ticket_price", "weather", "heritage_identity"])
    def test_external_basis_cannot_be_proven_by_activity_fact(self, basis):
        with pytest.raises(ValidationError) as error:
            _claim(proof="activity_fact", basis=basis, record_id="", quote="")
        assert "quote" in str(error.value)

    @pytest.mark.parametrize("basis", ["plan_date", "plan_time", "plan_schedule",
                                       "plan_transport", "plan_return"])
    def test_plan_basis_cannot_be_proven_by_quote_or_baseline(self, basis):
        with pytest.raises(ValidationError):
            _claim(proof="quote", basis=basis)
        with pytest.raises(ValidationError):
            _claim(proof="baseline", basis=basis, record_id="", quote="", change="removed")

    def test_generic_other_basis_is_gone(self):
        with pytest.raises(ValidationError):
            _claim(proof="activity_fact", basis="other", record_id="", quote="")

    def test_baseline_requires_declared_change_kind(self):
        with pytest.raises(ValidationError) as error:
            _claim(proof="baseline", basis="activity_change", record_id="", quote="")
        assert "change" in str(error.value)

    def test_replacement_requires_related_activity(self):
        with pytest.raises(ValidationError):
            _claim(proof="baseline", basis="activity_change", record_id="", quote="",
                   change="replaced")

    def test_plan_claim_reports_only_plan_facts_as_verified(self):
        notes = _notes(_claim(proof="activity_fact", basis="plan_schedule",
                                         record_id="", quote="",
                                         claim="第 1 天安排社火脸谱观摩"), insight="")
        check = _audit(notes)["checks"][0]
        assert check["status"] == "ok_structured"
        assert check["basis"] == "plan_schedule"
        assert check["verified"] == ["activity_present"]
        assert check["scope"] == "plan"

    def test_plan_time_claim_on_untimed_activity_is_rejected(self):
        plan = _plan(h1_time=None)
        notes = _notes(_claim(proof="activity_fact", basis="plan_time",
                                         record_id="", quote="", claim="14:00 开始观摩"), insight="")
        check = _audit(notes, plan=plan)["checks"][0]
        assert check["status"] == "plan_fact_missing"

    def test_plan_transport_claim_requires_transport_activity(self):
        notes = _notes(_claim(proof="activity_fact", basis="plan_transport",
                                         record_id="", quote="", claim="有直达交通"), insight="")
        check = _audit(notes)["checks"][0]
        assert check["status"] == "plan_fact_missing"

        transport = _notes(_claim(activity_id="t-out", proof="activity_fact",
                                             basis="plan_transport", record_id="", quote="",
                                             claim="第 1 天 09:00 驾车前往宝鸡"), insight="")
        check = _audit(transport)["checks"][0]
        assert check["status"] == "ok_structured"
        assert "planned_origin_destination" in check["verified"]
        assert "mode:driving" in check["verified"]

    def test_plan_return_claim_must_match_the_return_fact(self):
        notes = _notes(_claim(activity_id="t-return", proof="activity_fact",
                                         basis="plan_return", record_id="", quote="",
                                         claim="第 1 天返回西安"), insight="")
        check = _audit(notes)["checks"][0]
        assert check["status"] == "ok_structured"
        assert any(item.startswith("return_day:") for item in check["verified"])

        wrong = _notes(_claim(activity_id="t-out", proof="activity_fact",
                                          basis="plan_return", record_id="", quote="",
                                          claim="第 1 天返回西安"), insight="")
        assert _audit(wrong)["checks"][0]["status"] == "plan_fact_missing"


class TestQuoteObjectBinding:
    def test_heritage_quote_requires_matching_project(self):
        notes = _notes(_claim(quote="凤翔木版年画以套色印刷著称"))
        check = _audit(notes)["checks"][0]
        assert check["status"] == "wrong_project"

    def test_heritage_record_cannot_prove_a_non_heritage_activity(self):
        plan = _plan(h1_kind="poi")
        notes = _notes(_claim(), insight="看点")
        check = _audit(notes, plan=plan)["checks"][0]
        assert check["status"] == "project_unbound"

    def test_opening_claim_requires_date_title_and_time_in_quote(self):
        text = "2026年11月1日 社火脸谱观摩 14:00 开放"
        assert _audit(_notes(_claim(basis="opening", quote=text), insight=""),
                      _web_record(text))["checks"][0]["status"] == "matched"
        assert _audit(_notes(_claim(basis="opening", quote="2026年11月1日 社火脸谱观摩 开放"), insight=""),
                      _web_record("2026年11月1日 社火脸谱观摩 开放"))["checks"][0]["status"] == "time_mismatch"

    def test_price_claim_requires_a_price_in_the_quote(self):
        text = "2026年11月1日 社火脸谱观摩 14:00 票价 60 元"
        assert _audit(_notes(_claim(basis="ticket_price", quote=text), insight=""),
                      _web_record(text))["checks"][0]["status"] == "matched"
        text2 = "2026年11月1日 社火脸谱观摩 14:00 现场购票"
        assert _audit(_notes(_claim(basis="ticket_price", quote=text2), insight=""),
                      _web_record(text2))["checks"][0]["status"] == "price_missing"

    def test_weather_claim_requires_a_weather_record(self):
        text = "2026年11月1日 宝鸡 多云 12~20 度"
        weather = _web_record(text, record_id="rec-w", tool_name="lookup_travel_weather")
        assert _audit(_notes(_claim(basis="weather", record_id="rec-w", quote=text), insight=""),
                      weather)["checks"][0]["status"] == "matched"
        assert _audit(_notes(_claim(basis="weather", quote=text), insight=""),
                      _web_record(text))["checks"][0]["status"] == "wrong_source"


def _diff(*, removed=(), added=(), changed=()):
    return {"available": True, "artifact_id": "art-v1",
            "diff": {"removed": [{"activity_id": key, "day_index": 1, "title": "社火脸谱观摩",
                                  "kind": "heritage"} for key in removed],
                     "added": [{"activity_id": key, "day_index": 1, "title": "街边闲逛",
                                "kind": "rest"} for key in added],
                     "changed": list(changed), "days": []},
            "counts": {"removed": len(removed), "added": len(added),
                       "changed": len(changed), "days": 0}}


class TestBaselineObjectDomain:
    """版本变更的对象域是基线，不是当前稿：真正删除必须能被证明。"""

    def test_truly_removed_activity_is_proven_by_baseline(self):
        plan = _plan(include_h1=False)
        notes = ReportNotes(title="更新", overview="取消了社火脸谱观摩。",
                            activity_notes=(),
                            core_evidence=(_claim(proof="baseline", basis="activity_change",
                                                  activity_id="h1", record_id="", quote="",
                                                  change="removed",
                                                  claim="已取消上一版的社火脸谱观摩"),))
        check = _audit(notes, {}, plan=plan, baseline=_diff(removed=("h1",)))["checks"][0]
        assert check["status"] == "ok_structured"
        assert check["detected_change"] == "removed"
        assert check["activity_title"] == "社火脸谱观摩"
        assert check["day_index"] == 1

        document = _document(notes, {}, plan=plan, baseline=_diff(removed=("h1",)))
        evidence = document["evidence"][0]
        assert evidence["activity_title"] == "社火脸谱观摩"
        assert evidence.get("change") == "removed" or evidence.get("detected_change") == "removed"
        html = render_activity_report(document, assessment="partial")
        # 变更记录仍进文档/审阅；用户可见正文不再渲染内部证据区。
        assert "资料依据" not in html and "已移除" not in html

    def test_removed_activity_without_baseline_is_rejected(self):
        plan = _plan(include_h1=False)
        notes = ReportNotes(title="更新", overview="取消了社火脸谱观摩。",
                            core_evidence=(_claim(proof="baseline", basis="activity_change",
                                                  activity_id="h1", record_id="", quote="",
                                                  change="removed", claim="已取消该活动"),))
        check = _audit(notes, {}, plan=plan, baseline=None)["checks"][0]
        assert check["status"] == "baseline_unavailable"

    def test_declared_change_must_match_the_server_diff(self):
        plan = _plan(include_h1=False)
        claim = _claim(proof="baseline", basis="activity_change", activity_id="h1",
                       record_id="", quote="", change="modified", claim="修改了该活动")
        notes = ReportNotes(title="更新", overview="修改。", core_evidence=(claim,))
        check = _audit(notes, {}, plan=plan, baseline=_diff(removed=("h1",)))["checks"][0]
        assert check["status"] == "change_mismatch"
        assert check["detected_change"] == "removed"

    def test_move_and_modify_are_distinguished(self):
        moved = _diff(changed=({"activity_id": "h1", "day_index": 2, "field": "day_index",
                                "before": 1, "after": 2},))
        notes = ReportNotes(title="更新", overview="移到第 2 天。",
                            core_evidence=(_claim(proof="baseline", basis="activity_change",
                                                  activity_id="h1", record_id="", quote="",
                                                  change="moved", claim="移到第 2 天"),))
        check = _audit(notes, {}, baseline=moved)["checks"][0]
        assert check["status"] == "ok_structured"
        assert check["detected_change"] == "moved"

        modified = _diff(changed=({"activity_id": "h1", "day_index": 1, "field": "start_time",
                                   "before": "14:00", "after": "15:00"},))
        check = _audit(notes, {}, baseline=modified)["checks"][0]
        assert check["status"] == "change_mismatch"
        assert check["detected_change"] == "modified"

    def test_added_and_replacement_are_proven_explicitly(self):
        added = _diff(added=("h2",))
        notes = ReportNotes(title="更新", overview="新增街边闲逛。",
                            core_evidence=(_claim(proof="baseline", basis="activity_change",
                                                  activity_id="h2", record_id="", quote="",
                                                  change="added", claim="新增街边闲逛"),))
        # 新增对象必须在当前工作稿里：只有差异没有活动是自相矛盾的声明。
        assert _audit(notes, {}, plan=_plan_replaced(),
                      baseline=added)["checks"][0]["status"] == "ok_structured"

        replaced = _diff(removed=("h1",), added=("h2",))
        claim = _claim(proof="baseline", basis="activity_change", activity_id="h1",
                       record_id="", quote="", change="replaced", related_activity_id="h2",
                       claim="把社火脸谱观摩换成街边闲逛")
        notes = ReportNotes(title="更新", overview="替换。", core_evidence=(claim,))
        check = _audit(notes, {}, plan=_plan_replaced(), baseline=replaced)["checks"][0]
        assert check["status"] == "ok_structured"
        assert check["related_activity_id"] == "h2"
        assert check["related_title"] == "街边闲逛"

        unproven = _diff(removed=("h1",))
        assert _audit(notes, {}, plan=_plan_replaced(),
                      baseline=unproven)["checks"][0]["status"] == "related_activity_unproven"

    def test_forged_deletion_of_unchanged_activity_is_rejected(self):
        notes = ReportNotes(title="更新", overview="取消了。",
                            core_evidence=(_claim(proof="baseline", basis="activity_change",
                                                  activity_id="h1", record_id="", quote="",
                                                  change="removed", claim="已取消该活动"),))
        empty = _diff()
        check = _audit(notes, {}, baseline=empty)["checks"][0]
        assert check["status"] == "baseline_unproven"

    def test_deleted_object_is_locatable_in_review_feedback(self):
        plan = _plan(include_h1=False)
        notes = ReportNotes(title="更新", overview="取消了社火脸谱观摩。",
                            core_evidence=(_claim(proof="baseline", basis="activity_change",
                                                  activity_id="h1", record_id="", quote="",
                                                  change="modified", claim="修改了该活动"),))
        with pytest.raises(ReportContentConflict) as error:
            _document(notes, {}, plan=plan, baseline=_diff(removed=("h1",)))
        details = error.value.details
        assert details["evidence_status"] == "change_mismatch"
        assert details["activity_id"] == "h1"
        assert "社火脸谱观摩" in (details.get("activity_index") or "")
