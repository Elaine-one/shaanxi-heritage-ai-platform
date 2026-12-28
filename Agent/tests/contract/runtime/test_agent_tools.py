# -*- coding: utf-8 -*-
"""模型工具契约：``update_draft``（ 二期）与 ``start_planning``
（ 规划自发起）。

固化 ``api_v1/agent_tools.py`` 的分支行为：
- 正常路径：复用 PATCH 同段领域校验（``apply_updates``）+ 乐观并发写回
 （``expected_version=current.version``），返回草稿就绪摘要；
- owner 边界：非 owner actor / 不存在的 draft_id → store 错误语义透传，
 工具不放大也不吞掉；
- 参数防线：draft_id 空 / fields 空或非对象 / 缺执行身份 / 存储未就绪；
- actor / thread 注入链路：工具实现显式声明形参，经 ToolExecutor 执行时
 由执行上下文注入（模型伪造不了身份与线程归属）；
- ``start_planning``：建无收藏快照的空草稿，一线程一份（幂等）；
- 描述符形状：ask_user 只给描述符（拦截于 transport 层）、update_draft
 必填 draft_id+fields、start_planning 无业务参数。
"""

from __future__ import annotations

import asyncio
from datetime import date, timedelta

import pytest

from Agent.tools.agent_tools import (
    ASK_USER_TOOL_NAME,
    START_PLANNING_TOOL_NAME,
    UPDATE_DRAFT_TOOL_NAME,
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
)
from Agent.domain.planning_draft.explicit_input import (
    companion_group_supported,
    plan_date_supported,
    travel_mode_supported,
)
from Agent.runtime.execution.errors import HarnessRuntimeError
from Agent.runtime.tooling.tools import ToolExecutor

from Agent.tests.contract._runtime_fakes import tool_call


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


class TestUpdateDraftTool:
    def test_writes_field_and_returns_summary(self):
        draft = _make_draft()
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)

        out = asyncio.run(tool.func(
            draft_id="draft-1", fields={"departure_location": "西安市区"},
            actor_user_id="u1",
        ))
        assert out["ok"] is True
        assert out["draft_id"] == "draft-1"
        assert out["version"] == 2  # 乐观并发推进
        # 草稿是不可变值对象：apply_updates 产生新实例，store 持有新版本。
        entry = store._draft.requirements.entries["departure_location"]
        assert entry["value"] == "西安市区"
        assert entry["source"] == "user_input"

    def test_same_value_update_does_not_bump_version(self):
        """同值 update_draft 不产生无意义新版本（否则会误判需求变更）。"""
        draft = _make_draft()
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        first = asyncio.run(tool.func(
            draft_id="draft-1", fields={"departure_location": "西安市"},
            actor_user_id="u1",
        ))
        assert first["changed"] is True and first["version"] == 2
        stored_before = store._draft
        repeat = asyncio.run(tool.func(
            draft_id="draft-1", fields={"departure_location": "西安市"},
            actor_user_id="u1",
        ))
        assert repeat["ok"] is True
        assert repeat["version"] == 2
        assert repeat["changed"] is False
        assert "版本未推进" in repeat["note"]
        assert store._draft is stored_before
        # 真正修改一个字段仍然推进版本
        changed = asyncio.run(tool.func(
            draft_id="draft-1", fields={"travel_days": 3}, actor_user_id="u1",
        ))
        assert changed["version"] == 3 and changed["changed"] is True

    def test_owner_boundary_rejects_foreign_actor(self):
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(tool.func(
                draft_id="draft-1", fields={"departure_location": "宝鸡市"},
                actor_user_id="intruder",
            ))
        assert exc.value.code is ErrorCode.THREAD_FORBIDDEN

    def test_unknown_draft_id_rejected(self):
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(tool.func(
                draft_id="draft-404",
                fields={"departure_location": "宝鸡市"},
                actor_user_id="u1",
            ))
        assert exc.value.code is ErrorCode.PLANNING_DRAFT_NOT_FOUND

    def test_invalid_field_value_rejected_by_domain_rules(self):
        """字段校验复用 PATCH 领域规则：越界值被拒（不写第二套词表）。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(tool.func(
                draft_id="draft-1", fields={"travel_days": 16},
                actor_user_id="u1",
            ))
        assert exc.value.code is ErrorCode.VALIDATION_ERROR

    @pytest.mark.parametrize("kwargs", [
        {"draft_id": "  ", "fields": {"departure_location": "宝鸡市"}},
        {"draft_id": "draft-1", "fields": {}},
        {"draft_id": "draft-1", "fields": "departure_location"},
        {"draft_id": "", "fields": {"departure_location": "宝鸡市"}},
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
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(tool.func(
                draft_id="draft-1", fields={"departure_location": "宝鸡市"},
            ))
        assert exc.value.code is ErrorCode.VALIDATION_ERROR

    def test_store_not_ready_rejected(self):
        tool = build_update_draft_tool(lambda: None)
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(tool.func(
                draft_id="draft-1", fields={"departure_location": "宝鸡市"},
                actor_user_id="u1",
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
        result = asyncio.run(executor.execute_one(
            tool_call("c1", UPDATE_DRAFT_TOOL_NAME,
                      draft_id="draft-1",
                      fields={"departure_location": "宝鸡市"}),
            actor_user_id="u1",
        ))
        assert result.ok is True, result.error_message
        assert result.content["version"] == 2


class TestExplicitRequirementBoundary:
    def test_two_people_demotes_couple_to_inferred(self):
        """用户只说人数：companion_group 无证据 → inferred（不冒名 user_input），
        companion_count 明确 → user_input；摘要标注系统推测。"""
        draft = _make_draft()
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"companion_count": 2, "companion_group": "couple"},
            actor_user_id="u1",
            execution_context={"_user_input": "我们两个人去延安玩两天，坐高铁"},
        ))
        assert out["ok"] is True
        req = store._draft.requirements
        assert req.value_of("companion_count") == 2
        assert req.source_of("companion_count") == "user_input"
        group = req.entries["companion_group"]
        assert group["value"] == "couple"
        assert group["source"] == "inferred"
        assert group["basis"] == "model_assumption"
        assert "系统推测" in "".join(out["summary"])

    def test_two_people_records_count_only_and_keeps_default_date_source(self):
        draft = _make_draft()
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"companion_count": 2, "travel_days": 2,
                    "travel_mode": "public_transport"},
            actor_user_id="u1",
            execution_context={"_user_input": "我们两个人去延安玩两天，坐高铁"},
        ))
        assert out["ok"] is True
        req = store._draft.requirements
        assert req.value_of("companion_count") == 2
        assert req.source_of("companion_count") == "user_input"
        assert req.value_of("companion_group") is None
        assert req.source_of("plan_date") == "default"

    def test_unsupported_date_and_mode_demoted_to_inferred(self):
        """无证据的日期/方式不再拒绝，而是降级 inferred（摘要可修改）。"""
        draft = _make_draft()
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"plan_date": "2026-12-20", "travel_mode": "self_driving"},
            actor_user_id="u1",
            execution_context={"_user_input": "我们两个人去延安玩两天，日期都可以"},
        ))
        assert out["ok"] is True
        req = store._draft.requirements
        for field in ("plan_date", "travel_mode"):
            assert req.source_of(field) == "inferred"
            assert req.entries[field]["basis"] == "model_assumption"
        assert "系统推测" in "".join(out["summary"])

    def test_prior_ask_answers_stay_user_input_in_later_round(self):
        """多轮 Ask 后才落草稿：早前轮次的用户回答不降级（回归）。

        真实场景：第一轮 Ask（出发地/天数/方式/人数/人群）回答后草稿
        尚未建立，第二轮 Ask 回答后模型才调 update_draft——证据域必须
        是 Run 级累积的全部用户原话，否则用户明确条件会被误降级成
        "系统推测"（inferred/model_assumption）。
        """
        draft = _make_draft()
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        first_round = (
            "1. 你打算从哪里出发？\n回答：北京\n\n"
            "2. 想玩几天？\n回答：6天\n\n"
            "3. 偏好哪种出行方式？\n回答：公共交通\n\n"
            "4. 几个人出行，和谁一起？\n回答：一个人")
        from Agent.domain.planning_draft.explicit_input import normalize_user_evidence
        records = (normalize_user_evidence("我想规划一趟旅行")
                   + normalize_user_evidence(first_round))
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"departure_location": "北京", "travel_days": 6,
                    "travel_mode": "public_transport", "companion_count": 1,
                    "companion_group": "solo"},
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

    def test_negated_value_submission_is_still_rejected(self):
        """用户明确否定过的值提交 → 仍整体拒绝（不降级、不冒名）。"""
        draft = _make_draft()
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        with pytest.raises(HarnessRuntimeError) as error:
            asyncio.run(tool.func(
                draft_id="draft-1",
                fields={"companion_group": "couple"},
                actor_user_id="u1",
                execution_context={"_user_input": "我们不是情侣，是朋友"},
            ))
        details = error.value.error.details
        assert details["kind"] == "requirement_source_unconfirmed"
        assert store._draft.version == 1

    def test_departure_location_administrative_suffix_is_explicit_evidence(self):
        """用户说「西安」、模型写「西安市」：同一出发地的行政后缀不算推测。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields={"departure_location": "西安市"},
            actor_user_id="u1",
            execution_context={"_user_input": "从西安出发去榆林",
                               "_today": "2026-12-19"},
        ))
        assert out["ok"] is True
        req = store._draft.requirements
        assert req.value_of("departure_location") == "西安市"
        assert req.source_of("departure_location") == "user_input"

        store2 = FakeDraftStore(_make_draft())
        tool2 = build_update_draft_tool(lambda: store2)
        with pytest.raises(HarnessRuntimeError):
            asyncio.run(tool2.func(
                draft_id="draft-1", fields={"departure_location": "西安市"},
                actor_user_id="u1",
                execution_context={"_user_input": "不要从西安出发",
                                   "_today": "2026-12-19"},
            ))

    def test_explicit_relationship_and_date_are_accepted(self):
        # 原话日期取一周后的动态日期：写死的日历日期会随真实时钟过期，
        # 过去日期按契约安全降级（见 test_time_intent 冻结用例）。
        departure = date.today() + timedelta(days=7)
        draft = _make_draft()
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"companion_group": "couple",
                    "plan_date": departure.isoformat()},
            actor_user_id="u1",
            execution_context={
                "_original_user_input": (
                    f"{departure.year}年{departure.month}月{departure.day}日出发"),
                "_user_input": "我和女朋友一起去",
            },
        ))
        assert out["ok"] is True
        req = store._draft.requirements
        assert req.value_of("companion_group") == "couple"
        assert req.value_of("companion_count") == 2
        assert req.source_of("plan_date") == "user_input"

    def test_start_planning_demotes_inferred_relationship(self):
        """无证据关系值降级 inferred 落库（不再阻断建草稿）。"""
        store = FakeDraftStore()
        tool = build_start_planning_tool(lambda: store)
        out = asyncio.run(tool.func(
            actor_user_id="u1", thread_id="t1",
            fields={"companion_group": "couple"},
            execution_context={
                "_user_input": "我们两个人去延安玩两天",
                "planning_favorites": {
                    "actor_user_id": "u1", "status": "available", "items": []},
            },
        ))
        assert out["ok"] is True and out["created"] is True
        req = store._draft.requirements
        assert req.entries["companion_group"] == {
            "value": "couple", "source": "inferred", "basis": "model_assumption"}
        # 由推测人群派生的人数同为 inferred（摘要可修改）。
        assert req.source_of("companion_count") == "inferred"

    def test_start_planning_records_explicit_count_without_group(self):
        store = FakeDraftStore()
        tool = build_start_planning_tool(lambda: store)
        out = asyncio.run(tool.func(
            actor_user_id="u1", thread_id="t1",
            fields={"companion_count": 2, "travel_days": 2},
            execution_context={
                "_user_input": "我们两个人去延安玩两天",
                "planning_favorites": {
                    "actor_user_id": "u1", "status": "available", "items": []},
            },
        ))
        assert out["ok"] is True and out["created"] is True
        req = store._draft.requirements
        assert req.value_of("companion_count") == 2
        assert req.source_of("companion_count") == "user_input"
        assert req.value_of("companion_group") is None
        assert req.source_of("plan_date") == "default"

    def test_explicit_input_regex_rejects_ranges_negations_and_accepts_common_phrases(self):
        # 数字区间不是日期；具体日/号/月日才是。
        assert plan_date_supported("玩2-3天") is False
        assert plan_date_supported("预算1000-2000元") is False
        assert plan_date_supported("25号出发") is True
        assert plan_date_supported("12/20出发") is True
        # 带年份的完整日期用动态未来日：写死的日历日期会随真实时钟过期，
        # 过期后按契约降级（无候选即 unsupported，不得靠子串漂移撑通过）。
        departure = date.today() + timedelta(days=7)
        assert plan_date_supported(
            f"{departure.year}年{departure.month}月{departure.day}日出发") is True
        # 日期都可以不是对出行方式的回答；明确谈交通的“还没想好”才算。
        assert travel_mode_supported("undecided", "日期都可以") is False
        assert travel_mode_supported("undecided", "交通方式还没想好") is True
        assert travel_mode_supported("public_transport", "坐飞机去") is True
        # 否定句不能被当作明确支持。
        assert companion_group_supported("couple", "两口子一起去") is True
        assert companion_group_supported("couple", "我们不是情侣") is False
        assert travel_mode_supported("self_driving", "不要自驾") is False

    def test_resubmitting_confirmed_fields_is_idempotent_across_turns(self):
        # 日期用动态未来日：写死的日历日期会随真实时钟过期并降级 inferred。
        departure = (date.today() + timedelta(days=7)).isoformat()
        draft = _make_draft()
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        first = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"companion_group": "couple", "plan_date": departure},
            actor_user_id="u1",
            execution_context={
                "_original_user_input": f"{departure}和女朋友去延安",
                "_user_input": f"{departure}和女朋友去延安",
            },
        ))
        assert first["ok"] is True
        version = store._draft.version
        # 下一轮只谈预算，模型把已确认字段原样重发：不应误拒，也不白增版本。
        second = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"companion_group": "couple", "plan_date": departure},
            actor_user_id="u1",
            execution_context={"_user_input": "预算大概3000元"},
        ))
        assert second["ok"] is True and second["changed"] is False
        assert store._draft.version == version
        # 本轮明确否定旧值时必须拒绝，不能借幂等放行。
        with pytest.raises(HarnessRuntimeError) as error:
            asyncio.run(tool.func(
                draft_id="draft-1",
                fields={"companion_group": "couple"},
                actor_user_id="u1",
                execution_context={"_user_input": "我们不是情侣，是朋友"},
            ))
        assert error.value.error.details["kind"] == "requirement_source_unconfirmed"
        assert store._draft.version == version

    def test_negated_budget_and_interests_never_written_as_user_input(self):
        """否定感知覆盖文本/兴趣字段：被否定值拒绝，改口后的新值写入。"""
        draft = _make_draft()
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        with pytest.raises(HarnessRuntimeError) as error:
            asyncio.run(tool.func(
                draft_id="draft-1", fields={"budget_range": "3000"},
                actor_user_id="u1",
                execution_context={"_user_input": "预算不是3000，是3500"},
            ))
        assert error.value.error.details["kind"] == "requirement_source_unconfirmed"
        assert store._draft.version == 1
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields={"budget_range": "3500"},
            actor_user_id="u1",
            execution_context={"_user_input": "预算不是3000，是3500"},
        ))
        assert out["ok"] is True
        assert store._draft.requirements.entries["budget_range"] == {
            "value": "3500", "source": "user_input"}
        # 兴趣否定：被否定项提交被拒；肯定项原样写入。
        with pytest.raises(HarnessRuntimeError):
            asyncio.run(tool.func(
                draft_id="draft-1", fields={"interests": "food"},
                actor_user_id="u1",
                execution_context={"_user_input": "不要美食，看点别的"},
            ))
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields={"interests": "crafts"},
            actor_user_id="u1",
            execution_context={"_user_input": "不要美食，看手作工艺就行"},
        ))
        assert out["ok"] is True
        assert store._draft.requirements.value_of("interests") == ("crafts",)
        assert store._draft.requirements.source_of("interests") == "user_input"

    def test_budget_shorthand_units_match_normalized_amount_as_user_input(self):
        """真实样本「1W预算吧」：1W/1w/1万/一万 与 1万元 归一为同一金额。"""
        from Agent.domain.planning_draft.explicit_input import field_evidence_state

        for spoken, submitted in (
            ("1W预算吧", "1万元"), ("1w预算吧", "10000"),
            ("预算一万", "1万元"), ("预算 1.5 万", "15000"),
            ("预算一万五", "1.5万元"), ("预算 1万5", "1.5万元"),
            ("预算三千五", "3500"), ("预算两千五", "2500"),
            ("预算一百五", "150"), ("预算三千五百", "3500"),
            ("预算不超过1万", "1万元"), ("预算别超过1万", "10000"),
            ("预算控制在1万", "1万元"), ("预算一万以内", "1万元"),
        ):
            assert field_evidence_state(
                "budget_range", submitted, spoken) == "explicit", (spoken, submitted)
        # 1万5 = 15000，不可被截断成 1万 = 10000 而误判用户确认。
        assert field_evidence_state(
            "budget_range", "1万元", "预算 1万5") != "explicit"
        # 后缀否定同样拒绝（与时间意图公共否定语义一致）。
        for spoken in ("预算1万不行", "预算1万不要"):
            assert field_evidence_state(
                "budget_range", "1万元", spoken) == "negated", spoken
        draft = _make_draft()
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields={"budget_range": "1万元"},
            actor_user_id="u1",
            execution_context={"_user_input": "1W预算吧"},
        ))
        assert out["ok"] is True
        assert store._draft.requirements.entries["budget_range"] == {
            "value": "1万元", "source": "user_input"}
        assert "系统推测" not in "".join(out["summary"])

    def test_pace_spoken_aliases_count_as_explicit_user_input(self):
        """真实样本「节奏轻松」：口语同义表达归一到同一受控值，不标系统推测。"""
        from Agent.domain.planning_draft.explicit_input import field_evidence_state

        assert field_evidence_state("pace", "relaxed", "节奏轻松") == "explicit"
        assert field_evidence_state("pace", "intensive", "不轻松，要紧凑") == "explicit"
        assert field_evidence_state("pace", "relaxed", "不轻松，要紧凑") == "negated"
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields={"pace": "relaxed"},
            actor_user_id="u1",
            execution_context={"_user_input": "节奏轻松，帮我安排两天"},
        ))
        assert out["ok"] is True
        assert store._draft.requirements.entries["pace"] == {
            "value": "relaxed", "source": "user_input"}


class TestWeekendInferenceAndTimeIntent:
    """时间意图驱动的来源判定（冻结 today=2026-12-19 周六）。"""

    CONTEXT = {
        "_user_input": "我想找个周末去陕西看非遗，帮我安排一下。",
        "_today": "2026-12-19",
    }

    def test_find_a_weekend_writes_inferred_suggestions(self):
        """「找个周末」+模型只报 travel_days=2：天数/日期均 inferred 落库，
        出发日期是周六起点的完整周末（不产生周日-周一）。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields={"travel_days": 2},
            actor_user_id="u1",
            execution_context=dict(self.CONTEXT),
        ))
        assert out["ok"] is True
        req = store._draft.requirements
        assert req.entries["travel_days"] == {
            "value": 2, "source": "inferred", "basis": "weekend_range"}
        assert req.value_of("plan_date") == "2026-12-19"
        assert req.source_of("plan_date") == "inferred"
        assert req.entries["plan_date"]["basis"] == "weekend_range"
        assert req.value_of("plan_date") not in ("2026-12-20", "2026-12-21")
        assert "系统推测" in "".join(out["summary"])

    def test_explicit_tomorrow_date_is_user_input(self):
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        asyncio.run(tool.func(
            draft_id="draft-1", fields={"plan_date": "2026-12-20"},
            actor_user_id="u1",
            execution_context={"_user_input": "明天出发", "_today": "2026-12-19"},
        ))
        req = store._draft.requirements
        assert req.value_of("plan_date") == "2026-12-20"
        assert req.source_of("plan_date") == "user_input"
        assert "basis" not in req.entries["plan_date"]

    def test_multiturn_answer_correction_is_user_input(self):
        """原始请求 + Ask 回答改口：最新日期是用户明确输入，不是推断。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        asyncio.run(tool.func(
            draft_id="draft-1", fields={"plan_date": "2026-12-27"},
            actor_user_id="u1",
            execution_context={
                "_original_user_input": "2026年12月25日出发去延安",
                "_user_input": "改到27日",
                "_today": "2026-12-19",
            },
        ))
        req = store._draft.requirements
        assert req.value_of("plan_date") == "2026-12-27"
        assert req.source_of("plan_date") == "user_input"

    def test_server_fills_pinned_date_when_model_omits_plan_date(self):
        """用户明确说「下周末」而模型漏写 plan_date：服务端按原话落库
        user_input（出发日期=下周六），不保留默认次日。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields={"departure_location": "延安"},
            actor_user_id="u1",
            execution_context={"_user_input": "下周末出发去延安",
                               "_today": "2026-12-19"},
        ))
        assert out["ok"] is True
        req = store._draft.requirements
        assert req.value_of("plan_date") == "2026-12-26"
        assert req.source_of("plan_date") == "user_input"

    def test_sunday_this_weekend_clamps_to_today_and_keeps_user_confirmed(self):
        """周日说「这周末」不补写过去的周六（只剩当天）；草稿已有用户明确
        日期时服务端补写不覆盖。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        asyncio.run(tool.func(
            draft_id="draft-1", fields={},
            assumptions={"travel_days": {"value": 2, "basis": "day_range"}},
            actor_user_id="u1",
            execution_context={"_user_input": "这周末就在延安玩",
                               "_today": "2026-12-20"},
        ))
        req = store._draft.requirements
        assert req.value_of("plan_date") == "2026-12-20"
        assert req.source_of("plan_date") == "user_input"

        confirmed = TravelPlanningCoordinator.apply_updates(
            _make_draft(),
            [{"field": "plan_date", "value": "2027-01-01",
              "source": "user_input"}],
        )
        store2 = FakeDraftStore(confirmed)
        tool2 = build_update_draft_tool(lambda: store2)
        asyncio.run(tool2.func(
            draft_id="draft-1", fields={}, assumptions={}, actor_user_id="u1",
            execution_context={"_user_input": "这周末出发", "_today": "2026-12-20"},
        ))
        assert store2._draft.requirements.value_of("plan_date") == "2027-01-01"
        assert store2._draft.requirements.source_of("plan_date") == "user_input"

    def test_departure_date_wins_over_return_date_and_fills(self):
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        asyncio.run(tool.func(
            draft_id="draft-1", fields={}, assumptions={}, actor_user_id="u1",
            execution_context={"_user_input": "明天出发，12月26日回来",
                               "_today": "2026-12-19"},
        ))
        req = store._draft.requirements
        assert req.value_of("plan_date") == "2026-12-20"
        assert req.source_of("plan_date") == "user_input"

    def test_negating_weekend_and_giving_new_date_keeps_new_date(self):
        """「不要周末了，我想1月5日去」：明确新日期不能被同批清除删掉。"""
        draft = TravelPlanningCoordinator.apply_updates(
            _make_draft(),
            [{"field": "plan_date", "value": "2026-12-19",
              "source": "inferred", "basis": "weekend_range"}],
        )
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields={}, assumptions={}, actor_user_id="u1",
            execution_context={"_user_input": "不要周末了，我想1月5日去",
                               "_today": "2026-12-19"},
        ))
        assert out["ok"] is True
        req = store._draft.requirements
        assert req.value_of("plan_date") == "2027-01-05"
        assert req.source_of("plan_date") == "user_input"

    def test_enum_evidence_checks_only_submitted_value_label(self):
        """提交 raw 值 relaxed 时，用户说「节奏劳逸结合」不能证明 relaxed。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        asyncio.run(tool.func(
            draft_id="draft-1", fields={"pace": "relaxed"}, actor_user_id="u1",
            execution_context={"_user_input": "节奏劳逸结合", "_today": "2026-12-19"},
        ))
        assert store._draft.requirements.source_of("pace") == "inferred"

        store2 = FakeDraftStore(_make_draft())
        tool2 = build_update_draft_tool(lambda: store2)
        asyncio.run(tool2.func(
            draft_id="draft-1", fields={"pace": "relaxed"}, actor_user_id="u1",
            execution_context={"_user_input": "节奏轻松悠闲", "_today": "2026-12-19"},
        ))
        assert store2._draft.requirements.source_of("pace") == "user_input"

        store3 = FakeDraftStore(_make_draft())
        tool3 = build_update_draft_tool(lambda: store3)
        asyncio.run(tool3.func(
            draft_id="draft-1", fields={"budget_tier": "comfort"},
            actor_user_id="u1",
            execution_context={"_user_input": "预算标准一点", "_today": "2026-12-19"},
        ))
        assert store3._draft.requirements.source_of("budget_tier") == "inferred"

    def test_companion_count_ignores_non_person_units(self):
        from Agent.domain.planning_draft.explicit_input import companion_count_supported
        assert companion_count_supported(3, "3个非遗项目") is False
        assert companion_count_supported(3, "3个人") is True
        assert companion_count_supported(2, "两位") is True

    def test_negated_weekend_blocks_inferred_weekend_date_via_fields_and_assumptions(self):
        """用户否定周末后，模型用 fields/assumptions 写周末日期都不得落库。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        asyncio.run(tool.func(
            draft_id="draft-1", fields={},
            assumptions={"plan_date": {"value": "2026-12-26",
                                       "basis": "model_assumption"}},
            actor_user_id="u1",
            execution_context={"_user_input": "不要周末了", "_today": "2026-12-19"},
        ))
        assert store._draft.requirements.value_of("plan_date") != "2026-12-26"

        store2 = FakeDraftStore(_make_draft())
        tool2 = build_update_draft_tool(lambda: store2)
        with pytest.raises(HarnessRuntimeError):
            asyncio.run(tool2.func(
                draft_id="draft-1", fields={"plan_date": "2026-12-26"},
                actor_user_id="u1",
                execution_context={"_user_input": "不要周末了",
                                   "_today": "2026-12-19"},
            ))

    def test_day_range_value_demoted_with_day_range_basis(self):
        """「玩3到5天」中的 4 不是明确单值：inferred/day_range，不冒名。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        asyncio.run(tool.func(
            draft_id="draft-1", fields={"travel_days": 4},
            actor_user_id="u1",
            execution_context={"_user_input": "玩3到5天", "_today": "2026-12-19"},
        ))
        entry = store._draft.requirements.entries["travel_days"]
        assert entry == {"value": 4, "source": "inferred", "basis": "day_range"}

    def test_explicit_days_stay_user_input(self):
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        asyncio.run(tool.func(
            draft_id="draft-1", fields={"travel_days": 2},
            actor_user_id="u1",
            execution_context={"_user_input": "去铜川玩两天", "_today": "2026-12-19"},
        ))
        req = store._draft.requirements
        assert req.value_of("travel_days") == 2
        assert req.source_of("travel_days") == "user_input"
        assert "basis" not in req.entries["travel_days"]

    def test_user_confirmation_overrides_inferred_across_turns(self):
        """多轮覆盖：inferred 建议之后用户改口「玩三天」→ user_input。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        asyncio.run(tool.func(
            draft_id="draft-1", fields={"travel_days": 2},
            actor_user_id="u1", execution_context=dict(self.CONTEXT),
        ))
        assert store._draft.requirements.source_of("travel_days") == "inferred"
        second = asyncio.run(tool.func(
            draft_id="draft-1", fields={"travel_days": 3},
            actor_user_id="u1",
            execution_context={"_user_input": "改成玩三天吧", "_today": "2026-12-19"},
        ))
        assert second["ok"] is True
        req = store._draft.requirements
        assert req.value_of("travel_days") == 3
        assert req.source_of("travel_days") == "user_input"
        assert "basis" not in req.entries["travel_days"]

    def test_negating_weekend_clears_inferred_suggestions(self):
        """用户否定周末 → 清除 inferred 的 plan_date/travel_days。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        asyncio.run(tool.func(
            draft_id="draft-1", fields={"travel_days": 2},
            actor_user_id="u1", execution_context=dict(self.CONTEXT),
        ))
        assert store._draft.requirements.source_of("plan_date") == "inferred"
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields={}, assumptions={},
            actor_user_id="u1",
            execution_context={"_user_input": "不要周末了，换个时间",
                               "_today": "2026-12-19"},
        ))
        assert out["ok"] is True
        req = store._draft.requirements
        assert req.value_of("plan_date") is None
        assert req.value_of("travel_days") is None

    def test_resubmitting_negated_weekend_value_is_rejected(self):
        """否定周末后模型原样重发该推断值 → 拒绝（不借降级放行）。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        asyncio.run(tool.func(
            draft_id="draft-1", fields={"travel_days": 2},
            actor_user_id="u1", execution_context=dict(self.CONTEXT),
        ))
        version = store._draft.version
        with pytest.raises(HarnessRuntimeError) as error:
            asyncio.run(tool.func(
                draft_id="draft-1", fields={"plan_date": "2026-12-19"},
                actor_user_id="u1",
                execution_context={"_user_input": "不要周末了", "_today": "2026-12-19"},
            ))
        assert error.value.error.details["kind"] == "requirement_source_unconfirmed"
        assert store._draft.version == version

    def test_assumptions_declare_inferred_with_basis(self):
        """assumptions 显式声明的推测 → inferred 落库；缺省 basis 记
        model_assumption；fields 之外的假设才生效。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"departure_location": "西安市区"},
            assumptions={"travel_days": {"value": 3, "basis": "day_range"},
                         "companion_count": {"value": 2}},
            actor_user_id="u1",
            execution_context={"_user_input": "帮我从西安市区安排一下行程"},
        ))
        assert out["ok"] is True
        req = store._draft.requirements
        assert req.entries["departure_location"] == {
            "value": "西安市区", "source": "user_input"}
        assert req.entries["travel_days"] == {
            "value": 3, "source": "inferred", "basis": "day_range"}
        assert req.entries["companion_count"] == {
            "value": 2, "source": "inferred", "basis": "model_assumption"}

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

    def test_start_planning_writes_weekend_suggestions(self):
        store = FakeDraftStore()
        tool = build_start_planning_tool(lambda: store)
        out = asyncio.run(tool.func(
            actor_user_id="u1", thread_id="t1",
            fields={"travel_days": 2},
            execution_context={
                **self.CONTEXT,
                "planning_favorites": {
                    "actor_user_id": "u1", "status": "available", "items": []},
            },
        ))
        assert out["ok"] is True and out["created"] is True
        req = store._draft.requirements
        assert req.entries["travel_days"]["basis"] == "weekend_range"
        assert req.source_of("travel_days") == "inferred"
        assert req.value_of("plan_date") == "2026-12-19"
        assert req.source_of("plan_date") == "inferred"


class TestBatchAskAnswerEvidence:
    """复现 Thread（武汉/9/3人）：批量 Ask 答案必须按用户明确来源落库。

    根因：批量答案渲染成问答对后，裸数字「9」脱离题干会丢失语义，
    天数证据判不出 → ``travel_days`` 被降级 ``inferred/model_assumption``。
    渲染侧保留「题干 + 回答」问答对（不改写用户答案），证据侧按相邻
    题干识别天数问题的回答；其它数量问题的裸数字回答不提升。
    """

    _ORIGINAL = "想去西安看非遗，帮我安排一下"

    def _update(self, store, user_text, fields=None):
        tool = build_update_draft_tool(lambda: store)
        return asyncio.run(tool.func(
            draft_id="draft-1",
            fields=fields if fields is not None else {
                "travel_days": 9, "departure_location": "武汉",
                "companion_count": 3},
            actor_user_id="u1",
            execution_context={
                "_original_user_input": self._ORIGINAL,
                "_user_input": user_text,
                "_today": "2026-12-21"},
        ))

    def test_rendered_answers_with_question_prompts_are_user_input(self):
        """实际渲染输出（题干 + 裸数字回答）：三字段全 user_input，
        readiness 摘要不再标「系统推测」。"""
        from Agent.runtime.execution.interaction_batch import (
            format_answers_for_model, normalize_questions,
        )

        specs = normalize_questions([
            {"id": "days", "prompt": "这次想玩几天？", "field": "travel_days"},
            {"id": "from", "prompt": "从哪里出发？", "field": "departure_location"},
            {"id": "people", "prompt": "同行几个人？", "field": "companion_count"},
        ])
        user_text = format_answers_for_model(
            [("days", "9"), ("from", "武汉"), ("people", "3")], questions=specs)
        store = FakeDraftStore(_make_draft())
        out = self._update(store, user_text)
        assert out["ok"] is True
        req = store._draft.requirements
        for field in ("travel_days", "departure_location", "companion_count"):
            assert req.source_of(field) == "user_input", field
        assert req.value_of("travel_days") == 9
        assert req.value_of("companion_count") == 3
        assert req.value_of("departure_location") == "武汉"
        assert "系统推测" not in "".join(out["summary"])

    def test_bare_day_answer_after_day_question_is_user_input(self):
        """裸数字回答紧跟天数问题 → 仍按用户明确天数落 user_input。"""
        store = FakeDraftStore(_make_draft())
        out = self._update(store, (
            "1. 这次想玩几天？\n回答：9\n\n"
            "2. 从哪里出发？\n回答：武汉\n\n"
            "3. 同行几个人？\n回答：3人"))
        assert out["ok"] is True
        req = store._draft.requirements
        assert req.source_of("travel_days") == "user_input"
        assert req.value_of("travel_days") == 9
        assert "basis" not in req.entries["travel_days"]
        assert req.source_of("departure_location") == "user_input"
        assert req.source_of("companion_count") == "user_input"

    def test_bare_number_from_non_day_question_stays_inferred(self):
        """非天数问题（预算）的裸数字回答不是天数：travel_days 保持
        inferred/model_assumption，不把任意裸数字提升为 user_input。"""
        store = FakeDraftStore(_make_draft())
        self._update(store, "1. 预算大概多少？\n回答：9")
        entry = store._draft.requirements.entries["travel_days"]
        assert entry == {"value": 9, "source": "inferred",
                         "basis": "model_assumption"}

    def test_people_question_bare_number_answer_is_user_input(self):
        """人数题答案（问答对裸数字或带单位「3人」）→ companion_count
        按用户明确人数落库。"""
        store = FakeDraftStore(_make_draft())
        self._update(store, "同行几个人？\n回答：3",
                     fields={"companion_count": 3})
        req = store._draft.requirements
        assert req.value_of("companion_count") == 3
        assert req.source_of("companion_count") == "user_input"

    def test_people_question_negation_and_later_change(self):
        """问答对后的明确否定/改口按最新语义判定，裸数字不跨题干解读。"""
        from Agent.domain.planning_draft.explicit_input import companion_count_supported

        assert companion_count_supported(3, "同行几个人？\n回答：3") is True
        assert companion_count_supported(
            3, "1. 同行几个人？\n回答：3\n不要3个人了") is False
        assert companion_count_supported(3, "同行几个人？\n回答：0") is False
        assert companion_count_supported(
            4, "1. 同行几个人？\n回答：3\n还是4个人吧") is True
        assert companion_count_supported(
            3, "1. 同行几个人？\n回答：3\n不要4个人了") is True
        assert companion_count_supported(3, "预算多少？\n回答：3") is False


class TestScopedEvidenceIsolation:
    """证据按问题/答案作用域隔离：题干只作上下文，不同问题不互相污染。"""

    @pytest.mark.parametrize("text", [
        "1. 几个人出行？\n回答：2\n2. 住什么房？\n回答：3人间",
        "1. 几个人出行？\n回答：2\n2. 要订3人间吗？\n回答：不要",
        "1. 几个人出行？回答：2\n2. 住什么房？回答：3人间",
        "1. 几个人出行？回答：2\n2. 要订3人间吗？回答：不要",
    ])
    def test_reported_people_question_examples(self, text):
        from Agent.domain.planning_draft.explicit_input import (
            companion_count_supported, field_evidence_state,
        )

        assert companion_count_supported(2, text) is True
        assert companion_count_supported(3, text) is False
        assert field_evidence_state("companion_count", 2, text) == "explicit"
        assert field_evidence_state("companion_count", 3, text) == "unsupported"

    def test_later_question_answer_mentioning_room_does_not_override_people_answer(self):
        from Agent.domain.planning_draft.explicit_input import field_evidence_state

        # 第二题即便回答里含“3个人住一间”，其题干不是人数题，不参与人数
        # 证据；第一题回答 2 仍是唯一明确人数。
        text = "1. 几个人出行？\n回答：2\n2. 住什么房？\n回答：3个人住一间"
        assert field_evidence_state("companion_count", 2, text) == "explicit"
        assert field_evidence_state("companion_count", 3, text) == "unsupported"
        # 其他题目明确以“要”接住含人数的题干，仍不能把题干当用户表达。
        text = "1. 几个人出行？\n回答：2\n2. 要订3人间吗？\n回答：要"
        assert field_evidence_state("companion_count", 2, text) == "explicit"
        assert field_evidence_state("companion_count", 3, text) == "unsupported"

    def test_correction_in_same_message_only_latest_value_is_explicit(self):
        from Agent.domain.planning_draft.explicit_input import field_evidence_state

        assert field_evidence_state("companion_count", 2, "2人，改成3人") == "unsupported"
        assert field_evidence_state("companion_count", 3, "2人，改成3人") == "explicit"
        assert field_evidence_state("companion_count", 2, "2人，不是3人") == "explicit"
        assert field_evidence_state("companion_count", 3, "2人，不是3人") == "negated"

    def test_structured_records_scope_by_question_field_and_latest_round(self):
        from Agent.domain.planning_draft.explicit_input import field_evidence_state

        records = [
            {"kind": "message", "text": "想去西安看非遗"},
            {"kind": "ask_answer", "question_id": "people",
             "field": "companion_count", "prompt": "几个人出行？", "answer": "2"},
            {"kind": "ask_answer", "question_id": "room",
             "field": "special_requests", "prompt": "住什么房？", "answer": "3人间"},
        ]
        assert field_evidence_state("companion_count", 2, records) == "explicit"
        assert field_evidence_state("companion_count", 3, records) == "unsupported"
        # 同字段后续回答是新一轮明确决定，旧值不再 explicit。
        later = records + [{
            "kind": "ask_answer", "question_id": "people-2",
            "field": "companion_count", "prompt": "几个人出行？", "answer": "3"}]
        assert field_evidence_state("companion_count", 2, later) == "unsupported"
        assert field_evidence_state("companion_count", 3, later) == "explicit"
        # 后续明确答“不要”清空旧人数，不保留过期的明确值。
        cleared = records + [{
            "kind": "ask_answer", "question_id": "people-3",
            "field": "companion_count", "prompt": "几个人出行？", "answer": "不要"}]
        assert field_evidence_state("companion_count", 2, cleared) == "unsupported"

    def test_time_and_budget_questions_do_not_take_numbers_or_negation_from_prompts(self):
        from Agent.domain.planning_draft.explicit_input import field_evidence_state

        text = "1. 这次想玩几天？\n回答：2\n2. 要订3天酒店吗？\n回答：不要"
        assert field_evidence_state("travel_days", 2, text) == "explicit"
        assert field_evidence_state("travel_days", 3, text) == "unsupported"
        date_prompt = ("1. 几个人出行？\n回答：2\n"
                       "2. 要订2026-12-25的酒店吗？\n回答：不要")
        assert field_evidence_state("plan_date", "2026-12-25", date_prompt) == "unsupported"
        budget_and_room = ("1. 预算大概多少？\n回答：3000\n"
                           "2. 住什么房？\n回答：3人间")
        assert field_evidence_state("budget_range", "3000", budget_and_room) == "explicit"
        assert field_evidence_state("companion_count", 3, budget_and_room) == "unsupported"

    def test_update_draft_uses_scoped_evidence_and_never_claims_other_question_value(self):
        records = [
            {"kind": "ask_answer", "question_id": "people",
             "field": "companion_count", "prompt": "几个人出行？", "answer": "2"},
            {"kind": "ask_answer", "question_id": "room",
             "field": "special_requests", "prompt": "住什么房？", "answer": "3人间"},
        ]
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1", fields={"companion_count": 2},
            actor_user_id="u1", execution_context={"_user_evidence": records}))
        assert out["ok"] is True
        entry = store._draft.requirements.entries["companion_count"]
        assert entry == {"value": 2, "source": "user_input"}

        store2 = FakeDraftStore(_make_draft())
        tool2 = build_update_draft_tool(lambda: store2)
        asyncio.run(tool2.func(
            draft_id="draft-1", fields={"companion_count": 3},
            actor_user_id="u1", execution_context={"_user_evidence": records}))
        entry2 = store2._draft.requirements.entries["companion_count"]
        assert entry2["source"] == "inferred"
        assert entry2["source"] != "user_input"

    def test_update_draft_correction_old_count_not_user_input(self):
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        asyncio.run(tool.func(
            draft_id="draft-1", fields={"companion_count": 2},
            actor_user_id="u1", execution_context={"_user_input": "2人，改成3人"}))
        entry = store._draft.requirements.entries["companion_count"]
        assert entry["value"] == 2 and entry["source"] == "inferred"

        store2 = FakeDraftStore(_make_draft())
        tool2 = build_update_draft_tool(lambda: store2)
        asyncio.run(tool2.func(
            draft_id="draft-1", fields={"companion_count": 3},
            actor_user_id="u1", execution_context={"_user_input": "2人，改成3人"}))
        entry2 = store2._draft.requirements.entries["companion_count"]
        assert entry2 == {"value": 3, "source": "user_input"}


    @pytest.mark.parametrize("text,field,value,expected", [
        ("我们是情侣，不是朋友", "companion_group", "couple", "explicit"),
        ("坐高铁，不坐飞机", "travel_mode", "public_transport", "explicit"),
        ("自驾，不坐高铁", "travel_mode", "self_driving", "explicit"),
        ("标准就行，不要经济", "budget_tier", "standard", "explicit"),
        ("轻松一点，不要太紧凑", "pace", "relaxed", "explicit"),
        ("不轻松，要紧凑", "pace", "relaxed", "negated"),
        ("不轻松，要紧凑", "pace", "intensive", "explicit"),
    ])
    def test_negating_other_options_does_not_cancel_positive_target(
            self, text, field, value, expected):
        from Agent.domain.planning_draft.explicit_input import field_evidence_state
        assert field_evidence_state(field, value, text) == expected

    def test_latest_option_across_records_and_undecided_replacement(self):
        from Agent.domain.planning_draft.explicit_input import field_evidence_state
        pace = [
            {"kind": "message", "text": "节奏想轻松一点"},
            {"kind": "ask_answer", "field": "", "prompt": "节奏有偏好吗？", "answer": "紧凑"},
        ]
        assert field_evidence_state("pace", "relaxed", pace) == "unsupported"
        assert field_evidence_state("pace", "intensive", pace) == "explicit"
        budget = [
            {"kind": "message", "text": "预算档位想选经济实惠"},
            {"kind": "ask_answer", "field": "", "prompt": "预算档位？", "answer": "舒适"},
        ]
        assert field_evidence_state("budget_tier", "economy", budget) == "unsupported"
        assert field_evidence_state("budget_tier", "comfort", budget) == "explicit"
        mode = [
            {"kind": "message", "text": "出行方式还没想好"},
            {"kind": "ask_answer", "field": "", "prompt": "出行方式？", "answer": "自驾"},
        ]
        assert field_evidence_state("travel_mode", "undecided", mode) == "unsupported"
        assert field_evidence_state("travel_mode", "self_driving", mode) == "explicit"
        assert field_evidence_state(
            "travel_mode", "undecided", "还没想好，改成自驾") == "unsupported"
        assert field_evidence_state(
            "travel_mode", "self_driving", "还没想好，改成自驾") == "explicit"

    @pytest.mark.parametrize("text,field,value", [
        ("1. 住什么房？\n回答：朋友推荐的民宿", "companion_group", "friends"),
        ("1. 住什么房？\n回答：标准间", "budget_tier", "standard"),
        ("1. 住什么房？\n回答：300一晚", "budget_range", "300"),
        ("1. 预算大概多少？\n回答：都可以", "travel_mode", "undecided"),
    ])
    def test_fieldless_answers_do_not_pollute_unrelated_fields(self, text, field, value):
        from Agent.domain.planning_draft.explicit_input import field_evidence_state
        assert field_evidence_state(field, value, text) == "unsupported"

    def test_negation_in_unrelated_question_does_not_negate_original_field_answer(self):
        from Agent.domain.planning_draft.explicit_input import field_evidence_state
        # 日期用例取一周后的动态日期：写死的日历日期会随真实时钟过期。
        departure = (date.today() + timedelta(days=7)).isoformat()
        cases = [
            ("1. 预算大概多少？\n回答：3000\n2. 要订3000元一晚的酒店吗？\n回答：不要3000的",
             "budget_range", "3000"),
            (f"1. 什么时候出发？\n回答：{departure}\n2. 要订{departure}的酒店吗？"
             f"\n回答：不要{departure}的",
             "plan_date", departure),
            ("1. 玩几天？\n回答：2\n2. 要订2天的酒店吗？\n回答：不要2天的",
             "travel_days", 2),
        ]
        for text, field, value in cases:
            assert field_evidence_state(field, value, text) == "explicit"

    def test_room_type_question_is_not_a_people_count_question(self):
        from Agent.domain.planning_draft.explicit_input import field_evidence_state
        assert field_evidence_state(
            "companion_count", 3, "1. 想订几人间？\n回答：3") == "unsupported"
        text = "1. 几个人出行？\n回答：2\n2. 想订几人间？\n回答：三人间"
        assert field_evidence_state("companion_count", 2, text) == "explicit"
        text = "1. 几个人出行？\n回答：2\n2. 住几人间？\n回答：双人间"
        assert field_evidence_state("companion_count", 2, text) == "explicit"
        text = "1. 几个人出行？\n回答：2\n2. 想订几人间？\n回答：3"
        assert field_evidence_state("companion_count", 2, text) == "explicit"
        assert field_evidence_state("companion_count", 3, text) == "unsupported"

    def test_negated_full_date_stays_negated_not_demoted(self):
        """带年份完整日期被否定：证据态是 negated（拒绝写入），不得降级。

        「5日」弱子串距否定词超出窗口且按裸日解析得到同一日期，若不
        遮蔽完整日期区间，否定目标丢失、该值退化为 inferred 可写入。
        """
        from Agent.domain.planning_draft.explicit_input import field_evidence_state
        departure = date.today() + timedelta(days=7)
        text = f"不要{departure.year}年{departure.month}月{departure.day}日的"
        assert field_evidence_state(
            "plan_date", departure.isoformat(), text) == "negated"

    def test_time_negation_with_new_days_and_weekend_suggestion(self):
        from Agent.domain.planning_draft.explicit_input import field_evidence_state, parse_evidence_intent
        from datetime import date
        records = [
            {"kind": "message", "text": "明天出发"},
            {"kind": "ask_answer", "field": "", "prompt": "出发日期？",
             "answer": "不要明天，玩3天"},
        ]
        intent = parse_evidence_intent(records, date(2026, 12, 24))
        assert intent.start_date is None and intent.pins_day_count(3) is True
        assert field_evidence_state(
            "plan_date", "2026-12-25", records) != "explicit"
        assert field_evidence_state(
            "travel_days", 3, records) == "explicit"
        # 同句后出现的否定生效；后出现的肯定覆盖先前否定。
        assert field_evidence_state("travel_days", 3, "玩3天，不要3天") != "explicit"
        assert field_evidence_state("travel_days", 3, "不要3天，玩3天") == "explicit"

        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        weekend_records = [
            {"kind": "message", "text": "想找个周末去西安玩"},
            {"kind": "ask_answer", "field": "", "prompt": "玩几天？",
             "answer": "不要周末，玩3天"},
        ]
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"departure_location": "西安", "travel_days": 3},
            actor_user_id="u1",
            execution_context={"_user_evidence": weekend_records,
                               "_today": "2026-12-19"}))
        assert out["ok"] is True
        req = store._draft.requirements
        assert req.value_of("travel_days") == 3
        assert req.source_of("travel_days") == "user_input"
        assert req.entries.get("plan_date", {}).get("basis") != "weekend_range"

    @pytest.mark.parametrize("text,field,value", [
        ("1. 预算大概多少？\n回答：3000\n2. 预算包含交通吗？\n回答：包含",
         "budget_range", "3000"),
        ("1. 出行方式？\n回答：自驾\n2. 预算包含交通吗？\n回答：包含",
         "travel_mode", "self_driving"),
        ("1. 几个人出行？\n回答：2\n2. 人数包含孩子吗？\n回答：不包含",
         "companion_count", 2),
        ("1. 偏好什么节奏？\n回答：轻松\n2. 节奏可以调整吗？\n回答：可以",
         "pace", "relaxed"),
    ])
    def test_same_topic_followup_does_not_clear_prior_explicit_value(self, text, field, value):
        from Agent.domain.planning_draft.explicit_input import field_evidence_state
        assert field_evidence_state(field, value, text) == "explicit"

    @pytest.mark.parametrize("text,field,value", [
        ("1. 大概准备花多少钱？\n回答：3000", "budget_range", "3000"),
        ("1. 打算怎么过去？\n回答：自驾", "travel_mode", "self_driving"),
        ("1. 和哪些人一起去？\n回答：朋友", "companion_group", "friends"),
        ("1. 想要什么样的行程风格？\n回答：轻松一点", "pace", "relaxed"),
    ])
    def test_common_question_paraphrases_keep_field_scope(self, text, field, value):
        from Agent.domain.planning_draft.explicit_input import field_evidence_state
        assert field_evidence_state(field, value, text) == "explicit"

    def test_travel_mode_concrete_choice_survives_date_uncertainty(self):
        from Agent.domain.planning_draft.explicit_input import field_evidence_state
        for text in ("坐飞机，时间还没定", "坐大巴，出发时间未定", "打车去，时间未定"):
            assert field_evidence_state("travel_mode", "public_transport", text) == "explicit", text
            assert field_evidence_state("travel_mode", "undecided", text) != "explicit", text
        assert field_evidence_state("travel_mode", "self_driving", "自驾，日期待定") == "explicit"
        assert field_evidence_state("travel_mode", "undecided", "出行方式还没想好") == "explicit"
        assert field_evidence_state("travel_mode", "undecided", "日期都可以") != "explicit"

    def test_hotel_cost_question_does_not_become_overall_budget(self):
        from Agent.domain.planning_draft.explicit_input import field_evidence_state
        assert field_evidence_state(
            "budget_range", "300", "1. 住宿费用大概多少？\n回答：300") == "unsupported"

    def test_same_line_reaffirmation_after_negation_chooses_latest_positive(self):
        from datetime import date
        from Agent.domain.planning_draft.explicit_input import parse_evidence_intent
        intent = parse_evidence_intent("明天出发，不要明天，后天出发", date(2026, 12, 24))
        assert intent.pins_date("2026-12-26") is True
        intent = parse_evidence_intent("玩3天，不要3天，玩4天", date(2026, 12, 24))
        assert intent.pins_day_count(4) is True
        assert intent.pins_day_count(3) is False
        intent = parse_evidence_intent("找个周末，不要周末，后天出发", date(2026, 12, 24))
        assert intent.pins_date("2026-12-26") is True

    def test_negated_date_with_new_days_is_rejected_by_update_draft(self):
        records = [
            {"kind": "message", "text": "明天出发"},
            {"kind": "ask_answer", "field": "", "prompt": "出发日期？",
             "answer": "不要明天，玩3天"},
        ]
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        with pytest.raises(HarnessRuntimeError):
            asyncio.run(tool.func(
                draft_id="draft-1", fields={"plan_date": "2026-12-25"},
                actor_user_id="u1",
                execution_context={"_user_evidence": records,
                                   "_today": "2026-12-24"}))
        assert store._draft.version == 1

    def test_natural_message_with_answer_word_stays_message(self):
        from Agent.domain.planning_draft.explicit_input import field_evidence_state
        assert field_evidence_state("companion_count", 2, "我的回答：2人") == "explicit"

    def test_negated_single_question_prompt_still_excluded(self):
        # 单题题干即便带日期/人数数字，也不作为 user_input 证据。
        from Agent.domain.planning_draft.explicit_input import field_evidence_state
        records = [{
            "kind": "ask_answer", "question_id": "q1", "field": "",
            "prompt": "要安排2026-12-25出发吗？", "answer": "不要",
        }]
        assert field_evidence_state("plan_date", "2026-12-25", records) != "explicit"
        records = [{
            "kind": "ask_answer", "question_id": "q1",
            "field": "companion_count", "prompt": "几个人出行（例如2人或3人）？",
            "answer": "2",
        }]
        assert field_evidence_state("companion_count", 2, records) == "explicit"
        assert field_evidence_state("companion_count", 3, records) == "unsupported"


class TestPlanningToolReadiness:
    def test_update_draft_ready_depends_only_on_critical_route_fields(self):
        """关键路线条件齐备即 ready；预算/偏好/同行人数等只留作建议补充项。"""
        store = FakeDraftStore(_make_draft())
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"departure_location": "西安市", "travel_days": 6,
                    "travel_mode": "public_transport"},
            actor_user_id="u1",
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
            fields={"companion_count": "2人", "travel_days": "两天"}))
        assert out["created"] is False
        assert store._draft.requirements.value_of("companion_count") == 2
        assert store._draft.requirements.value_of("travel_days") == 2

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
        # 二选一形态（question 单题 / questions 批量）——见
        # TestAskUserBatchSchema：批量能力必须在 schema 中可见。
        assert d.input_schema["required"] == []
        assert "questions" in d.input_schema["properties"]
        assert d.input_schema["properties"]["options"]["maxItems"] == 6

    def test_ask_user_declares_optional_field(self):
        """``field`` 可选（不进 required，存量模型照旧可用），
 且说明里必须列出服务端认得的字段名与枚举标准说法——模型照抄
 才能与服务端反查词表对齐。"""
        d = build_ask_user_descriptor()
        assert "field" in d.input_schema["properties"]
        assert d.input_schema["required"] == []  # 二选一形态（见上）
        description = d.description
        for field in ("travel_mode", "departure_location", "travel_days"):
            assert field in description
        # 枚举标准说法逐字来自 ``_CARD_ENUM_OPTIONS``，与服务端反查同源。
        assert "自驾" in description
        assert "经济实惠" in description
        # 数字字段要求纯数字选项：真实模型实测天数问题惯给「3天」，服务端
        # 剥单位后仍收，但带限定词的读不出——故在源头要求纯数字。
        assert "纯数字" in description
        assert "travel_days" in description
        # 「能自动记录」清单由 ``FIELD_ANSWER_FIELDS`` 推导，与反查实现同源。
        for field in sorted(FIELD_ANSWER_FIELDS):
            assert field in description

    def test_update_draft_descriptor_shape(self):
        d = build_update_draft_descriptor()
        assert d.name == UPDATE_DRAFT_TOOL_NAME
        assert d.input_schema["required"] == ["draft_id", "fields"]
        # assumptions（模型推测显式声明）在 schema 中可见。
        assert "assumptions" in d.input_schema["properties"]
        basis_enum = (d.input_schema["properties"]["assumptions"]
                      ["additionalProperties"]["properties"]["basis"]["enum"])
        assert set(basis_enum) == {
            "model_assumption", "weekend_range", "day_range", "relative_day"}
        confirm = d.input_schema["properties"]["confirm_itinerary"]
        assert confirm["type"] == "boolean"
        assert "confirm_itinerary=true" in d.description
        assert "reconciled" in d.description
        assert "needs_itinerary_review" in d.description
        assert "预算、节奏、同行人数" in d.description

    def test_start_planning_descriptor_shape(self):
        d = build_start_planning_descriptor()
        assert d.name == START_PLANNING_TOOL_NAME
        # fields/assumptions 业务参数可选（线程归属走执行器注入）。
        assert set(d.input_schema["properties"]) == {"fields", "assumptions"}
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


class TestAskUserBatchSchema:
    """ 批量提问必须在**工具 schema** 中可见。

 浏览器真实多轮发现： 协议/后端/前端全部实现，但 ``ask_user`` 的
 input_schema 只有 ``question``、描述还写着"一次只问一个问题"——模型
 永远不知道能一次问多题，批量能力**生产不可达**（"实现了没接上"第三例）。
 """

    def test_schema_exposes_questions_array(self):
        from Agent.tools.agent_tools import build_ask_user_descriptor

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
        from Agent.tools.agent_tools import build_ask_user_descriptor

        assert build_ask_user_descriptor().input_schema["required"] == []

    def test_description_no_longer_forbids_multi(self):
        """描述不得再写"一次只问一个问题"（与实现直接矛盾）。"""
        from Agent.tools.agent_tools import build_ask_user_descriptor

        description = build_ask_user_descriptor().description
        assert "一次只问一个问题" not in description
        assert "questions" in description
