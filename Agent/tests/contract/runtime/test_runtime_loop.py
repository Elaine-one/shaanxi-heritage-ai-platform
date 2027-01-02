# -*- coding: utf-8 -*-
"""受控执行循环测试（正式规格 §5：limit/timeout/retry/cancellation 可预测终止）。

使用确定性 fake model / fake tool，绝不调用真实模型或外部服务。
"""

import asyncio

import pytest

from Agent.core.contracts import (
    EventType,
    ErrorCode,
    InMemoryRuntimeEventStore,
    RunStatus,
    for_testing,
)
from Agent.runtime import (
    AsyncTool,
    ControlledLoop,
    HarnessRuntimeError,
    ModelResponse,
    RuntimeEventProjector,
    ToolExecutor,
)

from Agent.tests.contract._runtime_fakes import FakeModel, make_tool, tool_call


async def _noop(**kwargs):
    return {"ok": True}


def _make_loop(model, tools=None, limits=None, is_cancelled=None, store=None):
    store = store or InMemoryRuntimeEventStore()
    projector = RuntimeEventProjector(store)
    executor = ToolExecutor(tools or [], default_timeout_seconds=10)
    loop = ControlledLoop(
        model=model,
        executor=executor,
        projector=projector,
        limits=limits or for_testing(),
        is_cancelled=is_cancelled or (lambda: False),
    )
    return loop, store


class TestLoopSimpleCompletion:
    def test_content_then_done(self):
        model = FakeModel([
            ModelResponse(content="你好", token_usage=10),
            ModelResponse(content="", done=True, token_usage=5),
        ])
        loop, store = _make_loop(model)
        result = asyncio.run(loop.run(
            run_id="r1", thread_id="t1", user_input="hi",
        ))
        assert result.status is RunStatus.COMPLETED
        assert result.content == "你好"
        assert result.total_tokens == 15
        # terminal done 事件存在
        types = [e.type for e in store.list_events("r1")]
        assert types.count(EventType.DONE) == 1
        assert types.count(EventType.CONTENT_DELTA) == 1

    def test_event_ids_monotonic_in_run(self):
        model = FakeModel([
            ModelResponse(content="a", token_usage=1),
            ModelResponse(content="b", token_usage=1),
            ModelResponse(done=True, token_usage=1),
        ])
        loop, store = _make_loop(model)
        asyncio.run(loop.run(run_id="r1", thread_id="t1", user_input="x"))
        events = store.list_events("r1")
        ids = [e.event_id for e in events]
        assert ids == sorted(ids)
        assert len(ids) == 3

    def test_cursor_read_after(self):
        model = FakeModel([
            ModelResponse(content="a", token_usage=1),
            ModelResponse(content="b", token_usage=1),
            ModelResponse(done=True, token_usage=1),
        ])
        loop, store = _make_loop(model)
        asyncio.run(loop.run(run_id="r1", thread_id="t1", user_input="x"))
        after = store.list_events("r1", after_event_id=1)
        assert [e.event_id for e in after] == [2, 3]


class TestLoopLimits:
    def test_max_model_steps_terminates_failed(self):
        # 模型永不结束 -> 触发 max_model_steps 上限
        model = FakeModel([ModelResponse(content="循环", token_usage=10)] * 100)
        limits = for_testing()
        limits = limits.model_copy(update={"max_model_steps": 3})
        loop, store = _make_loop(model, limits=limits)
        result = asyncio.run(loop.run(run_id="r1", thread_id="t1", user_input="x"))
        assert result.status is RunStatus.FAILED
        assert result.error is not None
        assert "最大模型步数" in result.error.error.message
        types = [e.type for e in store.list_events("r1")]
        assert EventType.ERROR in types

    def test_max_tool_rounds_terminates_failed(self):
        # 每轮都发工具调用且不结束 -> 触发 max_tool_rounds
        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("c1", "t")], token_usage=1),
        ] * 100)
        limits = for_testing().model_copy(update={"max_tool_rounds": 2})
        loop, _ = _make_loop(model, tools=[make_tool("t", _noop)], limits=limits)
        result = asyncio.run(loop.run(run_id="r1", thread_id="t1", user_input="x"))
        assert result.status is RunStatus.FAILED
        assert "最大工具轮数" in result.error.error.message



class TestLoopCancellation:
    def test_cancelled_after_tool_timeout_does_not_dispatch_or_acknowledge_a_retry(self):
        entered = []

        async def lookup():
            entered.append(True)
            if len(entered) == 1:
                raise asyncio.TimeoutError
            return {"unexpected": True}

        model = FakeModel([ModelResponse(tool_calls=[tool_call("c1", "lookup")], token_usage=1)])
        loop, store = _make_loop(model, [make_tool("lookup", lookup, retryable=True)],
                                 is_cancelled=lambda: bool(entered))
        result = asyncio.run(loop.run(run_id="r1", thread_id="t1", user_input="查询"))
        assert result.status is RunStatus.CANCELLED
        assert result.error.code is ErrorCode.RUN_CANCELLED
        assert len(entered) == 1
        assert not any(e.type == EventType.TOOL_RESULT and e.payload.get("ok")
                       for e in store.list_events("r1"))

    def test_cancelled_mid_loop(self):
        cancelled = {"flag": False}

        def set_cancelled(_req):
            cancelled["flag"] = True

        model = FakeModel(
            script=[
                ModelResponse(content="a", token_usage=1),
                ModelResponse(content="b", token_usage=1),
                ModelResponse(done=True, token_usage=1),
            ],
            on_step=set_cancelled,  # 第一步后即置取消标志
        )
        loop, store = _make_loop(model, is_cancelled=lambda: cancelled["flag"])
        result = asyncio.run(loop.run(run_id="r1", thread_id="t1", user_input="x"))
        assert result.status is RunStatus.CANCELLED
        assert result.error.code is ErrorCode.RUN_CANCELLED

    def test_interaction_pauses_run(self):
        model = FakeModel([
            ModelResponse(
                request_interaction=True, interaction_prompt="确认出发？",
                interaction_options=["是", "否"], token_usage=5,
            ),
        ])
        loop, store = _make_loop(model)
        result = asyncio.run(loop.run(run_id="r1", thread_id="t1", user_input="x"))
        assert result.status is RunStatus.WAITING_FOR_USER
        assert result.interaction is not None
        assert result.interaction.run_id == "r1"
        assert result.interaction.thread_id == "t1"
        types = [e.type for e in store.list_events("r1")]
        # 内核不投影交互事件（harness 在 pending interaction 持久化后投影）
        assert EventType.INTERACTION_REQUEST not in types

    def test_interaction_payload_safe(self):
        """§6：interaction 不包含思维链/内部 prompt 之外的敏感字段。"""
        model = FakeModel([
            ModelResponse(request_interaction=True, interaction_prompt="确认", token_usage=1),
        ])
        loop, _ = _make_loop(model)
        result = asyncio.run(loop.run(run_id="r1", thread_id="t1", user_input="x"))
        payload = result.interaction
        assert payload.prompt == "确认"
        assert "chain_of_thought" not in payload.prompt


class TestLoopToolIntegration:
    def test_tool_result_fed_to_next_model_step(self):
        seen = []

        def record(req):
            seen.append(req)

        model = FakeModel(
            script=[
                ModelResponse(
                    tool_calls=[tool_call("c1", "t", query="皮影")],
                    token_usage=1,
                ),
                ModelResponse(done=True, token_usage=1),
            ],
            on_step=record,
        )
        loop, store = _make_loop(model, tools=[make_tool("t", _noop)])
        result = asyncio.run(loop.run(run_id="r1", thread_id="t1", user_input="x"))
        assert result.status is RunStatus.COMPLETED
        # 第一轮无回填；第二轮必须同时携带结果与同一 tool_call_id 的
        # 完整调用 envelope，供严格 provider 发送真实 arguments，而不是 {}。
        assert len(seen[0].pending_tool_results) == 0
        assert seen[0].prior_tool_calls == ()
        assert len(seen[1].pending_tool_results) == 1
        assert len(seen[1].prior_tool_calls) == 1
        assert seen[1].prior_tool_calls[0].tool_call_id == "c1"
        assert dict(seen[1].prior_tool_calls[0].arguments) == {"query": "皮影"}
        assert seen[0].remaining_wall_clock_seconds is not None
        assert seen[1].remaining_wall_clock_seconds is not None
        types = [e.type for e in store.list_events("r1")]
        assert EventType.TOOL_CALL in types
        assert EventType.TOOL_RESULT in types

    def test_parallel_tool_calls_emitted(self):
        model = FakeModel([
            ModelResponse(
                tool_calls=[tool_call("a", "ta"), tool_call("b", "tb")],
                token_usage=1,
            ),
            ModelResponse(done=True, token_usage=1),
        ])
        loop, store = _make_loop(
            model,
            tools=[make_tool("ta", _noop), make_tool("tb", _noop)],
        )
        result = asyncio.run(loop.run(run_id="r1", thread_id="t1", user_input="x"))
        assert result.status is RunStatus.COMPLETED
        tool_calls = [e for e in store.list_events("r1") if e.type is EventType.TOOL_CALL]
        assert len(tool_calls) == 2
        assert {e.correlation_id for e in tool_calls} == {"a", "b"}


# ── 流式 delta 上抛（ delta 经 loop 进 RuntimeEvent） ────────


class _StreamingFakeModel:
    """流式替身：step 内经 ``request.stream_sink`` 逐段上抛文本增量。

 镜像生产链路语义：provider 流聚合期间把 delta 上抛给 loop 注入的
 sink（per-call），聚合完成后仍返回完整 ``ModelResponse``（含
 ``streamed=True`` 标记，loop 据此跳过整块 content_delta）。
 """

    def __init__(self, chunks, *, done=True, tool_calls=None):
        self._chunks = list(chunks)
        self._done = done
        self._tool_calls = list(tool_calls or [])

    async def step(self, request):
        sink = getattr(request, "stream_sink", None)
        if sink is not None:
            for chunk in self._chunks:
                sink(chunk)
        return ModelResponse(
            content="".join(self._chunks),
            tool_calls=list(self._tool_calls),
            done=self._done and not self._tool_calls,
            streamed=True,
        )


class TestLoopStreamingDelta:
    def test_streaming_step_emits_multiple_deltas_monotonic(self):
        model = _StreamingFakeModel(["你好", "，", "世界"])
        loop, store = _make_loop(model)
        result = asyncio.run(loop.run(
            run_id="r1", thread_id="t1", user_input="hi",
        ))
        assert result.status is RunStatus.COMPLETED
        events = store.list_events("r1")
        deltas = [e for e in events if e.type is EventType.CONTENT_DELTA]
        assert [e.payload["text"] for e in deltas] == ["你好", "，", "世界"]
        # event_id 全局单调（含 done 在内无重复）
        ids = [e.event_id for e in events]
        assert ids == sorted(ids)
        assert len(ids) == len(set(ids))
        assert sum(1 for e in events if e.type is EventType.DONE) == 1

    def test_streaming_delta_concatenation_matches_content(self):
        chunks = ["西安", "三日", "行程"]
        model = _StreamingFakeModel(chunks)
        loop, store = _make_loop(model)
        result = asyncio.run(loop.run(
            run_id="r1", thread_id="t1", user_input="hi",
        ))
        deltas = "".join(
            e.payload["text"]
            for e in store.list_events("r1")
            if e.type is EventType.CONTENT_DELTA
        )
        assert deltas == "".join(chunks)
        assert deltas == result.content  # 过程投影与最终正文同源

    def test_streaming_step_with_tool_calls_keeps_join(self):
        # 流式步携带 tool call：delta 照常上抛，tool 聚合/join 语义不变。
        # （第二段脚本曾用"零正文 done"收尾——那现在是静默收尾护栏的拦截面，
        # 工具轮之后应以有正文收尾，delta 顺延为两段。）
        model = _ScriptedStreamingModel([
            _StreamingFakeModel(["查一下"], tool_calls=[tool_call("a", "ta")]),
            FakeModel([ModelResponse(content="查好了。", done=True, token_usage=1)]),
        ])
        loop, store = _make_loop(model, tools=[make_tool("ta", _noop)])
        result = asyncio.run(loop.run(
            run_id="r1", thread_id="t1", user_input="x",
        ))
        assert result.status is RunStatus.COMPLETED
        types = [e.type for e in store.list_events("r1")]
        assert EventType.TOOL_CALL in types and EventType.TOOL_RESULT in types
        deltas = [e for e in store.list_events("r1")
                  if e.type is EventType.CONTENT_DELTA]
        assert [e.payload["text"] for e in deltas] == ["查一下", "查好了。"]

    def test_streaming_deltas_precede_done_event(self):
        model = _StreamingFakeModel(["a", "b"])
        loop, store = _make_loop(model)
        asyncio.run(loop.run(run_id="r1", thread_id="t1", user_input="x"))
        events = store.list_events("r1")
        delta_ids = [e.event_id for e in events
                     if e.type is EventType.CONTENT_DELTA]
        done_ids = [e.event_id for e in events if e.type is EventType.DONE]
        assert max(delta_ids) < min(done_ids)

    def test_non_streaming_model_keeps_single_block_semantics(self):
        # 非流式模型（未消费 sink、未标 streamed）：现状整块语义不变。
        model = FakeModel([ModelResponse(content="整块", token_usage=1),
                           ModelResponse(done=True, token_usage=1)])
        loop, store = _make_loop(model)
        result = asyncio.run(loop.run(
            run_id="r1", thread_id="t1", user_input="hi",
        ))
        deltas = [e for e in store.list_events("r1")
                  if e.type is EventType.CONTENT_DELTA]
        assert [e.payload["text"] for e in deltas] == ["整块"]
        assert result.content == "整块"


class _ScriptedStreamingModel:
    """按步轮换的流式模型替身（首步流式+tool call，后续步普通）。"""

    def __init__(self, steps):
        self._steps = list(steps)

    async def step(self, request):
        model = self._steps.pop(0)
        return await model.step(request)


def test_planning_limits_are_wired_for_tool_rounds_and_review_budget():
    from types import SimpleNamespace

    from Agent.runtime.loop.support import _segment_budget, _tool_round_limit

    limits = for_testing().model_copy(update={
        "max_tool_rounds": 15,
        "max_planning_tool_rounds": 30,
        "planning_token_budget": 409600,
    })
    rt = SimpleNamespace(limits=limits)
    assert _tool_round_limit(rt, {"tool_round_limit": 15}) == 15
    assert _tool_round_limit(
        rt, {"tool_round_limit": 15, "planning_active": True}) == 30
    assert _tool_round_limit(
        rt, {"tool_round_limit": 15}, SimpleNamespace(tool_rounds=7)) == 7
    assert _segment_budget(rt, {"planning_active": True}, None) == 409600
    assert _segment_budget(rt, {}, None) == limits.model_token_budget


def test_task_can_share_planning_ceiling_without_resetting_spend():
    from types import SimpleNamespace
    from Agent.runtime.loop.support import _segment_budget

    limits = for_testing().model_copy(update={"planning_token_budget": 800000})
    rt = SimpleNamespace(limits=limits)
    task = SimpleNamespace(key="writing", token_budget=600000, share_planning_budget=True)
    state = {"planning_active": True, "total_tokens": 550000}
    assert _segment_budget(rt, state, task) == 800000
    # 提前转入撰写时仍只允许任务自己的增量。重放或重试不得滚动增加。
    state["total_tokens"] = 50000
    cap = _segment_budget(rt, state, task)
    assert cap == 650000
    state.update(task_policy_key="writing", task_token_budget=cap, total_tokens=600000)
    assert _segment_budget(rt, state, task) == cap
    assert _segment_budget(rt, {}, task) == 600000
    resumed = {"planning_active": True, "segment_token_base": 700000, "total_tokens": 850000}
    assert _segment_budget(rt, resumed, task) == 1450000
    small = SimpleNamespace(limits=limits.model_copy(update={"planning_token_budget": 300000}))
    assert _segment_budget(small, resumed, task) == 1000000
    assert _segment_budget(small, {"total_tokens": 50000}, task) == 600000
    task.share_planning_budget = False
    assert _segment_budget(rt, state, task) == 600000
