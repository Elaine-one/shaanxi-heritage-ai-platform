"""Retirement is an authenticated owner action with no client-chosen authority."""
import pytest
from fastapi.testclient import TestClient

from Agent.runtime.lifecycle.retirement import SiteCounts, RetirementResult, retirement_error
from Agent.tests.api._identity_stub import SessionIdentityProviderStub
from Agent.tests.api.test_canonical_api import _build_app, _create_thread


@pytest.fixture
def run_client():
    with TestClient(_build_app()) as client:
        thread = _create_thread(client)
        response = client.post(f"/api/v1/threads/{thread}/runs", json={"user_input": "原始请求"},
                               headers=SessionIdentityProviderStub.headers("u1"))
        assert response.status_code == 201, response.text
        yield client, response.json()["run_id"], thread


def _result(run):
    return RetirementResult(run_id=run, retirement_id="retire-1", proof_digest="d" * 64,
                            counts=SiteCounts(2, 0, 1, 1), already_retired=False)


def test_retirement_requires_session_and_csrf(run_client):
    client, run, _ = run_client
    assert client.post(f"/api/v1/runs/{run}/retire", json={}).status_code == 401
    headers = {key: value for key, value in SessionIdentityProviderStub.headers("u1").items()
               if key.lower() != "x-csrftoken"}
    assert client.post(f"/api/v1/runs/{run}/retire", json={}, headers=headers).status_code == 403


def test_other_owner_is_rejected_before_the_harness_call(run_client):
    client, run, _ = run_client
    called = []

    async def retire(*args, **kwargs):
        called.append(True)

    client.app.state.deps.harness.retire_run = retire
    response = client.post(f"/api/v1/runs/{run}/retire", json={},
                           headers=SessionIdentityProviderStub.headers("intruder"))
    assert response.status_code == 403 and not called


@pytest.mark.parametrize("body", [{"actor_user_id": "u1"}, {"execution_token": "x"},
                                  {"checkpoint_path": "C:/x"}, {"budget": 1}])
def test_body_cannot_choose_authority_or_scope(run_client, body):
    client, run, _ = run_client
    response = client.post(f"/api/v1/runs/{run}/retire", json=body,
                           headers=SessionIdentityProviderStub.headers("u1"))
    assert response.status_code == 422


def test_authorized_retirement_returns_counts_and_server_actor(run_client):
    client, run, thread = run_client
    observed = []

    async def retire(run_id, actor_user_id):
        observed.append((run_id, actor_user_id))
        return _result(run_id)

    client.app.state.deps.harness.retire_run = retire
    response = client.post(f"/api/v1/runs/{run}/retire", json={},
                           headers=SessionIdentityProviderStub.headers("u1"))
    assert response.status_code == 200
    assert response.json() == {
        "run_id": run, "retirement_id": "retire-1", "checkpoint_rows": 2,
        "write_rows": 0, "tool_receipts": 1, "stage_receipts": 1,
        "already_retired": False,
    }
    assert observed == [(run, "u1")] and "private" not in response.text


def test_refusal_is_a_conflict_with_a_closed_reason_and_stage(run_client):
    client, run, _ = run_client

    async def retire(run_id, actor_user_id):
        raise retirement_error("lease_active", stage="precheck")

    client.app.state.deps.harness.retire_run = retire
    response = client.post(f"/api/v1/runs/{run}/retire", json={},
                           headers=SessionIdentityProviderStub.headers("u1"))
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "RETIREMENT_REFUSED"
    assert body["details"] == {"reason": "lease_active", "stage": "precheck"}
    assert body["retryable"] is False
    assert "未删除" in body["message"]


def test_post_delete_refusal_does_not_claim_zero_deletion(run_client):
    client, run, _ = run_client

    async def retire(run_id, actor_user_id):
        raise retirement_error("marker_invalid", stage="deleted")

    client.app.state.deps.harness.retire_run = retire
    response = client.post(f"/api/v1/runs/{run}/retire", json={},
                           headers=SessionIdentityProviderStub.headers("u1"))
    assert response.status_code == 409
    body = response.json()
    assert body["details"] == {"reason": "marker_invalid", "stage": "deleted"}
    assert "未删除" not in body["message"]
    assert "成功" not in body["message"]
