"""Recovery is an authenticated owner action, not an arbitrary checkpoint API."""
import pytest
from fastapi.testclient import TestClient
from Agent.tests.api.test_canonical_api import _build_app, _create_thread
from Agent.tests.api._identity_stub import SessionIdentityProviderStub
from Agent.runtime.execution.types import RunHandle
from Agent.core.contracts import RunStatus


@pytest.fixture
def run_client():
    with TestClient(_build_app()) as client:
        thread = _create_thread(client)
        response = client.post(f"/api/v1/threads/{thread}/runs", json={"user_input": "原始请求"},
            headers=SessionIdentityProviderStub.headers("u1"))
        assert response.status_code == 201, response.text
        yield client, response.json()["run_id"], thread


def test_recovery_requires_session_and_csrf(run_client):
    client, run, _ = run_client
    assert client.post(f"/api/v1/runs/{run}/recover", json={}).status_code == 401
    headers = SessionIdentityProviderStub.headers("u1")
    headers = {key: value for key, value in headers.items() if key.lower() != "x-csrftoken"}
    response = client.post(f"/api/v1/runs/{run}/recover", json={}, headers=headers)
    assert response.status_code == 403


def test_other_owner_is_rejected_before_recovery_call(run_client):
    client, run, _ = run_client
    called = []
    async def recover(*args, **kwargs):
        called.append(True)
    client.app.state.deps.harness.recover_run = recover
    response = client.post(f"/api/v1/runs/{run}/recover", json={},
        headers=SessionIdentityProviderStub.headers("intruder"))
    assert response.status_code == 403 and not called


@pytest.mark.parametrize("body", [{"actor_user_id": "u1"}, {"execution_context": {}},
    {"budget": 900000}, {"node": "model_step"}])
def test_recovery_body_cannot_choose_authority_budget_or_node(run_client, body):
    client, run, _ = run_client
    response = client.post(f"/api/v1/runs/{run}/recover", json=body,
        headers=SessionIdentityProviderStub.headers("u1"))
    assert response.status_code == 422


def test_authorized_recovery_returns_same_run_and_server_actor(run_client):
    client, run, thread = run_client
    observed = []
    async def recover(run_id, actor_user_id, execution_context=None):
        observed.append((run_id, actor_user_id))
        return RunHandle(run_id, thread, RunStatus.RUNNING)
    client.app.state.deps.harness.recover_run = recover
    response = client.post(f"/api/v1/runs/{run}/recover", json={},
        headers=SessionIdentityProviderStub.headers("u1"))
    assert response.status_code == 202 and response.json()["run_id"] == run
    assert observed == [(run, "u1")]
