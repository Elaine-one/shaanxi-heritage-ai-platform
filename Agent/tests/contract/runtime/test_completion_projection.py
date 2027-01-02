"""Completed is durable; event repair must never repeat business execution."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from Agent.core.contracts import EventType, InMemoryRuntimeEventStore, RunStatus, RuntimeEvent, utc_now
from Agent.runtime import HarnessRuntimeError, ModelResponse, StartRunCommand
from Agent.runtime.execution.run_lifecycle import PersistedRun
from Agent.tests.contract._runtime_fakes import FakeModel
from Agent.tests.contract.persistence.test_persistent_harness import (
    SharedComponents, _seed_thread, _wait_run_converged, _wait_terminal)


@pytest.mark.parametrize("terminal", [EventType.DONE, EventType.ERROR])
def test_completion_event_is_atomic_in_the_event_owner(terminal):
    store = InMemoryRuntimeEventStore()
    event = RuntimeEvent(run_id="run", thread_id="thread", type=terminal, payload={"assessment": "partial"})
    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(lambda _: store.append(event).event_id, range(32)))
    assert ids == [1] * 32 and len(store.list_events("run")) == 1
    assert store.list_events("run", 1) == []
    with pytest.raises(ValueError):
        store.append(event.model_copy(update={"thread_id": "other"}))


def test_v2_resume_kind_roundtrip_and_v1_compat():
    from Agent.core.contracts.completion import decode_completion, encode_completion

    encoded = encode_completion({"business_outcome": "incomplete",
                                 "resume_kind": "planning_continue"})
    assert decode_completion(encoded) == {"business_outcome": "incomplete",
                                          "resume_kind": "planning_continue"}
    # version 1 旧收据（无契约字段）仍可解码。
    assert decode_completion('{"version":1,"payload":{"business_outcome":"complete"}}') == {
        "business_outcome": "complete"}


@pytest.mark.parametrize("bad", ["null", "[]", "{}", '{"version":true,"payload":{}}',
    '{"version":3,"payload":{}}', '{"version":1,"payload":{"raw_prompt":"private"}}',
    '{"version":1,"payload":{"assessment":5}}',
    '{"version":2,"payload":{"resume_kind":"bogus"}}'])
def test_invalid_completion_receipt_does_not_produce_success(bad):
    from Agent.core.contracts.completion import decode_completion
    with pytest.raises(HarnessRuntimeError) as error:
        decode_completion(bad)
    assert error.value.error.details["reason"] == "completion_receipt_invalid"


def prepared():
    shared = SharedComponents()
    thread = _seed_thread(shared.thread_repo)
    run = PersistedRun(run_id="completion-run", thread_id=thread, user_id="u1", status=RunStatus.RUNNING,
        created_at=utc_now().isoformat(), updated_at=utc_now().isoformat(), execution_token="original")
    shared.store.create(run)
    return shared, run


def test_projection_failure_preserves_committed_run_and_reconnect_repairs_original_payload(monkeypatch, caplog):
    async def scenario():
        shared, run = prepared()
        h = shared.harness()
        original = shared.event_store.append
        def fail(event):
            if event.type is EventType.DONE:
                raise OSError("private backend diagnostic")
            return original(event)
        monkeypatch.setattr(shared.event_store, "append", fail)
        payload = {"operation_id": "original-op", "business_outcome": "saved", "assessment": "partial"}
        try:
            h._finalize_run(run.run_id, RunStatus.COMPLETED, content="已保存的公开回答",
                terminal_payload=payload, expected_execution_token="original")
            committed = shared.store.get(run.run_id)
            assert committed.status is RunStatus.COMPLETED and committed.completion_event
            assert "private backend diagnostic" not in caplog.text
            assert "completion_projection_failed" in caplog.text
            monkeypatch.setattr(shared.event_store, "append", original)
            class NeverCall:
                async def step(self, request):
                    pytest.fail("Projection repair must not call a model")
            other = shared.harness(model=NeverCall())
            try:
                events = [event async for event in other.stream_events(run.run_id)]
                done = [event for event in events if event.type is EventType.DONE]
                assert len(done) == 1 and done[0].payload == payload
                assert [event async for event in other.stream_events(run.run_id, done[0].event_id)] == []
                assert shared.store.get(run.run_id).execution_token == "original"
                assert len(shared.transcript.list_messages(run.thread_id)) == 1
            finally:
                await other.aclose()
        finally:
            await h.aclose()
    asyncio.run(scenario())


def test_legacy_completed_run_does_not_invent_a_receipt():
    async def scenario():
        shared, run = prepared()
        shared.store._runs[run.run_id] = replace(run, status=RunStatus.COMPLETED)
        h = shared.harness()
        try:
            assert [event async for event in h.stream_events(run.run_id)] == []
        finally:
            await h.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("status", [RunStatus.RUNNING, RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.WAITING_FOR_USER])
def test_noncompleted_state_cannot_be_upgraded_by_a_completion_receipt(status):
    from Agent.core.contracts.completion import encode_completion, reconcile_completion
    from Agent.runtime import RuntimeEventProjector
    shared, run = prepared()
    row = replace(run, status=status, completion_event=encode_completion({"business_outcome": "saved"}))
    reconcile_completion(RuntimeEventProjector(shared.event_store), row)
    assert shared.event_store.list_events(run.run_id) == []


def test_done_follows_transcript_and_run_commit(monkeypatch):
    async def scenario():
        shared = SharedComponents()
        value = shared.harness(model=FakeModel([
            ModelResponse(content="合成回答", done=True)]))
        tid = _seed_thread(shared.thread_repo)
        append = shared.event_store.append
        def observe(event):
            if event.type is EventType.DONE:
                row = shared.store.get(event.run_id)
                assert row.status is RunStatus.COMPLETED and row.completion_event
                assert shared.transcript.list_messages(tid)[-1].content == "合成回答"
            return append(event)
        monkeypatch.setattr(shared.event_store, "append", observe)
        try:
            handle = await value.start_run(StartRunCommand(
                thread_id=tid, user_input="你好", actor_user_id="u1"))
            await _wait_terminal(value, handle.run_id)
            await _wait_run_converged(value, shared.store, handle.run_id)
            assert sum(event.type is EventType.DONE
                       for event in shared.event_store.list_events(handle.run_id)) == 1
        finally:
            await value.aclose()
    asyncio.run(scenario())
