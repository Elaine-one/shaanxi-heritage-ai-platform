# -*- coding: utf-8 -*-
"""执行内核契约（create_agent 图 + 中间件组的端到端语义）。

驱动方式：``build_agent_loop_graph`` 编译新图，``KernelContext`` 承载既有
``LoopRuntimeContext``（FakeModel/ToolExecutor/projector 全部复用既有测试
替身），``ainvoke(initial, config, context=ctx)`` 直接驱动。锁定：

1. 纯文本完成：content_parts/model_history/terminal_payload/计数与旧图一致；
2. 工具轮：批计划 → 委托执行 → 簿记结算（连败/签名/历史/计数）闭环；
3. ask 挂起/恢复：interrupt 载荷精确、resume 不重调提问步、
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
from Agent.runtime.execution.errors import HarnessRuntimeError
from Agent.runtime.loop.agent_kernel import (
    KernelContext,
    ToolDelegateMiddleware,
    build_agent_loop_graph,
)
from Agent.runtime.loop.agent_state import initial_agent_state

from Agent.tests.contract._runtime_fakes import FakeModel, make_tool, tool_call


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
    """预算档位分段验证。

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
            is_cancelled=lambda: False)
        ctx = KernelContext(rt=rt, run_id="r1", thread_id="t1")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        final = asyncio.run(graph.ainvoke(
            initial_agent_state(user_input="继续", deadline_seconds=600, planning_active=planning),
            _config(), context=ctx))
        assert final["budget_exhausted"] is True
        assert final["content_parts"][-1].startswith("（系统：这次处理到执行上限")
        assert final.get("terminal_payload") == (
            {"business_outcome": "incomplete", "resume_kind": "planning_budget"}
            if planning else {})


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
        # DONE 由门面在 COMPLETED 时投影；内核层以正文投影收尾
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
        # 模型文本不经程序删改：普通回复按原样保留，不被关键词判定丢弃。
        assert final["content_parts"] == ["我先看看条件", "完成"]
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
    def test_ready_planning_mutation_does_not_create_delivery_obligation(self, tool_name):
        """记录需求 ready=True 不再自动触发交付义务；终答正常完成不追加缺口。"""
        async def start(**kwargs):
            return {"ready": True}

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("start", tool_name)]),
            ModelResponse(content="条件已记录，可以继续安排行程。", done=True),
        ])
        graph, adapter, ctx, store = _make_kernel(
            model, tools=[make_tool(tool_name, start)])
        initial = {**_initial("12月19日想去看农民画")}
        final = asyncio.run(graph.ainvoke(initial, _config(), context=ctx))
        assert final["planning_active"] is True
        assert "planning_delivery_requested" not in final
        assert final["content_parts"] == ["条件已记录，可以继续安排行程。"]
        assert final["terminal_payload"] == {}

    @pytest.mark.parametrize("truncated_tool_call", [False, True])
    def test_truncated_response_blocks_partial_tool_calls_and_keeps_text(self, truncated_tool_call):
        """长度截断：未完整工具调用不执行；纯文本仍可续写，规划中断标记未完成。"""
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
        initial = {**_initial(), "planning_active": True}

        final = asyncio.run(graph.ainvoke(initial, _config(), context=ctx))
        assert EventType.TOOL_CALL not in _events(store)
        if truncated_tool_call:
            # 含未完整工具调用：不续写、不执行工具；已生成正文保留，
            # 截断说明追加其后，规划过程标记未完成。
            assert final["terminal_payload"] == {
                "business_outcome": "incomplete", "resume_kind": "planning_continue"}
            assert final["content_parts"] == [
                "新行程已经保存", "\n\n回复达到长度上限，未能完整输出。"]
            assert final["total_tokens"] == 8
            assert not final.get("model_history")
        else:
            # 纯文本触顶：自动续写补完；正常终答不写业务裁决。
            assert final["terminal_payload"] == {}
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
        initial = {**_initial(), "planning_active": True}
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
        # nudge 字段映射与状态位一致（仅保留真实重试提示，无声明协议标记）
        marked = {**fresh, "silent_done_nudged": True}
        assert _nudge_used(marked, "silent_done") is True
        assert _nudge_used(marked, "task_completion") is False

    def test_terminal_decision_table(self):
        """终态事实表：任务路径排除；仅规划上下文的中断标记未完成+恢复契约。"""
        from Agent.runtime.loop.agent_kernel.steps import _decide_terminal

        assert _decide_terminal(task_present=True, planning_active=True,
                                truncated=True) is None
        assert _decide_terminal(planning_active=False, truncated=True) == {}
        assert _decide_terminal(planning_active=False, truncated=False) == {}
        assert _decide_terminal(planning_active=True, truncated=False) == {}
        assert _decide_terminal(planning_active=True, truncated=True) == {
            "business_outcome": "incomplete", "resume_kind": "planning_continue"}
        assert _decide_terminal(planning_active=True, truncated=False,
                                budget_exhausted=True) == {
            "business_outcome": "incomplete", "resume_kind": "planning_budget"}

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

    def test_web_search_frequency_uses_earlier_review_threshold(self):
        """联网检索换关键词不形成相同签名，4 次即提醒复用已有结果。"""
        from Agent.runtime.loop.support import _progress_notes

        state = {
            "tool_call_signatures": {
                "internet_search(query=甲)#a": 2,
                "internet_search(query=乙)#b": 2,
                "fetch_webpage(url=x)#c": 1,
            },
            "tool_signature_record_ids": {},
            "no_progress_nudged": [],
            "no_progress_rounds": 0,
            "planning_active": False,
        }
        notes, nudged = _progress_notes(state, None)
        contents = [str(note.get("content") or "") for note in notes]
        assert any("internet_search 共 4 次" in text for text in contents)
        assert "freq:internet_search" in nudged
        assert not any("fetch_webpage" in text for text in contents)
        assert "freq:fetch_webpage" not in nudged
        fetch_state = {
            **state,
            "tool_call_signatures": {
                "fetch_webpage(url=甲)#a": 2, "fetch_webpage(url=乙)#b": 2,
            },
        }
        fetch_notes, fetch_nudged = _progress_notes(fetch_state, None)
        assert any("fetch_webpage 共 4 次" in str(n.get("content") or "")
                   for n in fetch_notes)
        assert "freq:fetch_webpage" in fetch_nudged

    @pytest.mark.parametrize("repair", [False, True])
    def test_rejected_edit_and_visible_claim_reconciled_by_receipts(self, repair):
        """编辑失败后：无 gap nudge/不判失败；正文虚假成功声明由回执纠正。"""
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

        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        visible = "".join(event.payload.get("text", "") for event in store.list_events("r1")
                          if event.type is EventType.CONTENT_DELTA)
        assert final["terminal_payload"] == {}
        if repair:
            assert visible == "已重新保存。"
            assert "unresolved_edit_failures" not in final["working_receipts"]
        else:
            assert "改稿已全部保存。" in visible
            assert "系统核对" in visible and "未成功保存" in visible
            assert visible.index("改稿已全部保存。") < visible.index("未成功保存")
            assert final["working_receipts"]["unresolved_edit_failures"]

    def test_first_rejected_edit_keeps_planning_budget_for_argument_repair(self):
        budgets = []

        async def edit(**kwargs):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="缺少活动编号")

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("edit", "replace_itinerary_days")], token_usage=1),
            ModelResponse(content="无法保存，活动编号缺失。", done=True, token_usage=1),
        ], on_step=lambda request: budgets.append(request.budget.remaining_tokens))
        graph, adapter, ctx, store = _make_kernel(
            model, tools=[make_tool("replace_itinerary_days", edit)])
        from dataclasses import replace
        ctx = KernelContext(rt=replace(ctx.rt, limits=ctx.rt.limits.model_copy(
            update={"planning_token_budget": 819200})),
            run_id=ctx.run_id, thread_id=ctx.thread_id)
        adapter.kernel = ctx
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        assert budgets[:2] == [128000, 819199]
        assert final["planning_active"] is True
        assert final["terminal_payload"] == {}

    def test_ask_resume_then_plain_final_answer_completes_without_obligation(self):
        """Ask 恢复后普通终答直接完成；不再建立交付义务/不因缺口判失败。"""
        writes = []

        async def edit(**kwargs):
            writes.append(kwargs)
            return {"working_revision_id": f"rev-{len(writes)}"}

        responses = [
            ModelResponse(tool_calls=[tool_call("save", "replace_itinerary_days")], token_usage=1),
            ModelResponse(request_interaction=True, interaction_prompt="预算？",
                          interaction_options=["3000–6000 元"], token_usage=1),
            ModelResponse(content="已按你的条件安排好，可以继续补充细节。", done=True,
                          streamed=True, token_usage=1),
        ]
        model = FakeModel(responses)
        graph, adapter, ctx, store = _make_kernel(
            model, tools=[make_tool("replace_itinerary_days", edit)])
        first = asyncio.run(graph.ainvoke(_initial("想去玩，你觉得怎么样"), _config(), context=ctx))
        assert first.get("__interrupt__")
        resumed = KernelContext(rt=ctx.rt, run_id=ctx.run_id, thread_id=ctx.thread_id,
                                resume_answer="3000–6000 元")
        adapter.kernel = resumed
        final = asyncio.run(graph.ainvoke(Command(resume="3000–6000 元"), _config(), context=resumed))
        visible = "".join(e.payload.get("text", "") for e in store.list_events("r1")
                          if e.type is EventType.CONTENT_DELTA)
        assert "已按你的条件安排好" in visible
        assert final["terminal_payload"] == {}
        assert final["working_receipts"]["write_status"] == "ok"
        assert len(writes) == 1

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
        # 挂起：interrupt 载荷是我们的事件字段；内核步不再提前投影交互
        # 事件（事件由 harness 在 pending interaction 持久化后投影）。
        assert first.get("__interrupt__")
        payload = first["__interrupt__"][0].value
        assert payload["prompt"] == "玩几天？"
        assert payload["options"] == ["3", "5"]
        assert payload["interaction_id"]
        assert _events(store).count(EventType.INTERACTION_REQUEST) == 0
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
        # 用户原话证据累积：初始消息 + 本轮结构化 Ask 答案按时间序保留
        from datetime import datetime
        records = second["user_evidence"]
        assert len(records) == 2
        times = [datetime.fromisoformat(r["answered_at"]) for r in records]
        assert all(t.tzinfo is not None for t in times)
        assert times[0] <= times[1]
        assert [{k: v for k, v in r.items() if k != "answered_at"} for r in records] == [
            {"kind": "message", "text": "帮我规划"},
            {"kind": "ask_answer", "question_id": "q1", "field": "",
             "prompt": "玩几天？", "answer": "3",
             "interaction_id": payload["interaction_id"]},
        ]
        # 答案以 ToolMessage 回填（LC 配对）
        tool_messages = [m for m in second["messages"] if getattr(m, "tool_call_id", None)]
        assert any(m.content == "3" for m in tool_messages)
        # 恢复不重发交互事件（内核从不投影；harness 幂等由其自身契约测试覆盖）
        assert _events(store).count(EventType.INTERACTION_REQUEST) == 0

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
        """挂起超过墙钟的 Ask 恢复不得被挂起前 deadline 拦在归档预同步。

        预同步发生在答案消费（deadline 延长）**之前**；若按未延长的 deadline
        检查，挂起时长超过 wall_clock 的恢复必然报"执行归档提交时已超过本轮
        时限"，延长逻辑没有机会执行。预同步须先用
        ``_extend_deadline_over_pause`` 把挂起时长加回再检查。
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
        对话引导成 read_working_draft/start_planning。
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

    def test_resume_note_is_neutral_for_planning_ask(self):
        """Ask 恢复注记只说明事实与资料复用，不代模型排步骤。"""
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
        assert "read_thread_research" in notes[0]["content"]
        assert "start_planning" not in notes[0]["content"]
        assert "read_working_draft" not in notes[0]["content"]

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
        """**合成** ask_user 调用缺交互现场 = 内核装配错误 → fail-closed。

        （模型**自主**调用的 ask_user 不走此路：provider 未识别为合法交互时
        以可修正工具错误返回，见 ``TestDirectAskUserIsCorrectable``——
        模型参数不合规就让整 Run 失败，对用户不可接受。）
        """
        class AskOnlyModel(FakeModel):
            async def step(self, request):
                # 合成形态的 id 前缀（adapter 生成 ask_user_<hex>）
                from Agent.runtime.models.model import ToolCallRequest as TCR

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
    """模型**自主**调用 ask_user（provider 未识别为合法交互）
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
        from Agent.runtime.models.model import ToolCallRequest as TCR
        from Agent.tests.contract._runtime_fakes import FakeModel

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
        assert "参数需通过校验" in content and "questions" in content
        # 模型实际看到的历史（pending_tool_results 投影）也必须是纠正文案；
        # executor 的“工具不存在”会让模型误判提问能力不可用。
        exchange = [entry for entry in final["model_history"]
                    if entry.get("kind") == "tool_exchange"][-1]
        result = exchange["results"][-1]
        visible = str(result.get("error_message") or result.get("content") or "")
        assert "提问卡能力正常" in visible and "工具不存在" not in visible

    def test_mixed_ask_batch_executes_tools_and_rejects_ask(self):
        """ask_user 与普通工具同批：普通工具照常执行，ask_user 得到
        “必须单独调用”的可纠正错误——任何调用都不被静默丢弃。"""
        from langgraph.checkpoint.memory import InMemorySaver

        from Agent.core.contracts import InMemoryRuntimeEventStore, for_testing
        from Agent.runtime import ModelResponse, RuntimeEventProjector, ToolExecutor
        from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
        from Agent.runtime.loop.agent_state import initial_agent_state
        from Agent.runtime.loop.support import LoopRuntimeContext
        from Agent.runtime.models.model import ToolCallRequest as TCR
        from Agent.tests.contract._runtime_fakes import FakeModel, make_tool

        reads: list[dict] = []

        async def _search(**kwargs):
            reads.append(kwargs)
            return {"results": ["ok"]}

        class MixedAskThenDone(FakeModel):
            async def step(self, request):
                if not request.pending_tool_results:
                    return ModelResponse(content="", tool_calls=[
                        TCR(tool_call_id="call_a", name="search",
                            arguments={"q": "x"}),
                        TCR(tool_call_id="call_b", name="ask_user",
                            arguments={"question": "几天行程？"})])
                return ModelResponse(content="好的", done=True, token_usage=1)

        rt = LoopRuntimeContext(
            model=MixedAskThenDone([]),
            executor=ToolExecutor([make_tool("search", _search)],
                                  default_timeout_seconds=10),
            projector=RuntimeEventProjector(InMemoryRuntimeEventStore()),
            limits=for_testing(), is_cancelled=lambda: False)
        ctx = KernelContext(rt=rt, run_id="r-ask-mixed", thread_id="t-ask-mixed")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        final = asyncio.run(graph.ainvoke(
            initial_agent_state(user_input="x", deadline_seconds=300),
            {"configurable": {"thread_id": "ckpt:r-ask-mixed"}},
            context=ctx, durability="sync"))
        assert reads, "同批普通工具必须真实执行，不得随提问一起丢弃"
        assert final["content_parts"][-1] == "好的"
        tool_messages = [m for m in final["messages"]
                         if type(m).__name__ == "ToolMessage"]
        by_id = {str(m.tool_call_id): str(m.content) for m in tool_messages}
        assert "results" in by_id["call_a"]
        assert "单独调用" in by_id["call_b"]

    def test_synthetic_ask_user_without_site_still_fails_closed(self):
        """合成调用（ask_user_ 前缀）缺现场 = 真装配错误 → CHECKPOINT_FAILURE。"""
        import pytest as _pytest

        from Agent.runtime.execution.errors import HarnessRuntimeError

        with _pytest.raises(HarnessRuntimeError) as exc:
            self._run(call_id="ask_user_abc123", arguments={"prompt": "x"},
                      run_id="r-ask-synth")
        assert "内核装配错误" in exc.value.error.message


class TestReceiptBasedCompletion:
    """终答由真实回执与状态决定：无需声明工具，也不因无关缺口判失败。"""

    def test_plain_final_answer_completes_without_claim_or_gap(self):
        model = FakeModel([
            ModelResponse(content="条件已收到，接下来可以继续完善。", done=True, token_usage=1),
        ])
        graph, adapter, ctx, store = _make_kernel(model)
        initial = {**_initial(), "planning_active": True}
        final = asyncio.run(graph.ainvoke(initial, _config(), context=ctx))
        assert final["terminal_payload"] == {}
        assert final["content_parts"] == ["条件已收到，接下来可以继续完善。"]
        assert final["working_receipts"] == {}
        assert model.steps_taken == 1

    def test_no_write_receipt_does_not_guess_operation_result_from_prose(self):
        """操作结果由真实回执决定；无回执时不解析模型措辞推断并改写。"""
        model = FakeModel([
            ModelResponse(content="第2天的安排已经改好并保存。", done=True, token_usage=1),
        ])
        graph, adapter, ctx, store = _make_kernel(model)
        initial = {**_initial(), "planning_active": True}
        final = asyncio.run(graph.ainvoke(initial, _config(), context=ctx))
        visible = "".join(e.payload.get("text", "") for e in store.list_events("r1")
                          if e.type is EventType.CONTENT_DELTA)
        assert visible == "第2天的安排已经改好并保存。"
        assert "系统核对" not in visible
        assert final["working_receipts"] == {}
        assert final["terminal_payload"] == {}

    def test_failed_last_edit_with_claim_is_corrected_even_after_earlier_success(self):
        async def edit(**kwargs):
            if kwargs.get("activity_id") == "bad":
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="活动引用不存在")
            return {"working_revision_id": "rev-1"}

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("ok", "update_activity", activity_id="a1")], token_usage=1),
            ModelResponse(tool_calls=[tool_call("bad", "update_activity", activity_id="bad")], token_usage=1),
            ModelResponse(content="两处都已改好并保存。", done=True, token_usage=1),
        ])
        graph, adapter, ctx, store = _make_kernel(model, tools=[make_tool("update_activity", edit)])
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        visible = "".join(e.payload.get("text", "") for e in store.list_events("r1")
                          if e.type is EventType.CONTENT_DELTA)
        assert "两处都已改好并保存。" in visible
        assert "系统核对" in visible and "未成功保存" in visible
        receipts = final["working_receipts"]
        assert receipts["write_status"] == "failed"
        assert receipts["unresolved_edit_failures"][0]["targets"] == ["activity:bad"]

    def test_unrelated_success_does_not_resolve_failed_target(self):
        async def edit(**kwargs):
            if kwargs.get("activity_id") == "bad":
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="活动引用不存在")
            return {"working_revision_id": "rev-2"}

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("bad", "update_activity", activity_id="bad")], token_usage=1),
            ModelResponse(tool_calls=[tool_call("ok", "update_activity", activity_id="other")], token_usage=1),
            ModelResponse(content="已保存。", done=True, token_usage=1),
        ])
        graph, adapter, ctx, store = _make_kernel(model, tools=[make_tool("update_activity", edit)])
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        receipts = final["working_receipts"]
        assert receipts["write_status"] == "ok"
        assert receipts["unresolved_edit_failures"] == [
            {"tool": "update_activity", "targets": ["activity:bad"], "error": "活动引用不存在"}]
        visible = "".join(e.payload.get("text", "") for e in store.list_events("r1")
                          if e.type is EventType.CONTENT_DELTA)
        assert "未成功保存" in visible

    def test_same_target_success_resolves_failed_edit(self):
        state = {"failed": True}

        async def edit(**kwargs):
            if state["failed"]:
                state["failed"] = False
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="参数不合法")
            return {"working_revision_id": "rev-2"}

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("bad", "update_activity", activity_id="a1")], token_usage=1),
            ModelResponse(tool_calls=[tool_call("retry", "update_activity", activity_id="a1")], token_usage=1),
            ModelResponse(content="已按你的要求保存好。", done=True, token_usage=1),
        ])
        graph, adapter, ctx, store = _make_kernel(model, tools=[make_tool("update_activity", edit)])
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        receipts = final["working_receipts"]
        assert receipts["write_status"] == "ok"
        assert "unresolved_edit_failures" not in receipts
        visible = "".join(e.payload.get("text", "") for e in store.list_events("r1")
                          if e.type is EventType.CONTENT_DELTA)
        assert "系统核对" not in visible
        assert "已按你的要求保存好。" in visible

    def test_more_than_eight_unresolved_failures_are_not_truncated(self):
        async def edit(**kwargs):
            if kwargs.get("activity_id") != "good":
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="活动引用不存在")
            return {"working_revision_id": "rev-final"}

        responses = []
        for index in range(9):
            responses.append(ModelResponse(tool_calls=[
                tool_call(f"bad{index}", "update_activity", activity_id=f"bad{index}")],
                token_usage=1))
        responses.append(ModelResponse(tool_calls=[
            tool_call("unrelated", "update_activity", activity_id="good")], token_usage=1))
        responses.append(ModelResponse(content="已全部改好并保存。", done=True, token_usage=1))
        graph, adapter, ctx, store = _make_kernel(
            FakeModel(responses), tools=[make_tool("update_activity", edit)])
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        failures = final["working_receipts"]["unresolved_edit_failures"]
        assert len(failures) == 9
        assert {row["targets"][0] for row in failures} == {f"activity:bad{i}" for i in range(9)}
        visible = "".join(e.payload.get("text", "") for e in store.list_events("r1")
                          if e.type is EventType.CONTENT_DELTA)
        assert "未成功保存" in visible

    def test_replace_day_resolves_failed_activity_edits_on_that_day(self):
        async def remove_activities(**kwargs):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="位置链冲突")

        async def replace_itinerary_days(**kwargs):
            return {"working_revision_id": "rev-2", "requirements_version": 1}

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call(
                "bad", "remove_activities", activity_id="a1", day_index=2)], token_usage=1),
            ModelResponse(tool_calls=[tool_call(
                "fix", "replace_itinerary_days", days=[
                    {"day_index": 2, "items": [{"kind": "rest", "title": "x"}]}])], token_usage=1),
            ModelResponse(content="第2天已改好并保存。", done=True, token_usage=1),
        ])
        graph, adapter, ctx, store = _make_kernel(model, tools=[
            make_tool("remove_activities", remove_activities),
            make_tool("replace_itinerary_days", replace_itinerary_days),
        ])
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        receipts = final["working_receipts"]
        assert "unresolved_edit_failures" not in receipts
        assert receipts["write_status"] == "ok"
        visible = "".join(e.payload.get("text", "") for e in store.list_events("r1")
                          if e.type is EventType.CONTENT_DELTA)
        assert "系统核对" not in visible

    def test_replace_day_keeps_failures_on_other_days_unresolved(self):
        async def remove_activities(**kwargs):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="位置链冲突")

        async def update_activity(**kwargs):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="活动时间重叠")

        async def replace_itinerary_days(**kwargs):
            return {"working_revision_id": "rev-2", "requirements_version": 1}

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call(
                "bad2", "remove_activities", activity_id="a1", day_index=2)], token_usage=1),
            ModelResponse(tool_calls=[tool_call(
                "bad3", "update_activity", activity_id="b1", day_index=3)], token_usage=1),
            ModelResponse(tool_calls=[tool_call(
                "fix", "replace_itinerary_days", days=[
                    {"day_index": 2, "items": [{"kind": "rest", "title": "x"}]}])], token_usage=1),
            ModelResponse(content="已保存全部修改。", done=True, token_usage=1),
        ])
        graph, adapter, ctx, store = _make_kernel(model, tools=[
            make_tool("remove_activities", remove_activities),
            make_tool("update_activity", update_activity),
            make_tool("replace_itinerary_days", replace_itinerary_days),
        ])
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        failures = final["working_receipts"]["unresolved_edit_failures"]
        assert len(failures) == 1
        assert set(failures[0]["targets"]) == {"activity:b1", "day:3"}
        visible = "".join(e.payload.get("text", "") for e in store.list_events("r1")
                          if e.type is EventType.CONTENT_DELTA)
        assert "未成功保存" in visible

    def test_empty_final_after_saved_edit_uses_saved_statement(self):
        async def edit(**kwargs):
            return {"working_revision_id": "rev-2", "requirements_version": 1,
                    "change_summary": {"saved_statement": "已把第2天调整为轻松参观；其余不变。"}}

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("edit", "update_activity", activity_id="a1")], token_usage=1),
            ModelResponse(content="", done=True, token_usage=1),
        ])
        graph, adapter, ctx, store = _make_kernel(model, tools=[make_tool("update_activity", edit)])
        asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        visible = "".join(e.payload.get("text", "") for e in store.list_events("r1")
                          if e.type is EventType.CONTENT_DELTA)
        assert "已把第2天调整为轻松参观" in visible


class TestPlanningSaveWrapup:
    def test_successful_edit_clears_stale_other_edit_failure_streak(self):
        """最后一次编辑成功即已保存，不得被先前其它编辑工具的失败计数反判。"""
        async def fail_update(**kwargs):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="字段不合法")

        async def save_update(**kwargs):
            return {"working_revision_id": "rev-1"}

        responses = [
            ModelResponse(tool_calls=[tool_call("bad", "update_activity", activity_id="a1")], token_usage=1),
            ModelResponse(tool_calls=[tool_call("save", "update_activity", activity_id="a1")], token_usage=1),
            ModelResponse(content="已保存修改。", done=True, token_usage=1),
        ]
        attempts = {"count": 0}

        async def update_activity(**kwargs):
            attempts["count"] += 1
            if attempts["count"] == 1:
                return await fail_update(**kwargs)
            return await save_update(**kwargs)

        graph, adapter, ctx, store = _make_kernel(FakeModel(responses), tools=[
            make_tool("update_activity", update_activity),
        ])
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        visible = "".join(event.payload.get("text", "") for event in store.list_events("r1")
                          if event.type is EventType.CONTENT_DELTA)
        assert final["tool_failure_streaks"] == {}
        assert final["terminal_payload"] == {}
        assert visible == "已保存修改。"
        assert "未成功保存" not in visible

    def test_complete_save_keeps_tools_available_for_incremental_refinement(self):
        """保存不结束执行：完整覆盖后仍允许研究/继续编辑，不隐藏工具。"""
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
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        assert len(saved) == 1 and len(refined) == 1 and len(research_calls) == 1
        assert all(allowed is None for allowed in seen_allowed)
        assert final["terminal_payload"] == {}
        assert final["content_parts"][-1] == "行程已保存。"

    def test_edit_after_complete_save_executes_without_hidden_tools(self):
        """完整保存后的下一轮编辑仍正常执行并产生新版本。"""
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
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        assert len(update_calls) == 1
        assert final["content_parts"][-1] == "已补充细节。"
        assert final["terminal_payload"] == {}


def test_not_ready_planning_mutation_does_not_start_delivery_obligation():
    """记录条件不自动产生交付义务；终答正常完成。"""
    async def start(**kwargs):
        return {"ready": False}

    model = FakeModel([
        ModelResponse(tool_calls=[tool_call("start", "start_planning")], token_usage=1),
        ModelResponse(content="先记录一下条件。", done=True, token_usage=1),
    ])
    graph, adapter, ctx, store = _make_kernel(
        model, tools=[make_tool("start_planning", start)])
    final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
    assert "planning_delivery_requested" not in final
    assert final["terminal_payload"] == {}
    assert final["content_parts"][-1] == "先记录一下条件。"


def test_ask_resume_in_planning_context_has_no_delivery_obligation():
    """Ask 恢复后规划上下文继续生效，但不建立交付义务或改写终态。"""
    model = FakeModel([
        ModelResponse(content="想确认一下", request_interaction=True,
                      interaction_prompt="玩几天？",
                      interaction_options=["2", "3"], token_usage=2),
        ModelResponse(content="按三天安排", done=True, token_usage=2),
    ])
    graph, adapter, ctx, store = _make_kernel(model)
    initial = {**_initial(), "planning_active": True}
    first = asyncio.run(graph.ainvoke(initial, _config(), context=ctx))
    assert first.get("__interrupt__")
    ctx2 = KernelContext(rt=ctx.rt, run_id=ctx.run_id, thread_id=ctx.thread_id,
                         resume_answer="3")
    adapter.kernel = ctx2
    final = asyncio.run(graph.ainvoke(Command(resume="3"), _config(), context=ctx2))
    assert "planning_delivery_requested" not in final
    assert final["terminal_payload"] == {}
    assert final["content_parts"][-1] == "按三天安排"


def test_ask_resume_after_skill_only_completes_plain_answer():
    model = FakeModel([
        ModelResponse(content="想确认一下", request_interaction=True,
                      interaction_prompt="玩几天？",
                      interaction_options=["2", "3"], token_usage=2),
        ModelResponse(content="可以先聊条件。", done=True, token_usage=2),
    ])
    graph, adapter, ctx, store = _make_kernel(model)
    initial = {**_initial(), "planning_active": True}
    first = asyncio.run(graph.ainvoke(initial, _config(), context=ctx))
    assert first.get("__interrupt__")
    ctx2 = KernelContext(rt=ctx.rt, run_id=ctx.run_id, thread_id=ctx.thread_id,
                         resume_answer="3")
    adapter.kernel = ctx2
    final = asyncio.run(graph.ainvoke(Command(resume="3"), _config(), context=ctx2))
    assert final["terminal_payload"] == {}
    assert final["content_parts"][-1] == "可以先聊条件。"


class TestNoWorkflowNudge:
    """取消“先落框架”的强制提示：是否先编辑由模型自主决定。"""

    def test_research_before_first_save_gets_no_workflow_note(self):
        async def research(**kwargs):
            return {"ok": True, "matches": []}

        async def edit(**kwargs):
            return {"ok": True, "working_revision_id": "rev-1"}

        model = FakeModel([
            ModelResponse(content="先查项目", tool_calls=[
                tool_call("c1", "query_heritage_graph", region="陕西")]),
            ModelResponse(content="保存框架", tool_calls=[
                tool_call("c2", "replace_itinerary_days", days=[])]),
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
        assert notes == []
        assert final["planning_has_revision"] is True


class TestWallClockGateBehavior:
    """墙钟收尾闸门：剩余不足安全下限不发起下一次模型调用；余量偏紧时压低输出上限。"""

    def test_near_deadline_stops_before_model_and_keeps_saved_write_notice(self):
        model = FakeModel([ModelResponse(content="不应被调用", done=True)])
        graph, adapter, ctx, store = _make_kernel(model)
        state = initial_agent_state(user_input="继续完善行程", deadline_seconds=10)
        state["working_receipts"] = {
            "write": {"revision_id": "rev-saved"},
            "write_status": "ok",
        }
        final = asyncio.run(graph.ainvoke(state, _config(), context=ctx))
        assert model.steps_taken == 0
        assert final["budget_exhausted"] is True
        note = final["content_parts"][-1]
        assert "剩余时间不足" in note and "本轮的修改已成功保存进你的行程" in note
        assert "继续" in note
        # 仍在活动墙钟内（10s 后到期），不是被过期检查抛错
        assert final.get("__error__") is None

    def test_expired_deadline_between_steps_stops_gracefully(self):
        """步骤之间已过截止点（工具批/归档耗时）也必须体面收尾，不落 FAILED。

        真实场景中曾出现：正文已提示可「继续」，但归档提交后的时限复查抛错，
        整个 Run 被映射为 failed 并丢失 resume_kind。现在统一由模型前
        闸门输出时间不足说明与预算中断标记。
        """
        model = FakeModel([ModelResponse(content="不应被调用", done=True)])
        graph, adapter, ctx, store = _make_kernel(model)
        state = initial_agent_state(user_input="继续完善行程", deadline_seconds=-1)
        final = asyncio.run(graph.ainvoke(state, _config(), context=ctx))
        assert model.steps_taken == 0
        assert final.get("__error__") is None
        assert final["budget_exhausted"] is True
        note = final["content_parts"][-1]
        assert "时间上限前剩余时间不足" in note and "继续" in note

    def test_remaining_time_keeps_full_step_output_budget(self):
        """墙钟只做是否发起调用的闸门；不再按 35 tok/s 压缩单步输出。"""
        seen = []
        model = FakeModel(
            [ModelResponse(content="收尾回答", done=True, token_usage=4)],
            on_step=lambda request: seen.append(request.budget.max_output_tokens))
        graph, adapter, ctx, store = _make_kernel(model)
        state = initial_agent_state(user_input="查询天气", deadline_seconds=60)
        final = asyncio.run(graph.ainvoke(state, _config(), context=ctx))
        assert model.steps_taken == 1
        assert seen == [16384]
        assert final["content_parts"][-1] == "收尾回答"

    def test_wall_clock_gate_has_stop_floor_and_keeps_base_output(self):
        from Agent.runtime.loop.policies.budget import _wall_clock_limits_for_remaining
        assert _wall_clock_limits_for_remaining(36, 36, 16384) == (True, 0)
        assert _wall_clock_limits_for_remaining(46, 36, 16384) == (False, 16384)
        assert _wall_clock_limits_for_remaining(10.2, 10, 4096) == (False, 4096)
        assert _wall_clock_limits_for_remaining(100, 10, 512) == (False, 512)


class TestWallClockMidCallDeadline:
    """模型调用中途撞上墙钟截止点：体面 incomplete 收尾，不落 FAILED。

    真实运行中单次模型生成耗时可接近墙钟，若调用再慢几秒会被
    provider 的 asyncio 超时截断并整轮 FAILED；此处与调用前闸门同口径：
    保留已保存成果、记入已发生预留费用、输出时间不足说明并允许「继续」。
    """

    class _DeadlineModel(FakeModel):
        async def step(self, request):
            self._cursor += 1
            if request.budget is not None:
                request.budget.record({"phase": "reserved", "call_id": "c-deadline",
                                       "reserved_tokens": 100})
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.RUN_LIMIT_EXCEEDED,
                message="本轮执行时间已到，尚未完成",
                details={"reason": "wall_clock_deadline"})

    @staticmethod
    def _run(planning):
        from Agent.core.contracts import for_testing
        from Agent.runtime import RuntimeEventProjector, ToolExecutor
        from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
        from Agent.runtime.loop.support import LoopRuntimeContext
        from Agent.runtime.models.auxiliary_model import AuxiliaryUsage

        model = TestWallClockMidCallDeadline._DeadlineModel([])
        store = InMemoryRuntimeEventStore()
        rt = LoopRuntimeContext(
            model=model, executor=ToolExecutor([], default_timeout_seconds=10),
            projector=RuntimeEventProjector(store), limits=for_testing(),
            is_cancelled=lambda: False, pending_model_usage=AuxiliaryUsage())
        ctx = KernelContext(rt=rt, run_id="r1", thread_id="t1")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        state = initial_agent_state(user_input="继续完善行程", deadline_seconds=600,
                                    planning_active=planning)
        state["working_receipts"] = {
            "write": {"revision_id": "rev-saved", "requirements_version": 1},
            "write_status": "ok",
        }
        return asyncio.run(graph.ainvoke(state, _config(), context=ctx))

    def test_planning_deadline_timeout_stops_gracefully_with_saved_notice(self):
        final = self._run(planning=True)
        assert final["budget_exhausted"] is True
        assert final["terminal_payload"] == {
            "business_outcome": "incomplete", "resume_kind": "planning_budget"}
        note = final["content_parts"][-1]
        assert "时间上限前剩余时间不足" in note
        assert "本轮的修改已成功保存进你的行程" in note
        assert "继续" in note
        # 调用中已发生的预留费用并入本轮用量，不因体面收尾漏记。
        assert final["total_tokens"] == 100
        assert final["model_steps"] == 1

    def test_non_planning_deadline_timeout_keeps_plain_stop_notice(self):
        final = self._run(planning=False)
        assert final["budget_exhausted"] is True
        assert final.get("terminal_payload") == {}
        note = final["content_parts"][-1]
        assert "时间上限前剩余时间不足" in note and "继续" in note
        assert "已保存的内容不会丢失" not in note


class TestSavedTaskWallClockUsage:
    """已保存任务触发墙钟限制：保留业务终态、不误记预算中断、pending 用量并入。"""

    @staticmethod
    def _task():
        from Agent.runtime.execution.task_policy import TaskContract
        return TaskContract(
            key="report", token_budget=600000, model_steps=35, tool_rounds=30,
            wall_seconds=900, reserve_tokens=64000, reserve_steps=3,
            reserve_seconds=90, output_tokens=16384,
            pending_instruction="", status="complete",
            summary="攻略已生成并保存，可作为最终攻略使用。",
            operation_id="op-saved",
            input_state={"source_revision_id": "rev-src",
                         "result_artifact_id": "art-1"},
        )

    class _Policy:
        def __init__(self, task):
            self.task = task
            self.settled = []

        def current(self, **kwargs):
            return self.task

        def activate_run(self, **kwargs):
            pass

        def rebind_open_operations(self, **kwargs):
            pass

        def settle(self, **kwargs):
            self.settled.append(kwargs)

        def recover(self):
            return []

    @classmethod
    def _run(cls, *, deadline_seconds, mid_call, task=None):
        from Agent.runtime import RuntimeEventProjector, ToolExecutor
        from Agent.runtime.models.auxiliary_model import AuxiliaryUsage
        from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
        from Agent.runtime.loop.support import LoopRuntimeContext

        task = task if task is not None else cls._task()
        policy = cls._Policy(task)
        pending = AuxiliaryUsage()
        pending.charge(37, 1)
        model = (TestWallClockMidCallDeadline._DeadlineModel([]) if mid_call
                 else FakeModel([ModelResponse(content="不应被调用", done=True)]))
        store = InMemoryRuntimeEventStore()
        rt = LoopRuntimeContext(
            model=model, executor=ToolExecutor([], default_timeout_seconds=10),
            projector=RuntimeEventProjector(store), limits=for_testing(),
            is_cancelled=lambda: False, pending_model_usage=pending,
            task_policy=policy)
        ctx = KernelContext(rt=rt, run_id="r1", thread_id="t1")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        state = initial_agent_state(user_input="继续完善攻略",
                                    deadline_seconds=deadline_seconds)
        final = asyncio.run(graph.ainvoke(state, _config(), context=ctx))
        return final, model, policy

    def test_pre_call_wall_clock_gate_keeps_saved_outcome_and_pending_usage(self):
        final, model, policy = self._run(deadline_seconds=10, mid_call=False)
        assert model.steps_taken == 0
        assert final["terminal_payload"] == {
            "operation_id": "op-saved", "business_outcome": "complete",
            "assessment": "complete"}
        assert not final.get("budget_exhausted")
        assert policy.settled == []
        note = final["content_parts"][-1]
        assert "攻略已生成并保存" in note
        assert note == self._task().summary
        # pending 账本并入本轮真实用量（37 tokens / 1 step），漏记会被测出。
        assert final["total_tokens"] == 37
        assert final["model_steps"] == 1

    def test_saved_task_skips_model_even_with_ample_time_and_preserves_prior_usage(self):
        final, model, policy = self._run(deadline_seconds=600, mid_call=True)
        assert model.steps_taken == 0
        assert final["terminal_payload"] == {
            "operation_id": "op-saved", "business_outcome": "complete",
            "assessment": "complete"}
        assert not final.get("budget_exhausted")
        assert policy.settled == []
        assert final["content_parts"][-1] == "攻略已生成并保存，可作为最终攻略使用。"
        # 已有的 37 必须结算；不应再产生一次调用的 100 预留。
        assert final["total_tokens"] == 37
        assert final["model_steps"] == 1

    def test_pending_task_wall_clock_note_is_declared_by_task(self):
        """非保存态任务的墙钟收尾文案由任务声明（TaskContract.wall_clock_note）。

        报告等任务在 TaskContract 声明自己的文案，内核闸门逐字消费，不在内核
        硬编码报告措辞。
        """
        from dataclasses import replace

        from Agent.orchestration.report.report_task_policy import REPORT_WALL_CLOCK_NOTE

        declared = replace(self._task(), status="pending", summary="",
                           wall_clock_note=REPORT_WALL_CLOCK_NOTE)
        final, model, _ = self._run(deadline_seconds=-1, mid_call=False, task=declared)
        assert model.steps_taken == 0
        assert final["content_parts"][-1] == REPORT_WALL_CLOCK_NOTE
        assert final.get("budget_exhausted") is True

    def test_pending_task_without_wall_clock_note_falls_back_to_generic(self):
        """未声明 wall_clock_note 的任务回退任务无关通用口径（不带领域词）。"""
        from dataclasses import replace

        undeclared = replace(self._task(), status="pending", summary="",
                             wall_clock_note="")
        final, model, _ = self._run(deadline_seconds=-1, mid_call=False, task=undeclared)
        note = final["content_parts"][-1]
        assert model.steps_taken == 0
        assert "时间上限前剩余时间不足" in note and "继续" in note
        assert "攻略" not in note and "报告" not in note


class TestReportTruncatedToolCallRetry:
    """报告保存调用被长度截断：不得把未执行工具当业务失败，应在任务内压缩重试。"""

    def test_truncated_report_tool_call_retries_once_without_user_visible_half_text(self):
        from Agent.runtime import RuntimeEventProjector, ToolExecutor
        from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
        from Agent.runtime.loop.support import LoopRuntimeContext
        from Agent.runtime.execution.task_policy import TaskContract
        from Agent.orchestration.report.report_task_policy import (
            REPORT_TRUNCATION_DECLARATIONS,
        )

        task = TaskContract(
            key="report", token_budget=600000, model_steps=35, tool_rounds=30,
            wall_seconds=900, reserve_tokens=64000, reserve_steps=3,
            reserve_seconds=90, output_tokens=16384,
            pending_instruction="", status="pending",
            summary="攻略还未保存。", operation_id="op-open",
            input_state={"source_revision_id": "rev-src"},
            retry_on_truncation=True,
            **REPORT_TRUNCATION_DECLARATIONS,
        )
        policy = TestSavedTaskWallClockUsage._Policy(task)
        model = FakeModel([
            ModelResponse(
                content="这里是尚未完成的报告正文",
                tool_calls=[tool_call("cutoff", "save_travel_report")],
                done=False, finish_reason="length", token_usage=8),
            ModelResponse(content="已按压缩要求重新组织报告。", done=True,
                          token_usage=4),
        ])
        store = InMemoryRuntimeEventStore()
        ctx_rt = LoopRuntimeContext(
            model=model,
            executor=ToolExecutor([], default_timeout_seconds=10),
            projector=RuntimeEventProjector(store),
            limits=for_testing(), is_cancelled=lambda: False,
            task_policy=policy)
        ctx = KernelContext(rt=ctx_rt, run_id="r1", thread_id="t1")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        state = initial_agent_state(user_input="生成攻略", deadline_seconds=600)
        final = asyncio.run(graph.ainvoke(state, _config(), context=ctx))

        assert model.steps_taken == 2
        assert EventType.TOOL_CALL not in _events(store)
        # 半截报告正文不投影给用户；第二次模型能看到压缩重试说明。
        assert "这里是尚未完成的报告正文" not in "".join(final["content_parts"])
        notes = [entry.get("content") for entry in final.get("model_history") or []
                 if entry.get("kind") == "system_note"]
        assert any("save_travel_report" in str(note) and "单步输出上限" in str(note)
                   for note in notes)
        assert final["length_continuations"] == 1

    def test_truncated_non_save_tool_names_actual_tool_in_retry_note(self):
        """报告阶段被截断的是其他只读工具时，提示不能误称 save_travel_report。"""
        from Agent.runtime import RuntimeEventProjector, ToolExecutor
        from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
        from Agent.runtime.loop.support import LoopRuntimeContext
        from Agent.runtime.execution.task_policy import TaskContract
        from Agent.orchestration.report.report_task_policy import (
            REPORT_TRUNCATION_DECLARATIONS,
        )

        task = TaskContract(
            key="report", token_budget=600000, model_steps=35, tool_rounds=30,
            wall_seconds=900, reserve_tokens=64000, reserve_steps=3,
            reserve_seconds=90, output_tokens=16384,
            pending_instruction="", status="pending",
            summary="攻略还未保存。", operation_id="op-open",
            input_state={"source_revision_id": "rev-src"},
            retry_on_truncation=True,
            **REPORT_TRUNCATION_DECLARATIONS,
        )
        policy = TestSavedTaskWallClockUsage._Policy(task)
        model = FakeModel([
            ModelResponse(
                content="正在读取资料",
                tool_calls=[tool_call("cutoff", "read_thread_research")],
                done=False, finish_reason="length", token_usage=8),
            ModelResponse(content="已重新整理。", done=True, token_usage=4),
        ])
        store = InMemoryRuntimeEventStore()
        ctx_rt = LoopRuntimeContext(
            model=model,
            executor=ToolExecutor([], default_timeout_seconds=10),
            projector=RuntimeEventProjector(store),
            limits=for_testing(), is_cancelled=lambda: False,
            task_policy=policy)
        ctx = KernelContext(rt=ctx_rt, run_id="r1", thread_id="t1")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        state = initial_agent_state(user_input="生成攻略", deadline_seconds=600)
        final = asyncio.run(graph.ainvoke(state, _config(), context=ctx))
        notes = [entry.get("content") for entry in final.get("model_history") or []
                 if entry.get("kind") == "system_note"]
        assert any("read_thread_research" in str(note)
                   and "save_travel_report" in str(note)
                   for note in notes)
        assert not any("在准备调用 save_travel_report 时" in str(note)
                       for note in notes)


class TestPlanningGapFinishGuard:
    """首次保存后仍有核心缺口：收尾前提醒一次，不把粗糙框架直接当终答。"""

    @pytest.mark.parametrize("earlier_write", [False, True])
    def test_reading_existing_gaps_does_not_replace_handoff(self, earlier_write):
        handoff = "三人轮流讲解、提问、核对。活动地点待定。"
        model = FakeModel([
            ModelResponse(content=handoff, done=True, token_usage=2),
            ModelResponse(content="与上面的交班词一致。", done=True, token_usage=2),
        ])
        graph, _, ctx, _ = _make_kernel(model)
        state = initial_agent_state(user_input="只读，给一段交班词", deadline_seconds=600,
                                    planning_active=True, planning_has_revision=True)
        state["working_receipts"] = {
            "read": {"revision_id": "rev-1", "requirements_version": 1},
            "delivery": {"revision_id": "rev-1", "arrangement_gaps": [
                {"day": 1, "title": "交流", "missing": ["place"]},
            ]},
        }
        if earlier_write:
            state["working_receipts"]["write"] = {"revision_id": "rev-0"}
        final = asyncio.run(graph.ainvoke(state, _config(), context=ctx))
        assert model.steps_taken == 1
        assert final["content_parts"] == [handoff]

    def test_location_gap_reminder_does_not_request_time_edits(self):
        model = FakeModel([
            ModelResponse(content="已保存。", done=True, token_usage=2),
            ModelResponse(content="地点仍待核实。", done=True, token_usage=2),
        ])
        graph, _, ctx, _ = _make_kernel(model)
        state = initial_agent_state(user_input="安排小组交流", deadline_seconds=600,
                                    planning_active=True, planning_has_revision=True)
        state["working_receipts"] = {
            "write": {"revision_id": "rev-1", "requirements_version": 1},
            "delivery": {"arrangement_gaps": [
                {"day": 1, "title": "交流", "missing": ["place"]},
            ]},
        }
        final = asyncio.run(graph.ainvoke(state, _config(), context=ctx))
        notes = [row["content"] for row in final["model_history"]
                 if row["kind"] == "system_note" and "收尾前核对" in row["content"]]
        assert len(notes) == 1 and "具体地点" in notes[0]
        assert "time_note" not in notes[0]
        assert final["content_parts"] == ["地点仍待核实。"]

    def test_saved_plan_with_gaps_gets_one_nudge_before_final_answer(self):
        model = FakeModel([
            ModelResponse(content="框架已保存，先这样。", done=True, token_usage=2),
            ModelResponse(content="已补充建议时间，无法确认的已说明。", done=True,
                          token_usage=2),
        ])
        graph, adapter, ctx, store = _make_kernel(model)
        state = initial_agent_state(
            user_input="帮我规划两天行程", deadline_seconds=600,
            planning_active=True, planning_has_revision=True)
        state["working_receipts"] = {
            "write": {"revision_id": "rev-1", "requirements_version": 1},
            "write_status": "ok",
            "delivery": {
                "arrangement_gaps": [{
                    "day": 1, "title": "前往耀州窑", "missing": ["start_time"],
                }],
            },
        }
        final = asyncio.run(graph.ainvoke(state, _config(), context=ctx))
        assert model.steps_taken == 2
        assert final.get("planning_gaps_nudged") is True
        # 首次终答不投影；第二次终答才是用户可见正文。
        assert final["content_parts"] == ["已补充建议时间，无法确认的已说明。"]
        notes = [entry.get("content") for entry in final.get("model_history") or []
                 if entry.get("kind") == "system_note"]
        assert any("核心安排缺建议时间" in str(note) and "具体地点" not in str(note)
                   and "不要仅保存粗糙框架就收尾" in str(note) for note in notes)


class TestRequirementReviewFinishGuard:
    """结构性需求更新后，模型不得未核对便直接收尾（服务端回执驱动一次提醒）。"""

    def test_new_requirements_take_precedence_over_old_plan_gaps(self):
        model = FakeModel([
            ModelResponse(content="已经保存。", done=True, token_usage=1),
            ModelResponse(content="人数变化后尚未复核，地点待定。", done=True, token_usage=1),
            ModelResponse(content="见上文。", done=True, token_usage=1),
        ])
        graph, _, ctx, _ = _make_kernel(model)
        state = initial_agent_state(user_input="人数改成三人", deadline_seconds=600,
                                    planning_active=True, planning_has_revision=True)
        state["working_receipts"] = {
            "write": {"revision_id": "old", "requirements_version": 1},
            "delivery": {"revision_id": "old", "arrangement_gaps": [
                {"day": 1, "title": "交流", "missing": ["place"]},
            ]},
            "requirements_review": {"requirements_version": 2,
                                    "review_fields": ["companion_count"]},
        }
        final = asyncio.run(graph.ainvoke(state, _config(), context=ctx))
        assert model.steps_taken == 2
        assert final["working_receipts"]["requirements_review"]["nudged"] is True
        assert not final.get("planning_gaps_nudged")
        assert final["content_parts"] == ["人数变化后尚未复核，地点待定。"]

    def test_structural_update_receipt_nudges_once_before_final_answer(self):
        async def update_draft(**kwargs):
            return {
                "version": 2,
                "working_plan_sync": {
                    "status": "needs_itinerary_review",
                    "changed_fields": ["travel_days"],
                    "review_fields": ["travel_days"],
                    "requires_itinerary_review": True,
                    "next_step": "读取当前工作稿，只调整受影响的日期/活动并保存，"
                                 "再提示用户生成攻略；不要直接生成报告或声称行程已核对。",
                },
            }

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call(
                "req", "update_draft", travel_days=2)], token_usage=1),
            ModelResponse(content="条件已更新，可以直接生成攻略。",
                          done=True, token_usage=1),
            ModelResponse(content="我先按最新条件调整受影响的一天。",
                          done=True, token_usage=1),
        ])
        graph, adapter, ctx, store = _make_kernel(model, tools=[
            make_tool("update_draft", update_draft)])
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        receipts = final["working_receipts"]
        assert receipts["requirements_review"]["review_fields"] == ["travel_days"]
        assert receipts["requirements_review"]["nudged"] is True
        # 首次未核对的终答不投影；提醒后的第二次终答才可见。
        assert final["content_parts"] == ["我先按最新条件调整受影响的一天。"]
        notes = [entry.get("content") for entry in final.get("model_history") or []
                 if entry.get("kind") == "system_note"]
        assert any("最新条件需要核对当前行程" in str(note)
                   and "travel_days" in str(note) for note in notes)

    def test_successful_edit_clears_requirements_review_receipt(self):
        async def update_draft(**kwargs):
            return {"version": 2, "working_plan_sync": {
                "status": "needs_itinerary_review",
                "review_fields": ["travel_days"], "changed_fields": ["travel_days"],
            }}

        async def replace_itinerary_days(**kwargs):
            return {"working_revision_id": "rev-2", "requirements_version": 2}

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call(
                "req", "update_draft", travel_days=2)], token_usage=1),
            ModelResponse(tool_calls=[tool_call(
                "edit", "replace_itinerary_days", days=[
                    {"day_index": 2, "items": [{"kind": "rest", "title": "休息"}]}])],
                token_usage=1),
            ModelResponse(content="已按两天条件调整并保存。", done=True, token_usage=1),
        ])
        graph, adapter, ctx, store = _make_kernel(model, tools=[
            make_tool("update_draft", update_draft),
            make_tool("replace_itinerary_days", replace_itinerary_days),
        ])
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        assert "requirements_review" not in final["working_receipts"]
        assert final["content_parts"] == ["已按两天条件调整并保存。"]


class TestAskAnswerRequirementReviewGuard:
    """Ask 答案改变结构条件后：核对结论进入 working_receipts 并在收尾前提醒。"""

    def test_pending_review_does_not_certify_legacy_write_version(self):
        from Agent.runtime.loop.policies.notes import _execution_facts_note

        state = {"planning_active": True, "working_receipts": {
            "write": {"revision_id": "abcd1234", "requirements_version": 4,
                      "saved_statement": "当前行程已更新"},
            "requirements_review": {"requirements_version": 4, "review_fields": ["plan_date"]}}}
        note = _execution_facts_note(state, None)
        assert "rev=abcd1234 需求v4" not in note and "当前行程已更新" not in note
        assert "待按最新条件核对" in note and "plan_date" in note

    def test_resume_with_structural_answer_sync_nudges_once(self):
        from dataclasses import replace

        model = FakeModel([
            ModelResponse(content="想确认一下", request_interaction=True,
                          interaction_prompt="玩几天？",
                          interaction_options=["3", "5"], token_usage=3),
            ModelResponse(content="已改为五天，可以直接生成攻略。",
                          done=True, token_usage=4),
            ModelResponse(content="我先按五天条件调整当前行程。",
                          done=True, token_usage=4),
        ])
        graph, adapter, ctx, store = _make_kernel(model)
        asyncio.run(graph.ainvoke(_initial("帮我规划"), _config(), context=ctx))
        rt2 = replace(ctx.rt, execution_context={
            "interaction_working_plan_sync": {
                "status": "needs_itinerary_review",
                "review_fields": ["travel_days"],
                "changed_fields": ["travel_days"],
                "requirements_version": 2,
                "next_step": "读取当前工作稿，只调整受影响的日期/活动并保存。",
            },
        })
        ctx2 = KernelContext(rt=rt2, run_id=ctx.run_id, thread_id=ctx.thread_id,
                             resume_answer="5")
        adapter.kernel = ctx2
        final = asyncio.run(graph.ainvoke(Command(resume="5"), _config(), context=ctx2))
        assert final["working_receipts"]["requirements_review"]["review_fields"] == ["travel_days"]
        assert final["working_receipts"]["requirements_review"]["nudged"] is True
        assert final["content_parts"][-1] == "我先按五天条件调整当前行程。"
        assert "可以直接生成攻略" not in "".join(final["content_parts"])
        notes = [entry.get("content") for entry in final.get("model_history") or []
                 if entry.get("kind") == "system_note"]
        assert any("最新条件需要核对当前行程" in str(note) and "travel_days" in str(note)
                   for note in notes)


class TestEmptyFinalDelivery:
    """模型提示一次后仍空终答：completed 不得留下空回复。"""

    def test_second_empty_done_gets_truthful_system_note(self):
        # 第一步空终答触发一次提示；第二步仍空终答 → 给出确定性事实说明。
        model = FakeModel([
            ModelResponse(content="", done=True, token_usage=2),
            ModelResponse(content="", done=True, token_usage=2),
        ])
        graph, adapter, ctx, store = _make_kernel(model)
        state = initial_agent_state(user_input="帮我规划两天行程", deadline_seconds=600,
                                    planning_active=True)
        final = asyncio.run(graph.ainvoke(state, _config(), context=ctx))
        assert model.steps_taken == 2
        assert len(final["content_parts"]) == 1
        note = final["content_parts"][0]
        assert "本轮没有生成可展示的回复" in note
        assert "还没有保存任何行程安排" in note
        assert "继续" in note
        assert final.get("terminal_payload") == {}

    def test_non_empty_final_has_no_empty_delivery_note(self):
        model = FakeModel([ModelResponse(content="两天行程建议如下。", done=True, token_usage=2)])
        graph, adapter, ctx, store = _make_kernel(model)
        final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
        assert final["content_parts"] == ["两天行程建议如下。"]
        assert "本轮没有生成可展示的回复" not in "".join(final["content_parts"])


def _working_plan_tool(name, func):
    from dataclasses import replace
    tool = make_tool(name, func, input_schema={"type": "object"})
    return replace(tool, descriptor=tool.descriptor.model_copy(
        update={"mutation_scope": "working_plan"}))


def test_version_bound_proposal_never_chains_with_another_write():
    called = []

    async def edit(**kwargs):
        called.append(kwargs)
        return {"working_revision_id": "unexpected"}

    model = FakeModel([
        ModelResponse(tool_calls=[tool_call("a", "update_activity"),
                                  tool_call("b", "apply_timeline")], token_usage=1),
        ModelResponse(content="没有保存。", done=True, token_usage=1),
    ])
    graph, _, ctx, store = _make_kernel(model, tools=[
        _working_plan_tool("update_activity", edit), _working_plan_tool("apply_timeline", edit)])
    asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
    assert not called
    results = [e for e in store.list_events("r1") if e.type is EventType.TOOL_RESULT]
    assert len(results) == 2 and not any(e.payload["ok"] for e in results)


def test_two_working_plan_edits_in_one_batch_are_chained_serially():
    """同批多条工作稿编辑：服务端按顺序串行应用并自动对齐版本链。"""
    calls = []

    async def edit_a(**kwargs):
        calls.append(("a", dict(kwargs)))
        return {"working_revision_id": "rev-2", "requirements_version": 1}

    async def edit_b(**kwargs):
        calls.append(("b", dict(kwargs)))
        return {"working_revision_id": "rev-3", "requirements_version": 1}

    model = FakeModel([
        ModelResponse(tool_calls=[
            tool_call("e1", "update_activity", expected_revision_id="rev-1",
                      expected_draft_version=1),
            tool_call("e2", "add_activities", expected_revision_id="rev-1",
                      expected_draft_version=1),
        ], token_usage=1),
        ModelResponse(content="两处都已改好。", done=True, token_usage=1),
    ])
    graph, adapter, ctx, store = _make_kernel(
        model, tools=[_working_plan_tool("update_activity", edit_a),
                      _working_plan_tool("add_activities", edit_b)])
    final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
    assert [name for name, _ in calls] == ["a", "b"]
    assert calls[0][1]["expected_revision_id"] == "rev-1"
    assert calls[1][1]["expected_revision_id"] == "rev-2"
    assert calls[1][1]["expected_draft_version"] == 1
    receipts = final["working_receipts"]
    assert receipts["write"]["revision_id"] == "rev-3"
    assert receipts["edit_successes"] == 2
    visible = "".join(e.payload.get("text", "") for e in store.list_events("r1")
                      if e.type is EventType.CONTENT_DELTA)
    assert "两处都已改好。" in visible


def test_working_plan_chain_aligns_after_failed_call():
    """同批中间一条失败不阻断后续调用对齐到最近成功版本。"""
    calls = []

    async def edit_a(**kwargs):
        calls.append(("a", dict(kwargs)))
        return {"working_revision_id": "rev-2", "requirements_version": 1}

    async def edit_b(**kwargs):
        calls.append(("b", dict(kwargs)))
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message="位置链冲突")

    async def edit_c(**kwargs):
        calls.append(("c", dict(kwargs)))
        return {"working_revision_id": "rev-3", "requirements_version": 1}

    model = FakeModel([
        ModelResponse(tool_calls=[
            tool_call("e1", "update_activity", expected_revision_id="rev-1",
                      expected_draft_version=1),
            tool_call("e2", "add_activities", expected_revision_id="rev-1",
                      expected_draft_version=1),
            tool_call("e3", "remove_activities", expected_revision_id="rev-1",
                      expected_draft_version=1),
        ], token_usage=1),
        ModelResponse(content="已处理。", done=True, token_usage=1),
    ])
    graph, _, ctx, _ = _make_kernel(
        model, tools=[_working_plan_tool("update_activity", edit_a),
                      _working_plan_tool("add_activities", edit_b),
                      _working_plan_tool("remove_activities", edit_c)])
    asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
    assert [name for name, _ in calls] == ["a", "b", "c"]
    assert calls[0][1]["expected_revision_id"] == "rev-1"
    assert calls[1][1]["expected_revision_id"] == "rev-2"
    assert calls[2][1]["expected_revision_id"] == "rev-2"
    assert calls[2][1]["expected_draft_version"] == 1


def test_same_batch_chain_does_not_override_explicit_other_version():
    """显式传入不同版本时不被链式改写，交给 CAS 失败（不盲目覆盖）。"""
    calls = []

    async def edit_a(**kwargs):
        calls.append(("a", dict(kwargs)))
        return {"working_revision_id": "rev-2", "requirements_version": 1}

    async def edit_b(**kwargs):
        calls.append(("b", dict(kwargs)))
        return {"working_revision_id": "rev-3", "requirements_version": 1}

    model = FakeModel([
        ModelResponse(tool_calls=[
            tool_call("e1", "update_activity", expected_revision_id="rev-1",
                      expected_draft_version=1),
            tool_call("e2", "add_activities", expected_revision_id="rev-old",
                      expected_draft_version=1),
        ], token_usage=1),
        ModelResponse(content="已处理。", done=True, token_usage=1),
    ])
    graph, adapter, ctx, store = _make_kernel(
        model, tools=[_working_plan_tool("update_activity", edit_a),
                      _working_plan_tool("add_activities", edit_b)])
    asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
    assert calls[1][1]["expected_revision_id"] == "rev-old"


def test_working_plan_chain_replay_reuses_effective_args_and_journal_receipts():
    """链执行后重入：第二次仍按改写后的 effective 参数命中回执，不误报指纹冲突。"""
    from datetime import datetime, timedelta, timezone
    from Agent.runtime.loop.agent_kernel.execution import execute_working_plan_chain
    from Agent.runtime.loop.support import LoopRuntimeContext
    from Agent.runtime.models.model import ToolCallRequest
    from Agent.runtime.checkpointing.tool_journal import InMemoryToolExecutionJournal

    calls = []

    async def edit_a(**kwargs):
        calls.append(("a", dict(kwargs)))
        return {"working_revision_id": "rev-2", "requirements_version": 1}

    async def edit_b(**kwargs):
        calls.append(("b", dict(kwargs)))
        return {"working_revision_id": "rev-3", "requirements_version": 1}

    store = InMemoryRuntimeEventStore()
    journal = InMemoryToolExecutionJournal()
    rt = LoopRuntimeContext(
        model=None,
        executor=ToolExecutor([
            _working_plan_tool("update_activity", edit_a),
            _working_plan_tool("add_activities", edit_b),
        ], default_timeout_seconds=10),
        projector=RuntimeEventProjector(store), limits=for_testing(),
        is_cancelled=lambda: False, actor_user_id="u1", execution_context={},
        tool_journal=journal, execution_attempt="att-1")
    ctx = KernelContext(rt=rt, run_id="r-chain", thread_id="t1")
    state = {"deadline": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()}
    original = [
        ToolCallRequest("e1", "update_activity", {
            "activity_id": "a1", "expected_revision_id": "rev-1",
            "expected_draft_version": 1}),
        ToolCallRequest("e2", "add_activities", {
            "activities": [{"day_index": 1, "kind": "rest", "title": "x"}],
            "expected_revision_id": "rev-1", "expected_draft_version": 1}),
    ]
    first = asyncio.run(execute_working_plan_chain(
        ctx, state, original, round_index=0, emitted=set(),
        tool_execution_context={}, prior_usage={}))
    assert all(result.ok for result, _ in first.values())
    assert calls[1][1]["expected_revision_id"] == "rev-2"

    calls.clear()
    second = asyncio.run(execute_working_plan_chain(
        ctx, state, original, round_index=0, emitted=set(),
        tool_execution_context={}, prior_usage={}))
    assert all(result.ok for result, _ in second.values())
    assert calls == []
    assert second["e2"][0].content["working_revision_id"] == "rev-3"


def test_read_receipt_without_working_revision_is_recorded_for_version_alignment():
    """首次规划 work draft 为空：read_working_draft 的 revision=None 也计入回执。"""
    async def read_draft(**kwargs):
        return {"stage": "empty_working_draft", "days": [],
                "working_revision_id": None, "requirements_version": 1}

    model = FakeModel([
        ModelResponse(tool_calls=[tool_call("r1", "read_working_draft")], token_usage=1),
        ModelResponse(content="ok", done=True, token_usage=1),
    ])
    graph, adapter, ctx, store = _make_kernel(
        model, tools=[make_tool("read_working_draft", read_draft)])
    final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
    assert final["working_receipts"]["read"] == {
        "revision_id": None, "requirements_version": 1}


def test_start_planning_receipt_seeds_empty_draft_version_for_edits():
    """start_planning 成功回执提供需求版本与空工作稿基线，编辑可省略版本参数。"""
    async def start(**kwargs):
        return {"ok": True, "created": True, "draft_id": "d1", "version": 2}

    model = FakeModel([
        ModelResponse(tool_calls=[tool_call("s1", "start_planning")], token_usage=1),
        ModelResponse(content="已记录，可以继续。", done=True, token_usage=1),
    ])
    graph, adapter, ctx, store = _make_kernel(
        model, tools=[make_tool("start_planning", start)])
    final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
    assert final["working_receipts"]["read"] == {
        "revision_id": None, "requirements_version": 2}


def test_execution_facts_note_reports_receipts_deadline_and_requires_planning():
    """A′执行事实注记：纯回执派生；非规划轮/空回执不注入。"""
    from datetime import timedelta
    from Agent.core.contracts import utc_now
    from Agent.runtime.loop.agent_kernel.steps import _execution_facts_note

    deadline = utc_now() + timedelta(seconds=200)
    # 固定参考时刻：剩余秒数取整不得依赖执行耗时（200s 边界会抖成 199s）。
    fixed_now = deadline - timedelta(seconds=200)
    planning_state = {
        "planning_active": True,
        "working_receipts": {
            "write": {"revision_id": "abcd1234-1111-2222-3333-444444444444",
                      "requirements_version": 2,
                      "saved_statement": "已保存第 1-2 天"},
            "write_status": "ok",
            "unresolved_edit_failures": [
                {"tool": "add_activities", "targets": ["day:2:add"],
                 "error": "活动时间重叠"}],
        },
    }
    note = _execution_facts_note(planning_state, deadline, now=fixed_now)
    assert note is not None and isinstance(note, str)
    assert "rev=abcd1234" in note and "需求v2" in note and "已保存第 1-2 天" in note
    assert "未消解的修改失败 1 项" in note and "活动时间重叠" in note
    assert "剩余约 200s" in note
    budget_note = _execution_facts_note(
        planning_state, deadline, now=fixed_now, remaining_tokens=98000, last_prompt_tokens=27000)
    assert "98000 tokens" in budget_note and "27000 tokens" in budget_note
    # 本轮无成功写入时如实说明，不冒充已有成果
    empty_note = _execution_facts_note(
        {"planning_active": True, "working_receipts": {"read": {}}}, deadline)
    assert "本轮尚无成功保存的工作稿修改" in empty_note
    # 首次规划尚无任何工作稿版本：提示先保存可用框架再继续查证；
    # 已有工作稿版本时不再重复该提示。
    no_revision_note = _execution_facts_note(
        {"planning_active": True, "working_receipts": {"read": {}},
         "planning_has_revision": False}, deadline)
    assert "尚未保存任何工作稿" in no_revision_note
    assert "缺口可留待补充" in no_revision_note
    with_revision_note = _execution_facts_note(
        {"planning_active": True, "working_receipts": {"read": {}},
         "planning_has_revision": True}, deadline)
    assert "尚未保存任何工作稿" not in with_revision_note
    # 规划已开始且有预算读数时，即使没有工作稿也能感知资源消耗。
    pending = _execution_facts_note({"planning_active": True}, deadline, remaining_tokens=45678)
    assert "45678" in pending and "尚未取得行程读写回执" in pending
    # 非规划轮或缺少回执和预算读数时不注入
    assert _execution_facts_note(
        {"planning_active": False, "working_receipts": planning_state["working_receipts"]},
        deadline) is None
    assert _execution_facts_note({"planning_active": True, "working_receipts": {}},
                                 deadline) is None


def test_replace_day_failure_not_resolved_by_narrow_activity_update():
    """整天替换失败只能由成功的整天替换消解；局部单条更新不能冒充整日已重排。"""
    async def replace_itinerary_days(**kwargs):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message="时间重叠")

    async def update_activity(**kwargs):
        return {"working_revision_id": "rev-2", "requirements_version": 1}

    model = FakeModel([
        ModelResponse(tool_calls=[tool_call(
            "bad", "replace_itinerary_days", days=[
                {"day_index": 2, "items": [{"kind": "rest", "title": "x"}]}])], token_usage=1),
        ModelResponse(tool_calls=[tool_call(
            "fix", "update_activity", activity_id="a1", day_index=2)], token_usage=1),
        ModelResponse(content="第2天已改好并保存。", done=True, token_usage=1),
    ])
    graph, adapter, ctx, store = _make_kernel(model, tools=[
        make_tool("replace_itinerary_days", replace_itinerary_days),
        make_tool("update_activity", update_activity),
    ])
    final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
    failures = final["working_receipts"]["unresolved_edit_failures"]
    assert len(failures) == 1 and failures[0]["tool"] == "replace_itinerary_days"
    assert failures[0]["targets"] == ["day:2"]
    visible = "".join(e.payload.get("text", "") for e in store.list_events("r1")
                      if e.type is EventType.CONTENT_DELTA)
    assert "未成功保存" in visible


def test_replace_tool_level_failure_resolved_by_same_tool_success():
    """失败调用未提取到日目标（tool:replace...）时，同工具后续成功可消解。"""
    async def replace_itinerary_days(**kwargs):
        if isinstance(kwargs.get("days"), str):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="参数不合法")
        return {"working_revision_id": "rev-2", "requirements_version": 1}

    model = FakeModel([
        ModelResponse(tool_calls=[tool_call(
            "bad", "replace_itinerary_days", days="不是数组")], token_usage=1),
        ModelResponse(tool_calls=[tool_call(
            "fix", "replace_itinerary_days", days=[
                {"day_index": 2, "items": [{"kind": "rest", "title": "x"}]}])], token_usage=1),
        ModelResponse(content="第2天已改好并保存。", done=True, token_usage=1),
    ])
    graph, adapter, ctx, store = _make_kernel(model, tools=[
        make_tool("replace_itinerary_days", replace_itinerary_days)])
    final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
    receipts = final["working_receipts"]
    assert "unresolved_edit_failures" not in receipts


def test_update_draft_success_marks_old_failures_stale_and_unblocks_report():
    """需求版本更新成功后旧失败标 stale：不阻断报告门槛与停止文案。"""
    from Agent.orchestration.report.report_delivery import ensure_no_unresolved_edits

    async def update_activity(**kwargs):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message="活动引用不存在")

    async def update_draft(**kwargs):
        return {"version": 2}

    model = FakeModel([
        ModelResponse(tool_calls=[tool_call(
            "bad", "update_activity", activity_id="a1", day_index=1)], token_usage=1),
        ModelResponse(tool_calls=[tool_call(
            "req", "update_draft", budget_range="5000 元")], token_usage=1),
        ModelResponse(content="需求已更新。", done=True, token_usage=1),
    ])
    graph, adapter, ctx, store = _make_kernel(model, tools=[
        make_tool("update_activity", update_activity),
        make_tool("update_draft", update_draft),
    ])
    final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
    receipts = final["working_receipts"]
    failures = receipts["unresolved_edit_failures"]
    assert failures and all(item.get("stale") is True for item in failures)
    ensure_no_unresolved_edits(receipts)


def test_multi_day_replace_failure_resolved_by_sequential_day_replaces():
    """多日整批替换失败后逐日成功替换：覆盖的日期从失败目标移除，剩余继续跟踪。"""
    async def replace_itinerary_days(**kwargs):
        days = kwargs.get("days") or []
        if len(days) > 1:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="第2天时间重叠")
        return {"working_revision_id": "rev-2", "requirements_version": 1}

    model = FakeModel([
        ModelResponse(tool_calls=[tool_call(
            "bad", "replace_itinerary_days", days=[
                {"day_index": 1, "items": []}, {"day_index": 2, "items": []}])], token_usage=1),
        ModelResponse(tool_calls=[tool_call(
            "fix1", "replace_itinerary_days", days=[
                {"day_index": 1, "items": [{"kind": "rest", "title": "x"}]}])], token_usage=1),
        ModelResponse(tool_calls=[tool_call(
            "fix2", "replace_itinerary_days", days=[
                {"day_index": 2, "items": [{"kind": "rest", "title": "y"}]}])], token_usage=1),
        ModelResponse(content="两天都已重排并保存。", done=True, token_usage=1),
    ])
    graph, adapter, ctx, store = _make_kernel(model, tools=[
        make_tool("replace_itinerary_days", replace_itinerary_days)])
    final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
    receipts = final["working_receipts"]
    assert "unresolved_edit_failures" not in receipts
    assert receipts["edit_successes"] == 2


def test_idempotent_update_draft_same_version_does_not_hide_failure():
    """版本没有推进的 update_draft/start_planning 回执不能把旧失败标 stale。"""
    async def read_working_draft(**kwargs):
        return {"working_revision_id": "rev-1", "requirements_version": 1}

    async def update_activity(**kwargs):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message="活动引用不存在")

    async def update_draft(**kwargs):
        return {"version": 1}

    model = FakeModel([
        ModelResponse(tool_calls=[tool_call("rd", "read_working_draft")], token_usage=1),
        ModelResponse(tool_calls=[tool_call(
            "bad", "update_activity", activity_id="a1", day_index=1)], token_usage=1),
        ModelResponse(tool_calls=[tool_call(
            "req", "update_draft", budget_range="5000 元")], token_usage=1),
        ModelResponse(content="已记录。", done=True, token_usage=1),
    ])
    graph, adapter, ctx, store = _make_kernel(model, tools=[
        make_tool("read_working_draft", read_working_draft),
        make_tool("update_activity", update_activity),
        make_tool("update_draft", update_draft),
    ])
    final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
    failures = final["working_receipts"]["unresolved_edit_failures"]
    assert failures and not any(item.get("stale") for item in failures)


def test_nonexistent_update_activity_target_resolved_by_later_success():
    """无效 activity_id 的失败不永久阻断：同工具后续成功修正后报告门槛放行。"""
    from Agent.orchestration.report.report_delivery import ensure_no_unresolved_edits

    async def update_activity(**kwargs):
        if kwargs.get("activity_id") == "ghost":
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="目标活动不存在或缺少 day_index；请用 read_working_draft 返回的 activity_id 与所属日序",
                details={"kind": "activity_target_not_found"})
        return {"working_revision_id": "rev-2", "requirements_version": 1}

    model = FakeModel([
        ModelResponse(tool_calls=[tool_call(
            "bad", "update_activity", activity_id="ghost")], token_usage=1),
        ModelResponse(tool_calls=[tool_call(
            "fix", "update_activity", activity_id="real", day_index=2,
            route_record_id="r2")], token_usage=1),
        ModelResponse(content="已修正并保存。", done=True, token_usage=1),
    ])
    graph, adapter, ctx, store = _make_kernel(model, tools=[
        make_tool("update_activity", update_activity)])
    final = asyncio.run(graph.ainvoke(_initial(), _config(), context=ctx))
    receipts = final["working_receipts"]
    assert "unresolved_edit_failures" not in receipts
    ensure_no_unresolved_edits(receipts)


class TestPlanningResearchBudget:
    """剩余时间用于提醒，允许在首次落稿前核实关键证据。"""

    @staticmethod
    def _run(initial, responses, tools=None, capture=None):
        model = FakeModel(responses, on_step=capture)
        graph, adapter, ctx, store = _make_kernel(model, tools=tools or [])
        final = asyncio.run(graph.ainvoke(initial, _config(), context=ctx))
        return final, store

    def test_unwritten_plan_shows_time_and_keeps_tools(self):
        seen = []
        final, store = self._run(
            initial_agent_state(user_input="帮我规划两日行程",
                                deadline_seconds=100, planning_active=True),
            [ModelResponse(content="先保存框架。", done=True, token_usage=1)],
            tools=[make_tool("replace_itinerary_days",
                             lambda **kwargs: {"working_revision_id": "rev-1"}),
                   make_tool("lookup_travel_route", lambda **kwargs: {"ok": True})],
            capture=lambda request: seen.append(request),
        )
        assert seen[0].allowed_tools is None
        history = seen[0].model_history or ()
        assert "本轮剩余约" in "".join(
            str(entry.get("content") or "") for entry in history
            if isinstance(entry, dict))
        assert final["terminal_payload"] == {}

    def test_research_available_when_revision_exists(self):
        seen = []
        final, store = self._run(
            initial_agent_state(user_input="继续完善行程", deadline_seconds=100,
                                planning_active=True, planning_has_revision=True),
            [ModelResponse(content="继续研究。", done=True, token_usage=1)],
            tools=[make_tool("lookup_travel_route", lambda **kwargs: {"ok": True})],
            capture=lambda request: seen.append(request),
        )
        assert seen[0].allowed_tools is None
        assert final["terminal_payload"] == {}

    def test_research_executes_before_first_save(self):
        research_calls = []

        async def research(**kwargs):
            research_calls.append(kwargs)
            return {"ok": True}

        final, store = self._run(
            initial_agent_state(user_input="帮我规划两日行程",
                                deadline_seconds=100, planning_active=True),
            [ModelResponse(tool_calls=[tool_call("r1", "lookup_travel_route",
                                                origin="西安", destination="延安")],
                           token_usage=1),
             ModelResponse(content="先保存已有安排。", done=True, token_usage=1)],
            tools=[make_tool("lookup_travel_route", research),
                   make_tool("replace_itinerary_days",
                             lambda **kwargs: {"working_revision_id": "rev-1"})],
        )
        assert len(research_calls) == 1
        results = [event.payload for event in store.list_events("r1")
                   if event.type is EventType.TOOL_RESULT]
        assert results and results[0].get("ok") is True

    def test_slow_research_crossing_half_deadline_preserves_access(self, monkeypatch):
        from datetime import datetime, timedelta
        from Agent.runtime.loop.agent_kernel import steps as steps_module
        from Agent.runtime.loop.support import LoopRuntimeContext

        state = initial_agent_state(user_input="帮我规划两日行程",
                                    deadline_seconds=100, planning_active=True)
        base = datetime.fromisoformat(state["deadline"]) - timedelta(seconds=100)
        clock = {"offset": 0.0}
        fake_now = lambda: base + timedelta(seconds=clock["offset"])
        monkeypatch.setattr(steps_module, "utc_now", fake_now)
        from Agent.runtime.loop.policies import budget as budget_policy
        monkeypatch.setattr(budget_policy, "utc_now", fake_now)
        from Agent.runtime.loop.policies import notes
        monkeypatch.setattr(notes, "utc_now", fake_now)
        seen, research_calls = [], []

        async def slow_research(**kwargs):
            research_calls.append(kwargs)
            clock["offset"] = 60.0  # 单次慢研究跨过 50% 墙钟
            return {"ok": True}

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call(
                "r1", "lookup_travel_route", origin="西安", destination="延安")],
                token_usage=1),
            ModelResponse(content="先保存已有框架。", done=True, token_usage=1),
        ], on_step=seen.append)
        store = InMemoryRuntimeEventStore()
        limits = for_testing().model_copy(
            update={"wall_clock_deadline_seconds": 100})
        rt = LoopRuntimeContext(
            model=model,
            executor=ToolExecutor([
                make_tool("lookup_travel_route", slow_research),
                make_tool("replace_itinerary_days",
                          lambda **kwargs: {"working_revision_id": "rev-1"}),
            ], default_timeout_seconds=10),
            projector=RuntimeEventProjector(store), limits=limits,
            is_cancelled=lambda: False)
        ctx = KernelContext(rt=rt, run_id="r1", thread_id="t1")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        final = asyncio.run(graph.ainvoke(state, _config(), context=ctx))

        assert len(research_calls) == 1
        assert len(seen) == 2
        assert seen[0].allowed_tools is None
        assert seen[1].allowed_tools is None
        history_text = "".join(
            str(entry.get("content") or "")
            for entry in (seen[1].model_history or ())
            if isinstance(entry, dict))
        assert "本轮剩余约 40s" in history_text
        assert final["terminal_payload"] == {}


class TestBudgetTightBeforeToolRound:
    """非任务轮临近预算上限时提前收起工具面，避免再发起工具后无额度作答。"""

    def test_helper_uses_real_prompt_and_requires_room_for_next_round(self):
        from types import SimpleNamespace
        from Agent.runtime.loop.agent_kernel.steps import (
            _budget_tight_for_next_tool_round,
        )

        receipts = SimpleNamespace(last_settled_prompt_tokens=None)
        rt = SimpleNamespace(usage_receipts=receipts, model=None)
        assert _budget_tight_for_next_tool_round(
            rt, token_budget=120000, segment_used=86000) is False
        receipts.last_settled_prompt_tokens = 29596
        # prompt_estimate=33692; next round needs input 33692 + min output 4096.
        # remaining=34000 is not enough for one more call after this step.
        assert _budget_tight_for_next_tool_round(
            rt, token_budget=120000, segment_used=86000) is True
        # remaining=80000 -> after this round 80000-37788=42212 >= 37788.
        assert _budget_tight_for_next_tool_round(
            rt, token_budget=120000, segment_used=40000) is False
        # bool/<=0 prompt tokens are not real provider settled observations.
        receipts.last_settled_prompt_tokens = True
        assert _budget_tight_for_next_tool_round(
            rt, token_budget=120000, segment_used=119000) is False

    def test_kernel_hides_tools_and_nudges_final_answer_when_budget_tight(self):
        from Agent.runtime.models.model_accounting import ModelUsageReceipts
        from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
        from Agent.runtime.loop.support import LoopRuntimeContext

        seen = []
        model = FakeModel([
            ModelResponse(content="基于已查资料给出完整回答。", done=True, token_usage=1),
        ], on_step=seen.append)
        store = InMemoryRuntimeEventStore()
        receipts = ModelUsageReceipts()
        receipts.record({"phase": "settled", "call_id": "c0",
                         "actual_tokens": 30000, "prompt_tokens": 29596})
        rt = LoopRuntimeContext(
            model=model, executor=ToolExecutor([
                make_tool("internet_search", lambda **kwargs: {"hits": []}),
            ], default_timeout_seconds=10),
            projector=RuntimeEventProjector(store), limits=for_testing(),
            is_cancelled=lambda: False, usage_receipts=receipts)
        ctx = KernelContext(rt=rt, run_id="r1", thread_id="t1")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        state = {**_initial("现场"), "total_tokens": 86000}
        final = asyncio.run(graph.ainvoke(state, _config(), context=ctx))

        assert len(seen) == 1
        assert seen[0].allowed_tools == ()
        history_text = "".join(
            str(entry.get("content") or "")
            for entry in (seen[0].model_history or ())
            if isinstance(entry, dict))
        assert "本轮不提供工具调用" in history_text
        assert "直接基于已经拿到的资料" in history_text
        assert final["content_parts"][-1] == "基于已查资料给出完整回答。"
        assert not final.get("budget_exhausted")

    @pytest.mark.parametrize("reply", ["write", "ask", "text"])
    def test_budget_close_is_enforced_on_return_before_dispatch(self, reply):
        from Agent.runtime.loop.support import LoopRuntimeContext
        from Agent.runtime.models.model_accounting import ModelUsageReceipts

        effects, requests = [], []

        async def change():
            effects.append("write")
            return {"saved": True}

        def observe(request):
            requests.append(request)
            if request.stream_sink:
                request.stream_sink("正常答复" if reply == "text" else "已修改")

        response = {
            "write": ModelResponse(content="已修改", streamed=True, token_usage=22,
                                   tool_calls=[tool_call("c1", "change")]),
            "ask": ModelResponse(request_interaction=True, interaction_prompt="确认？",
                                 interaction_options=["是", "否"], token_usage=22),
            "text": ModelResponse(content="正常答复", done=True, streamed=True, token_usage=22),
        }[reply]
        usage = ModelUsageReceipts()
        usage.record({"phase": "settled", "call_id": "c0",
                      "actual_tokens": 30000, "prompt_tokens": 29596})
        rt = LoopRuntimeContext(
            model=FakeModel([response, ModelResponse(content="额外步骤", done=True)], on_step=observe),
            executor=ToolExecutor([make_tool("change", change)], default_timeout_seconds=10),
            projector=RuntimeEventProjector(InMemoryRuntimeEventStore()), limits=for_testing(),
            is_cancelled=lambda: False, usage_receipts=usage)
        ctx = KernelContext(rt=rt, run_id="r1", thread_id="t1")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        final = asyncio.run(graph.ainvoke({**_initial("现场"), "total_tokens": 86000},
                                          _config(), context=ctx))
        assert not effects and len(requests) == 1 and requests[0].allowed_tools == ()
        assert final["total_tokens"] == 86022 and not final.get("tool_rounds")
        assert not final.get("__interrupt__")
        events = rt.projector.list_after("r1")
        assert not any(e.type in (EventType.TOOL_CALL, EventType.TOOL_RESULT) for e in events)
        parts = [e.payload["text"] for e in events if e.type is EventType.CONTENT_DELTA]
        assert parts == final["content_parts"] and len(parts) == 1
        if reply == "text":
            assert parts == ["正常答复"] and not final.get("budget_exhausted")
        else:
            assert final.get("budget_exhausted") and "未执行" in parts[0] and "已修改" not in parts[0]

    def test_budget_tight_suppresses_conflicting_deadline_notes(self):
        from Agent.runtime.models.model_accounting import ModelUsageReceipts
        from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
        from Agent.runtime.loop.agent_state import initial_agent_state
        from Agent.runtime.loop.support import LoopRuntimeContext

        seen = []
        model = FakeModel([
            ModelResponse(content="直接给出已有资料结论。", done=True, token_usage=1),
        ], on_step=seen.append)
        receipts = ModelUsageReceipts()
        receipts.record({"phase": "settled", "call_id": "c0",
                         "actual_tokens": 30000, "prompt_tokens": 29596})
        limits = for_testing().model_copy(
            update={"model_token_budget": 128000, "planning_token_budget": 128000})
        rt = LoopRuntimeContext(
            model=model, executor=ToolExecutor([
                make_tool("internet_search", lambda **kwargs: {"hits": []}),
            ], default_timeout_seconds=10),
            projector=RuntimeEventProjector(InMemoryRuntimeEventStore()), limits=limits,
            is_cancelled=lambda: False, usage_receipts=receipts)
        ctx = KernelContext(rt=rt, run_id="r1", thread_id="t1")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        # 普通问答且已用过工具：预算收紧与墙钟收尾提示本来会同时出现。
        state = initial_agent_state(
            user_input="直接回答", deadline_seconds=30)
        state["total_tokens"] = 86000
        state["tool_rounds"] = 1
        final = asyncio.run(graph.ainvoke(state, _config(), context=ctx))

        assert len(seen) == 1
        assert seen[0].allowed_tools == ()
        history_text = "".join(
            str(entry.get("content") or "")
            for entry in (seen[0].model_history or ())
            if isinstance(entry, dict))
        assert "本轮不提供工具调用" in history_text
        for conflicting in ("剩余时间不多", "优先把已确认的安排保存下来"):
            assert conflicting not in history_text
        assert final["content_parts"][-1] == "直接给出已有资料结论。"

    def test_planning_active_never_hides_tools_for_budget_tight(self):
        """有状态规划/工作稿修改不能在预算收紧时被关闭保存与核对工具。"""
        from Agent.runtime.models.model_accounting import ModelUsageReceipts
        from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
        from Agent.runtime.loop.agent_state import initial_agent_state
        from Agent.runtime.loop.support import LoopRuntimeContext

        seen = []
        model = FakeModel([
            ModelResponse(content="继续完成条件核对。", done=True, token_usage=1),
        ], on_step=seen.append)
        receipts = ModelUsageReceipts()
        receipts.record({"phase": "settled", "call_id": "c0",
                         "actual_tokens": 30000, "prompt_tokens": 29596})
        limits = for_testing().model_copy(
            update={"model_token_budget": 128000, "planning_token_budget": 128000})
        rt = LoopRuntimeContext(
            model=model, executor=ToolExecutor([
                make_tool("update_draft", lambda **kwargs: {"ok": True, "version": 2}),
            ], default_timeout_seconds=10),
            projector=RuntimeEventProjector(InMemoryRuntimeEventStore()), limits=limits,
            is_cancelled=lambda: False, usage_receipts=receipts)
        ctx = KernelContext(rt=rt, run_id="r1", thread_id="t1")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        state = initial_agent_state(
            user_input="核对行程", deadline_seconds=600, planning_active=True)
        state["total_tokens"] = 86000
        final = asyncio.run(graph.ainvoke(state, _config(), context=ctx))

        assert len(seen) == 1
        assert (seen[0].allowed_tools is None
                or "update_draft" in seen[0].allowed_tools)
        history_text = "".join(
            str(entry.get("content") or "")
            for entry in (seen[0].model_history or ())
            if isinstance(entry, dict))
        assert "本轮不提供工具调用" not in history_text
        assert final["content_parts"][-1] == "继续完成条件核对。"
