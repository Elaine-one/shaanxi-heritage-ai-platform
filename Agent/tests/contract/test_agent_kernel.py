# -*- coding: utf-8 -*-
"""T2A 执行内核契约（create_agent 图 + 中间件组的端到端语义）。

驱动方式：``build_agent_loop_graph`` 编译新图，``KernelContext`` 承载既有
``LoopRuntimeContext``（FakeModel/ToolExecutor/projector 全部复用既有测试
替身），``ainvoke(initial, config, context=ctx)`` 直接驱动。锁定：

1. 纯文本完成：content_parts/model_history/terminal_payload/计数与旧图一致；
2. 工具轮：批计划 → 委托执行 → 簿记结算（连败/签名/历史/计数）闭环；
3. ask 挂起/恢复：interrupt 载荷精确、resume 不重调提问步（P0 门 2）、
   交互事件只投影一次、答案进入下一模型步；
4. 迁移现场恢复：state 带交互载荷、无 live interrupt 时经普通 invoke +
   ctx.resume_answer 走同一条答案消费路径；
5. fail-closed：无交互现场的 ask_user、无批计划的工具调用、脱离槽位的
   适配器调用——全部 CHECKPOINT_FAILURE/VALIDATION_ERROR，绝不静默。

全部使用确定性 fake model/tool，绝不调用真实模型或外部服务。
"""

from __future__ import annotations

import asyncio

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from Agent.core.contracts import (
    ErrorCode,
    EventType,
    InMemoryRuntimeEventStore,
    for_testing,
)
from Agent.runtime import ModelResponse, RuntimeEventProjector, ToolExecutor
from Agent.runtime.errors import HarnessRuntimeError
from Agent.runtime.loop.agent_kernel import (
    AgentStepsMiddleware,
    AskInterceptMiddleware,
    KernelContext,
    ToolDelegateMiddleware,
    build_agent_loop_graph,
)
from Agent.runtime.loop.agent_state import initial_agent_state
from Agent.runtime.loop.agent_kernel.adapter import RuntimeModelChatAdapter

from _runtime_fakes import FakeModel, make_tool, tool_call


def _make_kernel(model, tools=None, *, run_id="r1", thread_id="t1",
                 resume_answer=None, checkpointer=None):
    store = InMemoryRuntimeEventStore()
    projector = RuntimeEventProjector(store)
    rt = _runtime(model, projector, tools or [])
    ctx = KernelContext(rt=rt, run_id=run_id, thread_id=thread_id,
                        resume_answer=resume_answer)
    saver = checkpointer or InMemorySaver()
    graph, adapter = build_agent_loop_graph(checkpointer=saver)
    adapter.kernel = ctx
    return graph, adapter, ctx, store


def _runtime(model, projector, tools):
    from Agent.runtime.loop.support import LoopRuntimeContext

    return LoopRuntimeContext(
        model=model, executor=ToolExecutor(tools, default_timeout_seconds=10),
        projector=projector, limits=for_testing(), is_cancelled=lambda: False,
    )


def _config(run_id="r1"):
    return {"configurable": {"thread_id": f"ckpt:{run_id}"}}


def _initial(user_input="帮我规划"):
    return initial_agent_state(user_input=user_input, deadline_seconds=600)


def _events(store, run_id="r1"):
    return [e.type for e in store.list_events(run_id)]


class TestPlanningBudgetAtModelCallBoundary:
    """预算档位分段验证（真机 2026-11-07 复核）。

    用受控模型桩在**模型调用边界**读取实际 budget：同一未完成规划会话的
    两种请求，预置规划档只在「上一 Run 预算收尾后的继续」生效；转问普通
    知识的 Run 走普通对话段——不能只验证辅助函数返回值或是否建稿。
    """

    @staticmethod
    def _run_state(state, model):
        from Agent.core.contracts import for_testing
        from Agent.runtime import RuntimeEventProjector, ToolExecutor
        from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
        from Agent.runtime.loop.support import LoopRuntimeContext

        store = InMemoryRuntimeEventStore()
        limits = for_testing().model_copy(update={"planning_token_budget": 819200})
        rt = LoopRuntimeContext(
            model=model, executor=ToolExecutor([], default_timeout_seconds=10),
            projector=RuntimeEventProjector(store), limits=limits,
            is_cancelled=lambda: False)
        ctx = KernelContext(rt=rt, run_id="r1", thread_id="t1")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        return asyncio.run(graph.ainvoke(state, _config(), context=ctx))

    def test_continue_after_budget_exhaustion_uses_planning_segment(self):
        seen = []
        model = FakeModel(
            [ModelResponse(content="继续落实", done=True, token_usage=4)],
            on_step=lambda request: seen.append(request.budget.remaining_tokens))
        final = self._run_state(initial_agent_state(
            user_input="继续", deadline_seconds=600, planning_active=True), model)
        assert final["planning_active"] is True
        assert seen == [819200]  # 规划段预算

    def test_knowledge_question_uses_ordinary_segment(self):
        seen = []
        model = FakeModel(
            [ModelResponse(content="影偶多用牛皮", done=True, token_usage=4)],
            on_step=lambda request: seen.append(request.budget.remaining_tokens))
        final = self._run_state(initial_agent_state(
            user_input="皮影戏的影偶一般用什么材料制作？",
            deadline_seconds=600), model)
        assert final["planning_active"] is False
        assert seen == [128000]  # 普通对话段预算（for_testing 默认）

    @pytest.mark.parametrize("planning", [False, True])
    def test_budget_exhausted_flag_reaches_state(self, planning):
        """预算收尾在 state 留 budget_exhausted 标记（恢复上下文来源）。

        标记随 RecoveryState 落库，下一次「继续」据此恢复规划段预算——
        这是「继续规划 vs 转问知识」区分的唯一数据源。
        """
        from Agent.core.contracts import for_testing
        from Agent.runtime.loop.support import LoopRuntimeContext

        model = FakeModel([
            ModelResponse(content="先看看", token_usage=4),
            ModelResponse(content="不应被调用", done=True, token_usage=2),
        ])
        store = InMemoryRuntimeEventStore()
        limits = for_testing().model_copy(update={"model_token_budget": 1, "planning_token_budget": 1})
        rt = LoopRuntimeContext(
            model=model, executor=ToolExecutor([], default_timeout_seconds=10),
            projector=RuntimeEventProjector(store), limits=limits,
            is_cancelled=lambda: False,
            planning_gap=(lambda: "已保存目前的安排，第 1–6 天还没有排好。") if planning else None)
        ctx = KernelContext(rt=rt, run_id="r1", thread_id="t1")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        final = asyncio.run(graph.ainvoke(
            initial_agent_state(user_input="继续", deadline_seconds=600, planning_active=planning),
            _config(), context=ctx))
        assert final["budget_exhausted"] is True
        assert final["content_parts"][-1].startswith("（系统：这次处理到执行上限")
        assert final.get("terminal_payload") == ({"business_outcome": "incomplete", "resume_kind": "planning_budget"} if planning else {})
        assert ("第 1–6 天还没有排好" in final["content_parts"][-1]) is planning


class TestTextOnlyRun:
    def test_done_produces_content_and_terminal(self):
        model = FakeModel([ModelResponse(content="已按西安安排", done=True, token_usage=4)])
        graph, adapter, ctx, store = _make_kernel(model)
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        assert final["content_parts"] == ["已按西安安排"]
        assert final["total_tokens"] == 4
        assert final["model_steps"] == 1
        assert final["terminal_payload"] == {}
        assert final["model_history"] == [{"kind": "assistant", "content": "已按西安安排"}]
        assert model.steps_taken == 1
        # DONE 由门面在 COMPLETED 时投影（T2A-3 接线）；内核层以正文投影收尾
        assert _events(store)[-1] is EventType.CONTENT_DELTA

    def test_plain_reply_then_done_counts_two_steps(self):
        model = FakeModel([
            ModelResponse(content="我先看看条件", token_usage=2),
            ModelResponse(content="完成", done=True, token_usage=3),
        ])
        graph, adapter, ctx, store = _make_kernel(model)
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        assert final["model_steps"] == 2
        assert final["total_tokens"] == 5
        # 「我先看看条件」是开头过程叙述：出口守卫整段丢弃，且不留空串
        # （真机 2026-10-31 用户反馈：正文里的"我先读取…"属于内部过程）。
        assert final["content_parts"] == ["完成"]
        kinds = [entry["kind"] for entry in final["model_history"]]
        assert kinds == ["assistant", "assistant"]


class TestToolRound:
    def test_tool_round_executes_and_settles(self):
        executed = []

        async def _weather(**kwargs):
            executed.append(kwargs)
            return {"city": "西安", "temp": 20}

        model = FakeModel([
            ModelResponse(content="", tool_calls=[tool_call("c1", "weather", city="西安")],
                          token_usage=2),
            ModelResponse(content="西安 20 度", done=True, token_usage=3),
        ])
        graph, adapter, ctx, store = _make_kernel(
            model, tools=[make_tool("weather", _weather)])
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        assert executed == [{"city": "西安"}]
        assert final["tool_rounds"] == 1
        assert final["model_steps"] == 2
        assert final["total_tokens"] == 5
        exchange = final["model_history"][0]
        assert exchange["kind"] == "tool_exchange"
        assert exchange["calls"][0]["tool_call_id"] == "c1"
        assert exchange["results"][0]["ok"] is True
        # 事件：TOOL_CALL/TOOL_RESULT 各一次 + 模型 usage + DONE
        types = _events(store)
        assert types.count(EventType.TOOL_CALL) == 1
        assert types.count(EventType.TOOL_RESULT) == 1

    def test_tool_failure_increments_streak_and_nudges_once(self):
        async def _boom(**kwargs):
            raise RuntimeError("服务不可用")

        seen_notes = []

        def _capture(req):
            # 捕获每步请求里的连败提示（临时注：进 ModelRequest 不进 state）
            seen_notes.append([
                entry.get("content") for entry in (req.model_history or ())
                if entry.get("kind") == "system_note" and "连续失败" in str(entry.get("content"))
            ])

        model = FakeModel([
            ModelResponse(content="", tool_calls=[tool_call("c1", "boom")], token_usage=1),
            ModelResponse(content="", tool_calls=[tool_call("c2", "boom")], token_usage=1),
            ModelResponse(content="", tool_calls=[tool_call("c3", "boom")], token_usage=1),
            ModelResponse(content="如实说明", done=True, token_usage=2),
        ], on_step=_capture)
        graph, adapter, ctx, store = _make_kernel(
            model, tools=[make_tool("boom", _boom)])
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        assert final["tool_failure_streaks"] == {"boom": 3}
        # 第 1/2/3 步无提示（streak 未达 3）；第 4 步恰好一条；之后不再注入
        assert seen_notes[0] == [] and seen_notes[1] == [] and seen_notes[2] == []
        assert len(seen_notes[3]) == 1
        assert final["tool_failure_nudged"] == ["boom"]

    def test_write_tool_failure_nudge_prefers_local_fix_over_full_resubmit(self):
        from dataclasses import replace

        async def _boom(**kwargs):
            raise RuntimeError("提案被拒")

        seen_notes = []

        def _capture(req):
            seen_notes.extend(
                entry.get("content") for entry in (req.model_history or ())
                if entry.get("kind") == "system_note"
                and "连续失败" in str(entry.get("content")))

        model = FakeModel([
            ModelResponse(content="", tool_calls=[tool_call(f"c{i}", "edit")], token_usage=1)
            for i in range(3)
        ] + [ModelResponse(content="按错误局部修正", done=True, token_usage=1)],
            on_step=_capture)
        tool = make_tool("edit", _boom)
        tool = replace(tool, descriptor=tool.descriptor.model_copy(
            update={"mutation_scope": "working_plan"}))
        graph, adapter, ctx, store = _make_kernel(model, tools=[tool])
        asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        assert len(seen_notes) == 1
        assert "不要改用其他写入工具" in seen_notes[0]
        assert "不要重发整份草稿" in seen_notes[0]
        assert "先提交能通过的部分" in seen_notes[0]


class TestAskSuspendResume:
    @pytest.mark.parametrize("skill, planning", [
        ("travel-planning", True), ("plan-revision", True), ("heritage-knowledge", False),
    ])
    def test_loaded_skill_selects_budget_without_claiming_delivery(self, skill, planning):
        from dataclasses import replace

        async def load(**kwargs):
            return {"name": skill, "tools": []}

        budgets = []
        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("skill", "load_skill")]),
            ModelResponse(content="先确认同行人数。", request_interaction=True,
                          interaction_prompt="几个人同行？", interaction_options=["2", "3"]),
        ], on_step=lambda request: budgets.append(request.budget.remaining_tokens))
        graph, adapter, ctx, store = _make_kernel(model, tools=[make_tool("load_skill", load)])
        limits = ctx.rt.limits.model_copy(update={"model_token_budget": 128000,
                                                  "planning_token_budget": 819200})
        ctx = KernelContext(rt=replace(ctx.rt, limits=limits),
                            run_id=ctx.run_id, thread_id=ctx.thread_id)
        adapter.kernel = ctx
        final = asyncio.run(graph.ainvoke(_initial("按刚才的想法接着聊"), _config(), context=ctx))
        assert final["planning_active"] is planning
        assert budgets[0] == 128000
        assert budgets[1] == (819200 if planning else 128000)
        assert not final.get("planning_delivery_requested")
        assert final.get("__interrupt__")

    @pytest.mark.parametrize("tool_name", ["start_planning", "update_draft"])
    def test_ready_planning_mutation_checks_saved_itinerary_before_finishing(self, tool_name):
        from dataclasses import replace

        async def start(**kwargs):
            return {"ready": True}

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("start", tool_name)]),
            ModelResponse(content="准备查询并排行程。", done=True),
            ModelResponse(content="已全部安排。", done=True),
        ])
        graph, adapter, ctx, store = _make_kernel(
            model, tools=[make_tool(tool_name, start)])
        ctx = KernelContext(rt=replace(ctx.rt, planning_gap=lambda: "这次还没有保存行程安排。"),
                            run_id=ctx.run_id, thread_id=ctx.thread_id)
        adapter.kernel = ctx
        final = asyncio.run(graph.ainvoke(_initial("12月19日想去看农民画"), _config(), context=ctx))
        assert final["planning_delivery_requested"] is True
        assert final["terminal_payload"] == {"business_outcome": "incomplete", "resume_kind": "planning_continue"}
        # 系统缺口只能追加、不能替换正文：模型原话保留，缺口在其后。
        visible = "".join(final["content_parts"])
        assert "已全部安排" in visible
        assert "这次还没有保存行程安排。" in visible
        assert visible.index("已全部安排") < visible.index("这次还没有保存行程安排。")

    @pytest.mark.parametrize("truncated_tool_call", [False, True])
    def test_provider_output_limit_stops_before_new_planning_actions(self, truncated_tool_call):
        from dataclasses import replace

        async def unexpected_edit(**kwargs):
            pytest.fail("截断响应仍触发了写入")

        calls = [tool_call("cutoff", "replace_itinerary_days")] if truncated_tool_call else []
        responses = [ModelResponse(content="新行程已经保存", tool_calls=calls,
                                   done=not calls, finish_reason="length", token_usage=8)]
        if not truncated_tool_call:
            responses.append(ModelResponse(content="续写部分。", done=True, token_usage=2))
        model = FakeModel(responses)
        graph, adapter, ctx, store = _make_kernel(model, tools=[
            make_tool("replace_itinerary_days", unexpected_edit),
        ])
        ctx = KernelContext(rt=replace(ctx.rt, planning_gap=lambda: None),
                            run_id=ctx.run_id, thread_id=ctx.thread_id)
        adapter.kernel = ctx
        initial = {**_initial(), "planning_delivery_requested": True}

        final = asyncio.run(graph.ainvoke(initial, _config(), context=ctx))
        assert EventType.TOOL_CALL not in _events(store)
        if truncated_tool_call:
            # 含未完整工具调用：不续写、不执行工具；已生成正文保留，
            # 截断说明追加其后，仍落未完成。
            assert final["terminal_payload"] == {"business_outcome": "incomplete", "resume_kind": "planning_continue"}
            assert final["content_parts"] == [
                "新行程已经保存", "\n\n回复达到长度上限，未能完整输出。"]
            assert final["total_tokens"] == 8
            assert not final.get("model_history")
        else:
            # 纯文本触顶：自动续写补完，期间不触发任何规划写入工具。
            assert final["terminal_payload"] == {"business_outcome": "complete"}
            visible = "".join(final["content_parts"])
            assert "新行程已经保存" in visible and "续写部分。" in visible
            assert final["total_tokens"] == 10

    def test_truncated_reply_auto_continues_and_preserves_both_parts(self):
        """长度触顶自动续写：首段保留并投影，模型从中断处继续写完。"""
        seen_histories: list[list[dict]] = []

        def capture(request):
            seen_histories.append(list(request.model_history or ()))

        model = FakeModel([
            ModelResponse(content="第一天：西安出发前往鄠邑，", done=True,
                          finish_reason="length", token_usage=4),
            ModelResponse(content="参观农民画博物馆，傍晚返回。", done=True, token_usage=4),
        ], on_step=capture)
        graph, _adapter, _ctx, _store = _make_kernel(model)
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=_ctx))
        assert model.steps_taken == 2
        # 精确锁定：非流式纯对话续写不双投影（正文恰由两段组成、不重复）。
        assert final["content_parts"] == [
            "第一天：西安出发前往鄠邑，", "参观农民画博物馆，傍晚返回。"]
        notes = [entry.get("content") for entry in seen_histories[1]
                 if entry.get("kind") == "system_note"]
        assert any("未写完" in str(note) for note in notes)
        # 续写历史含被截断原文（模型须先看见已写部分）。
        assistant_texts = [entry.get("content") for entry in seen_histories[1]
                           if entry.get("kind") == "assistant"]
        assert any("第一天：西安出发前往鄠邑" in str(text) for text in assistant_texts)

    def test_truncated_reply_exhausts_continuations_and_keeps_text(self):
        """续写 2 次仍触顶：已生成正文保留，截断说明追加其后并落未完成。"""
        frag = ["第一段内容。", "第二段内容。", "第三段内容。"]
        model = FakeModel([
            ModelResponse(content=text, done=True, finish_reason="length", token_usage=4)
            for text in frag
        ])
        graph, _adapter, _ctx, _store = _make_kernel(model)
        initial = {**_initial(), "planning_delivery_requested": True}
        final = asyncio.run(graph.ainvoke(initial, _config(), context=_ctx))
        assert model.steps_taken == 3
        assert final["terminal_payload"] == {"business_outcome": "incomplete", "resume_kind": "planning_continue"}
        visible = "".join(final["content_parts"])
        for text in frag:
            assert text in visible
        assert "可直接说继续" in visible
        assert final["length_continuations"] == 2
        # 每段恰出现一次（无双投影/重复拼接）。
        for text in frag:
            assert visible.count(text) == 1

    def test_truncated_streamed_reply_continues_without_duplication(self):
        """流式截断续写：两段正文各投影一次，不双发、不重复拼接。"""
        model = FakeModel([
            ModelResponse(content="流式第一段。", done=True, streamed=True,
                          finish_reason="length", token_usage=4),
            ModelResponse(content="流式第二段。", done=True, streamed=True, token_usage=4),
        ])
        graph, _adapter, ctx, _store = _make_kernel(model)
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        assert model.steps_taken == 2
        assert final["content_parts"] == ["流式第一段。", "流式第二段。"]

    def test_derived_output_limit_bounds(self):
        from Agent.runtime.loop.support import derived_output_limit

        assert derived_output_limit(0) == 4096
        assert derived_output_limit(-100) == 4096
        assert derived_output_limit(20000) == 5000
        assert derived_output_limit(100000) == 16384
        assert derived_output_limit(819200) == 16384

    def test_continue_predicate_unifies_all_limits(self):
        """统一续跑资格谓词：步数/工具轮/段预算/墙钟任一触限即不可续跑。"""
        from Agent.runtime.loop.agent_kernel.steps import (
            _can_continue_one_more_step, _nudge_used)
        from Agent.runtime.loop.agent_state import initial_agent_state as _init

        _graph, _adapter, ctx, _store = _make_kernel(FakeModel([]))
        rt = ctx.rt
        fresh = _init(user_input="x", deadline_seconds=600)
        assert _can_continue_one_more_step(
            rt, fresh, model_steps=0, total_tokens=0) is True
        # 步数触限
        at_step_limit = {**fresh, "model_step_limit": 2}
        assert _can_continue_one_more_step(
            rt, at_step_limit, model_steps=2, total_tokens=0) is False
        # 工具轮触限
        at_tool_limit = {**fresh, "tool_round_limit": 1, "tool_rounds": 1}
        assert _can_continue_one_more_step(
            rt, at_tool_limit, model_steps=0, total_tokens=0) is False
        # 段预算触限
        assert _can_continue_one_more_step(
            rt, fresh, model_steps=0, total_tokens=10 ** 9) is False
        # 续跑段与模型节点同口径：扣除 segment_token_base 后按段内已用判定
        resumed = {**fresh, "segment_token_base": 10 ** 9}
        assert _can_continue_one_more_step(
            rt, resumed, model_steps=0, total_tokens=10 ** 9 + 5) is True
        # 墙钟已过
        expired = _init(user_input="x", deadline_seconds=-1)
        assert _can_continue_one_more_step(
            rt, expired, model_steps=0, total_tokens=0) is False
        # 剩余墙钟不足收尾预留（测试 limits wall=300 → 预留 60s）不得再续跑：
        # 续跑会在模型调用中被 deadline 截断，丢失已保存成果与终答。
        near_deadline = _init(user_input="x", deadline_seconds=30)
        assert _can_continue_one_more_step(
            rt, near_deadline, model_steps=0, total_tokens=0) is False
        enough = _init(user_input="x", deadline_seconds=120)
        assert _can_continue_one_more_step(
            rt, enough, model_steps=0, total_tokens=0) is True
        # nudge 字段映射与状态位一致
        marked = {**fresh, "silent_done_nudged": True}
        assert _nudge_used(marked, "silent_done") is True
        assert _nudge_used(marked, "turn_claim") is False

    def test_terminal_decision_table(self):
        """终态裁决规则表：任务路径排除、截断/缺口/预算/声明四类口径锁定。"""
        from Agent.runtime.loop.agent_kernel.steps import _decide_terminal

        # 任务路径不归裁决器
        assert _decide_terminal(task_present=True, planning_delivery=True,
                                claim_active=False, gap="x", truncated=True) is None
        # 纯普通对话无上下文 → 空载荷（旧 helper 语义）
        assert _decide_terminal(planning_delivery=False, claim_active=False,
                                gap=None, truncated=True) == {}
        assert _decide_terminal(planning_delivery=False, claim_active=False,
                                gap=None, truncated=False) == {}
        # 规划交付：无缺口完成、有缺口/截断未完成且带续跑契约
        assert _decide_terminal(planning_delivery=True, claim_active=False,
                                gap=None, truncated=False) == {"business_outcome": "complete"}
        assert _decide_terminal(planning_delivery=True, claim_active=False,
                                gap="缺口", truncated=False) == {
            "business_outcome": "incomplete", "resume_kind": "planning_continue"}
        assert _decide_terminal(planning_delivery=True, claim_active=False,
                                gap=None, truncated=True) == {
            "business_outcome": "incomplete", "resume_kind": "planning_continue"}
        # 预算收尾契约优先标记
        assert _decide_terminal(planning_delivery=True, claim_active=False,
                                gap="缺口", truncated=False, budget_exhausted=True) == {
            "business_outcome": "incomplete", "resume_kind": "planning_budget"}
        # 声明激活：中断一律未完成；声明结论直接映射
        assert _decide_terminal(planning_delivery=False, claim_active=True,
                                gap=None, truncated=True) == {
            "business_outcome": "incomplete", "resume_kind": "planning_continue"}
        assert _decide_terminal(planning_delivery=False, claim_active=True,
                                gap=None, truncated=False, claim_kind="complete") == {
            "business_outcome": "complete"}
        assert _decide_terminal(planning_delivery=False, claim_active=True,
                                gap=None, truncated=False, claim_kind="incomplete") == {
            "business_outcome": "incomplete", "resume_kind": "planning_continue"}

    def test_progress_notes_warn_on_tool_frequency_across_varied_args(self):
        """变参高频兜底：同名工具累计超阈值提醒一次，标记后不重复提醒。"""
        from Agent.runtime.loop.support import _progress_notes

        state = {
            "tool_call_signatures": {
                "maps_search(keywords=甲)#aaa": 18,
                "maps_search(keywords=乙)#bbb": 15,
            },
            "tool_signature_record_ids": {},
            "no_progress_nudged": [],
            "no_progress_rounds": 0,
            "planning_active": False,
        }
        notes, nudged = _progress_notes(state, None)
        contents = [str(note.get("content") or "") for note in notes]
        assert any("maps_search 共 33 次" in text for text in contents)
        assert "freq:maps_search" in nudged
        state2 = {**state, "no_progress_nudged": nudged}
        notes2, _ = _progress_notes(state2, None)
        assert not any("共 33 次" in str(n.get("content") or "") for n in notes2)

    @pytest.mark.parametrize("repair", [False, True])
    def test_rejected_edit_cannot_claim_an_existing_itinerary_was_updated(self, repair):
        from dataclasses import replace

        writes = []

        async def edit(**kwargs):
            writes.append(len(writes) + 1)
            if len(writes) == 2:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_CONFLICT, message="行程版本已更新")
            return {"working_revision_id": f"rev-{len(writes)}"}

        responses = [
            ModelResponse(tool_calls=[tool_call("save", "replace_itinerary_days")], token_usage=1),
            ModelResponse(tool_calls=[tool_call("conflict", "replace_itinerary_days")], token_usage=1),
            ModelResponse(content="改稿已全部保存。", done=True, streamed=True, token_usage=1),
        ]
        if repair:
            responses += [
                ModelResponse(tool_calls=[tool_call("repair", "replace_itinerary_days")], token_usage=1),
                ModelResponse(content="已重新保存。", done=True, token_usage=1),
            ]
        else:
            responses.append(ModelResponse(content="改稿已全部保存。", done=True, token_usage=1))
        graph, adapter, ctx, store = _make_kernel(
            FakeModel(responses), tools=[make_tool("replace_itinerary_days", edit)])
        ctx = KernelContext(rt=replace(ctx.rt, planning_gap=lambda: None),
                            run_id=ctx.run_id, thread_id=ctx.thread_id)
        adapter.kernel = ctx

        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        visible = "".join(event.payload.get("text", "") for event in store.list_events("r1")
                          if event.type is EventType.CONTENT_DELTA)
        assert final["terminal_payload"]["business_outcome"] == ("complete" if repair else "incomplete")
        # 未修复：模型原话保留在前，失败缺口追加在后（不替换、不静默）；
        # 已修复：中间终答被补稿提示消费，最终只剩修复后的确认。
        assert visible == ("已重新保存。" if repair
                           else "改稿已全部保存。\n\n本轮最后一次行程修改未保存。")

    def test_first_rejected_edit_keeps_planning_budget_for_argument_repair(self):
        from dataclasses import replace

        budgets = []

        async def edit(**kwargs):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="缺少活动编号")

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("edit", "replace_itinerary_days")], token_usage=1),
            ModelResponse(content="无法保存，活动编号缺失。", done=True, token_usage=1),
            ModelResponse(content="无法保存，活动编号缺失。", done=True, token_usage=1),
        ], on_step=lambda request: budgets.append(request.budget.remaining_tokens))
        graph, adapter, ctx, store = _make_kernel(model, tools=[make_tool("replace_itinerary_days", edit)])
        ctx = KernelContext(rt=replace(ctx.rt, limits=ctx.rt.limits.model_copy(
            update={"planning_token_budget": 819200}), planning_gap=lambda: None),
            run_id=ctx.run_id, thread_id=ctx.thread_id)
        adapter.kernel = ctx
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        assert budgets[:2] == [128000, 819199]
        assert final["planning_active"] is True
        assert final.get("no_progress_rounds") == 1
        assert final["terminal_payload"] == {"business_outcome": "incomplete", "resume_kind": "planning_continue"}

    @pytest.mark.parametrize("repair", [False, True])
    def test_saved_trip_then_changed_requirements_rechecks_before_final_reply(self, repair):
        from dataclasses import replace

        owner = {"stale": False, "writes": 0}

        async def edit(**kwargs):
            owner["stale"] = False
            owner["writes"] += 1
            return {"working_revision_id": f"rev-{owner['writes']}"}

        responses = [
            ModelResponse(tool_calls=[tool_call("save", "replace_itinerary_days")], token_usage=1),
            ModelResponse(request_interaction=True, interaction_prompt="预算？",
                          interaction_options=["3000–6000 元"], token_usage=1),
            ModelResponse(content="可以点击生成攻略了。", done=True, streamed=True, token_usage=1),
            *([ModelResponse(tool_calls=[tool_call("recheck", "replace_itinerary_days")], token_usage=1),
               ModelResponse(content="已按最新预算核对并保存。", done=True, token_usage=1)] if repair else
              [ModelResponse(content="旧行程可以直接生成。", done=True, streamed=True, token_usage=1)]),
        ]
        model = FakeModel(responses)
        graph, adapter, ctx, store = _make_kernel(model, tools=[make_tool("replace_itinerary_days", edit)])
        runtime = replace(ctx.rt, planning_gap=lambda: "之前的行程还在，按最新条件的调整还没有完成。"
                          if owner["stale"] else None)
        ctx = KernelContext(rt=runtime, run_id=ctx.run_id, thread_id=ctx.thread_id)
        adapter.kernel = ctx
        first = asyncio.run(graph.ainvoke(_initial("想去玩，你觉得怎么样"), _config(), context=ctx))
        assert first["planning_delivery_requested"] is True
        assert first.get("__interrupt__")
        owner["stale"] = True  # 模拟答案落库后需求版本更新
        resumed = KernelContext(rt=runtime, run_id=ctx.run_id, thread_id=ctx.thread_id,
                                resume_answer="3000–6000 元")
        adapter.kernel = resumed
        final = asyncio.run(graph.ainvoke(Command(resume="3000–6000 元"), _config(), context=resumed))
        visible = "".join(e.payload.get("text", "") for e in store.list_events("r1")
                          if e.type is EventType.CONTENT_DELTA)
        assert "可以点击生成攻略" not in visible
        if repair:
            assert "旧行程可以直接生成" not in visible
        else:
            # 未按最新条件调整：旧结论原话保留，过期缺口紧随其后更正。
            assert "旧行程可以直接生成" in visible
            assert (visible.index("旧行程可以直接生成")
                    < visible.index("按最新条件的调整还没有完成"))
        assert final["terminal_payload"] == (
            {"business_outcome": "complete"} if repair
            else {"business_outcome": "incomplete", "resume_kind": "planning_continue"})
        assert owner["writes"] == (2 if repair else 1)
        if repair:
            assert "已按最新预算核对并保存" in visible
        else:
            assert "按最新条件的调整还没有完成" in visible

    def test_suspend_resume_without_recalling_ask_step(self):
        seen_inputs = []
        model = FakeModel([
            ModelResponse(content="想确认一下", request_interaction=True,
                          interaction_prompt="玩几天？",
                          interaction_options=["3", "5"], token_usage=3),
            ModelResponse(content="按三天安排", done=True, token_usage=4),
        ], on_step=lambda req: seen_inputs.append(req.user_input))
        graph, adapter, ctx, store = _make_kernel(model)
        first = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        # 挂起：interrupt 载荷是我们的事件字段；交互事件已投影一次
        assert first.get("__interrupt__")
        payload = first["__interrupt__"][0].value
        assert payload["prompt"] == "玩几天？"
        assert payload["options"] == ["3", "5"]
        assert payload["interaction_id"]
        assert _events(store).count(EventType.INTERACTION_REQUEST) == 1
        assert model.steps_taken == 1

        # resume：新 ctx 携带答案；提问步不重跑
        ctx2 = KernelContext(rt=ctx.rt, run_id=ctx.run_id, thread_id=ctx.thread_id,
                             resume_answer="3")
        adapter.kernel = ctx2
        second = asyncio.run(graph.ainvoke(Command(resume="3"), _config(), context=ctx2))
        assert not second.get("__interrupt__")
        assert second["content_parts"] == ["想确认一下", "按三天安排"]
        assert model.steps_taken == 2
        assert seen_inputs == ["帮我规划", "3"]
        assert second["interaction_history"] == [{"prompt": "玩几天？", "answer": "3"}]
        assert second["interaction"] is None
        # 答案以 ToolMessage 回填（LC 配对）
        tool_messages = [m for m in second["messages"] if getattr(m, "tool_call_id", None)]
        assert any(m.content == "3" for m in tool_messages)
        assert _events(store).count(EventType.INTERACTION_REQUEST) == 1

    def test_resume_without_answer_fails_closed(self):
        model = FakeModel([
            ModelResponse(request_interaction=True, interaction_prompt="确认？"),
        ])
        graph, adapter, ctx, store = _make_kernel(model)
        asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        # 门面缺答案（ctx.resume_answer=None）→ before_model fail-closed
        ctx2 = KernelContext(rt=ctx.rt, run_id=ctx.run_id, thread_id=ctx.thread_id)
        adapter.kernel = ctx2
        with pytest.raises(HarnessRuntimeError) as exc_info:
            asyncio.run(graph.ainvoke(Command(resume="x"), _config(), context=ctx2))
        assert exc_info.value.code is ErrorCode.CHECKPOINT_FAILURE

    def test_resume_after_long_pause_passes_archive_deadline_check(self):
        """挂起超过墙钟的 Ask 恢复不得被旧 deadline 拦在归档预同步（真机 2026-11-07）。

        预同步发生在答案消费（deadline 延长）**之前**，此前用未延长的
        deadline 检查——挂起时长超过 wall_clock 的恢复必然报"执行归档
        提交时已超过本轮时限"，延长逻辑根本没机会执行。修复后预同步用
        ``_extend_deadline_over_pause``：把挂起时长加回再检查。
        """
        from Agent.core.contracts import utc_now

        class _Head:
            count = 0

        class _Archive:
            def sync(self, **kwargs):
                return _Head()

        model = FakeModel([
            ModelResponse(request_interaction=True, interaction_prompt="确认？"),
            ModelResponse(content="已按答案落实", done=True, token_usage=4),
        ])
        graph, adapter, ctx, store = _make_kernel(model)
        # LoopRuntimeContext 是 frozen dataclass：装配桩用 object.__setattr__
        object.__setattr__(ctx.rt, "execution_archive", _Archive())
        first = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        assert first.get("__interrupt__")
        # 模拟真实长挂起：挂起 60 分钟、deadline 已过期 30 分钟——
        # 扣除挂起时长后 deadline = 过期点 + 60min ≈ now+30min，应放行
        from datetime import timedelta
        asyncio.run(graph.aupdate_state(_config(), {
            "deadline": (utc_now() - timedelta(minutes=30)).isoformat(),
            "suspended_at": (utc_now() - timedelta(minutes=60)).isoformat(),
            "execution_archive_version": 1}))
        ctx2 = KernelContext(rt=ctx.rt, run_id=ctx.run_id, thread_id=ctx.thread_id,
                             resume_answer="确认")
        adapter.kernel = ctx2
        second = asyncio.run(graph.ainvoke(Command(resume="确认"), _config(), context=ctx2))
        assert second["content_parts"][-1] == "已按答案落实"
        assert second["suspended_at"] is None

    def test_resume_note_stays_light_for_non_planning_ask(self):
        """咨询类 Ask 恢复只保留防重复研究一句（不引导建稿/改稿）。

        Ask 也用于咨询、报告澄清——挂起前没有规划活动时，恢复注记不得把
        对话引导成 read_working_draft/start_planning（真机 2026-11-07 复核）。
        """
        model = FakeModel([
            ModelResponse(content="想先确认方向", request_interaction=True,
                          interaction_prompt="想了解哪方面？",
                          interaction_options=["历史", "技艺"]),
            ModelResponse(content="按你的选择介绍", done=True, token_usage=4),
        ])
        graph, adapter, ctx, store = _make_kernel(model)
        asyncio.run(graph.ainvoke(_initial("讲讲皮影"), _config(), context=ctx))
        ctx2 = KernelContext(rt=ctx.rt, run_id=ctx.run_id, thread_id=ctx.thread_id,
                             resume_answer="历史")
        adapter.kernel = ctx2
        final = asyncio.run(graph.ainvoke(Command(resume="历史"), _config(), context=ctx2))
        notes = [entry for entry in final["model_history"]
                 if entry.get("kind") == "system_note"]
        assert len(notes) == 1
        assert "start_planning" not in notes[0]["content"]
        assert "read_working_draft" not in notes[0]["content"]
        assert "read_thread_research" in notes[0]["content"]

    def test_resume_note_guides_planning_when_active(self):
        """规划中 Ask 恢复注入完整引导（读稿或建稿）。"""
        async def start_planning(**kwargs):
            return {"ok": True}

        model = FakeModel([
            ModelResponse(content="先建规划", tool_calls=[
                tool_call("p1", "start_planning", days=2)]),
            ModelResponse(content="想先确认条件", request_interaction=True,
                          interaction_prompt="从哪出发？",
                          interaction_options=["西安市", "宝鸡市"]),
            ModelResponse(content="按条件排稿", done=True, token_usage=4),
        ])
        graph, adapter, ctx, store = _make_kernel(
            model, tools=[make_tool("start_planning", start_planning)])
        asyncio.run(graph.ainvoke(_initial("安排两天行程"), _config(), context=ctx))
        ctx2 = KernelContext(rt=ctx.rt, run_id=ctx.run_id, thread_id=ctx.thread_id,
                             resume_answer="西安市")
        adapter.kernel = ctx2
        final = asyncio.run(graph.ainvoke(Command(resume="西安市"), _config(), context=ctx2))
        notes = [entry for entry in final["model_history"]
                 if entry.get("kind") == "system_note"]
        assert len(notes) == 1
        assert "start_planning" in notes[0]["content"]
        assert "read_working_draft" in notes[0]["content"]

    def test_migrated_site_resumes_via_plain_invoke(self):
        """迁移现场：state 带交互载荷、无 live interrupt；普通 invoke +
        ctx.resume_answer 走同一答案消费路径（不经过 Command(resume)）。"""
        seen_inputs = []
        model = FakeModel([
            ModelResponse(content="按三天安排", done=True, token_usage=4),
        ], on_step=lambda req: seen_inputs.append(req.user_input))
        graph, adapter, ctx, store = _make_kernel(model)
        seed = _initial()
        seed["interaction"] = {
            "interaction_id": "i-mig", "run_id": "r1", "thread_id": "t1",
            "type": "clarification", "prompt": "玩几天？", "options": ["3", "5"],
            "created_at": "2026-10-30T00:00:00+00:00", "expiry_at": None,
            "multi_select": False, "allow_free_text": True, "field": "",
        }
        seed["suspended_at"] = "2026-10-30T00:00:00+00:00"
        seed["pending_interaction_content"] = "想确认一下"
        seed["interaction_count"] = 1
        seed["deadline"] = "2026-10-30T00:10:00+00:00"
        # 迁移器同款落位：aupdate_state 写入现场（不触发执行），再以
        # ainvoke(None) 继续（无 live interrupt 的迁移现场恢复形态）。
        # 注意：adapter.kernel 与 invoke 的 context 必须指向同一 ctx
        # （门面单点保证；见 build_agent_loop_graph docstring）。
        asyncio.run(graph.aupdate_state(_config(), seed))
        ctx_mig = KernelContext(rt=ctx.rt, run_id="r1", thread_id="t1",
                                resume_answer="3 天")
        adapter.kernel = ctx_mig
        final = asyncio.run(graph.ainvoke(None, _config(), context=ctx_mig))
        assert final["content_parts"] == ["按三天安排"]
        assert seen_inputs == ["3 天"]
        assert final["interaction_history"] == [{"prompt": "玩几天？", "answer": "3 天"}]
        assert final["interaction"] is None
        assert final["suspended_at"] is None
        # 墙钟顺延：deadline 在原值之后（挂起时长被扣除）
        assert final["deadline"] > seed["deadline"]


class TestFailClosed:
    def test_ask_user_without_interaction_site_fails(self):
        """P0 条件 4：**合成** ask_user 调用缺交互现场 = 内核装配错误 → fail-closed。

        （模型**自主**调用的 ask_user 不走此路：provider 未识别为合法交互时
        以可修正工具错误返回，见 ``TestDirectAskUserIsCorrectable``——
        真机 2026-10-31 教训：模型想一次问 4 题、参数不合规，整 Run 失败
        对用户不可接受。）
        """
        class AskOnlyModel(FakeModel):
            async def step(self, request):
                # 合成形态的 id 前缀（adapter 生成 ask_user_<hex>）
                from Agent.runtime.model import ToolCallRequest as TCR

                return ModelResponse(content="", tool_calls=[
                    TCR(tool_call_id="ask_user_deadbeef", name="ask_user",
                        arguments={})])

        model = AskOnlyModel([])
        graph, adapter, ctx, store = _make_kernel(model)
        with pytest.raises(HarnessRuntimeError) as exc_info:
            asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        assert exc_info.value.code is ErrorCode.CHECKPOINT_FAILURE

    def test_tool_call_without_batch_plan_fails(self):
        """委托中间件的 fail-closed：无批计划的调用（重放错位/装配错误）
        单元级驱动验证——绝不直接执行。"""
        from types import SimpleNamespace

        model = FakeModel([ModelResponse(content="ok", done=True)])
        graph, adapter, ctx, store = _make_kernel(model)
        delegate = ToolDelegateMiddleware()
        request = SimpleNamespace(
            tool_call={"name": "weather", "args": {}, "id": "c1"},
            state={"messages": []},
            runtime=SimpleNamespace(context=ctx),
        )
        async def _never(request):
            raise AssertionError("handler 不应被调用")
        with pytest.raises(HarnessRuntimeError) as exc_info:
            asyncio.run(delegate.awrap_tool_call(request, _never))
        assert exc_info.value.code is ErrorCode.VALIDATION_ERROR

    def test_adapter_without_kernel_request_fails(self):
        model = FakeModel([ModelResponse(content="ok", done=True)])
        graph, adapter, ctx, store = _make_kernel(model)
        # 脱离 wrap_model_call 槽位直接调用适配器（kernel=None）→ fail-closed
        adapter.kernel = None
        import langchain_core.messages as lc_messages

        with pytest.raises(HarnessRuntimeError):
            asyncio.run(adapter._agenerate([lc_messages.HumanMessage(content="hi")]))


class TestEventProjection:
    def test_streamed_content_not_re_emitted(self):
        """流式内容：sink 已发增量时 after_model 不重发整段。"""
        from Agent.runtime.loop.support import LoopRuntimeContext

        store = InMemoryRuntimeEventStore()
        projector = RuntimeEventProjector(store)

        class StreamingModel(FakeModel):
            async def step(self, request):
                response = await super().step(request)
                if request.stream_sink is not None and response.content:
                    request.stream_sink(response.content)
                return ModelResponse(content=response.content, done=True,
                                     token_usage=response.token_usage,
                                     streamed=True)

        rt = LoopRuntimeContext(
            model=StreamingModel([ModelResponse(content="流式正文", done=True, token_usage=2)]),
            executor=ToolExecutor([], default_timeout_seconds=10),
            projector=projector, limits=for_testing(), is_cancelled=lambda: False)
        ctx = KernelContext(rt=rt, run_id="r1", thread_id="t1")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        deltas = [e for e in store.list_events("r1") if e.type is EventType.CONTENT_DELTA]
        texts = "".join(str(e.payload.get("text") or "") for e in deltas)
        assert texts == "流式正文"  # 只有流式增量，无整段重发
        assert final["content_parts"] == ["流式正文"]


class TestDirectAskUserIsCorrectable:
    """真机 2026-10-31：模型**自主**调用 ask_user（provider 未识别为合法交互）
    时不得让整个 Run 失败——以工具错误返回让模型修正参数。

    合成调用（adapter 生成 id 前缀 ``ask_user_``）缺现场才是内核装配错误。
    """

    @staticmethod
    def _run(*, call_id: str, arguments: dict, run_id: str):
        from langgraph.checkpoint.memory import InMemorySaver

        from Agent.core.contracts import InMemoryRuntimeEventStore, for_testing
        from Agent.runtime import ModelResponse, RuntimeEventProjector, ToolExecutor
        from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
        from Agent.runtime.loop.agent_state import initial_agent_state
        from Agent.runtime.loop.support import LoopRuntimeContext
        from Agent.runtime.model import ToolCallRequest as TCR
        from _runtime_fakes import FakeModel

        class AskThenDone(FakeModel):
            async def step(self, request):
                if not request.pending_tool_results:
                    return ModelResponse(content="", tool_calls=[
                        TCR(tool_call_id=call_id, name="ask_user",
                            arguments=dict(arguments))])
                return ModelResponse(content="好的", done=True, token_usage=1)

        rt = LoopRuntimeContext(
            model=AskThenDone([]), executor=ToolExecutor([], default_timeout_seconds=10),
            projector=RuntimeEventProjector(InMemoryRuntimeEventStore()),
            limits=for_testing(), is_cancelled=lambda: False)
        ctx = KernelContext(rt=rt, run_id=run_id, thread_id="t-ask-direct")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        return asyncio.run(graph.ainvoke(
            initial_agent_state(user_input="x", deadline_seconds=300),
            {"configurable": {"thread_id": f"ckpt:{run_id}"}},
            context=ctx, durability="sync"))

    def test_model_initiated_ask_user_returns_correctable_error(self):
        """模型直调（call_ 前缀、无 interaction 现场）→ 工具错误，Run 继续。"""
        final = self._run(
            call_id="call_00_direct",
            arguments={"questions": [{"prompt": "缺 id"}]},
            run_id="r-ask-direct")
        assert final["content_parts"][-1] == "好的"
        tool_messages = [m for m in final["messages"]
                         if type(m).__name__ == "ToolMessage"]
        assert tool_messages, "模型直调 ask_user 必须收到工具错误结果"
        content = str(tool_messages[-1].content)
        assert "参数未通过校验" in content and "questions" in content

    def test_synthetic_ask_user_without_site_still_fails_closed(self):
        """合成调用（ask_user_ 前缀）缺现场 = 真装配错误 → CHECKPOINT_FAILURE。"""
        import pytest as _pytest

        from Agent.runtime.errors import HarnessRuntimeError

        with _pytest.raises(HarnessRuntimeError) as exc:
            self._run(call_id="ask_user_abc123", arguments={"prompt": "x"},
                      run_id="r-ask-synth")
        assert "内核装配错误" in exc.value.error.message


_NO_CLAIM_PROVIDER = object()
_CLAIM_BASELINE = {"exists": True, "revision_id": "rev-1",
                   "requirements_version": 1, "payload_digest": "digest-1"}


def _claim(mode, **kwargs):
    from Agent.runtime.model import TurnClaim

    return TurnClaim(mode, **kwargs)


def _claim_snapshot(revision="rev-1", version=1, digest="digest-1", gap=None):
    return {"revision_id": revision, "requirements_version": version,
            "payload_digest": digest, "gap": gap}


def _claim_kernel(model, tools=(), *, snapshot=_NO_CLAIM_PROVIDER, planning_gap=None):
    from Agent.runtime.loop.support import LoopRuntimeContext

    provider = None
    if snapshot is not _NO_CLAIM_PROVIDER:
        provider = snapshot if callable(snapshot) else (lambda: snapshot)
    store = InMemoryRuntimeEventStore()
    rt = LoopRuntimeContext(
        model=model, executor=ToolExecutor(list(tools), default_timeout_seconds=10),
        projector=RuntimeEventProjector(store), limits=for_testing(),
        is_cancelled=lambda: False,
        planning_claim_snapshot=provider,
        planning_gap=planning_gap,
    )
    ctx = KernelContext(rt=rt, run_id="r1", thread_id="t1")
    graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
    adapter.kernel = ctx
    return graph, adapter, ctx, store


def _claim_state(*, baseline=None, active=True, **overrides):
    state = initial_agent_state(
        user_input="帮我改行程", deadline_seconds=600,
        planning_claim_baseline=(dict(_CLAIM_BASELINE) if baseline is None else baseline),
        planning_claim_active=active)
    state.update(overrides)
    return state


class TestTurnClaimProtocol:
    """终答声明协议：声明解释本轮，状态由本 Run 回执与 owner 快照裁决。"""

    def test_plain_final_answer_is_nudged_then_ends_incomplete(self):
        model = FakeModel([
            ModelResponse(content="第二天已经改好并保存。", done=True, token_usage=1),
            ModelResponse(content="第二天已经改好并保存。", done=True, token_usage=1),
        ])
        graph, _adapter, ctx, _store = _claim_kernel(
            model, snapshot=_claim_snapshot())
        final = asyncio.run(graph.ainvoke(
            _claim_state(planning_delivery_requested=True), _config(), context=ctx))
        assert final["terminal_payload"] == {"business_outcome": "incomplete", "resume_kind": "planning_continue"}
        assert model.steps_taken == 2
        visible = "".join(final["content_parts"])
        # 声明核对失败不能抹掉模型已经给出的可读回答；系统事实摘要追加，
        # 而不是替换正文。
        assert "第二天已经改好并保存" in visible
        assert "本轮没有成功保存的行程修改" in visible

    def test_weak_context_plain_answer_completes_without_claim(self):
        """有工作稿但本轮无交付义务：普通咨询不被强制声明，照原语义完成。"""
        model = FakeModel([
            ModelResponse(content="皮影的影偶多用牛皮制作。", done=True,
                          token_usage=1),
        ])
        graph, _adapter, ctx, _store = _claim_kernel(
            model, snapshot=_claim_snapshot())
        final = asyncio.run(graph.ainvoke(_claim_state(), _config(), context=ctx))
        assert final["terminal_payload"] == {"business_outcome": "complete"}
        assert model.steps_taken == 1
        assert "皮影的影偶多用牛皮制作" in "".join(final["content_parts"])

    def test_claim_nudge_is_not_consumed_by_delivery_nudge(self):
        """覆盖缺口已用掉自己的提示，不能吞掉终答声明提示。"""
        model = FakeModel([
            ModelResponse(content="先说明一下。", done=True, token_usage=1),
            ModelResponse(content="第二天已保存。", done=True,
                          turn_claim=_claim("changed", revision_id="rev-2"),
                          token_usage=1),
        ])
        graph, _adapter, ctx, _store = _claim_kernel(
            model, snapshot=_claim_snapshot(revision="rev-2", digest="digest-2"))
        final = asyncio.run(graph.ainvoke(_claim_state(
            planning_delivery_requested=True,
            planning_delivery_nudged=True,
            turn_claim_receipts={
                "write": {"revision_id": "rev-2", "requirements_version": 1},
                "write_status": "ok",
            }), _config(), context=ctx))
        assert model.steps_taken == 2
        assert final["terminal_payload"] == {"business_outcome": "complete"}

    def test_final_answer_preserved_when_coverage_gap_persists(self):
        """覆盖缺口提示（已消耗一次补稿提示后仍存在）只能追加在模型终答之后：
        模型正文保留、缺口随后、业务态 incomplete。真实样本：保存的参观
        落在午间闭馆空档，服务端缺口为 opening_hours_conflict 文案。"""
        conflict = ("第 1 天「参观博物馆」2026-12-15（周二）该地点开放时段为 "
                    "09:00–12:00、15:00–18:00，当前安排不在开放时段内，请调整到开放时段内")
        model = FakeModel([
            ModelResponse(content="行程已保存。", done=True,
                          turn_claim=_claim("changed", revision_id="rev-2"),
                          token_usage=1),
            ModelResponse(content="行程已保存。", done=True,
                          turn_claim=_claim("changed", revision_id="rev-2"),
                          token_usage=1),
        ])
        graph, _adapter, ctx, _store = _claim_kernel(
            model, snapshot=_claim_snapshot(revision="rev-2", digest="digest-2", gap=conflict),
            planning_gap=lambda: conflict)
        final = asyncio.run(graph.ainvoke(_claim_state(
            planning_delivery_requested=True,
            turn_claim_receipts={
                "write": {"revision_id": "rev-2", "requirements_version": 1},
                "write_status": "ok",
            }), _config(), context=ctx))
        assert model.steps_taken == 2
        assert final["terminal_payload"] == {"business_outcome": "incomplete", "resume_kind": "planning_continue"}
        visible = "".join(final["content_parts"])
        assert "行程已保存。" in visible
        assert conflict in visible
        assert visible.index("行程已保存。") < visible.index(conflict)

    def test_invalid_claim_gets_specific_nudge_then_can_complete(self):
        """内核必须区分“没有声明”与“声明了但非法”，并给出可纠正提示。"""
        seen_histories: list[list[dict]] = []

        def capture(request):
            seen_histories.append(list(request.model_history or ()))

        model = FakeModel([
            ModelResponse(content="本轮先回答到这里。", done=True,
                          turn_claim_issue="invalid_arguments", token_usage=1),
            ModelResponse(content="第二天已保存。", done=True,
                          turn_claim=_claim("changed", revision_id="rev-2"),
                          token_usage=1),
        ], on_step=capture)
        graph, _adapter, ctx, _store = _claim_kernel(
            model, snapshot=_claim_snapshot(revision="rev-2", digest="digest-2"))
        final = asyncio.run(graph.ainvoke(_claim_state(
            planning_delivery_requested=True,
            turn_claim_receipts={
                "write": {"revision_id": "rev-2", "requirements_version": 1},
                "write_status": "ok",
            }), _config(), context=ctx))
        assert model.steps_taken == 2
        notes = [entry.get("content") for entry in seen_histories[1]
                 if entry.get("kind") == "system_note"]
        assert any("参数不合法" in str(note) for note in notes)
        assert final["terminal_payload"] == {"business_outcome": "complete"}

    def test_saved_write_without_valid_claim_uses_plain_saved_summary(self):
        """已有本 Run 保存回执但声明未核对成功：用户可见摘要只说已保存，不泄露内部协议词。"""
        model = FakeModel([
            ModelResponse(content="先说明一下。", done=True,
                          turn_claim_issue="invalid_arguments", token_usage=1),
            ModelResponse(content="第二天已保存更新。", done=True, token_usage=1),
        ])
        graph, _adapter, ctx, _store = _claim_kernel(
            model, snapshot=_claim_snapshot(revision="rev-2", digest="digest-2"))
        final = asyncio.run(graph.ainvoke(_claim_state(
            planning_delivery_requested=True,
            turn_claim_receipts={
                "write": {"revision_id": "rev-2", "requirements_version": 1},
                "write_status": "ok",
            }), _config(), context=ctx))
        visible = "".join(final["content_parts"])
        assert "第二天已保存更新。" in visible
        assert "本轮行程修改已保存。" in visible
        assert "声明" not in visible and "模型" not in visible
        assert "没有成功保存的行程修改" not in visible

    def test_weak_context_invalid_claim_does_not_force_incomplete(self):
        """弱上下文没有交付义务：非法声明不把普通咨询升级为未完成。"""
        model = FakeModel([
            ModelResponse(content="皮影的影偶多用牛皮制作。", done=True,
                          turn_claim_issue="invalid_arguments", token_usage=1),
        ])
        graph, _adapter, ctx, _store = _claim_kernel(
            model, snapshot=_claim_snapshot())
        final = asyncio.run(graph.ainvoke(_claim_state(), _config(), context=ctx))
        assert model.steps_taken == 1
        assert final["terminal_payload"] == {"business_outcome": "complete"}
        assert "皮影的影偶多用牛皮制作" in "".join(final["content_parts"])

    def test_mixed_claim_feedback_reaches_next_model_step(self):
        """声明与普通工具同轮被移出后，下一模型步必须看到纠正注。"""
        seen_histories: list[list[dict]] = []

        async def read(**_kwargs):
            return {"working_revision_id": "rev-1", "requirements_version": 1}

        def capture(request):
            seen_histories.append(list(request.model_history or ()))

        model = FakeModel([
            ModelResponse(content="先核对当前行程。",
                          tool_calls=[tool_call("read", "read_working_draft")],
                          token_usage=1, turn_claim_issue="mixed_with_tools"),
            ModelResponse(content="当前行程已经满足要求。", done=True,
                          turn_claim=_claim("answer_only"), token_usage=1),
        ], on_step=capture)
        graph, _adapter, ctx, _store = _claim_kernel(
            model, tools=[make_tool("read_working_draft", read)],
            snapshot=_claim_snapshot())
        final = asyncio.run(graph.ainvoke(_claim_state(), _config(), context=ctx))
        notes = [entry.get("content") for entry in seen_histories[1]
                 if entry.get("kind") == "system_note"]
        assert any("与普通工具同轮提交" in str(note) for note in notes)
        assert final["terminal_payload"] == {"business_outcome": "complete"}

    def test_zero_tool_call_changed_is_not_credited(self):
        """完整旧稿 + 零工具调用 + 伪 changed：没有本 Run 回执，不能完成。"""
        model = FakeModel([
            ModelResponse(content="第二天已经改好并保存。", done=True,
                          turn_claim=_claim("changed", revision_id="rev-2"),
                          token_usage=1),
        ])
        graph, _adapter, ctx, _store = _claim_kernel(
            model, snapshot=_claim_snapshot(revision="rev-2", digest="digest-2"))
        final = asyncio.run(graph.ainvoke(_claim_state(), _config(), context=ctx))
        assert final["terminal_payload"] == {"business_outcome": "incomplete", "resume_kind": "planning_continue"}
        visible = "".join(final["content_parts"])
        assert "没有成功保存的记录" in visible
        assert "第二天已经改好并保存" in visible

    def test_changed_with_matching_run_receipt_completes(self):
        async def edit(**_kwargs):
            return {"working_revision_id": "rev-2", "requirements_version": 1,
                    "change_summary": {}}

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("save", "replace_itinerary_days")],
                          token_usage=1),
            ModelResponse(content="第二天已调整好。", done=True,
                          turn_claim=_claim("changed", revision_id="rev-2"),
                          token_usage=1),
        ])
        graph, _adapter, ctx, _store = _claim_kernel(
            model, tools=[make_tool("replace_itinerary_days", edit)],
            snapshot=_claim_snapshot(revision="rev-2", digest="digest-2"))
        final = asyncio.run(graph.ainvoke(_claim_state(), _config(), context=ctx))
        assert final["terminal_payload"] == {"business_outcome": "complete"}
        assert "第二天已调整好" in "".join(final["content_parts"])
        assert final["turn_claim_receipts"]["write_status"] == "ok"

    def test_empty_final_after_edit_is_nudged_to_confirm_in_text(self):
        """编辑成功但终答为空（只有声明）：先提示模型补一句面向用户的确认。"""
        async def edit(**_kwargs):
            return {"working_revision_id": "rev-2", "requirements_version": 1,
                    "change_summary": {
                        "saved_statement": "本次提交已保存，工作稿当前版本即此内容；最终回复以本回执为准。"}}

        seen_histories: list[list[dict]] = []

        def capture(request):
            seen_histories.append(list(request.model_history or ()))

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("save", "replace_itinerary_days")],
                          token_usage=1),
            ModelResponse(content="", done=True,
                          turn_claim=_claim("changed", revision_id="rev-2"),
                          token_usage=1),
            ModelResponse(content="第二天已调整好并保存。", done=True,
                          turn_claim=_claim("changed", revision_id="rev-2"),
                          token_usage=1),
        ], on_step=capture)
        graph, _adapter, ctx, _store = _claim_kernel(
            model, tools=[make_tool("replace_itinerary_days", edit)],
            snapshot=_claim_snapshot(revision="rev-2", digest="digest-2"))
        final = asyncio.run(graph.ainvoke(_claim_state(), _config(), context=ctx))
        assert model.steps_taken == 3
        assert final["terminal_payload"] == {"business_outcome": "complete"}
        assert "第二天已调整好并保存" in "".join(final["content_parts"])
        notes = [entry.get("content") for entry in seen_histories[2]
                 if entry.get("kind") == "system_note"]
        assert any("成功保存" in str(note) for note in notes)

    def test_empty_final_twice_falls_back_to_saved_statement(self):
        """提示后仍为空终答：以回执保存表述收尾，用户不面对沉默的完成。"""
        async def edit(**_kwargs):
            return {"working_revision_id": "rev-2", "requirements_version": 1,
                    "change_summary": {
                        "saved_statement": "本次提交已保存，工作稿当前版本即此内容；最终回复以本回执为准。"}}

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("save", "replace_itinerary_days")],
                          token_usage=1),
            ModelResponse(content="", done=True,
                          turn_claim=_claim("changed", revision_id="rev-2"),
                          token_usage=1),
            ModelResponse(content="", done=True,
                          turn_claim=_claim("changed", revision_id="rev-2"),
                          token_usage=1),
        ])
        graph, _adapter, ctx, _store = _claim_kernel(
            model, tools=[make_tool("replace_itinerary_days", edit)],
            snapshot=_claim_snapshot(revision="rev-2", digest="digest-2"))
        final = asyncio.run(graph.ainvoke(_claim_state(), _config(), context=ctx))
        assert model.steps_taken == 3
        assert final["terminal_payload"] == {"business_outcome": "complete"}
        visible = "".join(final["content_parts"])
        assert "本次提交已保存" in visible
        assert "以本回执为准" not in visible

    def test_changed_from_another_run_is_not_credited(self):
        async def edit(**_kwargs):
            return {"working_revision_id": "rev-2", "requirements_version": 1}

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("save", "replace_itinerary_days")],
                          token_usage=1),
            ModelResponse(content="已经保存。", done=True,
                          turn_claim=_claim("changed", revision_id="rev-1"),
                          token_usage=1),
        ])
        graph, _adapter, ctx, _store = _claim_kernel(
            model, tools=[make_tool("replace_itinerary_days", edit)],
            snapshot=_claim_snapshot(revision="rev-2", digest="digest-2"))
        final = asyncio.run(graph.ainvoke(_claim_state(), _config(), context=ctx))
        assert final["terminal_payload"] == {"business_outcome": "incomplete", "resume_kind": "planning_continue"}
        assert "不是成功保存的版本" in "".join(final["content_parts"])

    def test_failed_write_then_success_uses_last_receipt(self):
        attempts = []

        async def edit(**_kwargs):
            attempts.append(1)
            if len(attempts) == 1:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="缺少活动编号")
            return {"working_revision_id": "rev-2", "requirements_version": 1}

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("bad", "replace_itinerary_days")],
                          token_usage=1),
            ModelResponse(tool_calls=[tool_call("save", "replace_itinerary_days")],
                          token_usage=1),
            ModelResponse(content="第二天已重新保存。", done=True,
                          turn_claim=_claim("changed", revision_id="rev-2"),
                          token_usage=1),
        ])
        graph, _adapter, ctx, _store = _claim_kernel(
            model, tools=[make_tool("replace_itinerary_days", edit)],
            snapshot=_claim_snapshot(revision="rev-2", digest="digest-2"))
        final = asyncio.run(graph.ainvoke(_claim_state(), _config(), context=ctx))
        assert final["terminal_payload"] == {"business_outcome": "complete"}
        assert final["turn_claim_receipts"]["write_status"] == "ok"
        assert final["turn_claim_receipts"]["write"]["revision_id"] == "rev-2"

    def test_requirements_change_after_save_invalidates_changed(self):
        async def edit(**_kwargs):
            return {"working_revision_id": "rev-2", "requirements_version": 1}

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("save", "replace_itinerary_days")],
                          token_usage=1),
            ModelResponse(content="已经保存。", done=True,
                          turn_claim=_claim("changed", revision_id="rev-2"),
                          token_usage=1),
        ])
        graph, _adapter, ctx, _store = _claim_kernel(
            model, tools=[make_tool("replace_itinerary_days", edit)],
            snapshot=_claim_snapshot(revision="rev-2", version=2, digest="digest-2"))
        final = asyncio.run(graph.ainvoke(_claim_state(), _config(), context=ctx))
        assert final["terminal_payload"] == {"business_outcome": "incomplete", "resume_kind": "planning_continue"}
        assert "条件又有更新" in "".join(final["content_parts"])

    @pytest.mark.parametrize("read_revision, complete", [
        ("rev-1", True), ("rev-0", False),
    ])
    def test_already_satisfied_requires_current_read(self, read_revision, complete):
        async def read(**_kwargs):
            return {"working_revision_id": read_revision, "requirements_version": 1}

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("read", "read_working_draft")],
                          token_usage=1),
            ModelResponse(content="当前行程已经满足要求。", done=True,
                          turn_claim=_claim("no_change", reason="already_satisfied"),
                          token_usage=1),
        ])
        graph, _adapter, ctx, _store = _claim_kernel(
            model, tools=[make_tool("read_working_draft", read)],
            snapshot=_claim_snapshot(revision="rev-1"))
        final = asyncio.run(graph.ainvoke(_claim_state(), _config(), context=ctx))
        assert final["terminal_payload"] == {
            "business_outcome": "complete" if complete else "incomplete",
            **({} if complete else {"resume_kind": "planning_continue"})}
        if not complete:
            assert "不是当前版本" in "".join(final["content_parts"])

    def test_blocked_claim_is_incomplete_delivery(self):
        model = FakeModel([
            ModelResponse(content="目前无法修改行程。", done=True,
                          turn_claim=_claim("no_change", reason="blocked"),
                          token_usage=1),
        ])
        graph, _adapter, ctx, _store = _claim_kernel(
            model, snapshot=_claim_snapshot())
        final = asyncio.run(graph.ainvoke(_claim_state(), _config(), context=ctx))
        assert final["terminal_payload"] == {"business_outcome": "incomplete", "resume_kind": "planning_continue"}
        visible = "".join(final["content_parts"])
        assert "没有完成行程修改" in visible
        assert "声明" not in visible and "受阻" not in visible

    def test_answer_only_weak_context_completes(self):
        flags = []
        model = FakeModel([
            ModelResponse(content="皮影的影偶多用牛皮制作。", done=True,
                          turn_claim=_claim("answer_only"), token_usage=1),
        ], on_step=lambda request: flags.append(request.turn_claim_enabled))
        graph, _adapter, ctx, _store = _claim_kernel(
            model, snapshot=_claim_snapshot())
        final = asyncio.run(graph.ainvoke(_claim_state(), _config(), context=ctx))
        assert final["terminal_payload"] == {"business_outcome": "complete"}
        assert "皮影的影偶多用牛皮制作" in "".join(final["content_parts"])
        assert flags == [True]

    @pytest.mark.parametrize("obligation", ["delivery", "edit", "requirements"])
    def test_answer_only_cannot_discharge_strong_obligation(self, obligation):
        responses = []
        tools = []
        snapshot = _claim_snapshot()
        overrides = {}
        if obligation == "delivery":
            overrides["planning_delivery_requested"] = True
        elif obligation == "edit":
            async def edit(**_kwargs):
                return {"working_revision_id": "rev-2", "requirements_version": 1}
            tools = [make_tool("replace_itinerary_days", edit)]
            responses.append(ModelResponse(
                tool_calls=[tool_call("save", "replace_itinerary_days")], token_usage=1))
            snapshot = _claim_snapshot(revision="rev-2", digest="digest-2")
        else:
            snapshot = _claim_snapshot(version=2)
        responses.append(ModelResponse(
            content="本轮先回答到这里。", done=True,
            turn_claim=_claim("answer_only"), token_usage=1))
        model = FakeModel(responses)
        graph, _adapter, ctx, _store = _claim_kernel(
            model, tools=tools, snapshot=snapshot)
        final = asyncio.run(graph.ainvoke(
            _claim_state(**overrides), _config(), context=ctx))
        assert final["terminal_payload"] == {"business_outcome": "incomplete", "resume_kind": "planning_continue"}
        assert "不能按普通咨询结束" in "".join(final["content_parts"])

    def test_loaded_skill_only_changes_budget_not_delivery_obligation(self):
        async def load(**_kwargs):
            return {"name": "travel-planning", "tools": []}

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("skill", "load_skill")],
                          token_usage=1),
            ModelResponse(content="可以先看皮影的影偶材料。", done=True,
                          turn_claim=_claim("answer_only"), token_usage=1),
        ])
        graph, _adapter, ctx, _store = _claim_kernel(
            model, tools=[make_tool("load_skill", load)],
            snapshot=_claim_snapshot())
        final = asyncio.run(graph.ainvoke(_claim_state(), _config(), context=ctx))
        assert final["planning_active"] is True
        assert final["terminal_payload"] == {"business_outcome": "complete"}

    @pytest.mark.parametrize("digest, complete", [
        ("digest-1", True), ("digest-2", False),
    ])
    def test_intentional_revert_requires_baseline_digest(self, digest, complete):
        async def edit(**_kwargs):
            return {"working_revision_id": "rev-2", "requirements_version": 1}

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("revert", "replace_itinerary_days")],
                          token_usage=1),
            ModelResponse(content="已恢复原来的安排。", done=True,
                          turn_claim=_claim("no_change", reason="intentional_revert"),
                          token_usage=1),
        ])
        graph, _adapter, ctx, _store = _claim_kernel(
            model, tools=[make_tool("replace_itinerary_days", edit)],
            snapshot=_claim_snapshot(revision="rev-2", digest=digest))
        final = asyncio.run(graph.ainvoke(_claim_state(), _config(), context=ctx))
        assert final["terminal_payload"] == {
            "business_outcome": "complete" if complete else "incomplete",
            **({} if complete else {"resume_kind": "planning_continue"})}
        if not complete:
            assert "内容与本次请求开始时的版本不一致" in "".join(
                final["content_parts"])

    def test_length_truncation_never_uses_claim(self):
        # 每步截断响应携带的声明都不可信：续写耗尽后仍落截断终态，
        # 已生成正文保留在系统说明之前，业务态 incomplete。
        model = FakeModel([
            ModelResponse(content="已经保存好了。", done=True,
                          finish_reason="length",
                          turn_claim=_claim("changed", revision_id="rev-2"),
                          token_usage=1),
        ] * 3)
        graph, _adapter, ctx, _store = _claim_kernel(
            model, snapshot=_claim_snapshot(revision="rev-2", digest="digest-2"))
        final = asyncio.run(graph.ainvoke(_claim_state(), _config(), context=ctx))
        assert model.steps_taken == 3
        assert final["terminal_payload"] == {"business_outcome": "incomplete", "resume_kind": "planning_continue"}
        visible = "".join(final["content_parts"])
        assert "已经保存好了" in visible
        assert "可直接说继续" in visible

    @pytest.mark.parametrize("delivery_requested", [False, True])
    def test_budget_exhaustion_with_claim_active_is_incomplete(self, delivery_requested):
        """声明协议激活时预算中断没有可核对声明：不能按默认 complete 结算。"""
        from dataclasses import replace

        model = FakeModel([
            ModelResponse(content="先确认一下条件。", token_usage=4),
            ModelResponse(content="不应被调用", done=True, token_usage=2),
        ])
        graph, adapter, ctx, _store = _claim_kernel(
            model, snapshot=_claim_snapshot())
        limits = ctx.rt.limits.model_copy(
            update={"model_token_budget": 1, "planning_token_budget": 1})
        ctx = KernelContext(rt=replace(ctx.rt, limits=limits),
                            run_id="r1", thread_id="t1")
        adapter.kernel = ctx
        final = asyncio.run(graph.ainvoke(_claim_state(
            planning_delivery_requested=delivery_requested), _config(), context=ctx))
        assert final["budget_exhausted"] is True
        assert final["terminal_payload"] == {"business_outcome": "incomplete", "resume_kind": "planning_budget"}
        assert model.steps_taken == 1

    @pytest.mark.parametrize("claim, snapshot, receipts", [
        (_claim("answer_only"), _claim_snapshot(), {}),
        (_claim("changed", revision_id="rev-2"),
         _claim_snapshot(revision="rev-2", digest="digest-2"),
         {"write": {"revision_id": "rev-2", "requirements_version": 1},
          "write_status": "ok"}),
    ], ids=["answer_only", "changed_receipt"])
    def test_streamed_provider_text_is_projected_after_claim_decision(
            self, claim, snapshot, receipts):
        """provider 的 streamed 不等于已投影：协议关闭 sink 时必须整段补投影。"""
        sinks = []

        class StreamingModel:
            async def step(self, request):
                # 真实 provider 仍走流式传输；协议核对关闭可见 sink。
                sinks.append(request.stream_sink)
                return ModelResponse(content="皮影的影偶多用牛皮制作。", done=True,
                                     streamed=True, turn_claim=claim,
                                     token_usage=1)

        graph, _adapter, ctx, store = _claim_kernel(
            StreamingModel(), snapshot=snapshot)
        final = asyncio.run(graph.ainvoke(
            _claim_state(turn_claim_receipts=receipts), _config(), context=ctx))
        assert sinks == [None]
        visible = "".join(event.payload.get("text", "")
                          for event in store.list_events("r1")
                          if event.type is EventType.CONTENT_DELTA)
        assert "皮影的影偶多用牛皮制作" in visible
        assert final["content_parts"] == ["皮影的影偶多用牛皮制作。"]
        assert final["terminal_payload"] == {"business_outcome": "complete"}

    def test_resume_keeps_checkpoint_baseline(self):
        from dataclasses import replace

        # 重建执行环境时快照已完全不同；基线仍必须取检查点里的值。
        holder = {"snapshot": _claim_snapshot(version=2)}
        model = FakeModel([
            ModelResponse(request_interaction=True, interaction_prompt="玩几天？",
                          interaction_options=["3 天"], token_usage=1),
            ModelResponse(content="本轮先回答到这里。", done=True,
                          turn_claim=_claim("answer_only"), token_usage=1),
        ])
        graph, adapter, ctx, _store = _claim_kernel(
            model, snapshot=lambda: holder["snapshot"])
        interrupted = asyncio.run(graph.ainvoke(_claim_state(), _config(), context=ctx))
        assert interrupted.get("__interrupt__")
        holder["snapshot"] = _claim_snapshot(
            revision="rev-9", version=9, digest="digest-9")
        ctx2 = KernelContext(rt=replace(ctx.rt), run_id="r1", thread_id="t1",
                             resume_answer="3 天")
        adapter.kernel = ctx2
        final = asyncio.run(graph.ainvoke(
            Command(resume="3 天"), _config(), context=ctx2))
        assert final["turn_claim_baseline"]["revision_id"] == "rev-1"
        assert final["turn_claim_baseline"]["requirements_version"] == 1
        assert final["terminal_payload"] == {"business_outcome": "incomplete", "resume_kind": "planning_continue"}

    def test_first_planning_activates_protocol_within_run(self):
        holder = {"snapshot": None}
        flags = []

        async def start(**_kwargs):
            return {"ready": True}

        async def edit(**_kwargs):
            holder["snapshot"] = _claim_snapshot(revision="rev-2", digest="digest-2")
            return {"working_revision_id": "rev-2", "requirements_version": 1}

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("start", "start_planning")],
                          token_usage=1),
            ModelResponse(tool_calls=[tool_call("save", "replace_itinerary_days")],
                          token_usage=1),
            ModelResponse(content="行程已保存。", done=True,
                          turn_claim=_claim("changed", revision_id="rev-2"),
                          token_usage=1),
        ], on_step=lambda request: flags.append(request.turn_claim_enabled))
        graph, _adapter, ctx, _store = _claim_kernel(
            model,
            tools=[make_tool("start_planning", start),
                   make_tool("replace_itinerary_days", edit)],
            snapshot=lambda: holder["snapshot"])
        final = asyncio.run(graph.ainvoke(
            _claim_state(baseline={"exists": False}, active=False),
            _config(), context=ctx))
        assert final["turn_claim_active"] is True
        # start_planning 建立草稿后即进入协议；写入后继续保留。
        assert flags == [False, True, True]
        assert final["terminal_payload"] == {"business_outcome": "complete"}

    def test_resume_reuses_write_receipt_without_reexecuting(self):
        from dataclasses import replace

        attempts = []

        async def edit(**_kwargs):
            attempts.append(1)
            return {"working_revision_id": "rev-2", "requirements_version": 1}

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("save", "replace_itinerary_days")],
                          token_usage=1),
            ModelResponse(content="改好了，想确认一下预算。", request_interaction=True,
                          interaction_prompt="预算范围？",
                          interaction_options=["3000 元"], token_usage=1),
            ModelResponse(content="第二天已保存。", done=True,
                          turn_claim=_claim("changed", revision_id="rev-2"),
                          token_usage=1),
        ])
        graph, adapter, ctx, _store = _claim_kernel(
            model, tools=[make_tool("replace_itinerary_days", edit)],
            snapshot=_claim_snapshot(revision="rev-2", digest="digest-2"))
        interrupted = asyncio.run(graph.ainvoke(_claim_state(), _config(), context=ctx))
        assert interrupted.get("__interrupt__")
        assert len(attempts) == 1
        # 恢复走与生产相同的答案传递契约：新执行上下文必须携带 resume 答案。
        ctx2 = KernelContext(rt=replace(ctx.rt), run_id="r1", thread_id="t1",
                             resume_answer="3000 元")
        adapter.kernel = ctx2
        final = asyncio.run(graph.ainvoke(
            Command(resume="3000 元"), _config(), context=ctx2))
        assert len(attempts) == 1  # 恢复不重执行已完成的写入
        assert final["turn_claim_receipts"]["write_status"] == "ok"
        assert final["turn_claim_receipts"]["write"]["revision_id"] == "rev-2"
        assert final["terminal_payload"] == {"business_outcome": "complete"}

    def test_first_draft_creation_activates_protocol_before_itinerary(self):
        """首次规划：start_planning 建立草稿后，同一个 Run 的终答进入协议。"""
        holder = {"snapshot": None}
        flags = []

        async def start(**_kwargs):
            holder["snapshot"] = {
                "revision_id": None, "requirements_version": 1,
                "payload_digest": None, "gap": "这次还没有保存行程安排。"}
            return {"ready": False, "missing": ["出行偏好"]}

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("start", "start_planning")],
                          token_usage=1),
            ModelResponse(content="先确认几个条件。", done=True,
                          turn_claim=_claim("answer_only"), token_usage=1),
        ], on_step=lambda request: flags.append(request.turn_claim_enabled))
        graph, _adapter, ctx, _store = _claim_kernel(
            model, tools=[make_tool("start_planning", start)],
            snapshot=lambda: holder["snapshot"])
        final = asyncio.run(graph.ainvoke(
            _claim_state(baseline={"exists": False}, active=False),
            _config(), context=ctx))
        assert flags == [False, True]
        assert final["turn_claim_active"] is True
        assert final["terminal_payload"] == {"business_outcome": "complete"}

    def test_snapshot_failure_is_not_silent_success(self):
        def broken():
            raise RuntimeError("owner store unavailable")

        model = FakeModel([
            ModelResponse(content="已经保存好了。", done=True, token_usage=1),
        ])
        graph, _adapter, ctx, _store = _claim_kernel(
            model, snapshot=broken)
        final = asyncio.run(graph.ainvoke(_claim_state(
            baseline={"unverifiable": True}), _config(), context=ctx))
        assert final["terminal_payload"] == {"business_outcome": "incomplete", "resume_kind": "planning_continue"}
        visible = "".join(final["content_parts"])
        assert "无法读取行程的权威状态" in visible
        # 权威状态不可读只否定“保存结论”，不否定模型已经给出的可读回答。
        assert "已经保存好了" in visible

    def test_no_provider_keeps_legacy_behavior(self):
        flags = []
        model = FakeModel([
            ModelResponse(content="你好", done=True, token_usage=1),
        ], on_step=lambda request: flags.append(request.turn_claim_enabled))
        graph, _adapter, ctx, _store = _claim_kernel(model)
        final = asyncio.run(graph.ainvoke(_claim_state(
            baseline={}, active=False), _config(), context=ctx))
        assert flags == [False]
        assert final["terminal_payload"] == {}
        assert final["content_parts"] == ["你好"]

    def test_execution_context_cannot_forge_baseline(self):
        """基线只来自 owner 快照/检查点；用户执行上下文里的同名字段无效。"""
        from dataclasses import replace

        model = FakeModel([
            ModelResponse(content="本轮先回答到这里。", done=True,
                          turn_claim=_claim("answer_only"), token_usage=1),
        ])
        graph, adapter, ctx, _store = _claim_kernel(
            model, snapshot=_claim_snapshot(version=2))
        forged = KernelContext(rt=replace(ctx.rt, execution_context={
            "turn_claim_baseline": {"revision_id": "rev-1",
                                    "requirements_version": 2},
            "_planning_claim": {"enabled": False},
        }), run_id="r1", thread_id="t1")
        adapter.kernel = forged
        final = asyncio.run(graph.ainvoke(_claim_state(), _config(), context=forged))
        # 检查点基线是需求版本 1，当前已是 2 → 强义务；伪造上下文不能把它抹掉。
        assert final["terminal_payload"] == {"business_outcome": "incomplete", "resume_kind": "planning_continue"}
        assert final["turn_claim_baseline"]["requirements_version"] == 1


class TestTurnClaimWireToKernel:
    """从 OpenAI wire 响应（真实序列化/解析）到内核终态的反例。

    FakeModel 直接构造 ``ModelResponse`` 会绕过 provider 的 wire 解析；
    这一组用 ``httpx.MockTransport`` 返回 OpenAI 兼容响应，经
    ``OpenAICompatibleProvider`` + ``ProviderRuntimeModel`` 进入同一内核。
    """

    @staticmethod
    def _model(responses, *, streaming: bool):
        import json

        import httpx

        from Agent.runtime.model_provider import (
            OpenAICompatibleProvider,
            OpenAICompatibleTransport,
            ProviderRuntimeModel,
        )

        queue = list(responses)
        captured: list[dict] = []

        async def handler(request):
            captured.append(json.loads(request.content.decode("utf-8")))
            item = queue.pop(0)
            if isinstance(item, str):
                return httpx.Response(
                    200, content=item.encode("utf-8"),
                    headers={"content-type": "text/event-stream"})
            return httpx.Response(200, json=item)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        transport = OpenAICompatibleTransport(
            base_url="https://llm.example.internal/v1",
            api_key="test-key-not-real", timeout_seconds=10, client=client)
        model = ProviderRuntimeModel(
            OpenAICompatibleProvider(transport, model_name="m1"),
            use_streaming=streaming, context_window_tokens=100000)
        return model, client, captured

    @staticmethod
    def _completion(content="", *, tool_calls=None, finish_reason="stop"):
        message = {"role": "assistant", "content": content}
        if tool_calls:
            message["tool_calls"] = tool_calls
        return {
            "choices": [{
                "index": 0, "message": message, "finish_reason": finish_reason,
            }],
            # 生产约定要求可核对用量；无 usage 的响应会被
            # AttemptAccounting 拒绝（与真实供应方契约一致）。
            "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                      "total_tokens": 15},
        }

    @staticmethod
    def _claim_call(arguments, *, call_id="claim-1"):
        import json

        return {
            "id": call_id, "type": "function",
            "function": {
                "name": "submit_turn_claim",
                "arguments": json.dumps(arguments, ensure_ascii=False),
            },
        }

    @staticmethod
    def _tool_call(name, *, call_id="call-1"):
        return {
            "id": call_id, "type": "function",
            "function": {"name": name, "arguments": "{}"},
        }

    def test_streamed_wire_claim_reaches_kernel_complete(self):
        import json

        frames = [
            "data: " + json.dumps({"choices": [
                {"delta": {"content": "第二天已保存。"}}]}),
            "data: " + json.dumps({"choices": [
                {"delta": {"tool_calls": [
                    {**self._claim_call(
                        {"mode": "changed", "revision_id": "rev-2"}),
                     "index": 0}]}}]}),
            "data: " + json.dumps({"choices": [
                {"delta": {}, "finish_reason": "stop"}]}),
            "data: " + json.dumps({"choices": [], "usage": {
                "prompt_tokens": 10, "completion_tokens": 5,
                "total_tokens": 15}}),
            "data: [DONE]",
        ]
        sse = "\n\n".join(frames) + "\n\n"

        async def scenario():
            model, client, captured = self._model([sse], streaming=True)
            graph, _adapter, ctx, _store = _claim_kernel(
                model,
                snapshot=_claim_snapshot(revision="rev-2", digest="digest-2"))
            try:
                return (
                    await graph.ainvoke(_claim_state(
                        planning_delivery_requested=True,
                        turn_claim_receipts={
                            "write": {"revision_id": "rev-2",
                                      "requirements_version": 1},
                            "write_status": "ok",
                        }), _config(), context=ctx),
                    captured)
            finally:
                await model.aclose()
                await client.aclose()

        final, captured = asyncio.run(scenario())
        tool_names = [tool["function"]["name"] for tool in captured[0]["tools"]]
        assert "submit_turn_claim" in tool_names
        assert final["terminal_payload"] == {"business_outcome": "complete"}
        assert "第二天已保存" in "".join(final["content_parts"])

    def test_wire_mixed_claim_is_not_lost_and_feedback_reaches_next_request(self):
        async def edit(**_kwargs):
            return {"working_revision_id": "rev-2", "requirements_version": 1}

        responses = [
            self._completion(
                "先核对并保存。", finish_reason="tool_calls",
                tool_calls=[
                    self._claim_call({"mode": "answer_only"}),
                    self._tool_call("replace_itinerary_days", call_id="edit-1"),
                ]),
            self._completion(
                "第二天已保存。",
                tool_calls=[self._claim_call(
                    {"mode": "changed", "revision_id": "rev-2"})]),
        ]

        async def scenario():
            model, client, captured = self._model(responses, streaming=False)
            graph, _adapter, ctx, _store = _claim_kernel(
                model, tools=[make_tool("replace_itinerary_days", edit)],
                snapshot=_claim_snapshot(revision="rev-2", digest="digest-2"))
            try:
                return (
                    await graph.ainvoke(_claim_state(
                        planning_delivery_requested=True), _config(), context=ctx),
                    captured)
            finally:
                await model.aclose()
                await client.aclose()

        final, captured = asyncio.run(scenario())
        assert final["terminal_payload"] == {"business_outcome": "complete"}
        second_messages = captured[1]["messages"]
        visible = "\n".join(
            str(message.get("content") or "") for message in second_messages
            if message.get("role") == "system")
        # 混用声明被移出工具序列后，模型下一轮必须收到可纠正的反馈。
        assert "与普通工具同轮提交" in visible
        # 真实工具调用的消息配对仍完整：assistant(tool_calls) → tool。
        assistant_calls = [
            call["id"] for message in second_messages
            if message.get("role") == "assistant"
            for call in (message.get("tool_calls") or [])
        ]
        tool_ids = [message.get("tool_call_id") for message in second_messages
                    if message.get("role") == "tool"]
        assert assistant_calls == ["edit-1"]
        assert tool_ids == ["edit-1"]

    def test_wire_invalid_claim_is_specific_and_keeps_final_text(self):
        invalid = self._completion(
            "已经保存好了。",
            tool_calls=[self._claim_call({"mode": "changed"})])
        responses = [invalid, self._completion(
            "已经保存好了。",
            tool_calls=[self._claim_call({"mode": "changed"})])]

        async def scenario():
            model, client, captured = self._model(responses, streaming=False)
            graph, _adapter, ctx, _store = _claim_kernel(
                model,
                snapshot=_claim_snapshot(revision="rev-2", digest="digest-2"))
            try:
                return (
                    await graph.ainvoke(_claim_state(
                        planning_delivery_requested=True), _config(), context=ctx),
                    captured)
            finally:
                await model.aclose()
                await client.aclose()

        final, captured = asyncio.run(scenario())
        second_messages = captured[1]["messages"]
        visible = "\n".join(
            str(message.get("content") or "") for message in second_messages
            if message.get("role") == "system")
        # 非法声明（changed 缺 revision_id）必须给出参数级纠正提示，
        # 而不是重复“必须调用”的缺失提示。
        assert "参数不合法" in visible
        assert final["terminal_payload"] == {"business_outcome": "incomplete", "resume_kind": "planning_continue"}
        content = "".join(final["content_parts"])
        # 数据写入与否由系统正式裁决；模型的可读终答不能被摘要替换。
        assert "已经保存好了" in content
        assert "没有成功保存的行程修改" in content

class TestPlanningSaveWrapup:
    def test_successful_edit_clears_stale_other_edit_failure_streak(self):
        """最后一次编辑成功即已保存，不得被先前其它编辑工具的失败计数反判。"""
        from dataclasses import replace

        async def fail_update(**kwargs):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="字段不合法")

        async def save_replace(**kwargs):
            return {"working_revision_id": "rev-1"}

        responses = [
            ModelResponse(tool_calls=[tool_call("bad", "update_activity", activity_id="a1")], token_usage=1),
            ModelResponse(tool_calls=[tool_call("save", "replace_itinerary_days")], token_usage=1),
            ModelResponse(content="已保存修改。", done=True, token_usage=1),
        ]
        graph, adapter, ctx, store = _make_kernel(FakeModel(responses), tools=[
            make_tool("update_activity", fail_update),
            make_tool("replace_itinerary_days", save_replace),
        ])
        ctx = KernelContext(rt=replace(ctx.rt, planning_gap=lambda: None),
                            run_id=ctx.run_id, thread_id=ctx.thread_id)
        adapter.kernel = ctx
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        visible = "".join(event.payload.get("text", "") for event in store.list_events("r1")
                          if event.type is EventType.CONTENT_DELTA)
        assert final["tool_failure_streaks"] == {}
        assert final["terminal_payload"]["business_outcome"] == "complete"
        assert visible == "已保存修改。"
        assert "本轮最后一次行程修改未保存" not in visible

    def test_complete_save_keeps_tools_available_for_incremental_refinement(self):
        """保存不结束执行：完整覆盖后仍允许研究/继续编辑，不隐藏工具。"""
        from dataclasses import replace

        saved, refined, research_calls = [], [], []

        async def save_replace(**kwargs):
            saved.append(kwargs)
            return {"working_revision_id": "rev-1"}

        async def update_activity(**kwargs):
            refined.append(kwargs)
            return {"working_revision_id": "rev-2"}

        async def research(**kwargs):
            research_calls.append(kwargs)
            return {"hits": []}

        seen_allowed = []

        def capture(request):
            seen_allowed.append(request.allowed_tools)

        responses = [
            ModelResponse(tool_calls=[tool_call("save", "replace_itinerary_days")], token_usage=1),
            ModelResponse(tool_calls=[tool_call("u1", "update_activity", activity_id="a1")], token_usage=1),
            ModelResponse(tool_calls=[tool_call("r1", "research_extra", query="补充")], token_usage=1),
            ModelResponse(content="行程已保存。", done=True, token_usage=1),
        ]
        graph, adapter, ctx, store = _make_kernel(
            FakeModel(responses, on_step=capture), tools=[
                make_tool("replace_itinerary_days", save_replace),
                make_tool("update_activity", update_activity),
                make_tool("research_extra", research),
            ])
        ctx = KernelContext(rt=replace(ctx.rt, planning_gap=lambda: None),
                            run_id=ctx.run_id, thread_id=ctx.thread_id)
        adapter.kernel = ctx
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        assert len(saved) == 1 and len(refined) == 1 and len(research_calls) == 1
        assert all(allowed is None for allowed in seen_allowed)
        assert "planning_saved_complete" not in final
        assert "planning_post_save_rounds" not in final
        assert final["terminal_payload"]["business_outcome"] == "complete"
        assert final["content_parts"][-1] == "行程已保存。"

    def test_edit_after_complete_save_executes_without_hidden_tools(self):
        """完整保存后的下一轮编辑仍正常执行并产生新版本。"""
        from dataclasses import replace

        update_calls = []

        async def save_replace(**kwargs):
            return {"working_revision_id": "rev-1"}

        async def update_activity(**kwargs):
            update_calls.append(kwargs)
            return {"working_revision_id": "rev-2"}

        responses = [
            ModelResponse(tool_calls=[tool_call("save", "replace_itinerary_days")], token_usage=1),
            ModelResponse(tool_calls=[tool_call("u1", "update_activity", activity_id="a1")], token_usage=1),
            ModelResponse(content="已补充细节。", done=True, token_usage=1),
        ]
        graph, adapter, ctx, store = _make_kernel(
            FakeModel(responses), tools=[
                make_tool("replace_itinerary_days", save_replace),
                make_tool("update_activity", update_activity),
            ])
        ctx = KernelContext(rt=replace(ctx.rt, planning_gap=lambda: None),
                            run_id=ctx.run_id, thread_id=ctx.thread_id)
        adapter.kernel = ctx
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        assert len(update_calls) == 1
        assert final["content_parts"][-1] == "已补充细节。"
        assert final["terminal_payload"]["business_outcome"] == "complete"


def test_not_ready_planning_mutation_does_not_start_delivery_obligation():
    """关键条件未齐（ready=False）时只记录草稿，不升格为交付义务。"""
    from dataclasses import replace

    async def start(**kwargs):
        return {"ready": False}

    model = FakeModel([
        ModelResponse(tool_calls=[tool_call("start", "start_planning")], token_usage=1),
        ModelResponse(content="先记录一下条件。", done=True, token_usage=1),
    ])
    graph, adapter, ctx, store = _make_kernel(
        model, tools=[make_tool("start_planning", start)])
    ctx = KernelContext(rt=replace(ctx.rt, planning_gap=lambda: "这次还没有保存行程安排。"),
                        run_id=ctx.run_id, thread_id=ctx.thread_id)
    adapter.kernel = ctx
    final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
    assert not final.get("planning_delivery_requested")
    assert not final.get("terminal_payload")


def test_ask_resume_in_planning_context_sets_delivery_obligation():
    """Ask 回答是继续排程授权：挂起前已有规划上下文时恢复即建立交付义务。"""
    from dataclasses import replace

    model = FakeModel([
        ModelResponse(content="想确认一下", request_interaction=True,
                      interaction_prompt="玩几天？",
                      interaction_options=["2", "3"], token_usage=2),
        ModelResponse(content="按三天安排", done=True, token_usage=2),
    ])
    graph, adapter, ctx, store = _make_kernel(model)
    initial = {**_initial(), "planning_active": True, "turn_claim_active": True}
    first = asyncio.run(graph.ainvoke(initial, _config(), context=ctx))
    assert first.get("__interrupt__")
    ctx2 = KernelContext(rt=ctx.rt, run_id=ctx.run_id, thread_id=ctx.thread_id,
                         resume_answer="3")
    adapter.kernel = ctx2
    final = asyncio.run(graph.ainvoke(Command(resume="3"), _config(), context=ctx2))
    assert final["planning_delivery_requested"] is True
    assert final["content_parts"][-1] == "按三天安排"


def test_ask_resume_after_skill_only_does_not_claim_delivery_obligation():
    """仅加载规划技能（未建草稿/未编辑）的 Ask 恢复不升级为交付义务。"""
    model = FakeModel([
        ModelResponse(content="想确认一下", request_interaction=True,
                      interaction_prompt="玩几天？",
                      interaction_options=["2", "3"], token_usage=2),
        ModelResponse(content="可以先聊条件。", done=True, token_usage=2),
    ])
    graph, adapter, ctx, store = _make_kernel(model)
    initial = {**_initial(), "planning_active": True, "turn_claim_active": False}
    first = asyncio.run(graph.ainvoke(initial, _config(), context=ctx))
    assert first.get("__interrupt__")
    ctx2 = KernelContext(rt=ctx.rt, run_id=ctx.run_id, thread_id=ctx.thread_id,
                         resume_answer="3")
    adapter.kernel = ctx2
    final = asyncio.run(graph.ainvoke(Command(resume="3"), _config(), context=ctx2))
    assert not final.get("planning_delivery_requested")
    assert final["content_parts"][-1] == "可以先聊条件。"


class TestProgressiveFrameworkNudge:
    """首个工作稿保存前的检索批次要在工具结果后给出“先落框架”提示一次。"""

    def test_research_before_first_save_gets_framework_note_then_stops(self):
        async def research(**kwargs):
            return {"ok": True, "matches": []}

        async def edit(**kwargs):
            return {"ok": True, "working_revision_id": "rev-1"}

        model = FakeModel([
            ModelResponse(content="先查项目", tool_calls=[
                tool_call("c1", "query_heritage_graph", region="陕西")]),
            ModelResponse(content="保存框架", tool_calls=[
                tool_call("c2", "replace_itinerary_days", days=[])]),
            ModelResponse(content="继续补查", tool_calls=[
                tool_call("c3", "query_heritage_graph", region="陕西")]),
            ModelResponse(content="已保存", done=True, token_usage=4),
        ])
        graph, adapter, ctx, store = _make_kernel(model, tools=[
            make_tool("query_heritage_graph", research),
            make_tool("replace_itinerary_days", edit)])
        seed = _initial("安排两天行程")
        seed["planning_active"] = True
        final = asyncio.run(graph.ainvoke(seed, _config(), context=ctx))
        notes = [entry["content"] for entry in final["model_history"]
                 if entry.get("kind") == "system_note"
                 and "工作稿尚未保存" in entry.get("content", "")]
        assert len(notes) == 1
        assert "replace_itinerary_days" in notes[0]
        assert final["planning_has_revision"] is True


class TestWallClockGateBehavior:
    """墙钟收尾闸门：剩余不足安全下限不发起下一次模型调用；余量偏紧时压低输出上限。"""

    def test_near_deadline_stops_before_model_and_keeps_saved_write_notice(self):
        from datetime import datetime, timedelta, timezone

        model = FakeModel([ModelResponse(content="不应被调用", done=True)])
        graph, adapter, ctx, store = _make_kernel(model)
        state = initial_agent_state(user_input="继续完善行程", deadline_seconds=10)
        state["turn_claim_receipts"] = {
            "write": {"revision_id": "rev-saved"},
            "write_status": "ok",
        }
        final = asyncio.run(graph.ainvoke(state, _config(), context=ctx))
        assert model.steps_taken == 0
        assert final["budget_exhausted"] is True
        note = final["content_parts"][-1]
        assert "剩余时间不足" in note and "已成功保存的行程修改仍然有效" in note
        assert "继续" in note
        # 仍在活动墙钟内（10s 后到期），不是被过期检查抛错
        assert final.get("__error__") is None

    def test_remaining_time_caps_single_step_output_tokens(self):
        seen = []
        model = FakeModel(
            [ModelResponse(content="收尾回答", done=True, token_usage=4)],
            on_step=lambda request: seen.append(request.budget.max_output_tokens))
        graph, adapter, ctx, store = _make_kernel(model)
        state = initial_agent_state(user_input="查询天气", deadline_seconds=60)
        final = asyncio.run(graph.ainvoke(state, _config(), context=ctx))
        assert model.steps_taken == 1
        assert len(seen) == 1 and 256 <= seen[0] < 16384
        assert final["content_parts"][-1] == "收尾回答"

    def test_wall_clock_limit_calculation_has_stop_floor_and_output_lower_bound(self):
        from Agent.runtime.loop.agent_kernel.steps import _wall_clock_limits_for_remaining
        assert _wall_clock_limits_for_remaining(36, 36, 16384) == (True, 0)
        gate, cap = _wall_clock_limits_for_remaining(46, 36, 16384)
        assert gate is False and cap == 350
        gate, cap = _wall_clock_limits_for_remaining(10.2, 10, 4096)
        assert gate is False and cap == 256
        gate, cap = _wall_clock_limits_for_remaining(100, 10, 512)
        assert gate is False and cap == 512
