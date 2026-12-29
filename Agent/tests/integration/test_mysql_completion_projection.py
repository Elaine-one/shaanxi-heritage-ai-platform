"""Real transaction/process/owner proof; all model calls forbidden."""
import asyncio
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from Agent.api_v1 import CanonicalDeps, create_app
from Agent.core.contracts import EventType, RunStatus, RuntimeEvent
from Agent.infrastructure.persistence.event_store import MySqlRuntimeEventStore
from Agent.runtime import HarnessRuntimeError
from Agent.core.contracts.completion import encode_completion
from Agent.tests.api._identity_stub import SessionIdentityProviderStub
from Agent.tests.fixtures.completion_recovery_worker import PAYLOAD, harness
from Agent.tests.integration.test_mysql_report_operations import state
from conftest import requires_mysql

pytestmark = [pytest.mark.integration, requires_mysql]


@pytest.mark.parametrize("after_event", [False, True])
def test_process_death_reconnect_repairs_once_after_authorization(state, tmp_path, after_event):
    (tmp_path / "fixture.json").write_text(json.dumps(dict(run_id=state.run_id, token=state.token,
        after_event=after_event)), encoding="utf-8")
    with (tmp_path / "stdout.log").open("wb") as out, (tmp_path / "stderr.log").open("wb") as err:
        process = subprocess.Popen([sys.executable, "-m", "Agent.tests.fixtures.completion_recovery_worker",
            "--root", str(tmp_path)], env={**os.environ, "AGENT_E2E_DB_ENV_FILE": os.environ["AGENT_DB_ENV_FILE"]},
            stdout=out, stderr=err, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            deadline = time.monotonic() + 30
            while not (tmp_path / "ready").exists():
                if process.poll() is not None or time.monotonic() > deadline:
                    pytest.fail((tmp_path / "stderr.log").read_text(encoding="utf-8", errors="replace"))
                time.sleep(.05)
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=10)
    p = state.persistence
    assert p.run_store.get(state.run_id).status is RunStatus.COMPLETED
    async def scenario():
        value = harness(p)
        identity = SessionIdentityProviderStub()
        identity.add_user(state.actor)
        identity.add_user("u1")
        app = create_app(CanonicalDeps(harness=value, thread_repo=p.thread_store,
            transcript_repo=p.transcript_store, plan_repo=p.plan_store, artifact_service=p.artifact_store,
            identity_provider=identity))
        try:
            count = lambda: sum(event.type is EventType.DONE for event in p.event_store.list_events(state.run_id))
            assert count() == int(after_event)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
                assert (await client.get(f"/api/v1/runs/{state.run_id}/events")).status_code == 401
                denied = await client.get(f"/api/v1/runs/{state.run_id}/events",
                    headers=SessionIdentityProviderStub.headers("u1"))
                assert denied.status_code == 403 and count() == int(after_event)
                response = await client.get(f"/api/v1/runs/{state.run_id}/events",
                    headers=SessionIdentityProviderStub.headers(state.actor))
                assert response.status_code == 200 and response.text.count("event: done") == 1
            done = [event for event in p.event_store.list_events(state.run_id) if event.type is EventType.DONE]
            assert len(done) == 1 and done[0].payload == PAYLOAD
            assert [event async for event in value.stream_events(state.run_id, done[0].event_id)] == []
            assert p.run_store.get(state.run_id).execution_token == state.token
            assert len(p.transcript_store.list_messages(state.thread_id)) == 2
            assert not any(event.type is EventType.MODEL_USAGE for event in p.event_store.list_events(state.run_id))
            (tmp_path / "result.json").write_text(json.dumps(dict(after_event=after_event, done_count=1,
                done_event_id=done[0].event_id, status="completed", model_calls=0,
                lease_unchanged=True, original_payload_retained=True, wrong_owner_refused=True)), encoding="utf-8")
        finally:
            await value.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("terminal", [EventType.DONE, EventType.ERROR])
def test_concurrent_event_owners_and_late_writer_share_one_completion(state, terminal):
    payload = PAYLOAD if terminal is EventType.DONE else {"code": "TOOL_ERROR", "message": "本轮执行失败"}
    event = RuntimeEvent(run_id=state.run_id, thread_id=state.thread_id, type=terminal, payload=payload)
    owners = [MySqlRuntimeEventStore(state.persistence.pool) for _ in range(8)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(lambda owner: owner.append(event).event_id, owners))
    assert len(set(ids)) == 1
    assert owners[0].append(event.model_copy(update={"payload": {}})).payload == payload
    assert len(state.persistence.event_store.list_events(state.run_id)) == 1


def test_legacy_null_completion_key_reuses_original_event_without_backfill(state):
    event = RuntimeEvent(run_id=state.run_id, thread_id=state.thread_id, type=EventType.DONE, payload=PAYLOAD)
    store = state.persistence.event_store
    original = store.append(event)
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("UPDATE runtime_events SET completion_key=NULL WHERE run_id=%s", (state.run_id,))
    reused = store.append(event.model_copy(update={"payload": {}}))
    assert reused.event_id == original.event_id and reused.payload == PAYLOAD
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("SELECT completion_key FROM runtime_events WHERE run_id=%s", (state.run_id,))
        assert cursor.fetchall() == ((None,),)


def test_legacy_completed_row_without_intent_does_not_invent_done(state):
    store = state.persistence.run_store
    assert store.transition(state.run_id, expected_status=RunStatus.RUNNING, target_status=RunStatus.COMPLETED)
    async def scenario():
        value = harness(state.persistence)
        try:
            assert [event async for event in value.stream_events(state.run_id)] == []
            assert store.get(state.run_id).completion_event is None
        finally:
            await value.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("target", [RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.WAITING_FOR_USER])
def test_completion_intent_cannot_be_committed_in_other_states(state, target):
    with pytest.raises(ValueError):
        state.persistence.run_store.transition(state.run_id, expected_status=RunStatus.RUNNING,
            target_status=target, completion_event=encode_completion(PAYLOAD))
    assert state.persistence.run_store.get(state.run_id).status is RunStatus.RUNNING


def test_completion_intent_shares_state_and_token_cas(state):
    store = state.persistence.run_store
    assert not store.transition(state.run_id, expected_status=RunStatus.RUNNING, target_status=RunStatus.COMPLETED,
        execution_token="wrong", completion_event=encode_completion(PAYLOAD))
    assert store.get(state.run_id).completion_event is None
    assert store.transition(state.run_id, expected_status=RunStatus.RUNNING, target_status=RunStatus.COMPLETED,
        execution_token=state.token, completion_event=encode_completion(PAYLOAD))
    assert not store.transition(state.run_id, expected_status=RunStatus.COMPLETED, target_status=RunStatus.COMPLETED,
        completion_event=encode_completion({}))
    assert store.get(state.run_id).completion_event == encode_completion(PAYLOAD)


def test_corrupt_completion_is_not_promoted_to_success(state):
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("UPDATE runs SET status='completed',completion_event=%s WHERE run_id=%s",
            ('{"version":true,"payload":{}}', state.run_id))
    async def scenario():
        value = harness(state.persistence)
        try:
            with pytest.raises(HarnessRuntimeError) as error:
                [event async for event in value.stream_events(state.run_id)]
            assert error.value.error.details["reason"] == "completion_receipt_invalid"
            assert not state.persistence.event_store.list_events(state.run_id)
        finally:
            await value.aclose()
    asyncio.run(scenario())
