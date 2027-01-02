"""Unknown writes can only be recovered from a trusted owner's proven outcome."""
import asyncio
import pytest

from Agent.core.contracts import ErrorCode, ToolDescriptor
from Agent.runtime import HarnessRuntimeError, ToolExecutor
from Agent.runtime.tooling.tools import AsyncTool, InMemoryPermissionProvider, ProvenToolOutcome
from Agent.runtime.models.model import ToolCallRequest
from Agent.runtime.checkpointing.tool_journal import InMemoryToolExecutionJournal
from Agent.runtime.checkpointing.checkpoint_journal import SqliteToolExecutionJournal


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_proven_outcome_installs_once_without_overwriting_another_receipt(tmp_path, backend):
    async def scenario():
        journal = InMemoryToolExecutionJournal() if backend == "memory" else SqliteToolExecutionJournal(tmp_path / "site.db")
        key = ("run", 0, "save")
        result = {"result": {"ok": True}, "auxiliary_tokens": 13, "auxiliary_steps": 1}
        try:
            await journal.begin(key, fingerprint="hash", attempt_id="dead", recovery_safe=False)
            for identity, fingerprint, attempt in [(('run', 0, 'missing'), 'hash', 'new'), (key, 'forged', 'new'), (key, 'hash', 'dead')]:
                with pytest.raises(HarnessRuntimeError):
                    await journal.resolve(identity, fingerprint=fingerprint, attempt_id=attempt, outcome=result)
            await journal.resolve(key, fingerprint="hash", attempt_id="new", outcome=result)
            assert await journal.begin(key, fingerprint="hash", attempt_id="third", recovery_safe=False) == result
            assert await journal.completed_usage("run", 0) == {"save": (13, 1)}
            with pytest.raises(HarnessRuntimeError):
                await journal.resolve(key, fingerprint="hash", attempt_id="third", outcome=result)
        finally:
            await journal.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["allowed", "denied", "invalid", "cancelled", "no-proof", "error", "timeout", "blocking-timeout", "invalid-proof", "unconfigured"])
def test_reconciliation_uses_current_authority_never_the_write_or_retry(case):
    async def scenario():
        calls = []
        async def write(**kwargs):
            pytest.fail("Reconciliation must not dispatch the mutation")
        async def reconcile(value, *, actor_user_id, thread_id, run_id, execution_context, is_cancelled):
            calls.append((actor_user_id, thread_id, run_id, execution_context["token"]))
            if case == "error":
                raise ValueError("private-body-and-secret")
            if case == "timeout":
                await asyncio.Event().wait()
            if case == "blocking-timeout":
                import time
                time.sleep(.02)
            content = {"saved": True, "value": value}
            return None if case == "no-proof" else content if case == "invalid-proof" else ProvenToolOutcome(content)
        descriptor = ToolDescriptor(name="save", description="write", timeout_seconds=1,
            input_schema={"type": "object", "properties": {"value": {"type": "integer"}}, "required": ["value"], "additionalProperties": False},
            mutation_scope="report", permission_required="save")
        executor = ToolExecutor([AsyncTool(descriptor, write, reconcile=None if case == "unconfigured" else reconcile)],
            default_timeout_seconds=1, permission_provider=InMemoryPermissionProvider({"owner": [] if case == "denied" else ["save"]}))
        call = ToolCallRequest("call", "save", {"value": "wrong" if case == "invalid" else 3})
        params = dict(actor_user_id="owner", thread_id="thread", run_id="run", execution_context={"token": "current"},
                      is_cancelled=lambda: case == "cancelled", timeout_seconds=.01)
        if case in {"error", "timeout", "blocking-timeout", "invalid-proof", "cancelled"}:
            with pytest.raises(HarnessRuntimeError) as error:
                await executor.reconcile_one(call, **params)
            assert "private-body-and-secret" not in str(error.value)
            assert error.value.code is (ErrorCode.RUN_CANCELLED if case == "cancelled" else ErrorCode.CHECKPOINT_FAILURE)
        else:
            result = await executor.reconcile_one(call, **params)
            if case in {"no-proof", "unconfigured"}:
                assert result is None
            elif case in {"denied", "invalid"}:
                assert result is not None and not result.ok and not calls
            else:
                assert result.ok and result.reconciled and result.attempt_count == 0
                assert result.content == {"saved": True, "value": 3}
                assert calls == [("owner", "thread", "run", "current")]
        if case == "cancelled":
            assert not calls
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["proven", "unproven", "denied", "not-allowed", "unconfigured", "error", "cancelled"])
def test_unknown_batch_reconciles_before_siblings_and_retains_prior_costs(case):
    from Agent.core.contracts import EventType
    from Agent.tests.contract.checkpointing.test_tool_execution_journal import kernel, seed_round
    from Agent.runtime.checkpointing.tool_journal import call_fingerprint
    async def scenario():
        journal = InMemoryToolExecutionJournal()
        loop, model, events = kernel(journal)
        invoked, read, cancelled = [], [], [False]
        async def write():
            pytest.fail("Unknown write must never be dispatched again")
        async def reconcile():
            invoked.append(True)
            if case == "error":
                raise RuntimeError("private-secret")
            if case == "cancelled":
                cancelled[0] = True
            return None if case == "unproven" else ProvenToolOutcome({"saved": True})
        async def sibling():
            read.append(True)
            return {"read": True}
        descriptor = ToolDescriptor(name="save", description="save", input_schema={"type": "object"}, timeout_seconds=1,
            mutation_scope="report", permission_required="write")
        other = ToolDescriptor(name="read", description="read", input_schema={"type": "object"}, timeout_seconds=1)
        executor = ToolExecutor([AsyncTool(descriptor, write, reconcile=None if case == "unconfigured" else reconcile),
            AsyncTool(other, sibling)], 1, InMemoryPermissionProvider({"owner": [] if case == "denied" else ["write"]}))
        loop._executor, loop._is_cancelled = executor, lambda: cancelled[0]
        call = ToolCallRequest("write", "save", {})
        await seed_round(loop, journal, pending_calls=[dict(tool_call_id="write", name="save", arguments={}),
                                                      dict(tool_call_id="read", name="read", arguments={})])
        fingerprint = call_fingerprint(run_id="run", thread_id="thread", actor_user_id="owner", round_index=0,
                                       call=call, descriptor=descriptor)
        await journal.begin(("run", 0, "write"), fingerprint=fingerprint, attempt_id="dead", recovery_safe=False)
        for phase, amount in [("reserved", {"reserved_tokens": 100}), ("settled", {"actual_tokens": 13})]:
            loop._projector.emit(run_id="run", thread_id="thread", type=EventType.MODEL_USAGE,
                payload=dict(phase="review:"+phase, call_id="old-review", tool_round=0, tool_call_id="write",
                             auxiliary_invocation_id="one-review", **amount))
        try:
            result = await loop.run(run_id="run", thread_id="thread", user_input="", restore_tool_round=True,
                                    allowed_tools=("read",) if case == "not-allowed" else ("read", "save"))
            assert result.total_tokens == (23 if case == "proven" else 16)
            if case == "proven":
                assert result.status.value == "completed" and read == [True] and len(model.calls) == 1
                final = model.calls[0].pending_tool_results[0]
                assert final.reconciled and final.attempt_count == 0
                archived = [entry for entry in model.calls[0].model_history if entry.get("kind") == "tool_exchange"]
                assert next(item for entry in archived for item in entry["results"]
                            if item["tool_call_id"] == "write")["reconciled"] is True
                assert (await journal.completed_usage("run", 0))["write"] == (13, 1)
                assert any(e.payload.get("reconciled") for e in events.list_events("run") if e.type is EventType.TOOL_RESULT)
            else:
                assert not read and not model.calls
                assert result.status.value == ("cancelled" if case == "cancelled" else "failed")
            if case in {"denied", "not-allowed", "unconfigured"}:
                assert not invoked
        finally:
            await journal.aclose()
    asyncio.run(scenario())
