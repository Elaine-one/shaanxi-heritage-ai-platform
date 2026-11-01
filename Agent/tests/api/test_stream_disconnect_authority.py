# -*- coding: utf-8 -*-
"""RG-11: a real HTTP transport abort must not cancel or fake the Run result.

The browser-side reconciliation is covered by the shared SSE helper tests; this
test proves the server stays authoritative after the client closes a real
chunked SSE connection, and that GET /runs/{id} reports the eventual terminal
state without creating another Run.
"""
import asyncio
import socket
import threading
import time

import httpx
import pytest
import uvicorn

from Agent.api_v1.app import create_app
from Agent.api_v1.deps import CanonicalDeps
from Agent.core.contracts import (HarnessDependencies, InMemoryRuntimeEventStore,
                                  for_testing)
from Agent.domain import InMemoryArtifactService, InMemoryPlanRepository
from Agent.runtime import (InMemoryHeritageHarness, ModelResponse,
                           StaticToolCatalog, ToolExecutor,
                           default_context_assembler, default_transcript_resolver)
from Agent.tests.api._identity_stub import SessionIdentityProviderStub
from Agent.threads import (InMemoryThreadRepository, InMemoryTranscriptRepository,
                           MemoryRecoveryStore)


class SlowModel:
    def __init__(self):
        self.steps = 0

    async def step(self, request):
        self.steps += 1
        if self.steps == 1:
            return ModelResponse(content="第一段", token_usage=1)
        await asyncio.sleep(0.6)
        return ModelResponse(done=True, token_usage=1)


def _app():
    threads = InMemoryThreadRepository()
    transcript = InMemoryTranscriptRepository()
    recovery = MemoryRecoveryStore()
    harness = InMemoryHeritageHarness(
        deps=HarnessDependencies(
            limits=for_testing(), event_store=InMemoryRuntimeEventStore(),
            tool_catalog=StaticToolCatalog(),
            context_assembler=default_context_assembler(
                transcript_resolver=default_transcript_resolver(
                    thread_repo=threads, transcript_repo=transcript)),
            model_factory=None, checkpoint_provider=recovery._provider),
        thread_repo=threads, transcript_repo=transcript,
        recovery_store=recovery, model=SlowModel(),
        executor=ToolExecutor([], default_timeout_seconds=10))
    plan_repo = InMemoryPlanRepository()
    stub = SessionIdentityProviderStub()
    stub.add_user("u1")
    return create_app(CanonicalDeps(
        harness=harness, thread_repo=threads, transcript_repo=transcript,
        plan_repo=plan_repo, artifact_service=InMemoryArtifactService(plan_repo),
        identity_provider=stub)), stub


def _wait_server(server, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started, "uvicorn did not start"


@pytest.mark.slow
def test_http_disconnect_does_not_cancel_the_run_and_status_is_authoritative():
    app, stub = _app()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    headers = SessionIdentityProviderStub.headers("u1")
    try:
        _wait_server(server)
        with httpx.Client(timeout=httpx.Timeout(5.0, read=5.0)) as client:
            thread_response = client.post(
                f"http://127.0.0.1:{port}/api/v1/threads", json={}, headers=headers)
            assert thread_response.status_code in {200, 201}, thread_response.text
            thread_id = thread_response.json()["thread_id"]
            run_response = client.post(
                f"http://127.0.0.1:{port}/api/v1/threads/{thread_id}/runs",
                json={"user_input": "生成攻略"}, headers=headers)
            assert run_response.status_code in {200, 201}, run_response.text
            run_id = run_response.json()["run_id"]

            # Read the first real chunked frame, then close the connection.
            with client.stream(
                    "GET", f"http://127.0.0.1:{port}/api/v1/runs/{run_id}/events",
                    headers=headers) as response:
                assert response.status_code == 200
                saw_content = False
                for line in response.iter_lines():
                    if line.startswith("data: ") and "第一段" in line:
                        saw_content = True
                        break
                assert saw_content, "the real SSE stream did not deliver the first chunk"

            # The Run is independent of the transport. Poll the authoritative
            # endpoint; a disconnect must not have cancelled it.
            deadline = time.monotonic() + 8.0
            status = None
            while time.monotonic() < deadline:
                snapshot = client.get(
                    f"http://127.0.0.1:{port}/api/v1/runs/{run_id}", headers=headers)
                assert snapshot.status_code == 200, snapshot.text
                status = snapshot.json()["status"]
                if status in {"completed", "failed", "cancelled"}:
                    break
                time.sleep(0.05)
            assert status == "completed", status
            messages = client.get(
                f"http://127.0.0.1:{port}/api/v1/threads/{thread_id}/transcript",
                headers=headers)
            assert messages.status_code == 200, messages.text
            body = messages.json()
            assert "第一段" in str(body), body
    finally:
        server.should_exit = True
        thread.join(10)
