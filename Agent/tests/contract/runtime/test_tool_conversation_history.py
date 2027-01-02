"""同一 Run 的有序工具研究上下文及恢复边界。"""

from __future__ import annotations

import asyncio
import json

import pytest

from langgraph.checkpoint.memory import InMemorySaver

from Agent.core.contracts import (
    ErrorCode,
    InMemoryRuntimeEventStore,
    RunStatus,
    for_testing,
)
from Agent.runtime import (
    ControlledLoop,
    HarnessRuntimeError,
    ModelRequest,
    ModelResponse,
    RuntimeEventProjector,
    ToolCallRequest,
    ToolExecutor,
)
from Agent.runtime.checkpointing.checkpoint import open_sqlite_checkpointer
from Agent.runtime.loop.support import _tool_call_from_dict, _tool_result_from_dict
from Agent.runtime.loop.model_history import history_from_state, tool_exchange_entry
from Agent.runtime.model_provider import ProviderRuntimeModel
from Agent.runtime.tooling.tools import ToolResult
from Agent.tests.contract._runtime_fakes import FakeModel, make_tool, tool_call


class _Provider:
    async def complete(self, request):  # pragma: no cover - builder-only tests
        raise AssertionError("此处只测试请求装配")


def _provider_messages(entries):
    model = ProviderRuntimeModel(_Provider())
    request = ModelRequest(
        thread_id="thread-history",
        run_id="run-history",
        user_input="最近答案不应重复",
        initial_user_input="查陕西非遗",
        model_history=tuple(entries),
        # 非空兼容投影不得覆盖/重复新格式历史。
        interaction_history=(("旧问答", "旧答案"),),
        pending_tool_results=[ToolResult("old", "old_tool", True, content={})],
        prior_tool_calls=(ToolCallRequest("old", "old_tool", {}),),
    )
    return model._build_call_request(request).messages


def _make_loop(model, tools, saver, is_cancelled=lambda: False):
    return ControlledLoop(
        model=model,
        executor=ToolExecutor(tools, default_timeout_seconds=10),
        projector=RuntimeEventProjector(InMemoryRuntimeEventStore()),
        limits=for_testing(),
        is_cancelled=is_cancelled,
        checkpointer=saver,
    )


def test_three_tool_rounds_replay_once_in_order_with_interleaved_qa():
    entries = []
    for index in range(1, 4):
        call_id = f"call-{index}"
        entries.append({
            "kind": "tool_exchange",
            "content": f"准备第{index}步",
            "calls": [{"tool_call_id": call_id, "name": "search", "arguments": {"q": index}}],
            "results": [{"tool_call_id": call_id, "name": "search", "ok": True,
                         "content": {"fact": f"事实{index}"}, "error_message": None}],
        })
        if index == 2:
            entries.append({
                "kind": "interaction", "content": "需要补充条件", "prompt": "几天？", "answer": "3天",
            })

    messages = _provider_messages(entries)
    tool_call_messages = [m for m in messages if m.tool_calls]
    tool_results = [m for m in messages if m.role == "tool"]
    assert len(tool_call_messages) == 3
    assert [m.tool_calls[0].tool_call_id for m in tool_call_messages] == [
        "call-1", "call-2", "call-3",
    ]
    assert [m.tool_call_id for m in tool_results] == ["call-1", "call-2", "call-3"]
    assert [json.loads(m.content) for m in tool_results] == [
        {"fact": "事实1"}, {"fact": "事实2"}, {"fact": "事实3"},
    ]
    # 新历史拥有唯一优先权：不再额外追加旧兼容字段。
    assert all(m.content not in {"旧问答", "旧答案", "最近答案不应重复"} for m in messages)
    assert [(m.role, m.content) for m in messages] == [
        ("user", "查陕西非遗"),
        ("assistant", "准备第1步"), ("tool", json.dumps({"fact": "事实1"}, ensure_ascii=False)),
        ("assistant", "准备第2步"), ("tool", json.dumps({"fact": "事实2"}, ensure_ascii=False)),
        ("assistant", "需要补充条件"), ("assistant", "几天？"), ("user", "3天"),
        ("assistant", "准备第3步"), ("tool", json.dumps({"fact": "事实3"}, ensure_ascii=False)),
    ]


def test_failed_tool_result_is_preserved_and_exactly_paired():
    call = ToolCallRequest("failed-1", "search", {"q": "缺失"})
    result = ToolResult(
        "failed-1", "search", False, error_message="检索暂不可用",
    )
    entry = tool_exchange_entry(content="先查知识", calls=[call], results=[result])
    messages = _provider_messages([entry])
    assert len(messages) == 3  # assistant call + tool result; old compatibility fields ignored
    assistant = next(m for m in messages if m.tool_calls)
    tool_result = next(m for m in messages if m.role == "tool")
    assert assistant.tool_calls[0].tool_call_id == tool_result.tool_call_id == "failed-1"
    assert tool_result.content == "检索暂不可用"


def test_malformed_or_incomplete_tool_exchange_fails_closed():
    with pytest.raises(ValueError):
        tool_exchange_entry(
            content="", calls=[ToolCallRequest("c1", "search", {})], results=[]
        )
    messages = [{
        "kind": "tool_exchange", "content": "", "calls": [], "results": [],
    }]
    with pytest.raises(HarnessRuntimeError) as exc:
        _provider_messages(messages)
    assert exc.value.code is ErrorCode.VALIDATION_ERROR


def test_explicit_empty_new_history_takes_precedence_over_legacy_fields():
    messages = _provider_messages([])
    assert [(message.role, message.content) for message in messages] == [
        ("user", "查陕西非遗"),
    ]


def test_legacy_checkpoint_migrates_known_tail_then_continues_tool_ask_tool():
    old_call = ToolCallRequest("old-1", "search", {"q": "旧资料"})
    old_result = ToolResult("old-1", "search", True, {"fact": "旧事实"})
    state = {
        "interaction_history": [{"prompt": "出发地？", "answer": "西安"}],
        "prior_tool_calls": [{"tool_call_id": "old-1", "name": "search", "arguments": {"q": "旧资料"}}],
        "pending_tool_results": [{"tool_call_id": "old-1", "name": "search", "ok": True,
                                  "content": {"fact": "旧事实"}}],
        # 缺 model_history 即旧 checkpoint；只投影确实存下的最近尾部。
    }
    history = history_from_state(
        state, decode_call=_tool_call_from_dict, decode_result=_tool_result_from_dict,
    )
    history.append({"kind": "interaction", "content": "继续问", "prompt": "是否往返？", "answer": "是"})
    history.append(tool_exchange_entry(
        content="查返程", calls=[ToolCallRequest("new-1", "search", {"q": "返程"})],
        results=[ToolResult("new-1", "search", True, {"fact": "新事实"})],
    ))
    messages = _provider_messages(history)
    assert [message.tool_call_id for message in messages if message.role == "tool"] == [
        "old-1", "new-1",
    ]
    roles_and_content = [(message.role, message.content) for message in messages]
    assert roles_and_content.index(("assistant", "出发地？")) < roles_and_content.index(("user", "西安"))
    assert roles_and_content.index(("user", "西安")) < roles_and_content.index(("assistant", "继续问"))
    assert roles_and_content.index(("user", "是")) < roles_and_content.index(("assistant", "查返程"))


def test_assistant_text_and_nonterminal_text_are_kept_in_run_output_and_history():
    async def search(**kwargs):
        return {"answer": kwargs["q"]}

    captured = []
    model = FakeModel([
        ModelResponse(content="前置说明", token_usage=1),
        ModelResponse(content="调用说明", tool_calls=[tool_call("c1", "search", q="事实")]),
        ModelResponse(content="最终回答", done=True, token_usage=1),
    ], on_step=lambda request: captured.append(request))
    result = asyncio.run(_make_loop(model, [make_tool("search", search)], InMemorySaver()).run(
        run_id="run-content", thread_id="thread-content", user_input="研究",
    ))
    assert result.status is RunStatus.COMPLETED
    assert result.content == "前置说明调用说明最终回答"
    assert captured[1].model_history[0] == {"kind": "assistant", "content": "前置说明"}
    assert captured[2].model_history[1]["kind"] == "tool_exchange"
    assert captured[2].model_history[1]["content"] == "调用说明"


def test_parallel_out_of_order_results_remain_paired_by_call_id():
    calls = [ToolCallRequest("a", "search", {"n": 1}), ToolCallRequest("b", "search", {"n": 2})]
    results = [
        ToolResult("b", "search", True, {"answer": "B"}),
        ToolResult("a", "search", True, {"answer": "A"}),
    ]
    entry = tool_exchange_entry(content="", calls=calls, results=results)
    messages = _provider_messages([entry])
    assert [message.tool_call_id for message in messages if message.role == "tool"] == ["a", "b"]
    assert [json.loads(message.content) for message in messages if message.role == "tool"] == [
        {"answer": "A"}, {"answer": "B"},
    ]


def test_three_round_history_survives_sqlite_checkpoint_and_new_graph(tmp_path):
    db_path = str(tmp_path / "history.db")
    captured = []
    async def search(**kwargs):
        return {"answer": kwargs["q"], "detail": kwargs["meta"]}

    tools = [make_tool("search", search)]
    script = [
        ModelResponse(content="阶段甲", tool_calls=[tool_call("c1", "search", q="甲", meta={"place": {"city": "西安"}})]),
        ModelResponse(content="阶段乙", tool_calls=[tool_call("c2", "search", q="乙", meta={"place": {"city": "西安"}})]),
        ModelResponse(content="阶段丙", tool_calls=[tool_call("c3", "search", q="丙", meta={"place": {"city": "西安"}})]),
        ModelResponse(content="请提供天数", request_interaction=True, interaction_prompt="几天？"),
    ]

    async def first_leg():
        saver = await open_sqlite_checkpointer(db_path)
        try:
            result = await _make_loop(
                FakeModel(script), tools, saver
            ).run(run_id="run-persist", thread_id="thread-persist", user_input="研究路线")
            return result
        finally:
            await saver.conn.close()

    first = asyncio.run(first_leg())
    assert first.status is RunStatus.WAITING_FOR_USER
    assert first.tool_rounds == 3

    async def second_leg():
        saver = await open_sqlite_checkpointer(db_path)
        try:
            model = FakeModel(
                [ModelResponse(content="完成", done=True)],
                on_step=lambda request: captured.append(request),
            )
            result = await _make_loop(model, tools, saver).run(
                run_id="run-persist", thread_id="thread-persist", user_input="",
                resume_answer="3天",
            )
            return result
        finally:
            await saver.conn.close()

    resumed = asyncio.run(second_leg())
    assert resumed.status is RunStatus.COMPLETED
    entries = captured[0].model_history
    # 恢复注记：resume 消费在 interaction 之后追加一条
    # system_note，引导"先读工作稿、复用研究记录"——防止恢复 Run 盲查。
    assert [entry["kind"] for entry in entries] == [
        "tool_exchange", "tool_exchange", "tool_exchange", "interaction",
        "system_note",
    ]
    assert [entry["calls"][0]["tool_call_id"] for entry in entries[:3]] == ["c1", "c2", "c3"]
    assert [entry["content"] for entry in entries[:3]] == ["阶段甲", "阶段乙", "阶段丙"]
    assert [entry["results"][0]["content"] for entry in entries[:3]] == [
        {"answer": "甲", "detail": {"place": {"city": "西安"}}},
        {"answer": "乙", "detail": {"place": {"city": "西安"}}},
        {"answer": "丙", "detail": {"place": {"city": "西安"}}},
    ]
    assert [entry["calls"][0]["arguments"]["meta"]["place"]["city"] for entry in entries[:3]] == [
        "西安", "西安", "西安",
    ]


def test_new_run_on_same_thread_starts_with_empty_model_history():
    captured = []
    saver = InMemorySaver()

    async def search(**kwargs):
        return {"answer": "旧Run事实"}

    tools = [make_tool("search", search)]
    old_model = FakeModel([
        ModelResponse(tool_calls=[tool_call("old-1", "search", q="旧")]),
        ModelResponse(content="旧Run结束", done=True),
    ], on_step=lambda request: captured.append(("old", request)))
    old = asyncio.run(_make_loop(old_model, tools, saver).run(
        run_id="run-old", thread_id="same-thread", user_input="旧问题",
    ))
    new_model = FakeModel(
        [ModelResponse(content="新研究完成", done=True)],
        on_step=lambda request: captured.append(("new", request)),
    )
    new = asyncio.run(_make_loop(new_model, tools, saver).run(
        run_id="run-new", thread_id="same-thread", user_input="新问题",
    ))
    assert old.status is new.status is RunStatus.COMPLETED
    assert new.content == "新研究完成"
    new_request = next(request for owner, request in captured if owner == "new")
    assert new_request.model_history == ()
    assert new_request.pending_tool_results == []
    assert new_request.prior_tool_calls == ()


def test_cancellation_during_tool_execution_does_not_commit_partial_round():
    cancelled = False
    captured = []

    async def slow_tool(**kwargs):
        nonlocal cancelled
        cancelled = True
        return {"should_not_replay": True}

    model = FakeModel(
        [ModelResponse(tool_calls=[tool_call("cancel-1", "search", q="x")])],
        on_step=lambda request: captured.append(request),
    )
    loop = _make_loop(model, [make_tool("search", slow_tool)], InMemorySaver(),
                      is_cancelled=lambda: cancelled)
    result = asyncio.run(loop.run(
        run_id="run-cancel", thread_id="thread-cancel", user_input="查询",
    ))
    assert result.status is RunStatus.CANCELLED
    assert len(captured) == 1  # 没有后续模型步读到未完成工具轮
    config = loop._config(run_id="run-cancel", thread_id="thread-cancel")
    state = asyncio.run(loop._safe_state(config))
    assert state.get("model_history") == []
    # A：取消发生在工具节点执行前——批次尚未提交，调用留在批计划。
    plan = state.get("batch_plan") or {}
    assert [entry["call"]["tool_call_id"] for entry in plan.values()] == ["cancel-1"]
