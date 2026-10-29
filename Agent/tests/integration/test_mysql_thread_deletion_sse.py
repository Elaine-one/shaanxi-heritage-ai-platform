"""D-38: an established persistent event stream stops when the Thread is revoked."""
import asyncio
import socket
import threading
import time

import httpx
import pytest

import uvicorn

from Agent.core.contracts import EventType, RunStatus, RuntimeEvent
from Agent.api_v1.app import create_app
from Agent.api_v1.deps import CanonicalDeps
from Agent.domain import InMemoryArtifactService, InMemoryPlanRepository
from Agent.runtime.completion import encode_completion
from Agent.tests.api._identity_stub import SessionIdentityProviderStub
from Agent.tests.fixtures.completion_recovery_worker import harness as build_harness
from Agent.tests.integration.test_mysql_report_operations import state  # noqa: F401
from conftest import requires_mysql

pytestmark = [pytest.mark.integration, requires_mysql]


def _harness(state):
    return build_harness(
        state.persistence,
        summary_store=state.persistence.conversation_summary_store,
        planning_store=state.persistence.planning_store,
        research_store=state.persistence.research_store,
        thread_deletion_store=state.persistence.thread_deletion_store,
        report_store=state.persistence.report_store)


def _content_event(state, text):
    return state.persistence.event_store.append(RuntimeEvent(
        run_id=state.run_id, thread_id=state.thread_id,
        type=EventType.CONTENT_DELTA, payload={"text": text}))


async def _next(generator, timeout=1.0):
    return await asyncio.wait_for(generator.__anext__(), timeout)


def test_established_replay_stops_mid_batch_after_revocation(state):
    _content_event(state, "第一段")
    _content_event(state, "第二段")
    value = _harness(state)

    async def scenario():
        stream = value.stream_events(state.run_id, 0, poll_interval=0.01)
        try:
            first = await _next(stream)
            assert first.payload["text"] == "第一段"
            state.persistence.thread_deletion_store.revoke(state.thread_id, state.actor)
            with pytest.raises(StopAsyncIteration):
                await _next(stream)
        finally:
            await stream.aclose()
            await value.aclose()

    asyncio.run(scenario())


def test_live_tail_stops_after_revocation(state):
    _content_event(state, "第一段")
    value = _harness(state)

    async def scenario():
        stream = value.stream_events(state.run_id, 0, poll_interval=0.01)
        try:
            assert (await _next(stream)).payload["text"] == "第一段"
            state.persistence.thread_deletion_store.revoke(state.thread_id, state.actor)
            with pytest.raises(StopAsyncIteration):
                await _next(stream, timeout=1.5)
        finally:
            await stream.aclose()
            await value.aclose()

    asyncio.run(scenario())


def test_completion_repair_does_not_run_after_revocation(state):
    state.persistence.run_store.transition(
        state.run_id, expected_status=RunStatus.RUNNING,
        target_status=RunStatus.COMPLETED, execution_token=state.token,
        completion_event=encode_completion({}))
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("DELETE FROM runtime_events WHERE run_id=%s AND type='done'",
                       (state.run_id,))
    state.persistence.thread_deletion_store.revoke(state.thread_id, state.actor)
    value = _harness(state)

    async def scenario():
        stream = value.stream_events(state.run_id, 0, poll_interval=0.01)
        try:
            with pytest.raises(StopAsyncIteration):
                await _next(stream, timeout=1.0)
        finally:
            await stream.aclose()
            await value.aclose()

    asyncio.run(scenario())
    assert not [event for event in state.persistence.event_store.list_events(state.run_id)
                if event.type is EventType.DONE]




class PausedHarness:
    """Real harness, with a test barrier after the first HTTP frame.

    The barrier makes revocation happen *before* the real generator's next
    per-event check; it does not replace the production revocation logic.
    """

    def __init__(self, real):
        self.real = real
        self.resume = threading.Event()
        self.after_first = threading.Event()

    async def get_run(self, run_id):
        return await self.real.get_run(run_id)

    def is_thread_active(self, thread_id):
        return self.real.is_thread_active(thread_id)

    async def stream_events(self, run_id, after_event_id=0, poll_interval=0.05):
        stream = self.real.stream_events(run_id, after_event_id, poll_interval)
        count = 0
        try:
            while True:
                if count == 1:
                    self.after_first.set()
                    await asyncio.get_running_loop().run_in_executor(
                        None, self.resume.wait)
                event = await stream.__anext__()
                yield event
                count += 1
        except StopAsyncIteration:
            return
        finally:
            await stream.aclose()


def test_real_http_established_stream_stops_after_revocation(state):
    """A real uvicorn chunked HTTP stream, not a buffered ASGI transport."""
    _content_event(state, "第一段")
    _content_event(state, "第二段")
    value = _harness(state)
    harness = PausedHarness(value)
    plan_repo = InMemoryPlanRepository()
    stub = SessionIdentityProviderStub()
    stub.add_user(state.actor)
    deps = CanonicalDeps(
        harness=harness, thread_repo=state.persistence.thread_store,
        transcript_repo=state.persistence.transcript_store,
        plan_repo=plan_repo,
        artifact_service=InMemoryArtifactService(plan_repo),
        identity_provider=stub)
    app = create_app(deps)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started, "uvicorn did not start"
        headers = SessionIdentityProviderStub.headers(state.actor)
        with httpx.Client(timeout=httpx.Timeout(5.0, read=5.0)) as client:
            with client.stream(
                    "GET", f"http://127.0.0.1:{port}/api/v1/runs/{state.run_id}/events",
                    headers=headers) as response:
                assert response.status_code == 200
                lines = response.iter_lines()
                first = None
                for line in lines:
                    if line.startswith("data: "):
                        first = line[6:]
                        break
                assert first is not None and "第一段" in first
                assert harness.after_first.wait(2.0)
                state.persistence.thread_deletion_store.revoke(
                    state.thread_id, state.actor)
                harness.resume.set()
                remaining = []
                try:
                    for line in lines:
                        if line.startswith("data: "):
                            remaining.append(line[6:])
                except httpx.ReadTimeout:
                    pytest.fail("established HTTP SSE did not stop after revocation")
                assert all("第二段" not in item for item in remaining)
    finally:
        server.should_exit = True
        thread.join(10)
        asyncio.run(value.aclose())
