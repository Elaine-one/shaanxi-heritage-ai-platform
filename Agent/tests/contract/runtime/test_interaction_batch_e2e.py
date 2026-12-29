# -*- coding: utf-8 -*-
""" 多问题批量 ask —— 内核 + 门面端到端契约。

锁定：
1. 模型一次 ask_user 传 ``questions[]`` → 挂起现场的 interaction 带题目、
 顶层 prompt 由首题派生（交互事件由 harness 在持久化后按同一载荷投影，
 内核挂起时不提前发事件）；
2. 批量答案经门面 ``resume_answers`` 校验后渲染为编号文本喂下一模型步；
3. 数量不符/未知 id → VALIDATION_ERROR 且现场保持挂起（可重试）；
4. ``answer`` 与 ``answers`` 同时提供 → VALIDATION_ERROR；
5. 每批题数超限 → 挂起前 VALIDATION_ERROR；每 Run 题数累计超限 →
 RUN_LIMIT_EXCEEDED 并指明上限键。
"""

from __future__ import annotations

import asyncio

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from Agent.core.contracts import ErrorCode, InMemoryRuntimeEventStore, for_testing
from Agent.runtime import ModelResponse, RuntimeEventProjector, ToolExecutor
from Agent.runtime.execution.errors import HarnessRuntimeError
from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
from Agent.runtime.loop.agent_state import initial_agent_state
from Agent.runtime.loop.support import LoopRuntimeContext
from Agent.tests.contract._runtime_fakes import FakeModel


def _multi_question_response(*questions, content="请回答", token_usage=2):
    return ModelResponse(
        content=content, request_interaction=True,
        interaction_prompt=questions[0]["prompt"] if questions else "问",
        interaction_questions=tuple(questions), token_usage=token_usage)


def _kernel(model, *, limits=None, run_id="r-t3", thread_id="t-t3"):
    projector = RuntimeEventProjector(InMemoryRuntimeEventStore())
    rt = LoopRuntimeContext(
        model=model, executor=ToolExecutor([], default_timeout_seconds=10),
        projector=projector, limits=limits or for_testing(),
        is_cancelled=lambda: False)
    ctx = KernelContext(rt=rt, run_id=run_id, thread_id=thread_id)
    graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
    adapter.kernel = ctx
    return graph, ctx, projector


def _run(graph, ctx, state=None, input_=None):
    return asyncio.run(graph.ainvoke(
        input_ if input_ is not None else
        (state or initial_agent_state(user_input="规划", deadline_seconds=600)),
        {"configurable": {"thread_id": f"ckpt:{ctx.run_id}"}},
        context=ctx, durability="sync"))


class TestMultiQuestionSuspend:
    def test_questions_reach_interaction_suspend_payload(self):
        questions = (
            {"id": "departure", "prompt": "从哪出发？", "options": ["西安", "宝鸡"],
             "field": "departure_location"},
            {"id": "days", "prompt": "玩几天？", "allow_free_text": True},
        )
        model = FakeModel([_multi_question_response(*questions)])
        graph, ctx, projector = _kernel(model)
        asyncio.run(graph.ainvoke(
            initial_agent_state(user_input="规划", deadline_seconds=600),
            {"configurable": {"thread_id": "ckpt:r-t3"}},
            context=ctx, durability="sync"))
        snapshot = asyncio.run(graph.aget_state(
            {"configurable": {"thread_id": "ckpt:r-t3"}}))
        interaction = snapshot.values["interaction"]
        assert len(interaction["questions"]) == 2
        assert interaction["questions"][0]["id"] == "departure"
        assert interaction["questions"][1]["prompt"] == "玩几天？"
        # 顶层 prompt 由首题派生（旧消费者可读）
        assert interaction["prompt"] == "从哪出发？"
        # 内核不投影交互事件（挂起载荷经 interrupt 现场交给 harness，
        # 事件由 harness 在持久化后按同一字段投影）；挂起即发即失败。
        events = [e for e in projector.list_after("r-t3")
                  if e.type.value == "interaction_request"]
        assert events == []

    def test_batch_limit_rejects_before_suspend(self):
        questions = tuple({"id": f"q{i}", "prompt": f"问题{i}"} for i in range(5))
        model = FakeModel([_multi_question_response(*questions)])
        graph, ctx, _ = _kernel(model)
        with pytest.raises(HarnessRuntimeError) as exc:
            _run(graph, ctx)
        assert exc.value.code is ErrorCode.VALIDATION_ERROR
        assert exc.value.error.details["reason"] == "questions_over_batch_limit"

    def test_run_question_limit_cumulative(self):
        """两轮各 4 题：第二轮累计 8 > 上限 6 → RUN_LIMIT_EXCEEDED。

 走真实 resume 路径（不手工改 state——伪造挂起态会先被悬空调用检测
 拦截）。
 """
        from Agent.runtime.loop.loop import ControlledLoop

        limits = for_testing().model_copy(
            update={"interaction_max_questions_per_run": 6,
                    "interaction_max_questions_per_batch": 4})
        four = tuple({"id": f"q{i}", "prompt": f"问题{i}"} for i in range(4))
        model = FakeModel([
            _multi_question_response(*four),
            _multi_question_response(*four),
        ])
        loop = ControlledLoop(
            model=model, executor=ToolExecutor([], default_timeout_seconds=10),
            projector=RuntimeEventProjector(InMemoryRuntimeEventStore()),
            limits=limits, is_cancelled=lambda: False,
            checkpointer=InMemorySaver())
        first = asyncio.run(loop.run(run_id="r-cap", thread_id="t-cap",
                                     user_input="规划"))
        assert first.status.value == "waiting_for_user"
        second = asyncio.run(loop.run(
            run_id="r-cap", thread_id="t-cap", user_input="",
            resume_answers=tuple({"id": f"q{i}", "answer": "A"} for i in range(4))))
        # 第二轮 ask 触发累计上限 → Run 失败且明细指向上限键
        assert second.status.value == "failed"
        assert second.error is not None
        assert second.error.code is ErrorCode.RUN_LIMIT_EXCEEDED
        assert second.error.error.details["limit_key"] == (
            "AGENT_INTERACTION_MAX_QUESTIONS_PER_RUN")


class TestFacadeBatchResume:
    def _facade(self, model, *, limits=None):
        from Agent.runtime.loop.loop import ControlledLoop

        projector = RuntimeEventProjector(InMemoryRuntimeEventStore())
        return ControlledLoop(
            model=model,
            executor=ToolExecutor([], default_timeout_seconds=10),
            projector=projector, limits=limits or for_testing(),
            is_cancelled=lambda: False, checkpointer=InMemorySaver())

    def test_batch_answers_render_into_next_model_step(self):
        seen = []

        class RecordingModel(FakeModel):
            async def step(self, request):
                seen.append(request.user_input)
                return await super().step(request)

        questions = ({"id": "departure", "prompt": "从哪出发？"},
                     {"id": "days", "prompt": "玩几天？"})
        model = RecordingModel([
            _multi_question_response(*questions),
            ModelResponse(content="好的", done=True, token_usage=2),
        ])
        loop = self._facade(model)
        first = asyncio.run(loop.run(run_id="r-b1", thread_id="t-b1",
                                     user_input="规划"))
        assert first.status.value == "waiting_for_user"
        second = asyncio.run(loop.run(
            run_id="r-b1", thread_id="t-b1", user_input="",
            resume_answers=({"id": "departure", "answer": "西安"},
                            {"id": "days", "answer": "4天"})))
        assert second.status.value == "completed"
        # 答案按题目定义重排为编号文本
        assert seen[-1] == "1. 从哪出发？\n回答：西安\n\n2. 玩几天？\n回答：4天"

    def test_count_mismatch_keeps_site_suspended(self):
        questions = ({"id": "q1", "prompt": "问1"}, {"id": "q2", "prompt": "问2"})
        model = FakeModel([_multi_question_response(*questions),
                           ModelResponse(content="好", done=True)])
        loop = self._facade(model)
        asyncio.run(loop.run(run_id="r-b2", thread_id="t-b2", user_input="规划"))
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(loop.run(
                run_id="r-b2", thread_id="t-b2", user_input="",
                resume_answers=({"id": "q1", "answer": "A"},)))
        assert exc.value.code is ErrorCode.VALIDATION_ERROR
        assert exc.value.error.details["reason"] == "answers_count_mismatch"

    def test_answer_and_answers_both_provided_rejected(self):
        questions = ({"id": "q1", "prompt": "问1"},)
        model = FakeModel([_multi_question_response(*questions),
                           ModelResponse(content="好", done=True)])
        loop = self._facade(model)
        asyncio.run(loop.run(run_id="r-b3", thread_id="t-b3", user_input="规划"))
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(loop.run(
                run_id="r-b3", thread_id="t-b3", user_input="",
                resume_answer="A", resume_answers=({"id": "q1", "answer": "A"},)))
        assert exc.value.code is ErrorCode.VALIDATION_ERROR
        assert "只能提供其一" in exc.value.error.message

    def test_unknown_id_rejected(self):
        questions = ({"id": "q1", "prompt": "问1"},)
        model = FakeModel([_multi_question_response(*questions),
                           ModelResponse(content="好", done=True)])
        loop = self._facade(model)
        asyncio.run(loop.run(run_id="r-b4", thread_id="t-b4", user_input="规划"))
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(loop.run(
                run_id="r-b4", thread_id="t-b4", user_input="",
                resume_answers=({"id": "bogus", "answer": "A"},)))
        assert exc.value.error.details["reason"] == "answer_unknown_question"


class TestToolRoundRecoveryGuard:
    """批量答案不得与工具轮恢复混用（否则静默丢弃）。"""

    def test_resume_answers_with_restore_tool_round_rejected(self):
        from Agent.runtime.loop.loop import ControlledLoop

        loop = ControlledLoop(
            model=FakeModel([]), executor=ToolExecutor([], default_timeout_seconds=10),
            projector=RuntimeEventProjector(InMemoryRuntimeEventStore()),
            limits=for_testing(), is_cancelled=lambda: False,
            checkpointer=InMemorySaver())
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(loop.run(
                run_id="r-guard", thread_id="t-guard", user_input="",
                resume_answers=({"id": "q1", "answer": "A"},),
                restore_tool_round=True, restore_execution=True))
        # 两道门（run 外层"需显式执行回执站点" / _invoke 内"不能同时恢复
        # 交互和工具轮"）都会拒绝——语义都是**不静默丢弃批量答案**。
        assert exc.value.code is ErrorCode.CHECKPOINT_FAILURE
        assert "工具轮" in exc.value.error.message

    def test_mixed_recovery_hits_dedicated_guard_with_journal(self):
        """带 tool_journal 时走到专门的混用护栏（而非站点缺失门）。"""
        from Agent.runtime.loop.loop import ControlledLoop
        from Agent.runtime.checkpointing.tool_journal import InMemoryToolExecutionJournal

        loop = ControlledLoop(
            model=FakeModel([]), executor=ToolExecutor([], default_timeout_seconds=10),
            projector=RuntimeEventProjector(InMemoryRuntimeEventStore()),
            limits=for_testing(), is_cancelled=lambda: False,
            checkpointer=InMemorySaver(),
            tool_journal=InMemoryToolExecutionJournal())
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(loop.run(
                run_id="r-guard2", thread_id="t-guard2", user_input="",
                resume_answers=({"id": "q1", "answer": "A"},),
                restore_tool_round=True, restore_execution=True))
        assert exc.value.code is ErrorCode.CHECKPOINT_FAILURE
        assert "不能同时恢复交互和工具轮" in exc.value.error.message


class TestAskEvidenceToDraftChain:
    """批量 Ask 答案经结构化证据 → 模型命题提交 → 需求草稿最终状态。

    同一引文不能把已解析的人数改成其他题目中的数字。
    """

    @pytest.mark.parametrize("quote,value,expected_written", [
        ("2", 2, True),
        ("2", 3, False),
        ("5个人", 2, False),
    ])
    def test_answers_scope_to_question_and_reach_final_draft(
            self, quote, value, expected_written):
        from datetime import date

        from Agent.domain.planning_draft.planning import TravelPlanningCoordinator
        from Agent.runtime.loop.loop import ControlledLoop
        from Agent.tools.agent_tools import build_update_draft_tool
        from Agent.tests.contract._runtime_fakes import tool_call

        class Store:
            def __init__(self, draft):
                self.draft = draft

            def get(self, draft_id, actor_user_id):
                assert draft_id == self.draft.draft_id
                assert actor_user_id == self.draft.actor_user_id
                return self.draft

            def update(self, draft, *, expected_version):
                assert expected_version == self.draft.version
                self.draft = draft
                return draft

        draft = TravelPlanningCoordinator.create_draft(
            draft_id="draft-1", thread_id="t-people", actor_user_id="u1",
            favorites=[], selected_ids=[], today=date(2026, 9, 21))
        store = Store(draft)
        questions = (
            {"id": "people", "prompt": "几个人出行？", "field": "companion_count"},
            {"id": "room", "prompt": "住什么房？"},
        )
        model = FakeModel([
            _multi_question_response(*questions),
            ModelResponse(tool_calls=[tool_call(
                "u1", "update_draft", draft_id="draft-1",
                fields={"companion_count": {"value": value, "quote": quote}})],
                token_usage=1),
            ModelResponse(content="已记录。", done=True, token_usage=1),
        ])
        loop = ControlledLoop(
            model=model,
            executor=ToolExecutor([build_update_draft_tool(lambda: store)],
                                  default_timeout_seconds=10),
            projector=RuntimeEventProjector(InMemoryRuntimeEventStore()),
            limits=for_testing(), is_cancelled=lambda: False,
            actor_user_id="u1", checkpointer=InMemorySaver())
        first = asyncio.run(loop.run(
            run_id=f"r-people-{expected_written}", thread_id="t-people",
            user_input="想去西安看非遗"))
        assert first.status.value == "waiting_for_user"
        second = asyncio.run(loop.run(
            run_id=f"r-people-{expected_written}", thread_id="t-people", user_input="",
            resume_answers=({"id": "people", "answer": "2"},
                            {"id": "room", "answer": "3人间"})))
        assert second.status.value == "completed"
        entry = store.draft.requirements.entries.get("companion_count")
        if expected_written:
            assert entry is not None
            assert entry["value"] == 2
            assert entry["source"] == "user_input"
        else:
            assert entry is None


def test_same_offset_with_new_call_id_is_applied_once_per_user_turn():
    from Agent.domain.planning_draft.planning import TravelPlanningCoordinator
    from Agent.runtime.loop.loop import ControlledLoop
    from Agent.tests.contract._runtime_fakes import tool_call
    from Agent.tests.contract.runtime.test_agent_tools import FakeDraftStore, _make_draft
    from Agent.tools.agent_tools import build_update_draft_tool

    draft = TravelPlanningCoordinator.apply_updates(_make_draft(), [
        dict(field="travel_days", value=1, source="user_input")])
    store = FakeDraftStore(draft)
    observed = []

    def submit(call_id, days):
        return ModelResponse(tool_calls=[tool_call(call_id, "update_draft", draft_id="draft-1",
            fields={"travel_days": dict(kind="relative_offset", value=days, quote="多玩一天")})],
            token_usage=1)

    def observe(request):
        observed.extend(r.content for r in (request.pending_tool_results or ()) if r.ok)

    async def run():
        for rid, script, expected in [
                ("first", [submit("a", 2), submit("b", 2), submit("c", 3)], 2),
                ("next", [submit("d", 3)], 3)]:
            model = FakeModel([*script, ModelResponse(content="行程已调整", done=True,
                                                     token_usage=1)], on_step=observe)
            loop = ControlledLoop(model=model, executor=ToolExecutor(
                [build_update_draft_tool(lambda: store)], default_timeout_seconds=10),
                projector=RuntimeEventProjector(InMemoryRuntimeEventStore()),
                limits=for_testing(), is_cancelled=lambda: False,
                actor_user_id="u1", checkpointer=InMemorySaver())
            result = await loop.run(run_id=rid, thread_id="t1", user_input="多玩一天")
            assert result.status.value == "completed"
            assert store._draft.requirements.value_of("travel_days") == expected
            assert store._draft.version == draft.version + expected - 1

    asyncio.run(run())
    assert observed[0]["changed"] and not observed[1]["changed"]
    assert observed[2]["rejected"][0]["reason"] == "offset_already_applied"
    assert "server_value" not in observed[2]["rejected"][0]
    assert observed[-1]["changed"]
