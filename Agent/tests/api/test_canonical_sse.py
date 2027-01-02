# -*- coding: utf-8 -*-
"""Canonical SSE 契约测试（接口前缀为 ``/api/v1``、认证为 Session+CSRF）。

覆盖：event id 严格升序、event/data 格式、Last-Event-ID 严格校验与续传、
terminal 关闭、owner 校验（session 认证：缺失/无效 → 401，非 owner → 403，
失败不得建立事件流）、错误不泄露内部异常、未知 Run / 非法游标安全失败。
"""

import re
import time

import pytest
from fastapi.testclient import TestClient

from Agent.api_v1 import CanonicalDeps, create_app
from Agent.core.contracts import (
    ErrorCode,
    HarnessDependencies,
    InMemoryRuntimeEventStore,
    for_testing,
    new_run_id,
)
from Agent.domain import InMemoryArtifactService, InMemoryPlanRepository
from Agent.runtime import (
    InMemoryHeritageHarness,
    ModelResponse,
    StaticToolCatalog,
    ToolExecutor,
    default_context_assembler,
    default_transcript_resolver,
)
from Agent.threads import (
    InMemoryThreadRepository,
    InMemoryTranscriptRepository,
    MemoryRecoveryStore,
)
from _identity_stub import SessionIdentityProviderStub


class FakeModel:
    def __init__(self):
        self._step = 0

    async def step(self, request):
        self._step += 1
        if self._step == 1:
            return ModelResponse(content="你好", token_usage=1)
        return ModelResponse(done=True, token_usage=1)


@pytest.fixture
def client():
    trepo = InMemoryThreadRepository()
    tr = InMemoryTranscriptRepository()
    rs = MemoryRecoveryStore()
    deps_h = HarnessDependencies(
        limits=for_testing(), event_store=InMemoryRuntimeEventStore(),
        tool_catalog=StaticToolCatalog(),
        context_assembler=default_context_assembler(
            transcript_resolver=default_transcript_resolver(
                thread_repo=trepo, transcript_repo=tr,
            )
        ),
        model_factory=None,
        checkpoint_provider=rs._provider,
    )
    harness = InMemoryHeritageHarness(
        deps=deps_h, thread_repo=trepo, transcript_repo=tr,
        recovery_store=rs, model=FakeModel(),
        executor=ToolExecutor([], default_timeout_seconds=10),
    )
    plan_repo = InMemoryPlanRepository()
    stub = SessionIdentityProviderStub()
    for user_id in ("u1", "owner", "intruder"):
        stub.add_user(user_id)
    app = create_app(CanonicalDeps(
        harness=harness, thread_repo=trepo, transcript_repo=tr,
        plan_repo=plan_repo, artifact_service=InMemoryArtifactService(plan_repo),
        identity_provider=stub,
    ))
    with TestClient(app) as c:
        yield c


def _create_run(client, actor="u1"):
    r = client.post("/api/v1/threads",
                    headers=SessionIdentityProviderStub.headers(actor))
    tid = r.json()["thread_id"]
    r2 = client.post(f"/api/v1/threads/{tid}/runs",
                     json={"user_input": "hi"},
                     headers=SessionIdentityProviderStub.headers(actor))
    return r2.json()["run_id"]


class TestSSEFormat:
    def test_event_id_strictly_increasing(self, client):
        run_id = _create_run(client)
        time.sleep(0.3)
        r = client.get(f"/api/v1/runs/{run_id}/events",
                       headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 200
        assert "text/event-stream" in r.headers["content-type"]
        ids = [int(m) for m in re.findall(r"^id: (\d+)$", r.text, re.M)]
        assert ids == sorted(ids) and ids, "event id 必须严格升序且非空"

    def test_event_and_data_format(self, client):
        run_id = _create_run(client)
        time.sleep(0.3)
        r = client.get(f"/api/v1/runs/{run_id}/events",
                       headers=SessionIdentityProviderStub.headers("u1"))
        assert "event: content_delta" in r.text
        assert "data: " in r.text
        assert "event: done" in r.text

    def test_terminal_closes_stream(self, client):
        run_id = _create_run(client)
        time.sleep(0.3)
        r = client.get(f"/api/v1/runs/{run_id}/events",
                       headers=SessionIdentityProviderStub.headers("u1"))
        assert "event: done" in r.text
        assert r.text.endswith("\n\n")

    def test_unknown_run_safe_404(self, client):
        r = client.get(f"/api/v1/runs/{new_run_id()}/events",
                       headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 404
        assert r.json()["code"] == ErrorCode.RUN_NOT_FOUND.value

    def test_error_event_does_not_leak_internal(self, client):
        run_id = _create_run(client)
        time.sleep(0.3)
        r = client.get(f"/api/v1/runs/{run_id}/events",
                       headers=SessionIdentityProviderStub.headers("u1"))
        assert "Traceback" not in r.text
        assert "object at" not in r.text
        assert "D:\\" not in r.text


class TestSSEOwner:
    def test_missing_session_rejected_not_stream(self, client):
        """无 session → 401；不得建立事件流，不泄露事件帧或 Run ID。"""
        run_id = _create_run(client)
        r = client.get(f"/api/v1/runs/{run_id}/events")  # 无 cookie
        assert r.status_code == 401
        assert r.json()["code"] == ErrorCode.UNAUTHENTICATED.value
        assert "text/event-stream" not in r.headers.get("content-type", "")
        assert "event:" not in r.text
        assert "data:" not in r.text
        assert run_id not in r.text

    def test_invalid_session_rejected_not_stream(self, client):
        run_id = _create_run(client)
        r = client.get(f"/api/v1/runs/{run_id}/events",
                       headers={"Cookie": "sessionid=bogus-session-id"})
        assert r.status_code == 401
        assert r.json()["code"] == ErrorCode.UNAUTHENTICATED.value
        assert "text/event-stream" not in r.headers.get("content-type", "")
        assert "event:" not in r.text

    def test_cross_owner_sse_forbidden_not_stream(self, client):
        run_id = _create_run(client, actor="owner")
        time.sleep(0.3)
        r = client.get(f"/api/v1/runs/{run_id}/events",
                       headers=SessionIdentityProviderStub.headers("intruder"))
        assert r.status_code == 403
        assert "text/event-stream" not in r.headers.get("content-type", "")
        assert "event:" not in r.text

    def test_owner_replay_ok(self, client):
        run_id = _create_run(client, actor="u1")
        time.sleep(0.3)
        r = client.get(f"/api/v1/runs/{run_id}/events",
                       headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 200
        assert "event: done" in r.text


class TestSSECursor:
    def test_invalid_cursor_rejected(self, client):
        run_id = _create_run(client)
        time.sleep(0.3)
        for header in ("abc", "-1", "  ", "99999999999999999999999999"):
            r = client.get(f"/api/v1/runs/{run_id}/events",
                           headers={**SessionIdentityProviderStub.headers("u1"),
                                    "Last-Event-ID": header})
            assert r.status_code == 422, header
            assert r.json()["code"] == ErrorCode.VALIDATION_ERROR.value

    def test_invalid_query_cursor_rejected(self, client):
        run_id = _create_run(client)
        time.sleep(0.3)
        r = client.get(f"/api/v1/runs/{run_id}/events?after_event_id=-1",
                       headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 422

    def test_header_wins_over_conflicting_query(self, client):
        """Last-Event-ID 与 after_event_id 并存不再 422：header 优先。

        标准 EventSource 自动重连会同时携带两者（URL 里是旧 query），按
        冲突拒绝会让标准重连路径失效。以 header 游标为准续传（回放不含
        query 游标之后、header 游标之前的事件）。
        """
        run_id = _create_run(client)
        time.sleep(0.3)
        full = client.get(f"/api/v1/runs/{run_id}/events",
                          headers=SessionIdentityProviderStub.headers("u1")).text
        ids = [int(m) for m in re.findall(r"^id: (\d+)$", full, re.M)]
        header_cursor, query_cursor = ids[-1], ids[0]
        assert header_cursor > query_cursor
        r = client.get(
            f"/api/v1/runs/{run_id}/events?after_event_id={query_cursor}",
            headers={**SessionIdentityProviderStub.headers("u1"),
                     "Last-Event-ID": str(header_cursor)})
        assert r.status_code == 200
        replayed = [int(m) for m in re.findall(r"^id: (\d+)$", r.text, re.M)]
        # header 游标已是末尾事件：回放为空即证明 header 生效；若 query 生效，
        # (query_cursor, header_cursor] 区间的事件会被错误回放。
        assert replayed == []
        assert all(i > header_cursor for i in replayed)

    def test_invalid_header_rejected_even_with_valid_query(self, client):
        """header 优先 = header 是实际生效来源：header 非法仍 422（不静默
        回退到 query，也不静默回放为 0）。"""
        run_id = _create_run(client)
        time.sleep(0.3)
        r = client.get(f"/api/v1/runs/{run_id}/events?after_event_id=1",
                       headers={**SessionIdentityProviderStub.headers("u1"),
                                "Last-Event-ID": "bad"})
        assert r.status_code == 422
        assert r.json()["code"] == ErrorCode.VALIDATION_ERROR.value

    def test_header_query_consistent_ok(self, client):
        run_id = _create_run(client)
        time.sleep(0.3)
        r = client.get(f"/api/v1/runs/{run_id}/events?after_event_id=0",
                       headers={**SessionIdentityProviderStub.headers("u1"),
                                "Last-Event-ID": "0"})
        assert r.status_code == 200

    def test_last_event_id_replay_from_cursor(self, client):
        run_id = _create_run(client)
        time.sleep(0.3)
        full = client.get(f"/api/v1/runs/{run_id}/events",
                          headers=SessionIdentityProviderStub.headers("u1")).text
        ids = [int(m) for m in re.findall(r"^id: (\d+)$", full, re.M)]
        assert len(ids) >= 2
        after = ids[0]
        replayed = client.get(
            f"/api/v1/runs/{run_id}/events",
            headers={**SessionIdentityProviderStub.headers("u1"),
                     "Last-Event-ID": str(after)}).text
        replayed_ids = [int(m) for m in re.findall(r"^id: (\d+)$", replayed, re.M)]
        assert replayed_ids and replayed_ids[0] > after
        assert all(i > after for i in replayed_ids)

    def test_invalid_cursor_does_not_start_stream(self, client):
        run_id = _create_run(client)
        r = client.get(f"/api/v1/runs/{run_id}/events?after_event_id=bad",
                       headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 422
        assert "text/event-stream" not in r.headers.get("content-type", "")
