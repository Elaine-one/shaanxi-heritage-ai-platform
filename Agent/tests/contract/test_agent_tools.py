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
from datetime import date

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
from Agent.runtime.errors import HarnessRuntimeError
from Agent.runtime.tools import ToolExecutor

from _runtime_fakes import tool_call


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
    def test_two_people_does_not_become_couple_user_input(self):
        draft = _make_draft()
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        with pytest.raises(HarnessRuntimeError) as error:
            asyncio.run(tool.func(
                draft_id="draft-1",
                fields={"companion_count": 2, "companion_group": "couple"},
                actor_user_id="u1",
                execution_context={"_user_input": "我们两个人去延安玩两天，坐高铁"},
            ))
        assert error.value.error.code is ErrorCode.VALIDATION_ERROR
        details = error.value.error.details
        assert details["kind"] == "requirement_source_unconfirmed"
        assert [row["field"] for row in details["unsupported_fields"]] == ["companion_group"]
        # 原子拒绝：同次提交的 companion_count 也不得部分写入。
        assert store._draft.version == 1
        assert store._draft.requirements.value_of("companion_count") is None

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

    def test_unconfirmed_date_and_mode_are_rejected(self):
        draft = _make_draft()
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        with pytest.raises(HarnessRuntimeError) as error:
            asyncio.run(tool.func(
                draft_id="draft-1",
                fields={"plan_date": "2026-12-20", "travel_mode": "self_driving"},
                actor_user_id="u1",
                execution_context={"_user_input": "我们两个人去延安玩两天，日期都可以"},
            ))
        details = error.value.error.details
        assert details["kind"] == "requirement_source_unconfirmed"
        assert {row["field"] for row in details["unsupported_fields"]} == {
            "plan_date", "travel_mode"}
        assert store._draft.version == 1
        assert store._draft.requirements.source_of("plan_date") == "default"

    def test_explicit_relationship_and_date_are_accepted(self):
        draft = _make_draft()
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        out = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"companion_group": "couple", "plan_date": "2026-12-25"},
            actor_user_id="u1",
            execution_context={
                "_original_user_input": "2026年12月25日出发",
                "_user_input": "我和女朋友一起去",
            },
        ))
        assert out["ok"] is True
        req = store._draft.requirements
        assert req.value_of("companion_group") == "couple"
        assert req.value_of("companion_count") == 2
        assert req.source_of("plan_date") == "user_input"

    def test_start_planning_rejects_inferred_relationship_before_creating(self):
        store = FakeDraftStore()
        tool = build_start_planning_tool(lambda: store)
        with pytest.raises(HarnessRuntimeError) as error:
            asyncio.run(tool.func(
                actor_user_id="u1", thread_id="t1",
                fields={"companion_group": "couple"},
                execution_context={"_user_input": "我们两个人去延安玩两天"},
            ))
        assert error.value.error.details["kind"] == "requirement_source_unconfirmed"
        assert store._draft is None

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
        assert req.value_of("companion_group") is None
        assert req.source_of("plan_date") == "default"

    def test_explicit_input_regex_rejects_ranges_negations_and_accepts_common_phrases(self):
        # 数字区间不是日期；具体日/号/月日才是。
        assert plan_date_supported("玩2-3天") is False
        assert plan_date_supported("预算1000-2000元") is False
        assert plan_date_supported("25号出发") is True
        assert plan_date_supported("12/20出发") is True
        assert plan_date_supported("2026年12月25日出发") is True
        # 日期都可以不是对出行方式的回答；明确谈交通的“还没想好”才算。
        assert travel_mode_supported("undecided", "日期都可以") is False
        assert travel_mode_supported("undecided", "交通方式还没想好") is True
        assert travel_mode_supported("public_transport", "坐飞机去") is True
        # 否定句不能被当作明确支持。
        assert companion_group_supported("couple", "两口子一起去") is True
        assert companion_group_supported("couple", "我们不是情侣") is False
        assert travel_mode_supported("self_driving", "不要自驾") is False

    def test_resubmitting_confirmed_fields_is_idempotent_across_turns(self):
        draft = _make_draft()
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store)
        first = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"companion_group": "couple", "plan_date": "2026-12-25"},
            actor_user_id="u1",
            execution_context={
                "_original_user_input": "2026年12月25日和女朋友去延安",
                "_user_input": "2026年12月25日和女朋友去延安",
            },
        ))
        assert first["ok"] is True
        version = store._draft.version
        # 下一轮只谈预算，模型把已确认字段原样重发：不应误拒，也不白增版本。
        second = asyncio.run(tool.func(
            draft_id="draft-1",
            fields={"companion_group": "couple", "plan_date": "2026-12-25"},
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

    def test_start_planning_descriptor_shape(self):
        d = build_start_planning_descriptor()
        assert d.name == START_PLANNING_TOOL_NAME
        # 无业务参数（线程归属走执行器注入），故无 required 键。
        assert set(d.input_schema["properties"]) == {"fields"}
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
    """ 批量提问必须在**工具 schema** 中可见（浏览器真机验收抓到的缺口）。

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
