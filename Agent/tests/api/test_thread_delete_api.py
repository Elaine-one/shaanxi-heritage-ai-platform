"""Thread deletion API: owner/CSRF, idempotency and phase semantics."""
import pytest
from fastapi.testclient import TestClient

from Agent.runtime.lifecycle.thread_deletion import ThreadDeletionResult
from Agent.tests.api._identity_stub import SessionIdentityProviderStub
from Agent.tests.api.test_canonical_api import _build_app, _create_thread


@pytest.fixture
def thread_client():
    with TestClient(_build_app()) as client:
        thread = _create_thread(client)
        yield client, thread


def _headers(actor="u1"):
    return SessionIdentityProviderStub.headers(actor)


def test_delete_requires_session_csrf_and_body_authority(thread_client):
    client, thread = thread_client
    assert client.request("DELETE", f"/api/v1/threads/{thread}", json={}).status_code == 401
    headers = {k: v for k, v in _headers().items() if k.lower() != "x-csrftoken"}
    assert client.request("DELETE", f"/api/v1/threads/{thread}", json={},
                             headers=headers).status_code == 403
    for body in ({"actor_user_id": "u1"}, {"execution_token": "x"},
                 {"checkpoint_path": "C:/x"}, {"scope": "all"}):
        assert client.request("DELETE", f"/api/v1/threads/{thread}", json=body,
                                 headers=_headers()).status_code == 422
    assert client.request("DELETE", f"/api/v1/threads/{thread}", json={},
                             headers=_headers("intruder")).status_code == 403


def test_bare_delete_without_body_is_accepted(thread_client):
    client, thread = thread_client
    response = client.request("DELETE", f"/api/v1/threads/{thread}", headers=_headers())
    assert response.status_code == 200
    assert response.json()["status"] == "deleted"


def test_authorized_delete_revokes_access_and_hides_thread(thread_client):
    client, thread = thread_client
    first = client.request("DELETE", f"/api/v1/threads/{thread}", json={}, headers=_headers())
    assert first.status_code == 200
    body = first.json()
    assert body["thread_id"] == thread and body["status"] == "deleted"
    assert body["access_revoked"] is True and body["phase"] == "completed"
    assert body["cleanup_complete"] is True and body["blocked_reason"] is None
    listed = client.get("/api/v1/threads", headers=_headers())
    assert thread not in {row["thread_id"] for row in listed.json()["threads"]}
    assert client.get(f"/api/v1/threads/{thread}", headers=_headers()).status_code == 404
    assert client.get(f"/api/v1/threads/{thread}/transcript",
                      headers=_headers()).status_code == 404
    assert client.get(f"/api/v1/threads/{thread}/runs/active",
                      headers=_headers()).status_code == 404
    assert client.post(f"/api/v1/threads/{thread}/runs", json={"user_input": "x"},
                       headers=_headers()).status_code == 404
    again = client.request("DELETE", f"/api/v1/threads/{thread}", json={}, headers=_headers())
    assert again.status_code == 200 and again.json() == body


def test_blocked_cleanup_is_reported_without_faking_completion(thread_client):
    client, thread = thread_client

    async def blocked(thread_id, actor_user_id):
        return ThreadDeletionResult(
            thread_id=thread_id, deletion_id="d" * 64, phase="blocked",
            steps={"site": {"blocked_runs": 1}}, access_revoked=True,
            cleanup_complete=False, blocked_reason="execution_still_active")

    client.app.state.deps.harness.delete_thread = blocked
    response = client.request("DELETE", f"/api/v1/threads/{thread}", json={}, headers=_headers())
    assert response.status_code == 200
    body = response.json()
    assert body["access_revoked"] is True and body["cleanup_complete"] is False
    assert body["phase"] == "blocked" and body["blocked_reason"] == "execution_still_active"
    assert "content" not in str(body).lower()


def test_run_and_sse_are_revoked_after_thread_delete(thread_client):
    client, thread = thread_client
    created = client.post(f"/api/v1/threads/{thread}/runs", json={"user_input": "x"},
                          headers=_headers())
    assert created.status_code == 201, created.text
    run_id = created.json()["run_id"]
    assert client.request("DELETE", f"/api/v1/threads/{thread}", json={},
                          headers=_headers()).status_code == 200
    assert client.get(f"/api/v1/runs/{run_id}", headers=_headers()).status_code == 404
    assert client.get(f"/api/v1/runs/{run_id}/events", headers=_headers()).status_code == 404
