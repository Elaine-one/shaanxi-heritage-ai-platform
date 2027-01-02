"""Production lifecycle takeover after actual process death; synthetic model/tools."""
import asyncio
import json
import subprocess
import sys
import time
from contextlib import contextmanager
from uuid import uuid4

import pytest
import httpx

from Agent.core.contracts import HarnessDependencies, RunStatus, ErrorCode, for_testing
from Agent.runtime import PersistentHeritageHarness, ToolExecutor
from Agent.runtime.checkpointing.checkpoint_journal import SqliteToolExecutionJournal
from Agent.runtime.models.model import ModelResponse
from Agent.runtime.tooling.tools import AsyncTool, InMemoryPermissionProvider
from Agent.runtime.tooling.tool_catalog import StaticToolCatalog
from Agent.runtime.session.context_binding import default_context_assembler, default_transcript_resolver
from Agent.tests.fixtures.tool_recovery_worker import fixture_descriptors
from Agent.tests.api._identity_stub import SessionIdentityProviderStub
from Agent.tests.integration.test_mysql_report_operations import state as report_state
from conftest import requires_mysql

pytestmark = [pytest.mark.integration, requires_mysql]


@pytest.fixture
def state(report_state):
    try:
        yield report_state
    finally:
        with report_state.persistence.pool.transaction() as cursor:
            cursor.execute("DELETE FROM recovery_checkpoints WHERE thread_id=%s", (report_state.thread_id,))


@contextmanager
def live_worker(state, root, *, unknown=False):
    command = [sys.executable, "-m", "Agent.tests.fixtures.tool_recovery_worker", "--root", str(root),
        "--run-id", state.run_id, "--thread-id", state.thread_id, "--actor", state.actor]
    if unknown:
        command.append("--unknown-write")
    with (root / "stdout.log").open("wb") as out, (root / "stderr.log").open("wb") as err:
        process = subprocess.Popen(command, stdout=out, stderr=err,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            deadline = time.monotonic()+30
            while not (root / "ready").exists():
                if process.poll() is not None or time.monotonic() >= deadline:
                    pytest.fail((root / "stderr.log").read_text(encoding="utf-8", errors="replace"))
                time.sleep(.05)
            yield process
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=10)


def crash_worker(state, root, *, unknown=False):
    with live_worker(state, root, unknown=unknown):
        pass


def harness(state, root, *, read_gate=None):
    observations = []
    write_descriptor, read_descriptor = fixture_descriptors()
    async def write(execution_context):
        path = root / "counter.json"
        path.write_text(json.dumps(json.loads(path.read_text())+1))
        return {"committed_counter": json.loads(path.read_text())}
    async def read():
        if read_gate is not None:
            await read_gate.wait()
        return {"source": "synthetic", "read_after_restart": True}
    class Model:
        async def step(self, request):
            assert request.context_mode == "conversation"
            assert request.initial_user_input == "初始指令"
            assert request.pending_tool_results[0].content["committed_counter"] == 1
            observations.append(state.persistence.run_store.get(state.run_id).execution_token)
            return ModelResponse(content="恢复后已完成", done=True, token_usage=7)
    tools = [AsyncTool(write_descriptor, write), AsyncTool(read_descriptor, read)]
    p = state.persistence
    deps = HarnessDependencies(limits=for_testing(), event_store=p.event_store,
        checkpoint_provider=p.checkpoint_provider, tool_catalog=StaticToolCatalog([t.descriptor for t in tools]),
        context_assembler=default_context_assembler(transcript_resolver=default_transcript_resolver(
            thread_repo=p.thread_store, transcript_repo=p.transcript_store)))
    journal = SqliteToolExecutionJournal(root / "execution.db")
    permission = InMemoryPermissionProvider({state.actor: ["write"]})
    value = PersistentHeritageHarness(deps=deps, run_store=p.run_store, thread_repo=p.thread_store,
        transcript_repo=p.transcript_store, recovery_store=p.recovery_store, model=Model(),
        executor=ToolExecutor(tools, default_timeout_seconds=240,
            permission_provider=permission), permission_provider=permission,
        checkpoint_db=str(root / "execution.db"), tool_journal=journal)
    return value, journal, observations


async def converged(value, state):
    async with asyncio.timeout(10):
        while True:
            row = state.persistence.run_store.get(state.run_id)
            if row.is_terminal and row.execution_token is None:
                return row
            await asyncio.sleep(.02)


@pytest.mark.parametrize("unknown", [False, True])
def test_process_death_then_production_harness_takeover_same_run(state, tmp_path, unknown):
    crash_worker(state, tmp_path, unknown=unknown)
    async def scenario():
        value, journal, observed = harness(state, tmp_path)
        try:
            handle = await value.recover_run(state.run_id, state.actor)
            assert handle.run_id == state.run_id
            row = await converged(value, state)
            assert row.status is (RunStatus.FAILED if unknown else RunStatus.COMPLETED)
            assert json.loads((tmp_path / "counter.json").read_text()) == 1
            if unknown:
                assert row.error_code == "CHECKPOINT_FAILURE" and not observed
            else:
                assert len(observed) == 1 and observed[0] != state.token
                assert state.persistence.transcript_store.list_messages(state.thread_id)[-1].content == "恢复后已完成"
            assert len([m for m in state.persistence.transcript_store.list_messages(state.thread_id)
                        if m.role.value == "user"]) == 1
        finally:
            await value.aclose()
            await journal.aclose()
    asyncio.run(scenario())


def test_takeover_api_and_concurrent_service_refusal_then_shutdown(state, tmp_path):
    from Agent.api_v1 import CanonicalDeps, create_app
    from Agent.runtime.execution.errors import HarnessRuntimeError
    crash_worker(state, tmp_path)
    async def scenario():
        gate = asyncio.Event()
        first, journal1, _ = harness(state, tmp_path, read_gate=gate)
        second, journal2, _ = harness(state, tmp_path)
        identity = SessionIdentityProviderStub()
        identity.add_user(state.actor)
        app = create_app(CanonicalDeps(harness=first, thread_repo=state.persistence.thread_store,
            transcript_repo=state.persistence.transcript_store, plan_repo=state.persistence.plan_store,
            artifact_service=state.persistence.artifact_store, identity_provider=identity))
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
                response = await client.post(f"/api/v1/runs/{state.run_id}/recover", json={},
                    headers=SessionIdentityProviderStub.headers(state.actor))
                assert response.status_code == 202, response.text
            current = state.persistence.run_store.get(state.run_id).execution_token
            with pytest.raises(HarnessRuntimeError) as error:
                await second.recover_run(state.run_id, state.actor)
            assert error.value.code is ErrorCode.THREAD_BUSY
            assert state.persistence.run_store.get(state.run_id).execution_token == current
            await first.aclose()
            row = await converged(first, state)
            assert row.status is RunStatus.CANCELLED
            assert json.loads((tmp_path / "counter.json").read_text()) == 1
        finally:
            await first.aclose()
            await second.aclose()
            await journal1.aclose()
            await journal2.aclose()
    asyncio.run(scenario())


def test_recovery_lease_cas_and_stale_finalizer_cannot_stop_new_attempt(state, tmp_path):
    p = state.persistence
    new = str(uuid4())
    assert not p.run_store.acquire_recovery(state.run_id, actor_user_id="intruder", expected_token=state.token, execution_token=new)
    assert p.run_store.acquire_recovery(state.run_id, actor_user_id=state.actor, expected_token=state.token, execution_token=new)
    assert not p.run_store.acquire_recovery(state.run_id, actor_user_id=state.actor, expected_token=state.token, execution_token="another")
    assert not p.run_store.transition(state.run_id, expected_status=RunStatus.RUNNING,
        target_status=RunStatus.COMPLETED, execution_token=state.token)
    async def scenario():
        value, journal, _ = harness(state, tmp_path)
        try:
            value._finalize_run(state.run_id, RunStatus.FAILED, expected_execution_token=state.token)
            assert p.run_store.get(state.run_id).status is RunStatus.RUNNING
            assert not p.run_store.release_execution_lease(state.run_id, state.token)
        finally:
            await value.aclose()
            await journal.aclose()
    asyncio.run(scenario())


def test_production_takeover_refuses_still_live_original_process(state, tmp_path):
    from Agent.runtime.execution.errors import HarnessRuntimeError
    with live_worker(state, tmp_path):
        async def scenario():
            value, journal, observed = harness(state, tmp_path)
            try:
                with pytest.raises(HarnessRuntimeError) as error:
                    await value.recover_run(state.run_id, state.actor)
                assert error.value.code is ErrorCode.THREAD_BUSY
                assert state.persistence.run_store.get(state.run_id).execution_token == state.token
                assert not observed and json.loads((tmp_path / "counter.json").read_text()) == 1
            finally:
                await value.aclose()
                await journal.aclose()
        asyncio.run(scenario())


def test_interaction_cannot_resume_until_old_execution_has_fully_released(state):
    store = state.persistence.run_store
    assert store.transition(state.run_id, expected_status=RunStatus.RUNNING, target_status=RunStatus.WAITING_FOR_USER)
    assert not store.acquire_resume(state.run_id, execution_token="new-attempt")
    assert store.get(state.run_id).status is RunStatus.WAITING_FOR_USER
    assert store.release_execution_lease(state.run_id, state.token)
    assert store.acquire_resume(state.run_id, execution_token="new-attempt")


async def seed_site(value, journal, state, *, change=None):
    from datetime import timedelta
    from Agent.core.contracts import utc_now
    from Agent.runtime.checkpointing.checkpoint import checkpoint_thread_id
    from Agent.runtime.loop.agent_state import initial_agent_state
    from langchain_core.messages import AIMessage
    point = initial_agent_state(user_input="初始指令", deadline_seconds=300)
    scope = dict(run_id=state.run_id, thread_id=state.thread_id, actor_user_id=state.actor,
                 journal=journal.namespace)
    if change == "scope":
        scope["actor_user_id"] = "another-owner"
    point.update(execution_scope=scope, model_steps=1)
    if change == "expired":
        point["deadline"] = (utc_now()-timedelta(seconds=1)).isoformat()
    if change != "phase":
        # A 工具轮位点形态：批计划 + 带 tool_calls 的 AI 消息
        # （as_node=after_model 钩子 → next=("tools",)）。
        point["messages"] = [AIMessage(content="", tool_calls=[
            {"name": "search", "args": {}, "id": "seed-1"}])]
        point["batch_plan"] = {"seed-1": {"kind": "scheduled",
            "call": {"tool_call_id": "seed-1", "name": "search", "arguments": {}}}}
    loop = value._make_loop(state.persistence.run_store.get(state.run_id),
                            checkpointer=await value._runtime_checkpointer())
    await loop._graph.aupdate_state({"configurable": {"thread_id": checkpoint_thread_id(state.run_id)}},
                                    point, as_node="agent_steps.after_model")


@pytest.mark.parametrize("change,code", [("scope", ErrorCode.CHECKPOINT_FAILURE),
    ("phase", ErrorCode.INVALID_RESUME), ("expired", ErrorCode.RUN_LIMIT_EXCEEDED)])
def test_takeover_preflight_refusal_cannot_rotate_token_or_call_model(state, tmp_path, change, code):
    from Agent.runtime.execution.errors import HarnessRuntimeError
    async def scenario():
        value, journal, observed = harness(state, tmp_path)
        try:
            await seed_site(value, journal, state, change=change)
            with pytest.raises(HarnessRuntimeError) as error:
                await value.recover_run(state.run_id, state.actor)
            assert error.value.code is code
            row = state.persistence.run_store.get(state.run_id)
            assert row.status is RunStatus.RUNNING and row.execution_token == state.token
            assert not observed
            if change != "scope":
                await value.cancel_run(state.run_id, state.actor)
                assert state.persistence.run_store.get(state.run_id).execution_token is None
        finally:
            await value.aclose()
            await journal.aclose()
    asyncio.run(scenario())


def test_cancel_during_takeover_preflight_releases_proven_abandoned_lease(state, tmp_path, monkeypatch):
    from Agent.runtime import ControlledLoop
    from Agent.runtime.execution.errors import HarnessRuntimeError
    async def scenario():
        value, journal, observed = harness(state, tmp_path)
        canceller, other_journal, _ = harness(state, tmp_path)
        entered, release = asyncio.Event(), asyncio.Event()
        original = ControlledLoop.inspect_recovery_site
        async def paused(self, **kwargs):
            point = await original(self, **kwargs)
            if kwargs.get("require_tools", True):
                entered.set()
                await release.wait()
            return point
        monkeypatch.setattr(ControlledLoop, "inspect_recovery_site", paused)
        try:
            await seed_site(value, journal, state)
            recovery = asyncio.create_task(value.recover_run(state.run_id, state.actor))
            await asyncio.wait_for(entered.wait(), 5)
            await canceller.cancel_run(state.run_id, state.actor)
            release.set()
            with pytest.raises(HarnessRuntimeError) as error:
                await recovery
            assert error.value.code is ErrorCode.INVALID_RESUME
            row = await converged(value, state)
            assert row.status is RunStatus.CANCELLED and not observed
        finally:
            release.set()
            await value.aclose()
            await journal.aclose()
            await canceller.aclose()
            await other_journal.aclose()
    asyncio.run(scenario())
