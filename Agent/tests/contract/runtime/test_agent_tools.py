# -*- coding: utf-8 -*-
"""模型工具契约：``update_draft``（结构化命题 + 服务端验证）与
``start_planning``（规划自发起）。

固化以下工具行为契约：
- ``fields`` 是受控字段 → 命题对象 ``{value, quote, kind?}``：quote 必须
  逐字命中用户原话（``quote_not_found``）、时间字段按原话日历重算
  （``value_mismatch`` 附 ``server_value`` 供自纠；模糊表达返回
  ``needs_confirmation`` 候选值）、紧邻否定的引用被拦截
  （``negated_claim``，撤销走 ``withdraw``）；
- 验证失败的字段**不写任何来源**（不静默降级），回执逐字段给出
  ``rejected``/``needs_confirmation`` 与自纠 ``next_step``；
- ``withdraw``/``defer``：用户显式撤销/暂置（原话与预期旧值均须核对）；
- ``assumptions``：模型显式推断 → ``inferred``；
- 结构性约束：owner 边界、乐观并发、缺身份/存储未就绪、
  ``confirm_itinerary`` 单独调用；
- ``start_planning``：建无收藏快照的空草稿，一线程一份（幂等）。
"""

from __future__ import annotations

import asyncio
from datetime import date, timedelta

import pytest
from jsonschema import Draft202012Validator

from Agent.tools.agent_tools import (
    ASK_USER_TOOL_NAME,
    START_PLANNING_TOOL_NAME,
    UPDATE_DRAFT_TOOL_NAME,
    _UPDATE_DRAFT_DESCRIPTION,
    build_ask_user_descriptor,
    build_start_planning_descriptor,
    build_start_planning_tool,
    build_update_draft_descriptor,
    build_update_draft_tool,
)
from Agent.core.contracts import ErrorCode
from Agent.domain.planning_draft.planning import (
    FIELD_ANSWER_FIELDS,
    FIELD_LABELS,
    TravelPlanningCoordinator,
    compute_readiness,
    render_planning_guidance,
)
from Agent.domain.planning_draft.time_calc import TIME_KINDS
from Agent.runtime.execution.errors import HarnessRuntimeError
from Agent.runtime.tooling.tools import ToolExecutor

from Agent.tests.contract._runtime_fakes import tool_call
from Agent.tests.support.propositions import proposition, quote_fields


class FakeDraftStore:
    """镜像 ``MySqlPlanningDraftStore`` owner/版本语义的最小内存替身。"""

    def __init__(self, draft=None):
        self._draft = draft

    def create_or_get(self, draft, actor_user_id):
        """镜像真实现：thread 已有草稿则返回既有草稿（幂等），否则插入。"""
        if self._draft is not None:
            if self._draft.actor_user_id != actor_user_id:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.THREAD_FORBIDDEN, message="无权访问该规划草稿",
                )
            return self._draft, False
        self._draft = draft
        return draft, True

    def get(self, draft_id, actor_user_id):
        if self._draft is None or self._draft.draft_id != draft_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.PLANNING_DRAFT_NOT_FOUND,
                message=f"规划草稿不存在: {draft_id}",
            )
        if self._draft.actor_user_id != actor_user_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN, message="无权访问该规划草稿",
            )
        return self._draft

    def get_by_thread(self, thread_id, actor_user_id):
        if self._draft is None or self._draft.thread_id != thread_id:
            return None
        return self.get(self._draft.draft_id, actor_user_id)

    def update(self, draft, *, expected_version):
        if self._draft.version != expected_version:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.PLANNING_DRAFT_CONFLICT,
                message="规划草稿已被更新，请刷新后重试",
            )
        self._draft = draft
        return draft


def _make_draft(*, draft_id="draft-1", thread_id="t1", actor="u1"):
    return TravelPlanningCoordinator.create_draft(
        draft_id=draft_id, thread_id=thread_id, actor_user_id=actor,
        favorites=[], selected_ids=[], today=date(2026, 9, 21),
    )


@pytest.mark.parametrize("value, quote, accepted", [
    ("少走路；避开台阶；不参加上色", "不参加上色", True),
    (["少走路", "避开台阶", "不参加上色"], "不参加上色", False),
    (["少走路；避开台阶", "不参加上色"], "不参加上色", False),
    (["少走路", "不参加上色"], "不参加上色", False),
    (["避开台阶", "少走路", "不参加上色"], "不参加上色", False),
    (["少走路", "避开台阶", "参观展厅"], "不参加上色", False),
    (["少走路", "避开台阶", "参观展厅"], "参观展厅", False),
    (["少走路", "避开台阶", 1], "不参加上色", False),
    (["少走路", "避开台阶", "避开台阶"], "避开台阶", False),
    (["少走路", "避开台阶", "不参加上色", "参观展厅"], "不参加上色", False),
])
def test_preserve_confirmed_limits_on_quoted_append(value, quote, accepted):
    old = "少走路；避开台阶"
    draft = TravelPlanningCoordinator.apply_updates(_make_draft(), [
        {"field": "special_requests", "value": old, "source": "user_input"}])
    store = FakeDraftStore(draft)
    fields = {"special_requests": proposition(value, quote)}
    result = asyncio.run(build_update_draft_tool(lambda: store).func(
        draft_id=draft.draft_id, actor_user_id="u1", thread_id="t1", fields=fields,
        execution_context={"_user_input": "再加一条：不参加上色"}))
    assert result["changed"] is accepted
    assert bool(result.get("rejected")) is not accepted
    assert store._draft.version == draft.version + int(accepted)
    assert store._draft.requirements.value_of("special_requests") == (
        old + "；不参加上色" if accepted else old)
    assert fields["special_requests"]["value"] == value


@pytest.mark.parametrize("user", [
    "只留带水", "朋友说带水，我没同意，别改", "不要再加带水", "朋友说再加带水，我没同意，别改",
    "朋友说再加带水，我没同意，别改。原有限制都保留。",
])
def test_limit_array_cannot_turn_a_mention_into_an_append(user):
    draft = TravelPlanningCoordinator.apply_updates(_make_draft(), [
        {"field": "special_requests", "value": "少走路", "source": "user_input"}])
    store = FakeDraftStore(draft)
    result = asyncio.run(build_update_draft_tool(lambda: store).func(
        draft_id=draft.draft_id, actor_user_id="u1", thread_id="t1",
        fields={"special_requests": proposition(["少走路", "带水"], "带水")},
        execution_context={"_user_input": user}))
    assert result.get("rejected") and not result["changed"]
    assert store._draft.version == draft.version


def _ctx(fields, *, today=None, **extra):
    """命题 fields + 匹配证据的执行上下文（测试迁移 helper）。"""
    props, text = quote_fields(fields)
    context: dict[str, object] = {"_user_input": text}
    if today:
        context["_today"] = today
    context.update(extra)
    return props, context


def _rejected_reasons(out):
    return {item["field"]: item for item in (out.get("rejected") or ())}


class TestUpdateDraftTool:
    def test_writes_proposition_and_returns_summary(self):
        draft = _make_draft()
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        fields, context = _ctx({"departure_location": "西安市区"})

        out = asyncio.run(tool.func(
            draft_id="draft-1", fields=fields,
            actor_user_id="u1", execution_context=context,
        ))
        assert out["ok"] is True
        assert out["draft_id"] == "draft-1"
        assert out["version"] == 2  # 乐观并发推进
        # 草稿是不可变值对象：apply_updates 产生新实例，store 持有新版本。
        entry = store._draft.requirements.entries["departure_location"]
        assert entry["value"] == "西安市区"
        assert entry["source"] == "user_input"
        # quote 命中的证据序号进入回执（供审计追溯）。
        assert out["provenance"] == {"departure_location": 0}

    def test_same_value_resubmission_does_not_bump_version(self):
        """同值 update_draft 不产生无意义新版本（否则会误判需求变更）。"""
        draft = _make_draft()
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        fields, context = _ctx({"departure_location": "西安市"})
        first = asyncio.run(tool.func(
            draft_id="draft-1", fields=fields,
            actor_user_id="u1", execution_context=context,
        ))
        assert first["changed"] is True and first["version"] == 2
        stored_before = store._draft
        repeat = asyncio.run(tool.func(
            draft_id="draft-1", fields=fields,
            actor_user_id="u1", execution_context=context,
        ))
        assert repeat["ok"] is True
        assert repeat["version"] == 2
        assert repeat["changed"] is False
        assert "版本未推进" in repeat["note"]
        assert store._draft is stored_before
        # 真正修改一个字段仍然推进版本
        fields2, context2 = _ctx({"travel_days": 3}, today="2026-12-19")
        changed = asyncio.run(tool.func(
            draft_id="draft-1", fields=fields2,
            actor_user_id="u1", execution_context=context2,
        ))
        assert changed["version"] == 3 and changed["changed"] is True
        assert store._draft.requirements.value_of("travel_days") == 3

    def test_owner_boundary_rejects_foreign_actor(self):
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        fields, _ = _ctx({"departure_location": "宝鸡市"})
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(tool.func(
                draft_id="draft-1", fields=fields, actor_user_id="intruder",
            ))
        assert exc.value.code is ErrorCode.THREAD_FORBIDDEN

    def test_unknown_draft_id_rejected(self):
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        fields, _ = _ctx({"departure_location": "宝鸡市"})
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(tool.func(
                draft_id="draft-404", fields=fields, actor_user_id="u1",
            ))
        assert exc.value.code is ErrorCode.PLANNING_DRAFT_NOT_FOUND

    def test_out_of_range_value_rejected_in_receipt(self):
        """越界值不再整体失败工具调用：逐字段拒绝（invalid_value）可自纠。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        fields, context = _ctx({"travel_days": 16}, today="2026-12-19")
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields=fields,
            actor_user_id="u1", execution_context=context,
        ))
        assert out["ok"] is True and out["changed"] is False
        rejected = _rejected_reasons(out)
        assert rejected["travel_days"]["reason"] == "invalid_value"
        assert "next_step" in out
        assert store._draft.version == 1

    @pytest.mark.parametrize("kwargs", [
        {"draft_id": "  ", "fields": {"departure_location": {"value": "宝鸡市", "quote": "宝鸡市"}}},
        {"draft_id": "draft-1", "fields": {}},
        {"draft_id": "draft-1", "fields": "departure_location"},
        {"draft_id": "", "fields": {"departure_location": {"value": "宝鸡市", "quote": "宝鸡市"}}},
    ])
    def test_malformed_arguments_rejected(self, kwargs):
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(tool.func(actor_user_id="u1", **kwargs))
        assert exc.value.code is ErrorCode.VALIDATION_ERROR

    def test_missing_actor_rejected(self):
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        fields, _ = _ctx({"departure_location": "宝鸡市"})
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(tool.func(draft_id="draft-1", fields=fields))
        assert exc.value.code is ErrorCode.VALIDATION_ERROR

    def test_store_not_ready_rejected(self):
        tool = build_update_draft_tool(lambda: None)
        fields, _ = _ctx({"departure_location": "宝鸡市"})
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(tool.func(
                draft_id="draft-1", fields=fields, actor_user_id="u1",
            ))
        assert exc.value.code is ErrorCode.VALIDATION_ERROR

    def test_executor_injects_actor_on_execution(self):
        """actor 注入链路：模型 tool_call 只带 draft_id/fields，执行身份
        由 ToolExecutor 从执行上下文注入——模型无法伪造 actor。"""
        draft = _make_draft()
        store = FakeDraftStore(draft)
        executor = ToolExecutor(
            [build_update_draft_tool(lambda: store)], default_timeout_seconds=10,
        )
        fields, _ = _ctx({"departure_location": "宝鸡市"})
        result = asyncio.run(executor.execute_one(
            tool_call("c1", UPDATE_DRAFT_TOOL_NAME,
                      draft_id="draft-1", fields=fields),
            actor_user_id="u1",
            execution_context={"_user_input": "宝鸡市，不要西安了"},
        ))
        assert result.ok is True, result.error_message
        assert result.content["version"] == 2


class TestPropositionVerification:
    """命题验证流水逐 reason_code（e2e；单元覆盖见 test_propositions.py）。"""

    def test_quote_not_found_rejects_without_writing(self):
        """quote 未命中用户原话：拒绝且零写入（不静默降级）。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"departure_location": proposition("西安市区", "从西安市区出发")},
            actor_user_id="u1",
            execution_context={"_user_input": "我想去延安玩"},
        ))
        assert out["ok"] is True and out["changed"] is False
        rejected = _rejected_reasons(out)
        assert rejected["departure_location"]["reason"] == "quote_not_found"
        assert "assumptions" in out["next_step"]
        assert store._draft.version == 1
        assert store._draft.requirements.value_of("departure_location") is None

    def test_value_mismatch_returns_server_value_and_resubmit_succeeds(self):
        """提交值与服务端重算不一致：拒绝附 server_value；自纠后重提通过。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"plan_date": proposition(
                "2026-12-26", "12月25日出发", kind="month_day")},
            actor_user_id="u1",
            execution_context={"_user_input": "12月25日出发去延安",
                               "_today": "2026-12-19"},
        ))
        rejected = _rejected_reasons(out)
        assert rejected["plan_date"]["reason"] == "value_mismatch"
        assert rejected["plan_date"]["server_value"] == "2026-12-25"
        assert "server_value" in out["next_step"]
        assert store._draft.requirements.source_of("plan_date") == "default"
        # 自纠重提：以服务端值再次提交（quote 不变）。
        fixed = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"plan_date": proposition(
                "2026-12-25", "12月25日出发", kind="month_day")},
            actor_user_id="u1",
            execution_context={"_user_input": "12月25日出发去延安",
                               "_today": "2026-12-19"},
        ))
        assert fixed["ok"] is True and fixed["changed"] is True
        req = store._draft.requirements
        assert req.value_of("plan_date") == "2026-12-25"
        assert req.source_of("plan_date") == "user_input"

    def test_negated_claim_rejected_and_withdraw_succeeds(self):
        """紧邻否定的引用不作为正向断言；撤销须引用原话并指明旧值。"""
        draft = TravelPlanningCoordinator.apply_updates(_make_draft(), [
            {"field": "plan_date", "value": "2026-12-26",
             "source": "inferred", "basis": "weekend_range"}])
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"plan_date": proposition(
                "2026-12-26", "周末", kind="weekend")},
            actor_user_id="u1",
            execution_context={"_user_input": "不要周末了", "_today": "2026-12-19"},
        ))
        rejected = _rejected_reasons(out)
        assert rejected["plan_date"]["reason"] == "negated_claim"
        assert "withdraw" in out["next_step"]
        assert store._draft.requirements.value_of("plan_date") == "2026-12-26"
        # 原话和旧值均匹配，撤销已记录的日期。
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields={},
            withdraw={"plan_date": {"quote": "不要周末了", "expected_value": "2026-12-26"}},
            actor_user_id="u1",
            execution_context={"_user_input": "不要周末了", "_today": "2026-12-19"},
        ))
        assert out["ok"] is True and out["changed"] is True
        assert out["withdrawn"] == ["plan_date"]
        assert store._draft.requirements.value_of("plan_date") is None
        assert store._draft.requirements.entries.get("plan_date") is None

    def test_needs_confirmation_returns_candidates(self):
        """模糊表达（无前缀周末）不写死：回执候选值，请模型 ask_user。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"plan_date": proposition(
                "2026-12-26", "找个周末出发", kind="weekend")},
            actor_user_id="u1",
            execution_context={"_user_input": "想找个周末出发去陕西",
                               "_today": "2026-12-19"},
        ))
        assert out["ok"] is True and out["changed"] is False
        (item,) = out["needs_confirmation"]
        assert item["field"] == "plan_date"
        # 2026-12-19 恰为周六：无前缀「周末」= 即将到来的本周末（周日进行中
        # 不额外顺延），候选 = 周六+周日两天。
        assert item["candidates"] == ["2026-12-19", "2026-12-20"]
        assert "ask_user" in out["next_step"]
        assert store._draft.requirements.source_of("plan_date") == "default"

    def test_needs_confirmation_for_missing_offset_anchor_uses_reason(self):
        """缺少偏移基准时回执带可行动 reason，而不是「候选：[]」。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"travel_days": proposition(
                4, "多玩一天", kind="relative_offset")},
            actor_user_id="u1",
            execution_context={"_user_input": "多玩一天",
                               "_today": "2026-12-19"},
        ))
        assert out["ok"] is True and out["changed"] is False
        (item,) = out["needs_confirmation"]
        assert item["field"] == "travel_days"
        assert item["candidates"] == []
        assert "缺少偏移基准" in out["next_step"]
        assert "候选：[]" not in out["next_step"]

    def test_invalid_time_expression_rejected(self):
        """不可解析的时间表达（quote 无日期）：invalid_expression，不猜。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"plan_date": proposition(
                "2026-12-25", "圣诞节出发", kind="month_day")},
            actor_user_id="u1",
            execution_context={"_user_input": "圣诞节出发吧",
                               "_today": "2026-12-19"},
        ))
        assert _rejected_reasons(out)["plan_date"]["reason"] == "invalid_expression"
        assert store._draft.requirements.value_of("plan_date") != "2026-12-25"

    def test_unknown_field_rejected(self):
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"departure_place": proposition("宝鸡市", "从宝鸡市出发")},
            actor_user_id="u1",
            execution_context={"_user_input": "从宝鸡市出发"},
        ))
        assert _rejected_reasons(out)["departure_place"]["reason"] == "invalid_field"

    def test_conflicting_claim_rejected(self):
        """同字段同时 fields + withdraw：整字段拒绝（含糊指令）。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"travel_mode": proposition("self_driving", "自驾去")},
            withdraw={"travel_mode": {"quote": "自驾去", "expected_value": None}},
            actor_user_id="u1",
            execution_context={"_user_input": "自驾去，不要自驾了"},
        ))
        assert _rejected_reasons(out)["travel_mode"]["reason"] == "conflicting_claim"
        assert store._draft.version == 1

    def test_no_evidence_fail_closed_but_assumptions_still_land(self):
        """无用户原话：命题全部 quote_not_found（fail-closed）；
        显式 assumptions 仍可落 inferred。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"departure_location": proposition("西安市区", "西安市区")},
            assumptions={"travel_days": {"value": 3, "basis": "day_range"}},
            actor_user_id="u1",
        ))
        assert out["ok"] is True and out["changed"] is True
        req = store._draft.requirements
        assert _rejected_reasons(out)["departure_location"]["reason"] == "quote_not_found"
        assert req.value_of("departure_location") is None
        assert req.entries["travel_days"] == {
            "value": 3, "source": "inferred", "basis": "day_range"}


class TestWithdrawDeferLifecycle:
    def test_withdraw_removes_entry_and_receipt_reports_it(self):
        draft = TravelPlanningCoordinator.apply_updates(_make_draft(), [
            {"field": "travel_days", "value": 5, "source": "user_input"}])
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields={},
            withdraw={"travel_days": {"quote": "天数先不要了", "expected_value": 5}},
            actor_user_id="u1",
            execution_context={"_user_input": "天数先不要了，其他再说"},
        ))
        assert out["ok"] is True and out["withdrawn"] == ["travel_days"]
        assert store._draft.requirements.value_of("travel_days") is None

    def test_withdraw_critical_field_flips_ready_to_collecting(self):
        draft = TravelPlanningCoordinator.apply_updates(_make_draft(), [
            {"field": "departure_location", "value": "西安", "source": "user_input"},
            {"field": "travel_days", "value": 5, "source": "user_input"},
            {"field": "travel_mode", "value": "self_driving", "source": "user_input"}])
        assert draft.status.value == "ready"
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields={},
            withdraw={"travel_days": {"quote": "天数不要了", "expected_value": 5}},
            actor_user_id="u1",
            execution_context={"_user_input": "天数不要了，重新想"},
        ))
        assert out["withdrawn"] == ["travel_days"]
        assert out["ready"] is False
        assert out["status"] == "collecting"

    def test_withdraw_requires_quote_hit(self):
        """未授权撤销=0：withdraw quote 未命中 → 拒绝且条目保留。"""
        draft = TravelPlanningCoordinator.apply_updates(_make_draft(), [
            {"field": "travel_days", "value": 5, "source": "user_input"}])
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields={},
            withdraw={"travel_days": {"quote": "不想去了", "expected_value": 5}},
            actor_user_id="u1",
            execution_context={"_user_input": "再帮我看看别的路线"},
        ))
        assert _rejected_reasons(out)["travel_days"]["reason"] == "quote_not_found"
        assert out.get("withdrawn") is None
        assert store._draft.requirements.value_of("travel_days") == 5
        assert store._draft.version == 2

    @pytest.mark.parametrize("action", ["withdraw", "defer"])
    def test_stale_action_preserves_draft_and_returns_exact_target(self, action):
        draft = TravelPlanningCoordinator.apply_updates(_make_draft(), [
            {"field": "heritage_interests", "value": ["甲、乙"], "source": "user_input"}])
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        text = "之前指定的项目先取消"
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields={}, actor_user_id="u1",
            execution_context={"_user_input": text},
            **{action: {"heritage_interests": {"quote": text, "expected_value": ["甲", "乙"]}}},
        ))
        assert not out["changed"] and store._draft is draft
        assert not out.get("withdrawn") and not out.get("deferred")
        rejected, = out["rejected"]
        assert rejected["reason"] == "action_target_changed"
        assert list(rejected["current_value"]) == ["甲、乙"]
        assert out["next_step"]

    @pytest.mark.parametrize("action", ["withdraw", "defer"])
    def test_previous_action_cannot_clear_new_duration(self, action):
        draft = TravelPlanningCoordinator.apply_updates(_make_draft(), [
            {"field": "travel_days", "value": 5, "source": "user_input"}])
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        text = "原先的时长先取消"

        def submit(days):
            record = {"kind": "message", "text": text, "anchor": {"travel_days": days}}
            return asyncio.run(tool.func(
                draft_id="draft-1", fields={}, actor_user_id="u1",
                execution_context={"_user_evidence": [record]},
                **{action: {"travel_days": {"quote": text, "expected_value": 5}}},
            ))

        stale = submit(3)
        assert not stale["changed"] and store._draft is draft
        assert _rejected_reasons(stale)["travel_days"]["reason"] == "action_target_changed"
        assert submit(5)["changed"]
        assert store._draft.requirements.value_of("travel_days") is None
        assert ("travel_days" in store._draft.requirements.deferred) == (action == "defer")

    def test_withdraw_absent_field_reports_nothing(self):
        """对不存在字段的 withdraw 不宣称已撤回。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields={},
            withdraw={"departure_location": {"quote": "出发地不要了", "expected_value": None}},
            actor_user_id="u1",
            execution_context={"_user_input": "出发地不要了，重新想"},
        ))
        assert out["ok"] is True
        assert "withdrawn" not in out
        assert out["changed"] is False
        assert store._draft.version == 1

    def test_withdraw_companion_count_not_rederived(self):
        """withdraw companion_count 不被 solo 派生覆盖回写。"""
        draft = TravelPlanningCoordinator.apply_updates(_make_draft(), [
            {"field": "companion_group", "value": "solo", "source": "user_input"},
            {"field": "companion_count", "value": 1, "source": "user_input"}])
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields={},
            withdraw={"companion_count": {"quote": "人数先不要了", "expected_value": 1}},
            actor_user_id="u1",
            execution_context={"_user_input": "人数先不要了，后面再说"},
        ))
        assert out["withdrawn"] == ["companion_count"]
        req = store._draft.requirements
        assert req.value_of("companion_count") is None
        assert req.value_of("companion_group") == "solo"  # 人群保留
        assert req.deferred == frozenset()

    def test_defer_companion_count_tool_level(self):
        """defer companion_count 落暂置且无条目、派生不回写。"""
        draft = TravelPlanningCoordinator.apply_updates(_make_draft(), [
            {"field": "companion_group", "value": "solo", "source": "user_input"},
            {"field": "companion_count", "value": 1, "source": "user_input"}])
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields={},
            defer={"companion_count": {"quote": "人数先不定", "expected_value": 1}},
            actor_user_id="u1",
            execution_context={"_user_input": "人数先不定，到时候再说"},
        ))
        assert out["deferred"] == ["companion_count"]
        req = store._draft.requirements
        assert req.deferred == frozenset({"companion_count"})
        assert req.value_of("companion_count") is None
        assert req.value_of("companion_group") == "solo"

    def test_defer_marks_field_blocks_inference_and_user_value_releases(self):
        """暂置生命周期：暂置 → 推断不得写入 → 用户明确值自动解除。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields={},
            defer={"departure_location": {"quote": "出发地先不定", "expected_value": None}},
            assumptions={"travel_days": {"value": 3, "basis": "day_range"}},
            actor_user_id="u1",
            execution_context={"_user_input": "出发地先不定，天数先按三天估"},
        ))
        assert out["ok"] is True
        assert out["deferred"] == ["departure_location"]
        req = store._draft.requirements
        assert req.deferred == frozenset({"departure_location"})
        assert req.value_of("departure_location") is None
        assert req.value_of("travel_days") == 3  # 其他字段照常推进
        # 引导文本显式告知勿重复追问。
        guidance = render_planning_guidance(store._draft, compute_readiness(store._draft))
        assert "用户已暂置：出发地" in guidance and "勿重复询问" in guidance
        assert all("出发地" not in line for line in guidance.splitlines()
                   if line.startswith(("关键条件未确认", "建议补充")))
        # 暂置字段推断不得写入（deferred_locked）。
        blocked = asyncio.run(tool.func(
            draft_id="draft-1", fields={},
            assumptions={"departure_location": {"value": "宝鸡市"}},
            actor_user_id="u1",
            execution_context={"_user_input": "出发地先不定，其他再说"},
        ))
        assert _rejected_reasons(blocked)["departure_location"]["reason"] == "deferred_locked"
        # 用户给出明确值 → 写入并自动移出暂置。
        released = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"departure_location": proposition("西安市区", "从西安市区出发")},
            actor_user_id="u1",
            execution_context={"_user_input": "出发地先不定，还是从西安市区出发吧"},
        ))
        assert released["ok"] is True and released["changed"] is True
        req = store._draft.requirements
        assert req.value_of("departure_location") == "西安市区"
        assert req.source_of("departure_location") == "user_input"
        assert req.deferred == frozenset()

    def test_deferred_field_counts_as_missing_for_readiness(self):
        """暂置字段按 missing 计入就绪阻塞。"""
        draft = TravelPlanningCoordinator.apply_updates(_make_draft(), [
            {"field": "travel_days", "value": 5, "source": "user_input"},
            {"field": "travel_mode", "value": "self_driving", "source": "user_input"},
        ], )
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields={},
            defer={"departure_location": {"quote": "出发地再想想", "expected_value": None}},
            actor_user_id="u1",
            execution_context={"_user_input": "出发地再想想"},
        ))
        assert out["ready"] is False
        assert "departure_location" in compute_readiness(store._draft).missing_fields
        assert out["deferred"] == ["departure_location"]
        assert "出发地" not in out["missing"]


class TestSourceAndAssumptions:
    def test_explicit_quote_is_user_input_and_assumption_is_inferred(self):
        """quote 命中 → user_input；assumptions → inferred（不变）。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        fields, context = _ctx({"departure_location": "西安市区"})
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields=fields,
            assumptions={"travel_days": {"value": 3, "basis": "day_range"},
                         "companion_count": {"value": 2}},
            actor_user_id="u1", execution_context=context,
        ))
        assert out["ok"] is True
        req = store._draft.requirements
        assert req.entries["departure_location"] == {
            "value": "西安市区", "source": "user_input"}
        assert req.entries["travel_days"] == {
            "value": 3, "source": "inferred", "basis": "day_range"}
        assert req.entries["companion_count"] == {
            "value": 2, "source": "inferred", "basis": "model_assumption"}
        assert "系统推测" in "".join(out["summary"])

    def test_same_field_in_fields_and_assumptions_fields_wins(self):
        """同字段双通道：fields 优先，assumption 丢弃（不降级不覆盖）。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        fields, context = _ctx({"companion_count": 2})
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields=fields,
            assumptions={"companion_count": {"value": 5}},
            actor_user_id="u1", execution_context=context,
        ))
        assert out["ok"] is True
        entry = store._draft.requirements.entries["companion_count"]
        assert entry == {"value": 2, "source": "user_input"}

    def test_numeric_normalization_in_proposition_values(self):
        """整数字段命题值接受单位后缀/中文数字（工具层机械归一，与
        resolve_field_answer 同源）；日历权威校验仍按 quote 原话。"""
        store = FakeDraftStore()
        tool = build_start_planning_tool(lambda: store)
        out = asyncio.run(tool.func(
            actor_user_id="u1", thread_id="t1",
            fields={"companion_count": proposition("2人", "两个人同行"),
                    "travel_days": proposition("两天", "玩两天", kind="day_count")},
            execution_context={
                "_user_input": "我们两个人同行，玩两天",
                "planning_favorites": {
                    "actor_user_id": "u1", "status": "available", "items": []},
            },
        ))
        assert out["ok"] is True and out["created"] is True
        req = store._draft.requirements
        assert req.value_of("companion_count") == 2
        assert req.source_of("companion_count") == "user_input"
        assert req.value_of("travel_days") == 2
        assert req.source_of("travel_days") == "user_input"

    def test_companion_contradiction_still_rejected_by_domain(self):
        """领域一致性（同行人群/人数矛盾）拒绝语义不变（整批失败）。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        fields, context = _ctx({"companion_group": "couple", "companion_count": 3})
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(tool.func(
                draft_id="draft-1", fields=fields,
                actor_user_id="u1", execution_context=context,
            ))
        assert exc.value.code is ErrorCode.VALIDATION_ERROR
        assert store._draft.version == 1

    def test_assumptions_only_update_allowed(self):
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields={},
            assumptions={"travel_days": {"value": 4, "basis": "day_range"}},
            actor_user_id="u1",
            execution_context={"_user_input": "先按个大概来吧"},
        ))
        assert out["ok"] is True
        entry = store._draft.requirements.entries["travel_days"]
        assert entry == {"value": 4, "source": "inferred", "basis": "day_range"}

    def test_prior_ask_answers_stay_user_input_in_later_round(self):
        """多轮 Ask 后才落草稿：早前轮次的用户回答不降级（回归）。

        证据域是 Run 级累积的全部用户原话；模型命题 quote 引用早前回答
        仍逐字命中。
        """
        from Agent.domain.planning_draft.explicit_input import normalize_user_evidence

        draft = _make_draft()
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        first_round = (
            "1. 你打算从哪里出发？\n回答：北京\n\n"
            "2. 想玩几天？\n回答：6天\n\n"
            "3. 偏好哪种出行方式？\n回答：公共交通\n\n"
            "4. 几个人出行，和谁一起？\n回答：一个人")
        records = (normalize_user_evidence("我想规划一趟旅行")
                   + normalize_user_evidence(first_round))
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={
                "departure_location": proposition("北京", "北京"),
                "travel_days": proposition(6, "6天", kind="day_count"),
                "travel_mode": proposition("public_transport", "公共交通"),
                "companion_count": proposition(1, "一个人"),
                "companion_group": proposition("solo", "一个人"),
            },
            actor_user_id="u1",
            execution_context={
                "_user_evidence": records,
                "_original_user_input": "我想规划一趟旅行",
                "_user_input": "美食、1W够吗、轻松悠闲",
            },
        ))
        assert out["ok"] is True
        req = store._draft.requirements
        for field in ("departure_location", "travel_days", "travel_mode",
                      "companion_count", "companion_group"):
            assert req.source_of(field) == "user_input", field
        assert req.entries["departure_location"]["value"] == "北京"

    def test_explicit_relationship_and_date_are_accepted(self):
        departure = date.today() + timedelta(days=7)
        draft = _make_draft()
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        original = f"{departure.year}年{departure.month}月{departure.day}日出发"
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={
                "companion_group": proposition("couple", "我和女朋友"),
                "plan_date": proposition(departure.isoformat(), original,
                                         kind="ymd"),
            },
            actor_user_id="u1",
            execution_context={
                "_original_user_input": original,
                "_user_input": "我和女朋友一起去",
            },
        ))
        assert out["ok"] is True
        req = store._draft.requirements
        assert req.value_of("companion_group") == "couple"
        assert req.value_of("companion_count") == 2
        assert req.source_of("plan_date") == "user_input"


class TestConfirmItineraryPath:
    def test_confirm_requires_isolated_call(self):
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        fields, _ = _ctx({"budget_range": "1万元"})
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(tool.func(
                draft_id="draft-1", fields=fields,
                actor_user_id="u1", confirm_itinerary=True,
            ))
        assert exc.value.code is ErrorCode.VALIDATION_ERROR
        with pytest.raises(HarnessRuntimeError):
            asyncio.run(tool.func(
                draft_id="draft-1", fields={},
                withdraw={"departure_location": {"quote": "不要了", "expected_value": None}},
                actor_user_id="u1", confirm_itinerary=True,
            ))

    def test_confirm_itinerary_keeps_requirements_untouched(self):
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields={},
            actor_user_id="u1", confirm_itinerary=True,
        ))
        assert out["ok"] is True and out["changed"] is False
        assert "仅核对并确认现有行程" in out["note"]
        assert store._draft.version == 1


class TestBatchAskAnswerEvidence:
    """题干用于理解问题，不提供用户没有说出的单位或字段绑定。"""

    _ORIGINAL = "想去西安看非遗，帮我安排一下"

    def _update(self, store, user_text, fields=None):
        tool = build_update_draft_tool(lambda: store)
        if fields is None:
            fields = {
                "travel_days": proposition(9, "9天", kind="day_count"),
                "departure_location": proposition("武汉", "武汉"),
                "companion_count": proposition(3, "3"),
            }
        return asyncio.run(tool.func(
            draft_id="draft-1",
            fields=fields,
            actor_user_id="u1",
            execution_context={
                "_original_user_input": self._ORIGINAL,
                "_user_input": user_text,
                "_today": "2026-12-21"},
        ))

    def test_bound_batch_retains_answers_and_field_sources(self):
        from Agent.runtime.execution.interaction_batch import answer_records, normalize_questions

        specs = normalize_questions([
            {"id": "days", "prompt": "想待多久？", "field": "travel_days"},
            {"id": "from", "prompt": "从哪里出发？", "field": "departure_location"},
            {"id": "people", "prompt": "同行几个人？", "field": "companion_count"},
        ])
        records = answer_records([("days", "9"), ("from", "武汉"), ("people", "3")],
                                 questions=specs)
        store = FakeDraftStore(_make_draft())
        out = asyncio.run(build_update_draft_tool(lambda: store).func(
            draft_id="draft-1", actor_user_id="u1",
            fields={"travel_days": proposition(9, "9", kind="day_count"),
                    "departure_location": proposition("武汉", "武汉"),
                    "companion_count": proposition(3, "3")},
            execution_context={"_user_evidence": records}))
        assert out["provenance"] == {"travel_days": 0, "departure_location": 1,
                                     "companion_count": 2}
        for field, value in (("travel_days", 9), ("departure_location", "武汉"),
                             ("companion_count", 3)):
            assert store._draft.requirements.entries[field] == {
                "source": "user_input", "value": value}

    def test_rendered_answer_does_not_inherit_unit_from_prompt(self):
        store = FakeDraftStore(_make_draft())
        out = self._update(store, (
            "1. 这次想玩几天？\n回答：9\n\n"
            "2. 从哪里出发？\n回答：武汉\n\n"
            "3. 同行几个人？\n回答：3人"))
        assert _rejected_reasons(out)["travel_days"]["reason"] == "quote_not_found"
        assert store._draft.requirements.value_of("travel_days") is None
        assert store._draft.requirements.value_of("departure_location") == "武汉"
        assert store._draft.requirements.value_of("companion_count") == 3

    def test_bare_number_quote_from_bound_answer_is_valid_day_count(self):
        """结构化 Ask 记录（field 绑定）的裸数字回答逐字进入证据域：
        quote="9" 可用，补单位的 quote="9天" 不属于原话。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        records = [{"kind": "ask_answer", "question_id": "days",
                    "field": "travel_days", "prompt": "这次想玩几天？",
                    "answer": "9"}]
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"travel_days": proposition(9, "9", kind="day_count")},
            actor_user_id="u1",
            execution_context={"_user_evidence": records,
                               "_today": "2026-12-21"}))
        assert out["ok"] is True and out["changed"] is True
        assert store._draft.requirements.entries["travel_days"] == {
            "value": 9, "source": "user_input"}
        assert out["provenance"] == {"travel_days": 0}
        out2 = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"travel_days": proposition(9, "9天", kind="day_count")},
            actor_user_id="u1",
            execution_context={"_user_evidence": records,
                               "_today": "2026-12-21"}))
        assert not out2["changed"] and "travel_days" not in out2.get("provenance", {})
        assert _rejected_reasons(out2)["travel_days"]["reason"] == "quote_not_found"

    def test_bare_number_quote_from_unbound_text_needs_context(self):
        """自由消息/未绑定文本中的裸数字不作为时间命题证据：拒绝并提示
        引用带单位/日期的原话或改用 ask_user。"""
        store = FakeDraftStore(_make_draft())
        out = self._update(store, "我们3个人，预算2500",
                           fields={"travel_days": proposition(3, "3", kind="day_count")})
        rejected = _rejected_reasons(out)["travel_days"]
        assert rejected["reason"] == "quote_needs_context"
        assert "ask_user" in rejected["message"]
        assert store._draft.requirements.value_of("travel_days") is None

    def test_bound_answer_cannot_support_other_field_claim(self):
        """绑定到其他字段的 Ask 回答不能支持本字段命题
        （quote_field_mismatch）；自由消息与未绑定回答不受限。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        records = [
            {"kind": "ask_answer", "question_id": "room", "field": "special_requests",
             "prompt": "住什么房？", "answer": "3人间"},
            {"kind": "ask_answer", "question_id": "people", "field": "companion_count",
             "prompt": "几个人出行？", "answer": "2"},
        ]
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"companion_count": proposition(3, "3人间")},
            actor_user_id="u1", execution_context={"_user_evidence": records}))
        assert _rejected_reasons(out)["companion_count"]["reason"] == "quote_field_mismatch"
        assert store._draft.requirements.value_of("companion_count") is None
        # 同字段答案照常支持。
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"companion_count": proposition(2, "2")},
            actor_user_id="u1", execution_context={"_user_evidence": records}))
        assert store._draft.requirements.entries["companion_count"] == {
            "value": 2, "source": "user_input"}
        assert out["provenance"] == {"companion_count": 1}

    def test_people_question_bare_number_answer_is_user_input(self):
        """人数题答案（问答对裸数字）→ companion_count 按用户明确人数落库。"""
        store = FakeDraftStore(_make_draft())
        out = self._update(store, "同行几个人？\n回答：3",
                           fields={"companion_count": proposition(3, "3")})
        req = store._draft.requirements
        assert req.value_of("companion_count") == 3
        assert req.source_of("companion_count") == "user_input"

    @pytest.mark.parametrize("quote,value,accepted", [
        ("2027年3月18日", "2027-03-18", True),
        ("2027年3月18日", "2027-03-19", False),
        ("2027年3月19日", "2027-03-19", False),
    ])
    def test_full_date_literal_still_requires_user_evidence_and_agreement(
            self, quote, value, accepted):
        store = FakeDraftStore(_make_draft())
        initial = store._draft.requirements.value_of("plan_date")
        out = asyncio.run(build_update_draft_tool(lambda: store).func(
            draft_id="draft-1", actor_user_id="u1",
            fields={"plan_date": proposition(value, quote, kind="iso_date")},
            execution_context={"_user_input": "2027年3月18日出发", "_today": "2026-12-19"}))
        assert ("plan_date" not in _rejected_reasons(out)) == accepted
        assert store._draft.requirements.value_of("plan_date") == (value if accepted else initial)

    def test_prompt_text_is_not_evidence(self):
        """题干不是用户原话：引用题干日期的命题被拒（题干隔离不变）。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"plan_date": proposition(
                "2026-12-25", "2026-12-25", kind="iso_date")},
            actor_user_id="u1",
            execution_context={"_user_evidence": [{
                "kind": "ask_answer", "question_id": "q1", "field": "",
                "prompt": "要安排2026-12-25出发吗？", "answer": "不要",
            }], "_today": "2026-12-19"},
        ))
        assert _rejected_reasons(out)["plan_date"]["reason"] == "quote_not_found"
        assert store._draft.requirements.value_of("plan_date") != "2026-12-25"

    def test_structured_records_support_latest_round_quotes(self):
        """同字段后续回答是新一轮明确决定：引用新答案写新值。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        records = [
            {"kind": "message", "text": "想去西安看非遗"},
            {"kind": "ask_answer", "question_id": "people",
             "field": "companion_count", "prompt": "几个人出行？", "answer": "2"},
            {"kind": "ask_answer", "question_id": "people-2",
             "field": "companion_count", "prompt": "几个人出行？", "answer": "3"},
        ]
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"companion_count": proposition(3, "3")},
            actor_user_id="u1",
            execution_context={"_user_evidence": records},
        ))
        assert out["ok"] is True
        assert store._draft.requirements.entries["companion_count"] == {
            "value": 3, "source": "user_input"}


class TestPlanningToolReadiness:
    def test_update_draft_ready_depends_only_on_critical_route_fields(self):
        """关键路线条件齐备即 ready；预算/偏好/同行人数等只留作建议补充项。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        fields, context = _ctx({
            "departure_location": "西安市", "travel_days": 6,
            "travel_mode": "public_transport",
        })
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields=fields,
            actor_user_id="u1", execution_context=context,
        ))
        assert out["ready"] is True
        assert out["status"] == "ready"
        assert "critical_ready" not in out
        assert "全程总预算范围" in out["missing"]
        assert "同行人数" in out["missing"]


class TestStartPlanningTool:
    def test_creates_empty_draft_for_thread(self):
        """模型自发起：建的是无收藏快照的空草稿，必需字段全缺。"""
        store = FakeDraftStore()
        tool = build_start_planning_tool(lambda: store)

        out = asyncio.run(tool.func(actor_user_id="u1", thread_id="t1"))

        assert out["ok"] is True
        assert out["created"] is True
        assert out["status"] == "collecting"
        assert out["ready"] is False
        assert out["missing"] == [
            FIELD_LABELS["departure_location"], FIELD_LABELS["travel_days"],
            FIELD_LABELS["travel_mode"], FIELD_LABELS["companion_count"], FIELD_LABELS["budget_range"],
            "出行偏好",
        ]
        # 线程归属来自执行上下文（非模型参数）。
        assert store._draft.thread_id == "t1"
        assert store._draft.actor_user_id == "u1"

    def test_idempotent_per_thread(self):
        """一线程一份：重复调用返回既有草稿，不新建。"""
        store = FakeDraftStore()
        tool = build_start_planning_tool(lambda: store)
        first = asyncio.run(tool.func(actor_user_id="u1", thread_id="t1"))
        second = asyncio.run(tool.func(actor_user_id="u1", thread_id="t1"))

        assert second["created"] is False
        assert second["draft_id"] == first["draft_id"]
        assert second["version"] == 1

    def test_existing_draft_accepts_same_numeric_forms_as_new_draft(self):
        """同一输入不能因草稿是否已存在而时好时坏：`2人`/`两天` 在两个
        分支都必须归一化后交给领域校验（回归：既有草稿分支曾用原始值）。"""
        store = FakeDraftStore()
        tool = build_start_planning_tool(lambda: store)
        asyncio.run(tool.func(actor_user_id="u1", thread_id="t1"))
        out = asyncio.run(tool.func(
            actor_user_id="u1", thread_id="t1",
            fields={"companion_count": proposition("2人", "两个人同行"),
                    "travel_days": proposition("两天", "玩两天", kind="day_count")},
            execution_context={
                "_user_input": "我们两个人同行，玩两天",
                "planning_favorites": {
                    "actor_user_id": "u1", "status": "available", "items": []},
            }))
        assert out["created"] is False
        assert store._draft.requirements.value_of("companion_count") == 2
        assert store._draft.requirements.value_of("travel_days") == 2

    def test_start_planning_writes_propositions_and_receipt(self):
        store = FakeDraftStore()
        tool = build_start_planning_tool(lambda: store)
        fields, context = _ctx(
            {"departure_location": "武汉", "travel_days": 9},
            today="2026-12-21",
            planning_favorites={
                "actor_user_id": "u1", "status": "available", "items": []},
        )
        out = asyncio.run(tool.func(
            actor_user_id="u1", thread_id="t1", fields=fields,
            execution_context=context,
        ))
        assert out["ok"] is True and out["created"] is True
        req = store._draft.requirements
        assert req.source_of("departure_location") == "user_input"
        assert req.source_of("travel_days") == "user_input"
        assert req.value_of("travel_days") == 9
        assert "rejected" not in out

    def test_start_planning_rejects_bad_quotes_with_receipt(self):
        """start_planning 与 update_draft 同一验证面：quote 未命中不落库。"""
        store = FakeDraftStore()
        tool = build_start_planning_tool(lambda: store)
        out = asyncio.run(tool.func(
            actor_user_id="u1", thread_id="t1",
            fields={"departure_location": proposition("武汉", "武汉")},
            execution_context={
                "_user_input": "想去西安看非遗",
                "planning_favorites": {
                    "actor_user_id": "u1", "status": "available", "items": []},
            },
        ))
        assert out["ok"] is True and out["created"] is True
        assert _rejected_reasons(out)["departure_location"]["reason"] == "quote_not_found"
        assert store._draft.requirements.value_of("departure_location") is None
        assert "next_step" in out

    def test_start_planning_anchor_matches_update_draft_at_month_boundary(self):
        """新建草稿路径的日历参照与 create_draft 落库默认明日对齐。

        月末边界的裸日表达在 start_planning 与 update_draft 结果一致：
        start_planning 新建草稿时以落库默认明日 plan_date 作为 anchor，不能
        因 anchor 为空而把裸日按今天月解释成需确认，导致同话不同果。"""
        favorites = {
            "actor_user_id": "u1", "status": "available", "items": []}
        fields = {"plan_date": proposition("2027-01-15", "15号出发",
                                           kind="bare_day")}
        # start_planning 新建（today=2026-12-31，默认明日=2027-01-01）。
        store = FakeDraftStore()
        start = build_start_planning_tool(lambda: store)
        out = asyncio.run(start.func(
            actor_user_id="u1", thread_id="t-anchor", fields=fields,
            execution_context={"_user_input": "15号出发去延安",
                               "_today": "2026-12-31",
                               "planning_favorites": favorites},
        ))
        assert "needs_confirmation" not in out, out.get("needs_confirmation")
        assert store._draft.requirements.value_of("plan_date") == "2027-01-15"
        assert store._draft.requirements.source_of("plan_date") == "user_input"
        # update_draft 同 quote、同 today、锚点=既有草稿默认明日（2027-01-01）：
        # 同结果。
        same_day_draft = TravelPlanningCoordinator.create_draft(
            draft_id="draft-1", thread_id="t-anchor", actor_user_id="u1",
            favorites=[], selected_ids=[], today=date(2026, 12, 31))
        store2 = FakeDraftStore(same_day_draft)
        update = build_update_draft_tool(lambda: store2)
        out2 = asyncio.run(update.func(
            draft_id="draft-1", fields=fields, actor_user_id="u1",
            execution_context={"_user_input": "15号出发去延安",
                               "_today": "2026-12-31"},
        ))
        assert "needs_confirmation" not in out2, out2.get("needs_confirmation")
        assert store2._draft.requirements.value_of("plan_date") == "2027-01-15"

    def test_start_planning_withdraw_merges_into_existing_draft(self):
        """合并路径：start_planning 的 withdraw 对既有草稿同样生效。"""
        favorites = {
            "actor_user_id": "u1", "status": "available", "items": []}
        store = FakeDraftStore()
        tool = build_start_planning_tool(lambda: store)
        asyncio.run(tool.func(
            actor_user_id="u1", thread_id="t1",
            fields={"travel_days": proposition(9, "玩九天", kind="day_count")},
            execution_context={
                "_user_input": "玩九天", "_today": "2026-12-21",
                "planning_favorites": favorites},
        ))
        assert store._draft.requirements.value_of("travel_days") == 9
        out = asyncio.run(tool.func(
            actor_user_id="u1", thread_id="t1",
            withdraw={"travel_days": {"quote": "九天不要了", "expected_value": 9}},
            execution_context={
                "_user_input": "九天不要了，重新规划",
                "planning_favorites": favorites},
        ))
        assert out["created"] is False
        assert out["withdrawn"] == ["travel_days"]
        assert store._draft.requirements.value_of("travel_days") is None

    @pytest.mark.parametrize("kwargs", [
        {"thread_id": "t1"},
        {"actor_user_id": "u1"},
        {"actor_user_id": "u1", "thread_id": "  "},
    ])
    def test_missing_identity_or_thread_rejected(self, kwargs):
        tool = build_start_planning_tool(lambda: FakeDraftStore())
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(tool.func(**kwargs))
        assert exc.value.code is ErrorCode.VALIDATION_ERROR

    def test_store_not_ready_rejected(self):
        tool = build_start_planning_tool(lambda: None)
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(tool.func(actor_user_id="u1", thread_id="t1"))
        assert exc.value.code is ErrorCode.VALIDATION_ERROR

    def test_executor_injects_thread_and_actor(self):
        """注入链路：模型 tool_call 无任何参数，actor 与 thread 均由执行器
        从当前 Run 注入——模型既伪造不了身份，也伪造不了线程归属。"""
        store = FakeDraftStore()
        executor = ToolExecutor(
            [build_start_planning_tool(lambda: store)], default_timeout_seconds=10,
        )
        result = asyncio.run(executor.execute_one(
            tool_call("c1", START_PLANNING_TOOL_NAME),
            actor_user_id="u1", thread_id="t1",
        ))
        assert result.ok is True, result.error_message
        assert result.content["created"] is True
        assert store._draft.thread_id == "t1"


class TestToolDescriptors:
    def test_ask_user_descriptor_shape(self):
        d = build_ask_user_descriptor()
        assert d.name == ASK_USER_TOOL_NAME
        # 二选一形态（question 单题 / questions 批量）。
        assert d.input_schema["required"] == []
        assert "questions" in d.input_schema["properties"]
        assert d.input_schema["properties"]["options"]["maxItems"] == 6

    def test_ask_user_declares_optional_field(self):
        d = build_ask_user_descriptor()
        assert "field" in d.input_schema["properties"]
        assert d.input_schema["required"] == []
        # 字段词表与枚举标准词集中在 field 参数说明（同一工具定义内可见，
        # 描述统一指向 fields/field 参数说明）。
        field_desc = d.input_schema["properties"]["field"]["description"]
        for field in ("travel_mode", "departure_location", "travel_days"):
            assert field in field_desc
        assert "自驾" in field_desc
        assert "经济实惠" in field_desc
        assert "纯数字" in d.description
        assert "travel_days" in field_desc
        assert "plan_date（出发日期）" not in field_desc
        assert "plan_date 不能声明 field" in field_desc
        for field in sorted(FIELD_ANSWER_FIELDS):
            assert field in field_desc

    def test_update_draft_proposition_schema(self):
        """fields schema 是命题对象：value+quote 必填、禁额外键、kind 词表。"""
        d = build_update_draft_descriptor()
        assert d.name == UPDATE_DRAFT_TOOL_NAME
        assert d.input_schema["required"] == ["draft_id", "fields"]
        prop = d.input_schema["properties"]["fields"]["additionalProperties"]
        assert set(prop["required"]) == {"value", "quote"}
        assert prop["additionalProperties"] is False
        assert set(prop["properties"]["kind"]["enum"]) == set(TIME_KINDS)
        # withdraw/defer 在 schema 中可见（撤销/暂置生命周期）。
        for name in ("withdraw", "defer"):
            action = d.input_schema["properties"][name]
            assert action["type"] == "object"
            validator = Draft202012Validator(action)
            for value in (None, 3, "西安", ["photography"]):
                assert validator.is_valid({"field": {"quote": "先不定", "expected_value": value}})
            assert not validator.is_valid({"travel_days": "先不定"})
            assert not validator.is_valid({"travel_days": {"quote": "先不定"}})
        # assumptions（模型推测显式声明）在 schema 中可见。
        assert "assumptions" in d.input_schema["properties"]
        basis_enum = (d.input_schema["properties"]["assumptions"]
                      ["additionalProperties"]["properties"]["basis"]["enum"])
        assert set(basis_enum) == {
            "model_assumption", "weekend_range", "day_range", "relative_day"}
        confirm = d.input_schema["properties"]["confirm_itinerary"]
        assert confirm["type"] == "boolean"

    def test_update_draft_description_contract(self):
        d = build_update_draft_descriptor()
        description = d.description
        # 命题纪律与自纠回执关键词（命题纪律来自 prompts.fragments 单一来源）。
        assert "逐字" in description and "quote" in description
        assert "withdraw" in description and "defer" in description
        assert "needs_confirmation" in description
        assert "server_value" in description
        assert "assumptions" in description
        # working_plan_sync 两态摘要留在描述；confirm 推进规则（confirm_itinerary
        # =true 的完整 SOP、预算/节奏等影响字段枚举）已收拢进技能片段
        # （prompts.fragments.WORKING_PLAN_SYNC），描述只保留 schema 内的
        # confirm_itinerary 单独调用约束。
        assert "reconciled" in description
        assert "needs_itinerary_review" in description
        assert "travel-planning 技能" in description
        confirm_desc = d.input_schema["properties"]["confirm_itinerary"]["description"]
        assert "fields 传 {}" in confirm_desc
        # 受控值清单从描述移入 fields 参数说明（同一轮工具定义内可见）。
        fields_desc = d.input_schema["properties"]["fields"]["description"]
        assert "受控值" in fields_desc and "charter" in fields_desc

    def test_start_planning_descriptor_shape(self):
        d = build_start_planning_descriptor()
        assert d.name == START_PLANNING_TOOL_NAME
        # fields/withdraw/defer/assumptions 业务参数可选（线程归属走执行器注入）。
        assert set(d.input_schema["properties"]) == {
            "fields", "withdraw", "defer", "assumptions"}
        prop = d.input_schema["properties"]["fields"]["additionalProperties"]
        assert set(prop["required"]) == {"value", "quote"}
        assert "required" not in d.input_schema
        assert d.idempotent is True

    def test_descriptions_separate_heritage_interests_from_favorite_ids(self):
        from Agent.domain.planning_draft.planning import FIELD_INPUT_VALUES
        from Agent.tools.agent_tools import (
            _ASK_USER_DESCRIPTION, _START_PLANNING_DESCRIPTION,
            _UPDATE_DRAFT_DESCRIPTION,
        )
        # 开放文本数组不进枚举受控值表，避免模型以为只能填固定词表。
        assert "heritage_interests" not in FIELD_INPUT_VALUES
        for description in (_ASK_USER_DESCRIPTION, _START_PLANNING_DESCRIPTION,
                            _UPDATE_DRAFT_DESCRIPTION):
            assert "heritage_interests" in description
            assert "具体非遗项目兴趣" in description
            assert "selected_heritage_ids" in description
            assert "不要编造" in description
            assert "每个项目名须逐字出现在 quote" in description


class TestAskUserBatchSchema:
    """批量提问必须在**工具 schema** 中可见。"""

    def test_schema_exposes_questions_array(self):
        descriptor = build_ask_user_descriptor()
        properties = descriptor.input_schema["properties"]
        assert "questions" in properties, "ask_user schema 必须暴露 questions"
        items = properties["questions"]["items"]
        assert set(items["required"]) == {"id", "prompt"}
        assert set(items["properties"]) == {
            "id", "prompt", "options", "multi_select", "allow_free_text", "field"}
        assert properties["questions"]["maxItems"] == 4

    def test_question_no_longer_required_alone(self):
        """二选一：question 不再强制（否则批量形态无法通过 schema 约束）。"""
        assert build_ask_user_descriptor().input_schema["required"] == []

    def test_description_no_longer_forbids_multi(self):
        description = build_ask_user_descriptor().description
        assert "一次只问一个问题" not in description
        assert "questions" in description


class TestAskFieldSchemaContract:
    """ask_user 单题与批量共用同一 field 词表（enum 由 domain 词表渲染）：
    批量项不再缺字段词表/枚举标准词信息，模型不能自造字段名。"""

    def test_single_and_batch_field_share_enum(self):
        descriptor = build_ask_user_descriptor()
        properties = descriptor.input_schema["properties"]
        top_field = properties["field"]
        batch_field = properties["questions"]["items"]["properties"]["field"]
        assert top_field["enum"] == batch_field["enum"]
        enum = set(batch_field["enum"])
        # 合法自动落库字段全部可见（含项目选择卡专用字段）。
        assert enum >= set(FIELD_ANSWER_FIELDS) | {"selected_heritage_ids"}
        # plan_date 不在自动记录范围：枚举中不提供，防止无效声明。
        assert "plan_date" not in enum

    def test_batch_field_description_points_to_field_parameter(self):
        descriptor = build_ask_user_descriptor()
        batch_field = (descriptor.input_schema["properties"]["questions"]
                       ["items"]["properties"]["field"])
        assert "field 参数说明" in batch_field["description"]
        # 描述精简：完整词表只在顶层 field 说明渲染一次（防 token 膨胀）。
        assert "可用字段：" not in batch_field["description"]

    def test_fields_empty_placeholder_mentions_withdraw_and_defer(self):
        # fields={} 说明补齐 withdraw/defer（纯撤销/暂置也必须传 fields={}）。
        assert "withdraw" in _UPDATE_DRAFT_DESCRIPTION
        assert "defer" in _UPDATE_DRAFT_DESCRIPTION
        sentence = [line for line in _UPDATE_DRAFT_DESCRIPTION.split("。")
                    if "fields={}" in line]
        assert sentence and "withdraw" in sentence[0] and "defer" in sentence[0]


class TestProposalEvidence:
    def test_choice_and_its_source_survive_repeated_and_contradictory_claims(self):
        draft = TravelPlanningCoordinator.apply_updates(_make_draft(), [
            dict(field="travel_mode", value="self_driving", source="choice_card"),
            dict(field="companion_count", value=2, source="choice_card"),
        ])
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        records = [
            dict(kind="ask_answer", field="companion_count", answer="2", options=["2", "3"]),
            dict(kind="ask_answer", field="travel_mode", answer="自驾", options=["自驾", "公共交通"]),
        ]
        for count, mode in ((3, "public_transport"), (2, "self_driving")):
            result = asyncio.run(tool.func(
                draft_id="draft-1", actor_user_id="u1", thread_id="t1",
                fields={"travel_mode": proposition(mode, "自驾"),
                        "companion_count": proposition(count, "2")},
                execution_context={"_user_evidence": records}))
            assert not result["changed"]
            assert store._draft.version == draft.version
            assert store._draft.requirements.entries == draft.requirements.entries
            if count == 3:
                assert [r["reason"] for r in result["rejected"]] == ["answer_mismatch"] * 2
            else:
                assert result["provenance"] == {"travel_mode": 1, "companion_count": 0}

        result = asyncio.run(tool.func(
            draft_id="draft-1", actor_user_id="u1", fields={},
            withdraw={"travel_mode": {"quote": "自驾", "expected_value": "self_driving"}},
            defer={"companion_count": {"quote": "2", "expected_value": 2}},
            execution_context={"_user_evidence": records}))
        assert [r["reason"] for r in result["rejected"]] == ["answer_mismatch"] * 2
        assert not result["changed"] and store._draft is draft

    def test_start_rejects_stale_proposal_before_merging_existing_draft(self):
        current = _make_draft()
        newer = TravelPlanningCoordinator.apply_updates(current, [
            dict(field="travel_days", value=5, source="user_input")])

        class RacingStore(FakeDraftStore):
            def create_or_get(self, draft, actor_user_id):
                self._draft = newer
                return super().create_or_get(draft, actor_user_id)

        store = RacingStore(current)
        tool = build_start_planning_tool(lambda: store)
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(tool.func(thread_id="t1", actor_user_id="u1",
                fields={"travel_days": proposition(4, "4天", "day_count")},
                execution_context={"_user_evidence": [dict(kind="message", text="4天")],
                                   "planning_favorites": {"actor_user_id": "u1",
                                                          "status": "available", "items": []}}))
        assert exc.value.code is ErrorCode.PLANNING_DRAFT_CONFLICT
        assert store._draft is newer

    def test_latest_unbound_correction_and_action_scope(self):
        tool = build_update_draft_tool(lambda: store)
        store = FakeDraftStore(_make_draft())
        records = [
            dict(kind="ask_answer", field="budget_range", answer="3000元"),
            dict(kind="ask_answer", field="", answer="改成4000元，一行3人"),
        ]
        out = asyncio.run(tool.func(
            draft_id="draft-1", actor_user_id="u1",
            fields={"budget_range": proposition("4000元")},
            withdraw={"plan_date": {"quote": "3", "expected_value": None}},
            defer={"travel_days": {"quote": "3", "expected_value": None}},
            execution_context={"_user_evidence": records}))
        assert out["provenance"] == {"budget_range": 1}
        assert store._draft.requirements.value_of("budget_range") == "4000元"
        assert {r["field"] for r in out["rejected"]} == {"travel_days", "plan_date"}
        assert store._draft.requirements.source_of("plan_date") == "default"
        assert not store._draft.requirements.deferred

    def test_relative_date_uses_original_local_day_and_frozen_anchor(self):
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        records = [dict(kind="message", text="明天出发", answered_at="2026-12-19T15:59:59Z"),
                   dict(kind="ask_answer", field="travel_days", answer="3",
                        answered_at="2026-12-19T16:00:01Z")]
        out = asyncio.run(tool.func(
            draft_id="draft-1", actor_user_id="u1",
            fields={"plan_date": proposition("2026-12-20", "明天", "relative_day")},
            execution_context={"_today": "2026-12-20", "_user_evidence": records}))
        assert out["provenance"] == {"plan_date": 0}
        assert store._draft.requirements.value_of("plan_date") == "2026-12-20"
        original = store._draft
        out = asyncio.run(tool.func(
            draft_id="draft-1", actor_user_id="u1",
            fields={"plan_date": proposition("2026-12-20", "明天", "relative_day")},
            execution_context={"_today": "2026-12-21", "_user_evidence": records}))
        assert out["rejected"][0]["reason"] == "expired_date"
        assert "server_value" not in out["rejected"][0]
        assert store._draft is original
        out = asyncio.run(tool.func(
            draft_id="draft-1", actor_user_id="u1",
            fields={"plan_date": proposition("2026-12-21", "推后一天", "relative_offset")},
            execution_context={"_today": "2026-12-20", "_user_evidence": [
                dict(kind="message", text="推后一天", anchor=dict(plan_date="2026-12-25"))]}))
        assert out["rejected"][0]["reason"] == "offset_base_changed"
        assert "server_value" not in out["rejected"][0]
        assert store._draft is original

    def test_only_the_named_live_suggestion_can_be_confirmed(self):
        draft = TravelPlanningCoordinator.apply_updates(_make_draft(), [
            dict(field="plan_date", value="2027-01-03", source="inferred", basis="model_assumption"),
            dict(field="pace", value="relaxed", source="inferred", basis="model_assumption")])
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        quote = "按你建议的日期来"
        record = dict(kind="message", text=quote, answered_at=draft.updated_at,
                      anchor={"version": draft.version})
        def submit(version, value="2027-01-03", **extra):
            return asyncio.run(tool.func(
                draft_id="draft-1", actor_user_id="u1", thread_id="t1",
                fields={"plan_date": dict(value=value, quote=quote, confirm_version=version),
                        **extra},
                execution_context={"_user_evidence": [record], "_today": "2026-12-30"}))
        for out in (submit(draft.version - 1), submit(draft.version, "2027-01-04"),
                    submit(draft.version, pace=dict(quote=quote[1:], confirm_version=draft.version,
                                                    value="relaxed"))):
            assert out["rejected"][0]["reason"] == "stale_confirmation"
            assert out["version"] == draft.version and not out["changed"]
        assert store._draft is draft
        confirmed = submit(draft.version)
        assert confirmed["provenance"] == {"plan_date": 0}
        assert confirmed["version"] == draft.version + 1
        assert store._draft.requirements.entries["plan_date"] == {
            "value": "2027-01-03", "source": "user_input"}
        assert store._draft.requirements.source_of("pace") == "inferred"
        assert not submit(draft.version)["changed"]
