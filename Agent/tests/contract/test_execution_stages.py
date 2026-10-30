"""Phase results survive the graph commit gap; unknown model calls never replay."""
import asyncio
import json
import pytest

from Agent.core.contracts import ErrorCode
from Agent.runtime import HarnessRuntimeError
from Agent.runtime.tool_journal import InMemoryToolExecutionJournal
from Agent.runtime.checkpoint_journal import SqliteToolExecutionJournal


def test_auxiliary_stage_cannot_close_the_parent_run_stream():
    from Agent.core.contracts import EventType, InMemoryRuntimeEventStore, for_testing
    from Agent.runtime import ModelResponse, RuntimeEventProjector
    from Agent.runtime.loop.controlled_model_stage import complete_model_stage

    class Model:
        async def step(self, request):
            return ModelResponse(content='{"selected":[]}', done=True, token_usage=7)

    store = InMemoryRuntimeEventStore()
    result = asyncio.run(complete_model_stage(model=Model(), limits=for_testing(),
        system="合成结构化阶段", prompt="请选择", stage="route_focus", run_id="parent-run",
        thread_id="thread", actor_user_id="actor", is_cancelled=lambda: False,
        projector=RuntimeEventProjector(store)))
    assert result == '{"selected":[]}'
    assert not any(event.type is EventType.DONE for event in store.list_events("parent-run"))


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_stage_intent_result_and_fingerprint_are_fenced(tmp_path, backend):
    async def scenario():
        journal = InMemoryToolExecutionJournal() if backend == "memory" else SqliteToolExecutionJournal(tmp_path / "stage.db")
        try:
            stages = journal.stage_receipts
            key = ("run", "model_step", 2)
            assert await stages.begin(key, fingerprint="input", attempt_id="old") is None
            with pytest.raises(HarnessRuntimeError) as unknown:
                await stages.begin(key, fingerprint="input", attempt_id="new")
            assert unknown.value.error.details["reason"] == "stage_outcome_unknown"
            with pytest.raises(HarnessRuntimeError):
                await stages.finish(key, fingerprint="input", attempt_id="new", output={"version": 1, "changes": {}})
            await stages.finish(key, fingerprint="input", attempt_id="old", output={"version": 1, "changes": {}})
            assert await stages.begin(key, fingerprint="input", attempt_id="new") == {"version": 1, "changes": {}}
            with pytest.raises(HarnessRuntimeError):
                await stages.begin(key, fingerprint="changed", attempt_id="new")
        finally:
            await journal.aclose()
        with pytest.raises(HarnessRuntimeError):
            await journal.stage_receipts.begin(("run", "model_step", 3), fingerprint="x", attempt_id="new")
    asyncio.run(scenario())


def test_stage_output_stores_append_delta_and_checks_its_base():
    from Agent.runtime.stage_journal import pack_output, unpack_output
    base = {"model_history": [{"content": "x" * 50000}], "total_tokens": 100}
    output = {"model_history": base["model_history"] + [{"content": "next"}], "total_tokens": 107}
    packed = pack_output(base, output)
    assert len(json.dumps(packed)) < 500 and "x" * 100 not in json.dumps(packed)
    assert unpack_output(base, packed) == output
    with pytest.raises(HarnessRuntimeError):
        unpack_output({**base, "model_history": []}, packed)


def test_stage_usage_is_net_per_attempt_and_logical_call():
    from Agent.runtime.stage_journal import stage_usage
    from Agent.core.contracts import EventType, RuntimeEvent
    rows = [dict(call_id="first", phase="reserved", reserved_tokens=100, logical_call_id="main"),
            dict(call_id="first", phase="unknown", reserved_tokens=100, logical_call_id="main"),
            dict(call_id="retry", phase="settled", actual_tokens=7, logical_call_id="main"),
            dict(call_id="summary", phase="compaction:settled", actual_tokens=13, logical_call_id="summary"),
            dict(call_id="other", phase="settled", actual_tokens=999, execution_stage_id="other")]
    events = [RuntimeEvent(run_id="run", thread_id="thread", type=EventType.MODEL_USAGE,
        payload={"execution_stage_id": "stage", **row}) for row in rows]
    assert stage_usage(events, "stage") == (120, 2)


@pytest.mark.parametrize("journal_enabled", [False, True])
def test_error_after_model_response_keeps_costs_even_after_branching(monkeypatch, journal_enabled):
    from Agent.core.contracts import InMemoryRuntimeEventStore, for_testing, EventType
    from Agent.runtime import ControlledLoop, ModelResponse, RuntimeEventProjector, ToolExecutor
    # T2A：交互轮数上限由内核承载（旧图常量已随迁移退役）。
    from Agent.runtime.loop.agent_kernel import steps as kernel_steps
    monkeypatch.setattr(kernel_steps, "_MAX_INTERACTIONS_PER_RUN", 0)
    class Model:
        async def step(self, request):
            request.budget.record(dict(phase="settled", call_id="paid", actual_tokens=7))
            return ModelResponse(request_interaction=True, interaction_prompt="不能再提问", token_usage=7)
    async def scenario():
        loop = ControlledLoop(model=Model(), executor=ToolExecutor([], 1),
            projector=RuntimeEventProjector(InMemoryRuntimeEventStore()), limits=for_testing(), is_cancelled=lambda: False,
            tool_journal=InMemoryToolExecutionJournal() if journal_enabled else None)
        result = await loop.run(run_id="run", thread_id="thread", user_input="请求")
        assert result.status.value == "failed" and result.error.code is ErrorCode.RUN_LIMIT_EXCEEDED
        assert result.total_tokens == 7 and result.model_steps == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("invalid", [None, [], {}, {"version": 1, "changes": []}])
def test_invalid_completed_stage_cannot_be_confused_with_no_intent(invalid):
    from Agent.runtime.stage_journal import seal, unseal, digest
    with pytest.raises(HarnessRuntimeError):
        seal(invalid)
    with pytest.raises(HarnessRuntimeError):
        unseal(json.dumps({"output": invalid, "sha256": digest(invalid)}))


def test_stage_commit_failure_retains_returned_cost_and_does_not_leak_exception():
    from Agent.core.contracts import InMemoryRuntimeEventStore, for_testing, EventType
    from Agent.runtime import ControlledLoop, ModelResponse, RuntimeEventProjector, ToolExecutor
    class Model:
        calls = 0
        async def step(self, request):
            self.calls += 1
            request.budget.record(dict(phase="settled", call_id="paid", actual_tokens=7))
            return ModelResponse(content="公开内容", done=True, token_usage=7)
    async def scenario():
        journal, model = InMemoryToolExecutionJournal(), Model()
        original = journal.stage_receipts.finish
        async def failed(key, **kwargs):
            if key[1] == "model_step":
                raise OSError("secret database path")
            await original(key, **kwargs)
        journal.stage_receipts.finish = failed
        events = InMemoryRuntimeEventStore()
        loop = ControlledLoop(model=model, executor=ToolExecutor([], 1),
            projector=RuntimeEventProjector(events), limits=for_testing(),
            is_cancelled=lambda: False, tool_journal=journal)
        first = await loop.run(run_id="run", thread_id="thread", user_input="请求")
        assert first.total_tokens == 7 and first.error.error.details["reason"] == "stage_commit_failed"
        assert "secret" not in str(first.error)
        second = await loop.run(run_id="run", thread_id="thread", user_input="不能覆盖", restore_execution=True)
        assert second.total_tokens == 7 and model.calls == 1
        assert second.error.error.details["reason"] == "stage_outcome_unknown"
        assert not any(event.type is EventType.DONE for event in events.list_events("run"))
        await journal.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("version", [None, True, 999])
def test_legacy_or_unknown_model_phase_protocol_never_starts_a_new_call(version):
    from Agent.tests.contract.test_tool_execution_journal import kernel, seed_round
    async def scenario():
        journal = InMemoryToolExecutionJournal()
        loop, model, _ = kernel(journal)
        await seed_round(loop, journal, route="again")
        if version is not None:
            from Agent.runtime.checkpoint import checkpoint_thread_id
            # T2A：版本种子经 __start__ 写入（next 落在模型前钩子位点）。
            await loop._graph.aupdate_state({"configurable": {"thread_id": checkpoint_thread_id("run")}},
                {"stage_journal_version": version}, as_node="__start__")
        with pytest.raises(HarnessRuntimeError):
            await loop.run(run_id="run", thread_id="thread", user_input="", restore_execution=True)
        assert not model.calls
        await journal.aclose()
    asyncio.run(scenario())
