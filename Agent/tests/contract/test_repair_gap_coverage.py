# -*- coding: utf-8 -*-
"""上一轮独立审查确认的测试缺口补齐（P6-a）。

覆盖：
1. 真实工具 + 内核的同批链式编辑（非 fake 工具桩）。
2. 同日多次整日替换的链式语义（last-write-wins 显式钉住）。
3. 停止文案六态矩阵（零保存/旧稿保留/本轮保存/未消解失败/报告任务/纯咨询）。
4. 复合请求"零相关修改"事实交付：begin 回执 run_facts 必须带用户请求原文
   与本 Run 保存摘要，供模型自查（服务端不判语义）。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from Agent.core.contracts import InMemoryRuntimeEventStore, ErrorCode, for_testing
from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.plan_artifacts.plan import InMemoryPlanRepository
from Agent.runtime import ModelResponse, RuntimeEventProjector, ToolExecutor
from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
from Agent.runtime.loop.agent_state import initial_agent_state
from Agent.runtime.loop.support import LoopRuntimeContext, _planning_stop_clause, _budget_exhausted_note
from Agent.runtime.tools import ToolCallRequest
from Agent.tools.report_preparation import build_report_task_tool, report_task_descriptor
from Agent.tools.working_draft import (
    build_edit_working_draft_tools, build_read_working_draft_tool,
)
from langgraph.checkpoint.memory import InMemorySaver

from _runtime_fakes import FakeModel, tool_call
import test_working_draft as twd


ACTOR, THREAD, RUN = twd.ACTOR, twd.THREAD, twd.RUN


def _composition():
    draft_store = twd.DraftStore(twd._draft())
    return twd.Composition(SimpleNamespace(
        plan_store=InMemoryPlanRepository(requirements_reader=draft_store.get_by_thread),
        planning_store=draft_store,
        research_store=twd.ResearchStore(),
    ))


def _kernel(model, tools):
    store = InMemoryRuntimeEventStore()
    projector = RuntimeEventProjector(store)
    rt = LoopRuntimeContext(
        model=model, executor=ToolExecutor(tools, default_timeout_seconds=10),
        projector=projector, limits=for_testing(), is_cancelled=lambda: False,
        actor_user_id=ACTOR)
    ctx = KernelContext(rt=rt, run_id=RUN, thread_id=THREAD)
    graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
    adapter.kernel = ctx
    return graph, ctx, store


@pytest.mark.asyncio
async def test_real_tools_two_edits_same_batch_chain():
    """真实工作稿工具在同批多编辑下按模型顺序串行并机械对齐版本链。"""
    composition = _composition()
    resolver = lambda: composition  # noqa: E731
    tools = [build_read_working_draft_tool(resolver),
             *build_edit_working_draft_tools(resolver)]
    model = FakeModel([
        ModelResponse(tool_calls=[tool_call("read-1", "read_working_draft")],
                      token_usage=1),
        ModelResponse(tool_calls=[
            tool_call("e1", "add_activities", day_index=1, activities=[
                {"day_index": 1, "kind": "rest", "title": "第一天休息"}]),
            tool_call("e2", "add_activities", day_index=2, activities=[
                {"day_index": 2, "kind": "rest", "title": "第二天休息"}]),
        ], token_usage=1),
        ModelResponse(content="两天的安排都已保存。", done=True, token_usage=1),
    ])
    graph, ctx, store = _kernel(model, tools)
    final = await graph.ainvoke(
        initial_agent_state(user_input="帮我规划两天", deadline_seconds=600),
        {"configurable": {"thread_id": "ckpt:real-chain"}}, context=ctx)
    plan = composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR)[0]
    revision = composition.persistence.plan_store.get_revision(
        plan.working_revision_id, ACTOR)
    saved = ActivityPlan.from_payload(revision.payload)
    titles = [item.title for day in saved.days for item in day.items]
    assert titles == ["第一天休息", "第二天休息"], titles
    receipts = final["working_receipts"]
    assert receipts["edit_attempts"] == 2 and receipts["edit_successes"] == 2, receipts
    assert not receipts.get("unresolved_edit_failures"), receipts


@pytest.mark.asyncio
async def test_same_day_double_replace_chain_is_last_write_wins():
    """同日两次整日替换在同批链中**后者覆盖前者**（显式钉住语义）。

    模型按顺序提交时这是预期行为；测试把语义钉住，防止未来改成静默
    丢弃或整批拒绝而无记录。两条编辑各自成功并进入回执计数。
    """
    composition = _composition()
    resolver = lambda: composition  # noqa: E731
    tools = [build_read_working_draft_tool(resolver),
             *build_edit_working_draft_tools(resolver)]
    model = FakeModel([
        ModelResponse(tool_calls=[tool_call("read-1", "read_working_draft")],
                      token_usage=1),
        ModelResponse(tool_calls=[
            tool_call("r1", "replace_itinerary_days", days=[
                {"day_index": 1, "items": [{"kind": "rest", "title": "第一版"}]}]),
            tool_call("r2", "replace_itinerary_days", days=[
                {"day_index": 1, "items": [{"kind": "rest", "title": "第二版"}]}]),
        ], token_usage=1),
        ModelResponse(content="第 1 天以最新一版为准。", done=True, token_usage=1),
    ])
    graph, ctx, store = _kernel(model, tools)
    final = await graph.ainvoke(
        initial_agent_state(user_input="重排第一天", deadline_seconds=600),
        {"configurable": {"thread_id": "ckpt:same-day"}}, context=ctx)
    plan = composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR)[0]
    revision = composition.persistence.plan_store.get_revision(
        plan.working_revision_id, ACTOR)
    saved = ActivityPlan.from_payload(revision.payload)
    titles = [item.title for day in saved.days for item in day.items]
    assert titles == ["第二版"], titles
    receipts = final["working_receipts"]
    assert receipts["edit_successes"] == 2, receipts


def test_stop_note_states_cover_six_real_outcomes():
    """停止文案六态：措辞必须与回执事实一致，零保存不得暗示已有成果。"""
    base = {"planning_active": True, "planning_has_revision": False,
            "working_receipts": {}}
    # 1 规划轮零保存
    note = _budget_exhausted_note(None, base)
    assert "还没有保存任何行程安排" in note
    # 2 有旧稿、本轮无写入
    note = _budget_exhausted_note(None, {**base, "planning_has_revision": True})
    assert "此前保存的行程都还在" in note and "没有新的修改保存成功" in note
    # 3 本轮保存成功
    saved = {**base, "working_receipts": {"write_status": "ok"}}
    note = _budget_exhausted_note(None, saved)
    assert "已成功保存进你的行程" in note
    # 4 未消解失败优先于保存状态
    failed = {**base, "planning_has_revision": True,
              "working_receipts": {"write_status": "ok",
                                   "unresolved_edit_failures": [
                                       {"tool": "add_activities", "error": "重叠"}]}}
    note = _budget_exhausted_note(None, failed)
    assert "1 处修改没有保存成功" in note and "此前已保存的内容不受影响" in note
    # 5 纯咨询轮
    note = _budget_exhausted_note(None, {"planning_active": False, "working_receipts": {}})
    assert "已记录的内容不会丢" in note
    # 6 报告任务（task 分支，指向攻略卡状态）
    note = _budget_exhausted_note(SimpleNamespace(operation_id="op"))
    assert "攻略是否已保存以攻略卡的实际状态为准" in note
    # 状态机本身
    assert _planning_stop_clause({"planning_active": False, "working_receipts": {}}) == \
        "已记录的内容不会丢。"


def test_begin_run_facts_deliver_compound_request_truth():
    """复合请求里只完成无关编辑时，begin 回执必须交付：用户请求原文 +
    本 Run 保存摘要（事实自查输入；服务端不判语义）。"""
    composition = _composition()
    resolver = lambda: composition  # noqa: E731

    class _Service:
        def activate(self, **kwargs):
            self.kwargs = kwargs
            return {"operation_id": "op-1", "source_revision_id": "rev-9",
                    "requirements_version": 3}

    service = _Service()
    composition.deps = SimpleNamespace(report_service=service)
    # Ask 恢复后 _user_input=用户回答、_original_user_input=原始复合请求：
    # run_facts 必须取**原始请求**，否则模型无从对照未落实项。
    context = {
        "_run_execution_token": "token",
        "_original_user_input": "把第 2 天改成博物院，然后生成攻略保存。",
        "_user_input": "① 青铜器博物院 ② 周末下午都可以",
        "_working_receipts": {"write_status": "ok",
                              "write": {"revision_id": "rev-8",
                                        "requirements_version": 3,
                                        "saved_statement": "第 1 天晚餐已改为火锅"}},
    }
    executor = ToolExecutor([build_report_task_tool(resolver)], default_timeout_seconds=5)
    result = asyncio.run(executor.execute_one(ToolCallRequest(
        tool_call_id="begin-1", name="begin_report_task",
        arguments={"purpose": "executable"}),
        actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False, execution_context=context))
    assert result.ok, result.error_message
    facts = result.content["run_facts"]
    assert "博物院" in facts["user_request"]
    assert "火锅" in facts["saved_this_run"]
    # 省略版本参数时按回执派生（本 Run 最近保存 rev-8），事实如实反映来源
    assert facts["source_revision_id"] == "rev-8"
    # 描述明确要求逐项对照（模型侧自查指令存在）
    assert "逐项对照" in report_task_descriptor().description


@pytest.mark.asyncio
async def test_begin_run_facts_lists_unresolved_failures():
    composition = _composition()
    resolver = lambda: composition  # noqa: E731

    class _Service:
        def activate(self, **kwargs):
            return {"operation_id": "op-2", "source_revision_id": "rev-7",
                    "requirements_version": 3}

    composition.deps = SimpleNamespace(report_service=_Service())
    context = {
        "_run_execution_token": "token",
        "_original_user_input": "改第 2 天并生成攻略。",
        "_working_receipts": {"write_status": "ok",
                              "write": {"revision_id": "rev-7",
                                        "requirements_version": 3},
                              "basis": {"revision_id": "rev-7",
                                        "requirements_version": 3},
                              "unresolved_edit_failures": [
                                  {"tool": "update_activity", "targets": ["day:2"],
                                   "error": "时间重叠"}]},
    }
    executor = ToolExecutor([build_report_task_tool(resolver)], default_timeout_seconds=5)
    result = await executor.execute_one(ToolCallRequest(
        tool_call_id="begin-2", name="begin_report_task",
        arguments={"purpose": "draft"}),
        actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN,
        is_cancelled=lambda: False, execution_context=context)
    assert result.ok, result.error_message
    failures = result.content["run_facts"]["unresolved_edit_failures"]
    assert failures and "时间重叠" in failures[0]["error"]