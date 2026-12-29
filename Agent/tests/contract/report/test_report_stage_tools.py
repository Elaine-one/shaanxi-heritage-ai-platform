# -*- coding: utf-8 -*-
"""报告阶段的工具面约束：报告任务不能改稿或无限扩展检索。

若报告 Run 与规划轮拿到同一套工具，模型可能在报告里调用编辑工具补行程，
导致 report_operation 因 source_changed 反复作废重开；也可能逐页重复读取
研究记录耗尽预算。任务契约声明阶段白名单，与运行期可用集取交集以收窄工具面。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from Agent.orchestration.report.report_task_policy import REPORT_STAGE_TOOLS
from Agent.runtime.loop.agent_kernel.steps import _stage_allowed_tools


def test_report_stage_excludes_editing_planning_and_research_tools():
    forbidden = {
        "replace_itinerary_days", "update_draft", "start_planning",
        "prepare_travel_report",
    }
    assert forbidden.isdisjoint(REPORT_STAGE_TOOLS)
    # 报告必需的能力必须在白名单里
    assert {"begin_report_task", "save_travel_report",
            "read_working_draft", "read_thread_research",
            "query_heritage_graph", "lookup_travel_route",
            "lookup_travel_weather", "amap_maps_search_detail",
            "amap_maps_text_search", "internet_search",
            "query_heritage_graph", "lookup_travel_location"} <= set(REPORT_STAGE_TOOLS)


def test_stage_tools_intersect_runtime_catalog():
    rt = SimpleNamespace(allowed_tools=("ask_user", "replace_itinerary_days",
                                        "read_working_draft", "save_travel_report"))
    task = SimpleNamespace(allowed_tools=REPORT_STAGE_TOOLS)
    narrowed = _stage_allowed_tools(rt, task)
    assert narrowed == ("ask_user", "read_working_draft", "save_travel_report")


def test_unknown_task_or_open_whitelist_keeps_runtime_set():
    rt = SimpleNamespace(allowed_tools=("a", "b"))
    # 没有任务：保持运行期集合
    assert _stage_allowed_tools(rt, None) == ("a", "b")
    # 任务没声明白名单：不额外收窄
    assert _stage_allowed_tools(rt, SimpleNamespace(allowed_tools=())) == ("a", "b")
    # 运行期不限制（None）但任务声明白名单：阶段白名单就是唯一限制
    rt_none = SimpleNamespace(allowed_tools=None)
    assert _stage_allowed_tools(
        rt_none, SimpleNamespace(allowed_tools=REPORT_STAGE_TOOLS)
    ) == REPORT_STAGE_TOOLS


def test_empty_intersection_fails_closed():
    """白名单与运行期完全不重合时返回空集（零工具），不得回退全量。

 若用 ``narrowed or allowed`` 回退，工具改名/目录裁剪导致空交集时会
 静默取消整段收窄，让模型拿到运行期全量工具。
 """
    rt = SimpleNamespace(allowed_tools=("only_tool",))
    task = SimpleNamespace(allowed_tools=("save_travel_report",))
    assert _stage_allowed_tools(rt, task) == ()


def test_stage_whitelist_blocks_execution_not_just_schema():
    """执行门必须用阶段交集，不能只收窄 schema。

 若 ``_plan_tool_batch`` 用 ``rt.allowed_tools``（运行期全量）做执行门，
 报告阶段调用白名单外的 ``update_draft`` 会照常执行（只是模型看不到
 schema）；``search_tools`` 也会按运行期集披露。这里用真实内核装配路径
 断言：模型强行发出 ``update_draft`` 时 executor 不得被调用。
 """
    import asyncio
    import json

    from langgraph.checkpoint.memory import InMemorySaver

    from Agent.core.contracts import EventType, InMemoryRuntimeEventStore, for_testing
    from Agent.runtime import ModelResponse, RuntimeEventProjector, ToolExecutor
    from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
    from Agent.runtime.loop.agent_state import initial_agent_state
    from Agent.runtime.loop.support import LoopRuntimeContext
    from Agent.runtime.execution.task_policy import TaskContract
    from Agent.tests.contract._runtime_fakes import FakeModel, make_tool, tool_call

    executed: list[dict] = []

    async def _update(**kwargs):
        executed.append(kwargs)
        return {"ok": True}

    async def _read(**kwargs):
        return {"ok": True}

    class _Policy:
        def __init__(self, task):
            self._task = task

        def current(self, **kwargs):
            return self._task

    task = TaskContract(
        key="report", token_budget=100_000, model_steps=10, tool_rounds=5,
        wall_seconds=600, reserve_tokens=1000, reserve_steps=1,
        reserve_seconds=10, output_tokens=1024, pending_instruction="",
        allowed_tools=("read_working_draft",))

    model = FakeModel([
        ModelResponse(content="", tool_calls=[tool_call("c1", "update_draft")],
                      token_usage=1),
        ModelResponse(content="不改稿，如实说明缺口", done=True, token_usage=1),
        ModelResponse(content="结束", done=True, token_usage=1),
    ])
    store = InMemoryRuntimeEventStore()
    projector = RuntimeEventProjector(store)
    rt = LoopRuntimeContext(
        model=model,
        executor=ToolExecutor([make_tool("update_draft", _update),
                               make_tool("read_working_draft", _read)],
                              default_timeout_seconds=10),
        projector=projector, limits=for_testing(), is_cancelled=lambda: False,
        allowed_tools=("update_draft", "read_working_draft"),
        task_policy=_Policy(task),
    )
    ctx = KernelContext(rt=rt, run_id="r1", thread_id="t1")
    graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
    adapter.kernel = ctx
    asyncio.run(graph.ainvoke(
        initial_agent_state(user_input="生成攻略", deadline_seconds=600),
        {"configurable": {"thread_id": "ckpt:r1"}}, context=ctx))

    assert executed == [], "阶段白名单外的工具不得到达 executor"
    results = [event.payload for event in store.list_events("r1")
               if event.type is EventType.TOOL_RESULT]
    assert any("工具不可用: update_draft" in json.dumps(payload, ensure_ascii=False)
               for payload in results)


# ── B2b：任务注记注入"本会话已查资料摘要"（消 28 次跨 Run 重查）────────

def _policy_with(rows):
    from Agent.orchestration.report.report_task_policy import ReportTaskPolicy

    class _Ops:
        def latest_for_run(self, run_id, actor):
            return None

    class _Store:
        def list_for_thread(self, **kwargs):
            return rows

    class _Service:
        persistence = SimpleNamespace(research_store=_Store())
        operations = _Ops()

    return ReportTaskPolicy(_Service())


def _context_with_action():
    return {"report_action": {"purpose": "draft"}}


def test_fatal_tool_error_stops_the_run():
    """工具错误包含 details.fatal 时立即终止 Run，避免反复提交直至预算耗尽。"""
    import asyncio

    from langgraph.checkpoint.memory import InMemorySaver

    from Agent.core.contracts import ErrorCode, InMemoryRuntimeEventStore, for_testing
    from Agent.runtime import ModelResponse, RuntimeEventProjector, ToolExecutor
    from Agent.runtime.execution.errors import HarnessRuntimeError
    from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
    from Agent.runtime.loop.agent_state import initial_agent_state
    from Agent.runtime.loop.support import LoopRuntimeContext
    from Agent.tests.contract._runtime_fakes import FakeModel, make_tool, tool_call

    async def _fatal(**kwargs):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.REPORT_DRAFT_INVALID,
            message="工作稿存在报告无法绕过的缺口",
            details={"kind": "report_draft_issue", "fatal": True})

    model = FakeModel([
        ModelResponse(content="", tool_calls=[tool_call("c1", "read_working_draft")],
                      token_usage=1),
        ModelResponse(content="继续重试", done=True, token_usage=1),
    ])
    store = InMemoryRuntimeEventStore()
    projector = RuntimeEventProjector(store)
    rt = LoopRuntimeContext(
        model=model,
        executor=ToolExecutor([make_tool("read_working_draft", _fatal)],
                              default_timeout_seconds=10),
        projector=projector, limits=for_testing(), is_cancelled=lambda: False,
    )
    ctx = KernelContext(rt=rt, run_id="r1", thread_id="t1")
    graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
    adapter.kernel = ctx
    with pytest.raises(HarnessRuntimeError) as caught:
        asyncio.run(graph.ainvoke(
            initial_agent_state(user_input="生成攻略", deadline_seconds=600),
            {"configurable": {"thread_id": "ckpt:r1"}}, context=ctx))
    assert caught.value.error.code is ErrorCode.REPORT_DRAFT_INVALID
    assert caught.value.error.details["fatal_tool_error"] is True
    assert model.steps_taken == 1, "fatal 后不得再进入下一次模型调用"


def test_recovery_reject_helper_marks_stage_foreign_calls():
    """恢复批次的 scheduled 调用与 planner 共用同一拒绝规则。"""
    from Agent.runtime.loop.agent_kernel.steps import _reject_disallowed_calls
    from Agent.runtime.models.model import ToolCallRequest

    calls = [ToolCallRequest("c1", "update_draft", {}),
             ToolCallRequest("c2", "read_working_draft", {})]
    rejections = _reject_disallowed_calls(
        calls, ("read_working_draft",), stage_note="报告任务阶段工具面（本阶段不能修改工作稿）")
    assert set(rejections) == {"c1"}
    assert rejections["c1"]["kind"] == "reject"
    # 阶段工具面拒绝是校验类错误，不是线程越权（不污染权限指标）。
    assert rejections["c1"]["result"]["error_code"] == "VALIDATION_ERROR"
    message = rejections["c1"]["result"]["error_message"]
    assert "工具不可用" in message
    # 回执可行动：包含阶段原因与可用工具面。
    assert "报告任务阶段工具面" in message
    assert "read_working_draft" in message
    details = rejections["c1"]["result"]["details"]
    assert details["tool"] == "update_draft"
    assert details["allowed_tools"] == ["read_working_draft"]
    assert "next_step" in details
    # 运行期不限制时（None）不做额外拒绝；空阶段集=零工具，全部拒绝（fail-closed）。
    assert _reject_disallowed_calls(calls, None) == {}
    assert set(_reject_disallowed_calls(calls, ())) == {"c1", "c2"}
    # 可用工具面较多时有界截断，不无限膨胀回执。
    many = tuple(f"tool_{i}" for i in range(40))
    crowded = _reject_disallowed_calls(
        [ToolCallRequest("c9", "update_draft", {})], many)
    truncated = crowded["c9"]["result"]["details"]["allowed_tools"]
    assert len(truncated) == 24
    assert "…" in crowded["c9"]["result"]["error_message"]


def test_research_digest_lists_terms_and_count():
    policy = _policy_with([
        {"query": "华阴老腔", "record_id": "r1"},
        {"query": {"name": "陕西皮影戏"}, "record_id": "r2"},
    ])
    contract = policy.current(run_id="r-1", thread_id="t-1",
                              actor_user_id="u1",
                              execution_context=_context_with_action())
    assert "已查资料 2 条" in contract.pending_instruction
    assert "华阴老腔" in contract.pending_instruction
    assert "不要凭印象重新查询" in contract.pending_instruction


def test_research_digest_empty_store_means_no_injection():
    policy = _policy_with([])
    contract = policy.current(run_id="r-1", thread_id="t-1",
                              actor_user_id="u1",
                              execution_context=_context_with_action())
    assert "已查资料" not in contract.pending_instruction


def test_research_digest_failure_does_not_block_task():
    from Agent.orchestration.report.report_task_policy import ReportTaskPolicy

    class _Broken:
        persistence = SimpleNamespace(research_store=SimpleNamespace(
            list_for_thread=lambda **kwargs: (_ for _ in ()).throw(RuntimeError("db down"))))

    class _Service:
        persistence = _Broken.persistence
        operations = SimpleNamespace(
            latest_for_run=lambda run_id, actor: None)

    policy = ReportTaskPolicy(_Service())
    contract = policy.current(run_id="r-1", thread_id="t-1",
                              actor_user_id="u1",
                              execution_context=_context_with_action())
    assert contract is not None
    assert "已查资料" not in contract.pending_instruction


def test_same_batch_activation_re_gates_remaining_calls():
    """激活先行后同批编辑调用不得按激活前快照执行（批门旁路回归）。

    模型在同一响应里同时发 begin_report_task 与编辑工具：批规划在批开始
    时用规划期快照算工具面，激活成功后其余 scheduled 调用必须按新任务
    重算执行门，编辑类调用被拒绝而不是真实执行。
    """
    import asyncio
    import json

    from langgraph.checkpoint.memory import InMemorySaver

    from Agent.core.contracts import (
        EventType, InMemoryRuntimeEventStore, ToolDescriptor, for_testing,
    )
    from Agent.runtime import ModelResponse, RuntimeEventProjector, ToolExecutor
    from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
    from Agent.runtime.loop.agent_state import initial_agent_state
    from Agent.runtime.loop.support import LoopRuntimeContext
    from Agent.runtime.execution.task_policy import TaskContract
    from Agent.runtime.tooling.tools import AsyncTool
    from Agent.tests.contract._runtime_fakes import FakeModel, make_tool, tool_call

    executed: list[dict] = []
    policy_holder: dict = {}

    class _SwitchingPolicy:
        def current(self, **kwargs):
            if not policy_holder.get("active"):
                return None
            return TaskContract(
                key="report", token_budget=100_000, model_steps=10,
                tool_rounds=5, wall_seconds=600, reserve_tokens=1000,
                reserve_steps=1, reserve_seconds=10, output_tokens=1024,
                pending_instruction="",
                allowed_tools=("begin_report_task", "read_working_draft",
                               "save_travel_report"))

    async def _begin(**kwargs):
        policy_holder["active"] = True
        return {"ok": True, "operation_id": "op-1"}

    async def _update(**kwargs):
        executed.append(kwargs)
        return {"ok": True}

    reads: list[dict] = []

    async def _read(**kwargs):
        reads.append(kwargs)
        return {"ok": True}

    begin_tool = AsyncTool(
        descriptor=ToolDescriptor(
            name="begin_report_task", description="激活报告任务",
            input_schema={"type": "object"}, timeout_seconds=10,
            task_activation=True),
        func=_begin)
    model = FakeModel([
        ModelResponse(content="", tool_calls=[
            tool_call("c1", "begin_report_task"),
            tool_call("c2", "update_draft"),
            tool_call("c3", "read_working_draft"),
        ], token_usage=1),
        ModelResponse(content="报告阶段不改稿", done=True, token_usage=1),
    ])
    store = InMemoryRuntimeEventStore()
    rt = LoopRuntimeContext(
        model=model,
        executor=ToolExecutor([begin_tool,
                               make_tool("update_draft", _update),
                               make_tool("read_working_draft", _read)],
                              default_timeout_seconds=10),
        projector=RuntimeEventProjector(store), limits=for_testing(),
        is_cancelled=lambda: False,
        allowed_tools=("begin_report_task", "update_draft", "read_working_draft"),
        task_policy=_SwitchingPolicy())
    ctx = KernelContext(rt=rt, run_id="r1", thread_id="t1")
    graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
    adapter.kernel = ctx
    asyncio.run(graph.ainvoke(
        initial_agent_state(user_input="生成攻略", deadline_seconds=600),
        {"configurable": {"thread_id": "ckpt:r1"}}, context=ctx))

    assert executed == [], "同批激活后编辑类调用不得到达 executor"
    assert len(reads) == 1, "白名单内的兄弟调用应照常执行(重算不是一律拒绝)"
    results = [event.payload for event in store.list_events("r1")
               if event.type is EventType.TOOL_RESULT]
    assert any("报告阶段工具面" in json.dumps(payload, ensure_ascii=False)
               for payload in results)


def test_same_batch_activation_with_empty_stage_whitelist_does_not_crash():
    """空阶段白名单 + 运行期不限制(None)时重算不得把 None 当空集(Typerror 回归)。

    _stage_allowed_tools 返回 None 表示「没有额外限制」,语义上绝不能按
    空集拒绝全部;未声明 allowed_tools 的任务策略(测试替身/未来实现)在
    同批激活后必须继续正常工作。
    """
    import asyncio

    from langgraph.checkpoint.memory import InMemorySaver

    from Agent.core.contracts import (
        EventType, InMemoryRuntimeEventStore, ToolDescriptor, for_testing,
    )
    from Agent.runtime import ModelResponse, RuntimeEventProjector, ToolExecutor
    from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
    from Agent.runtime.loop.agent_state import initial_agent_state
    from Agent.runtime.loop.support import LoopRuntimeContext
    from Agent.runtime.execution.task_policy import TaskContract
    from Agent.runtime.tooling.tools import AsyncTool
    from Agent.tests.contract._runtime_fakes import FakeModel, make_tool, tool_call

    executed: list[dict] = []
    policy_holder: dict = {}

    class _SwitchingPolicy:
        def current(self, **kwargs):
            if not policy_holder.get("active"):
                return None
            # 不声明 allowed_tools(空=无阶段限制)
            return TaskContract(
                key="report", token_budget=100_000, model_steps=10,
                tool_rounds=5, wall_seconds=600, reserve_tokens=1000,
                reserve_steps=1, reserve_seconds=10, output_tokens=1024,
                pending_instruction="")

    async def _begin(**kwargs):
        policy_holder["active"] = True
        return {"ok": True}

    async def _update(**kwargs):
        executed.append(kwargs)
        return {"ok": True}

    begin_tool = AsyncTool(
        descriptor=ToolDescriptor(
            name="begin_report_task", description="激活报告任务",
            input_schema={"type": "object"}, timeout_seconds=10,
            task_activation=True),
        func=_begin)
    model = FakeModel([
        ModelResponse(content="", tool_calls=[
            tool_call("c1", "begin_report_task"),
            tool_call("c2", "update_draft"),
        ], token_usage=1),
        ModelResponse(content="完成", done=True, token_usage=1),
    ])
    store = InMemoryRuntimeEventStore()
    rt = LoopRuntimeContext(
        model=model,
        executor=ToolExecutor([begin_tool, make_tool("update_draft", _update)],
                              default_timeout_seconds=10),
        projector=RuntimeEventProjector(store), limits=for_testing(),
        is_cancelled=lambda: False,
        allowed_tools=None,
        task_policy=_SwitchingPolicy())
    ctx = KernelContext(rt=rt, run_id="r1", thread_id="t1")
    graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
    adapter.kernel = ctx
    asyncio.run(graph.ainvoke(
        initial_agent_state(user_input="生成攻略", deadline_seconds=600),
        {"configurable": {"thread_id": "ckpt:r1"}}, context=ctx))

    assert len(executed) == 1, "无阶段限制时同批兄弟调用应照常执行，不得 TypeError"
    assert any(event.type is EventType.TOOL_RESULT
               for event in store.list_events("r1"))
