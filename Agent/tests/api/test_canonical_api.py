# -*- coding: utf-8 -*-
"""Canonical API 契约测试（接口前缀为 ``/api/v1``、认证为 Session+CSRF）。

覆盖：唯一 actor 规则（身份只来自注入的身份验证能力：session cookie；
unsafe 方法需 CSRF；``X-Actor-User-Id`` 被拒绝）、schema extra 拒绝、
规范 ID / owner 隔离、统一错误 HTTP 映射、Plan/Artifact 不变量不可被
API 绕过、legacy adapter 边界。
"""

import asyncio
import time
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from Agent.api_v1 import CanonicalDeps, create_app
from Agent.core.contracts import (
    ErrorCode,
    HarnessDependencies,
    InMemoryRuntimeEventStore,
    RevisionStatus,
    RunStatus,
    ThreadStatus,
    for_testing,
    new_plan_id,
    new_revision_id,
    new_run_id,
    new_thread_id,
    utc_now,
)
from Agent.domain import (
    InMemoryArtifactService,
    InMemoryPlanRepository,
    PlanRevision,
)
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
    ThreadMetadata,
)
from Agent.threads.thread_cursor import decode_thread_cursor, encode_thread_cursor
from _identity_stub import SessionIdentityProviderStub


class FakeModel:
    def __init__(self):
        self._done = False

    async def step(self, request):
        if not self._done:
            self._done = True
            return ModelResponse(content="你好", token_usage=1)
        return ModelResponse(done=True, token_usage=1)


def _build_app_and_repo(model=None, readiness_probes=(),
                        interaction_answer_sink=None):
    """构建 app 并同时返回 thread repo（供历史列表分页测试直接注入数据）。"""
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
        recovery_store=rs, model=model or FakeModel(),
        executor=ToolExecutor([], default_timeout_seconds=10),
    )
    plan_repo = InMemoryPlanRepository()
    stub = SessionIdentityProviderStub()
    for user_id in ("u1", "owner", "intruder", "u_new"):
        stub.add_user(user_id)
    deps = CanonicalDeps(
        harness=harness, thread_repo=trepo, transcript_repo=tr,
        plan_repo=plan_repo, artifact_service=InMemoryArtifactService(plan_repo),
        identity_provider=stub,
        readiness_probes=readiness_probes,
        interaction_answer_sink=interaction_answer_sink,
    )
    return create_app(deps), trepo


def _build_app(model=None, readiness_probes=(), interaction_answer_sink=None):
    return _build_app_and_repo(model, readiness_probes, interaction_answer_sink)[0]


@pytest.fixture
def client():
    with TestClient(_build_app()) as c:
        yield c


def _create_thread(client, user_id="u1"):
    r = client.post("/api/v1/threads",
                    headers=SessionIdentityProviderStub.headers(user_id))
    assert r.status_code == 201, r.text
    return r.json()["thread_id"]


class TestActorRule:
    """唯一 actor：身份只来自注入的身份验证能力（session cookie；unsafe
 方法需 CSRF）；缺失/无效 session → 401；body 不得携带身份；
 ``X-Actor-User-Id`` 被拒绝（422），不产生 header 身份后门。"""

    def test_thread_create_requires_credentials(self, client):
        """无任何凭据的 unsafe 请求 → 401（session 判定一律先于
 CSRF/来源校验；该场景必须返回 401 而非 CSRF_FAILURE，反例已在
 test_no_session_no_csrf_401 与本测试双处锁定）；纯 session 缺失语义
 由 GET 路径验证（test_get_thread_requires_session）。"""
        r = client.post("/api/v1/threads", json={"display_metadata": {}})
        assert r.status_code == 401
        assert r.json()["code"] == ErrorCode.UNAUTHENTICATED.value

    def test_thread_create_forbids_body_owner(self, client):
        """body 不得指定 owner（伪造他人创建）。"""
        r = client.post("/api/v1/threads", json={"user_id": "intruder"},
                        headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 422  # extra=forbid 拒绝未知字段

    def test_get_thread_requires_session(self, client):
        tid = _create_thread(client)
        r = client.get(f"/api/v1/threads/{tid}")
        assert r.status_code == 401
        assert r.json()["code"] == ErrorCode.UNAUTHENTICATED.value

    def test_invalid_session_rejected(self, client):
        r = client.get(f"/api/v1/threads/{_create_thread(client)}",
                       headers={"Cookie": "sessionid=bogus-session-id"})
        assert r.status_code == 401
        assert r.json()["code"] == ErrorCode.UNAUTHENTICATED.value

    def test_run_create_forbids_body_actor(self, client):
        tid = _create_thread(client)
        r = client.post(f"/api/v1/threads/{tid}/runs",
                        json={"user_input": "hi", "actor_user_id": "u1"},
                        headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 422  # extra=forbid 拒绝 body actor


class TestSchemaAndOwnership:
    def test_thread_extra_field_rejected(self, client):
        r = client.post("/api/v1/threads", json={"bogus": 1},
                        headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 422

    def test_thread_owner_isolation(self, client):
        tid = _create_thread(client, user_id="owner")
        r = client.get(f"/api/v1/threads/{tid}",
                       headers=SessionIdentityProviderStub.headers("intruder"))
        assert r.status_code == 403
        assert r.json()["code"] == ErrorCode.THREAD_FORBIDDEN.value

    def test_noncanonical_thread_id_rejected(self, client):
        r = client.get("/api/v1/threads/session-123",
                       headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 422  # validate_id 拒绝非 canonical

    def test_old_session_id_not_accepted_as_canonical(self, client):
        r = client.post("/api/v1/threads/session-123/runs",
                        json={"user_input": "x"},
                        headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 422  # path 参数 validate_id 失败


class TestRunAndErrorMapping:
    def test_create_and_get_run(self, client):
        tid = _create_thread(client)
        r = client.post(f"/api/v1/threads/{tid}/runs",
                        json={"user_input": "hi"},
                        headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 201
        run_id = r.json()["run_id"]
        r2 = client.get(f"/api/v1/runs/{run_id}",
                        headers=SessionIdentityProviderStub.headers("u1"))
        assert r2.status_code == 200
        assert r2.json()["run_id"] == run_id

    def test_run_read_requires_session(self, client):
        tid = _create_thread(client)
        r = client.post(f"/api/v1/threads/{tid}/runs",
                        json={"user_input": "hi"},
                        headers=SessionIdentityProviderStub.headers("u1"))
        run_id = r.json()["run_id"]
        r2 = client.get(f"/api/v1/runs/{run_id}")  # 无 session
        assert r2.status_code == 401
        assert r2.json()["code"] == ErrorCode.UNAUTHENTICATED.value

    def test_run_cross_owner_forbidden(self, client):
        tid = _create_thread(client, user_id="owner")
        r = client.post(f"/api/v1/threads/{tid}/runs",
                        json={"user_input": "hi"},
                        headers=SessionIdentityProviderStub.headers("owner"))
        run_id = r.json()["run_id"]
        r2 = client.get(f"/api/v1/runs/{run_id}",
                        headers=SessionIdentityProviderStub.headers("intruder"))
        assert r2.status_code == 403

    def test_unknown_run_404(self, client):
        r = client.get(f"/api/v1/runs/{new_run_id()}",
                       headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 404
        assert r.json()["code"] == ErrorCode.RUN_NOT_FOUND.value

    def test_thread_busy_maps_409(self):
        """同 Thread 并发第二个 Run → THREAD_BUSY(409)（用挂起模型占住线程）。"""

        class HangingModel:
            async def step(self, request):
                await asyncio.Event().wait()

        with TestClient(_build_app(HangingModel())) as c:
            tid = _create_thread(c)
            r1 = c.post(f"/api/v1/threads/{tid}/runs",
                        json={"user_input": "hi"},
                        headers=SessionIdentityProviderStub.headers("u1"))
            r2 = c.post(f"/api/v1/threads/{tid}/runs",
                        json={"user_input": "again"},
                        headers=SessionIdentityProviderStub.headers("u1"))
            assert r2.status_code == 409
            assert r2.json()["code"] == ErrorCode.THREAD_BUSY.value


class TestArtifactRequestEndpoint:
    """POST /revisions/{id}/artifacts 成功路径：创建 Artifact 且不改变
    工作版本与 Plan 工作指针（种子经仓储 append，端点本身只做装配）。"""

    def test_artifact_request_success_and_revision_unchanged(self, client):
        tid = _create_thread(client, user_id="u1")
        plan_repo = client.app.state.deps.plan_repo
        pid, rid = new_plan_id(), new_revision_id()
        plan_repo.create_plan(pid, tid, "u1")
        plan_repo.append_working_revision(
            PlanRevision(revision_id=rid, plan_id=pid, thread_id=tid,
                         payload={"days": 3}, created_by_user_id="u1"),
            "u1", expected_revision_id=None)
        r = client.post(f"/api/v1/revisions/{rid}/artifacts",
                        json={"format": "pdf"},
                        headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["revision_id"] == rid
        assert body["plan_id"] == pid
        assert body["format"] == "pdf"
        # 端点不得推进工作版本或改写 revision 状态
        stored = plan_repo.get_revision(rid, "u1")
        assert stored.status is RevisionStatus.WORKING
        assert plan_repo.get_plan(pid, "u1").working_revision_id == rid
        # 同 revision 同 format 幂等：再次请求返回同一 Artifact
        r2 = client.post(f"/api/v1/revisions/{rid}/artifacts",
                         json={"format": "pdf"},
                         headers=SessionIdentityProviderStub.headers("u1"))
        assert r2.status_code == 201, r2.text
        assert r2.json()["artifact_id"] == body["artifact_id"]


class TestResumeRunConsistency:
    """resume 路径 run_id 必须与 interaction 所属 Run 一致。"""

    def test_cross_run_resume_rejected(self):
        """Run A 路径 + Run B 的 interaction → 拒绝，两个 Run 保持 waiting。"""
        from Agent.runtime import ModelResponse as MR

        class InteractionModel:
            async def step(self, request):
                return MR(request_interaction=True, interaction_prompt="确认？",
                          interaction_options=["是"], token_usage=1)

        with TestClient(_build_app(InteractionModel())) as c:
            # 两个 thread 各一个 waiting run
            runs = []
            for _ in range(2):
                tid = _create_thread(c)
                r = c.post(f"/api/v1/threads/{tid}/runs",
                           json={"user_input": "规划"},
                           headers=SessionIdentityProviderStub.headers("u1"))
                run_id = r.json()["run_id"]
                for _ in range(50):
                    snap = c.get(f"/api/v1/runs/{run_id}",
                                 headers=SessionIdentityProviderStub.headers("u1")).json()
                    if snap["status"] == "waiting_for_user" and snap["interaction_id"]:
                        runs.append((run_id, snap["interaction_id"]))
                        break
                    time.sleep(0.02)
            assert len(runs) == 2
            run_a, inter_a = runs[0]
            run_b, inter_b = runs[1]
            # Run A 路径 + Run B interaction → 同 owner 路径不一致：409 INVALID_RESUME
            r = c.post(f"/api/v1/runs/{run_a}/interactions/{inter_b}/resume",
                       json={"answer": "是"},
                       headers=SessionIdentityProviderStub.headers("u1"))
            assert r.status_code == 409, r.text
            assert r.json()["code"] == ErrorCode.INVALID_RESUME.value
            # 响应不得泄露实际 Run B ID / interaction_run_id 字段
            assert run_b not in r.text
            assert "interaction_run_id" not in r.text
            # 两个 Run 状态不变（仍 waiting）
            for run_id, _ in runs:
                snap = c.get(f"/api/v1/runs/{run_id}",
                             headers=SessionIdentityProviderStub.headers("u1")).json()
                assert snap["status"] == "waiting_for_user"

    def test_cross_owner_cross_run_forbidden(self):
        """跨 owner + 路径 Run 不一致 → 403 THREAD_FORBIDDEN，响应不含受保护 ID。

 复现：interaction B 属于 owner 的 Run B；intruder 携带自己的 Run A 路径
 + interaction B。授权必须先于路径一致性检查，返回 403（而非 409/
 INVALID_RESUME），且响应 body 不得含 Run B ID、interaction_run_id、
 thread_id、traceback 或内部异常。
 """
        from Agent.runtime import ModelResponse as MR

        class AlwaysInteractionModel:
            async def step(self, request):
                return MR(request_interaction=True, interaction_prompt="确认？",
                          interaction_options=["是"], token_usage=1)

        with TestClient(_build_app(AlwaysInteractionModel())) as c:
            # owner 的 Run B
            tid_b = _create_thread(c, user_id="owner")
            r = c.post(f"/api/v1/threads/{tid_b}/runs", json={"user_input": "规划"},
                       headers=SessionIdentityProviderStub.headers("owner"))
            run_b = r.json()["run_id"]
            # intruder 的 Run A
            tid_a = _create_thread(c, user_id="intruder")
            r = c.post(f"/api/v1/threads/{tid_a}/runs", json={"user_input": "入侵"},
                       headers=SessionIdentityProviderStub.headers("intruder"))
            run_a = r.json()["run_id"]
            inter_b = None
            run_a_waiting = False
            for _ in range(100):
                snap_b = c.get(f"/api/v1/runs/{run_b}",
                               headers=SessionIdentityProviderStub.headers("owner")).json()
                if not run_a_waiting:
                    snap_a = c.get(f"/api/v1/runs/{run_a}",
                                   headers=SessionIdentityProviderStub.headers("intruder")).json()
                    run_a_waiting = (snap_a["status"] == "waiting_for_user")
                if snap_b["status"] == "waiting_for_user" and snap_b["interaction_id"]:
                    inter_b = snap_b["interaction_id"]
                    if run_a_waiting:
                        break
                time.sleep(0.02)
            assert inter_b is not None and run_a_waiting
            # intruder：Run A 路径 + owner 的 interaction B → 必须 403 THREAD_FORBIDDEN
            r = c.post(f"/api/v1/runs/{run_a}/interactions/{inter_b}/resume",
                       json={"answer": "是"},
                       headers=SessionIdentityProviderStub.headers("intruder"))
            assert r.status_code == 403, r.text
            assert r.json()["code"] == ErrorCode.THREAD_FORBIDDEN.value
            # 响应不得泄露受保护 ID / 内部异常
            body = r.text
            assert run_b not in body
            assert run_a not in body
            assert tid_b not in body and tid_a not in body
            assert inter_b not in body
            assert "interaction_run_id" not in body
            assert "Traceback" not in body
            # 状态不变：两 Run 仍 waiting（各自 owner 可读）
            for run_id, owner in ((run_a, "intruder"), (run_b, "owner")):
                snap = c.get(f"/api/v1/runs/{run_id}",
                             headers=SessionIdentityProviderStub.headers(owner)).json()
                assert snap["status"] == "waiting_for_user"

    def test_normal_resume_same_run(self, client):
        """正常同 Run interaction 可恢复。"""
        from Agent.runtime import ModelResponse as MR

        class InteractionThenDoneModel:
            def __init__(self):
                self._step = 0

            async def step(self, request):
                self._step += 1
                if self._step == 1:
                    return MR(request_interaction=True, interaction_prompt="确认？",
                              interaction_options=["是"], token_usage=1)
                return MR(content="好的", token_usage=1) if self._step == 2 \
                    else MR(done=True, token_usage=1)

        with TestClient(_build_app(InteractionThenDoneModel())) as c:
            tid = _create_thread(c)
            r = c.post(f"/api/v1/threads/{tid}/runs",
                       json={"user_input": "规划"},
                       headers=SessionIdentityProviderStub.headers("u1"))
            run_id = r.json()["run_id"]
            for _ in range(50):
                snap = c.get(f"/api/v1/runs/{run_id}",
                             headers=SessionIdentityProviderStub.headers("u1")).json()
                if snap["status"] == "waiting_for_user" and snap["interaction_id"]:
                    interaction_id = snap["interaction_id"]
                    break
                time.sleep(0.02)
            else:
                raise AssertionError("未进入 waiting_for_user")
            r2 = c.post(f"/api/v1/runs/{run_id}/interactions/{interaction_id}/resume",
                        json={"answer": "是"},
                        headers=SessionIdentityProviderStub.headers("u1"))
            assert r2.status_code == 200
            assert r2.json()["run_id"] == run_id


class TestResumeAnswerSinkWiring:
    """resume 端点的草稿落库接线与**顺序**。

 处理器的自身行为由 ``test_planning_interaction`` 单独覆盖；此处补的是
 端点这一层——``interaction_answer_sink`` 是否被调用、参数是否传对，
 以及最关键的**顺序**：写入必须在 ``harness.resume_interaction`` **之前**
 发生，否则下一个模型步读到的引导文本仍缺本轮答案，白挂一轮。
 """

    class _InteractionThenDoneModel:
        def __init__(self):
            self._step = 0

        async def step(self, request):
            self._step += 1
            if self._step == 1:
                return ModelResponse(
                    request_interaction=True,
                    interaction_prompt="从哪出发？",
                    interaction_options=["西安市", "宝鸡市"],
                    interaction_field="departure_location",
                    token_usage=1,
                )
            return ModelResponse(content="好的", token_usage=1) \
                if self._step == 2 else ModelResponse(done=True, token_usage=1)

    @staticmethod
    def _suspend_in(client, headers, thread_id):
        """在**既有** Thread 上发起并等到挂起（草稿须预先挂在该 Thread 上）。"""
        r = client.post(f"/api/v1/threads/{thread_id}/runs",
                        json={"user_input": "规划"}, headers=headers)
        run_id = r.json()["run_id"]
        for _ in range(50):
            snap = client.get(f"/api/v1/runs/{run_id}", headers=headers).json()
            if snap["status"] == "waiting_for_user" and snap["interaction_id"]:
                return run_id, snap["interaction_id"]
            time.sleep(0.02)
        raise AssertionError("未进入 waiting_for_user")

    @classmethod
    def _suspend(cls, client, headers):
        return cls._suspend_in(client, headers, _create_thread(client))

    def test_sink_receives_answer_and_actor(self):
        calls = []

        async def sink(harness, run_id, answer, actor):
            calls.append((run_id, answer, actor))

        with TestClient(_build_app(
            self._InteractionThenDoneModel(), interaction_answer_sink=sink,
        )) as c:
            headers = SessionIdentityProviderStub.headers("u1")
            run_id, interaction_id = self._suspend(c, headers)
            r = c.post(
                f"/api/v1/runs/{run_id}/interactions/{interaction_id}/resume",
                json={"answer": "西安市"}, headers=headers,
            )
            assert r.status_code == 200
        assert calls == [(run_id, "西安市", "u1")]

    def test_sink_runs_after_admission_before_loop_consumes(self):
        """只有准入成功的请求才写草稿：回调时 Run 已转 RUNNING（持新租约），
        但执行循环尚未启动（后续模型步骤/草稿读取尚未发生）。"""
        observed = []

        async def sink(harness, run_id, answer, actor):
            snapshot = await harness.get_run(run_id)
            observed.append(snapshot.status)

        with TestClient(_build_app(
            self._InteractionThenDoneModel(), interaction_answer_sink=sink,
        )) as c:
            headers = SessionIdentityProviderStub.headers("u1")
            run_id, interaction_id = self._suspend(c, headers)
            r = c.post(
                f"/api/v1/runs/{run_id}/interactions/{interaction_id}/resume",
                json={"answer": "西安市"}, headers=headers,
            )
            assert r.status_code == 200
        assert observed == [RunStatus.RUNNING]

    def test_invalid_single_choice_does_not_write_or_consume_question(self):
        writes = []

        async def sink(harness, run_id, answer, actor):
            writes.append(answer)

        with TestClient(_build_app(self._InteractionThenDoneModel(), interaction_answer_sink=sink)) as c:
            headers = SessionIdentityProviderStub.headers("u1")
            run_id, interaction_id = self._suspend(c, headers)
            response = c.post(f"/api/v1/runs/{run_id}/interactions/{interaction_id}/resume",
                              json={"answer": "西安市、宝鸡市"}, headers=headers)
            assert response.status_code == 422
            assert response.json()["details"]["reason"] == "single_answer_multiple_options"
            assert writes == []
            snapshot = c.get(f"/api/v1/runs/{run_id}", headers=headers).json()
            assert snapshot["status"] == "waiting_for_user"
            response = c.post(f"/api/v1/runs/{run_id}/interactions/{interaction_id}/resume",
                              json={"answer": "西安市"}, headers=headers)
            assert response.status_code == 200
            assert writes == ["西安市"]
            repeated = c.post(f"/api/v1/runs/{run_id}/interactions/{interaction_id}/resume",
                              json={"answer": "宝鸡市"}, headers=headers)
            assert repeated.status_code in (404, 409)
            assert writes == ["西安市"]

    def test_repeated_resume_same_answer_is_idempotent(self):
        """重复提交同一答案（网络重试/双击）→ 幂等 200：答案不被重复消费
        （sink 只调一次），响应为当前 Run 状态（completed）。"""
        calls = []

        async def sink(harness, run_id, answer, actor):
            calls.append(answer)

        with TestClient(_build_app(
            self._InteractionThenDoneModel(), interaction_answer_sink=sink,
        )) as c:
            headers = SessionIdentityProviderStub.headers("u1")
            run_id, interaction_id = self._suspend(c, headers)
            r = c.post(
                f"/api/v1/runs/{run_id}/interactions/{interaction_id}/resume",
                json={"answer": "西安市"}, headers=headers,
            )
            assert r.status_code == 200
            for _ in range(50):
                snap = c.get(f"/api/v1/runs/{run_id}", headers=headers).json()
                if snap["status"] == "completed":
                    break
                time.sleep(0.02)
            else:
                raise AssertionError("未完成")
            replay = c.post(
                f"/api/v1/runs/{run_id}/interactions/{interaction_id}/resume",
                json={"answer": "西安市"}, headers=headers,
            )
            assert replay.status_code == 200, replay.text
            assert replay.json()["run_id"] == run_id
            assert replay.json()["status"] == "completed"
        assert calls == ["西安市"]  # 答案未被重复消费/重复落库

    def test_resume_unaffected_when_sink_absent(self):
        """未装配处理器（未启用规划能力的 app）时端点行为不变。"""
        with TestClient(_build_app(self._InteractionThenDoneModel())) as c:
            headers = SessionIdentityProviderStub.headers("u1")
            run_id, interaction_id = self._suspend(c, headers)
            r = c.post(
                f"/api/v1/runs/{run_id}/interactions/{interaction_id}/resume",
                json={"answer": "西安市"}, headers=headers,
            )
            assert r.status_code == 200
            assert r.json()["run_id"] == run_id

    def test_sink_failure_does_not_block_resume(self):
        """降级是端点层的硬约定：处理器抛错不得让 resume 变成 5xx。
 （生产处理器自身已内联降级，此处守住接线不引入新的失败面。）"""
        async def sink(harness, run_id, answer, actor):
            raise RuntimeError("sink boom")

        with TestClient(_build_app(
            self._InteractionThenDoneModel(), interaction_answer_sink=sink,
        )) as c:
            headers = SessionIdentityProviderStub.headers("u1")
            run_id, interaction_id = self._suspend(c, headers)
            r = c.post(
                f"/api/v1/runs/{run_id}/interactions/{interaction_id}/resume",
                json={"answer": "西安市"}, headers=headers,
            )
            assert r.status_code == 200

    def test_real_sink_writes_draft_through_endpoint(self):
        """真实处理器 + 内存草稿仓储，走完整 HTTP 路径：模型为受控枚举
 字段声明 ``field`` → POST resume → 草稿出现受控值。

 开放文本字段不再由服务端自动写入（由模型按命题调用 update_draft），
 故此处用受控枚举字段验证端点 → 处理器 → 草稿存储的完整链路。
 """
        from Agent.orchestration.planning_interaction import build_interaction_answer_sink
        from Agent.domain.planning_draft.planning import TravelPlanningCoordinator
        from test_planning_api import InMemoryPlanningDraftStore

        class _TravelModeModel:
            def __init__(self):
                self._step = 0

            async def step(self, request):
                self._step += 1
                if self._step == 1:
                    return ModelResponse(
                        request_interaction=True,
                        interaction_prompt="怎么走？",
                        interaction_options=["自驾", "公共交通"],
                        interaction_field="travel_mode",
                        token_usage=1,
                    )
                return ModelResponse(content="好的", token_usage=1) \
                    if self._step == 2 else ModelResponse(done=True, token_usage=1)

        store = InMemoryPlanningDraftStore()
        with TestClient(_build_app(
            _TravelModeModel(),
            interaction_answer_sink=build_interaction_answer_sink(store),
        )) as c:
            headers = SessionIdentityProviderStub.headers("u1")
            tid = _create_thread(c)
            store.create_or_get(
                TravelPlanningCoordinator.create_draft(
                    draft_id="draft-1", thread_id=tid, actor_user_id="u1",
                    favorites=(), selected_ids=[], today=date(2026, 9, 16),
                ),
                "u1",
            )
            # 该 helper 自建 Thread，故此处按同一 Thread 重新挂起。
            run_id, interaction_id = self._suspend_in(
                c, headers, tid,
            )
            r = c.post(
                f"/api/v1/runs/{run_id}/interactions/{interaction_id}/resume",
                json={"answer": "自驾"}, headers=headers,
            )
            assert r.status_code == 200
        entry = store.get_by_thread(tid, "u1").requirements.entries["travel_mode"]
        assert entry["value"] == "self_driving"
        assert entry["source"] == "choice_card"  # 「自驾」在选项内

    def test_real_sink_skips_open_text_answer_for_model_followup(self):
        """开放文本 Ask 答案不自动写入：resume 后草稿保持未写入，
        由模型下一步按命题调用 update_draft（此处模型未提交，故条目为空）。"""
        from Agent.orchestration.planning_interaction import build_interaction_answer_sink
        from Agent.domain.planning_draft.planning import TravelPlanningCoordinator
        from test_planning_api import InMemoryPlanningDraftStore

        store = InMemoryPlanningDraftStore()
        with TestClient(_build_app(
            self._InteractionThenDoneModel(),
            interaction_answer_sink=build_interaction_answer_sink(store),
        )) as c:
            headers = SessionIdentityProviderStub.headers("u1")
            tid = _create_thread(c)
            store.create_or_get(
                TravelPlanningCoordinator.create_draft(
                    draft_id="draft-1", thread_id=tid, actor_user_id="u1",
                    favorites=(), selected_ids=[], today=date(2026, 9, 16),
                ),
                "u1",
            )
            run_id, interaction_id = self._suspend_in(c, headers, tid)
            r = c.post(
                f"/api/v1/runs/{run_id}/interactions/{interaction_id}/resume",
                json={"answer": "西安市"}, headers=headers,
            )
            assert r.status_code == 200
        entries = store.get_by_thread(tid, "u1").requirements.entries
        assert "departure_location" not in entries


class TestActiveRunPendingInteraction:
    """runs/active 投影 pending_interaction（前端刷新恢复
 重建交互卡的数据源）；无挂起时为 null。"""

    @staticmethod
    def _run_with_interaction_model(model, scenario):
        with TestClient(_build_app(model)) as c:
            scenario(c)

    def test_batch_questions_survive_refresh_recovery(self):
        """批量题目必须随 runs/active 返回——刷新后重建多题卡。

 未携带 questions 时前端退化为单题卡，用户按单题作答会被
 answers_count_mismatch 整批拒绝 → 永久不可答。
 """
        from Agent.runtime import ModelResponse as MR

        class BatchModel:
            async def step(self, request):
                return MR(
                    request_interaction=True,
                    interaction_prompt="从哪出发？",
                    interaction_field="departure_location",
                    interaction_questions=(
                        {"id": "departure", "prompt": "从哪出发？",
                         "options": ["西安", "宝鸡"],
                         "field": "departure_location"},
                        {"id": "days", "prompt": "玩几天？"},
                    ),
                    token_usage=1)

        def scenario(c):
            tid = _create_thread(c)
            headers = SessionIdentityProviderStub.headers("u1")
            r = c.post(f"/api/v1/threads/{tid}/runs",
                       json={"user_input": "规划"}, headers=headers)
            run_id = r.json()["run_id"]
            for _ in range(50):
                snap = c.get(f"/api/v1/runs/{run_id}", headers=headers).json()
                if snap["status"] == "waiting_for_user":
                    break
                time.sleep(0.02)
            else:
                raise AssertionError("未进入 waiting_for_user")
            body = c.get(f"/api/v1/threads/{tid}/runs/active",
                         headers=headers).json()
            pending = body["run"]["pending_interaction"]
            assert [item["id"] for item in pending["questions"]] == [
                "departure", "days"]
            assert pending["questions"][1]["prompt"] == "玩几天？"
            assert pending["field"] == "departure_location"

        self._run_with_interaction_model(BatchModel(), scenario)

    def test_waiting_run_projects_pending_interaction(self):
        from Agent.runtime import ModelResponse as MR

        class InteractionModel:
            async def step(self, request):
                return MR(request_interaction=True,
                          interaction_prompt="想覆盖哪些主题？",
                          interaction_options=["民俗", "戏曲"],
                          interaction_multi_select=True,
                          interaction_allow_free_text=False,
                          token_usage=1)

        def scenario(c):
            tid = _create_thread(c)
            r = c.post(f"/api/v1/threads/{tid}/runs",
                       json={"user_input": "规划"},
                       headers=SessionIdentityProviderStub.headers("u1"))
            run_id = r.json()["run_id"]
            for _ in range(50):
                snap = c.get(f"/api/v1/runs/{run_id}",
                             headers=SessionIdentityProviderStub.headers("u1")).json()
                if snap["status"] == "waiting_for_user":
                    break
                time.sleep(0.02)
            else:
                raise AssertionError("未进入 waiting_for_user")
            r2 = c.get(f"/api/v1/threads/{tid}/runs/active",
                       headers=SessionIdentityProviderStub.headers("u1"))
            assert r2.status_code == 200
            body = r2.json()
            assert body["run"]["run_id"] == run_id
            assert body["run"]["status"] == "waiting_for_user"
            pending = body["run"]["pending_interaction"]
            assert pending["interaction_id"] == snap["interaction_id"]
            assert pending["run_id"] == run_id
            assert pending["prompt"] == "想覆盖哪些主题？"
            assert pending["options"] == ["民俗", "戏曲"]
            assert pending["multi_select"] is True
            assert pending["allow_free_text"] is False

        self._run_with_interaction_model(InteractionModel(), scenario)

    def test_no_interaction_projects_null_pending(self):
        def scenario(c):
            tid = _create_thread(c)
            r = c.post(f"/api/v1/threads/{tid}/runs",
                       json={"user_input": "你好"},
                       headers=SessionIdentityProviderStub.headers("u1"))
            run_id = r.json()["run_id"]
            for _ in range(50):
                snap = c.get(f"/api/v1/runs/{run_id}",
                             headers=SessionIdentityProviderStub.headers("u1")).json()
                if snap["status"] == "completed":
                    break
                time.sleep(0.02)
            else:
                raise AssertionError("未完成")
            r2 = c.get(f"/api/v1/threads/{tid}/runs/active",
                       headers=SessionIdentityProviderStub.headers("u1"))
            body = r2.json()
            # Run 已完成：不再属于"活动 Run"（run 为 null），也无待答交互。
            assert body["run"] is None

        self._run_with_interaction_model(None, scenario)

    def test_active_run_includes_last_event_id_as_replay_cursor(self):
        """active run 携带 ``last_event_id``（已持久化的最后事件 id）：
        挂起时 >0（interaction_request 已随持久化投影），且作为
        Last-Event-ID 游标只重放其后的事件（B：断线续传增量语义）。"""
        import re

        from Agent.runtime import ModelResponse as MR

        class InteractionThenDoneModel:
            def __init__(self):
                self._step = 0

            async def step(self, request):
                self._step += 1
                if self._step == 1:
                    return MR(request_interaction=True,
                              interaction_prompt="确认？",
                              interaction_options=["是"], token_usage=1)
                return MR(content="好的", token_usage=1) \
                    if self._step == 2 else MR(done=True, token_usage=1)

        with TestClient(_build_app(InteractionThenDoneModel())) as c:
            headers = SessionIdentityProviderStub.headers("u1")
            tid = _create_thread(c)
            r = c.post(f"/api/v1/threads/{tid}/runs",
                       json={"user_input": "规划"}, headers=headers)
            run_id = r.json()["run_id"]
            for _ in range(50):
                snap = c.get(f"/api/v1/runs/{run_id}", headers=headers).json()
                if snap["status"] == "waiting_for_user" and snap["interaction_id"]:
                    break
                time.sleep(0.02)
            else:
                raise AssertionError("未进入 waiting_for_user")
            body = c.get(f"/api/v1/threads/{tid}/runs/active",
                         headers=headers).json()
            cursor = body["run"]["last_event_id"]
            assert cursor > 0
            # resume 到完成后再取事件流：cursor 是流内真实事件 id，
            # 以它为 Last-Event-ID 只重放其后的事件（含 done）。
            r = c.post(f"/api/v1/runs/{run_id}/interactions/{snap['interaction_id']}/resume",
                       json={"answer": "是"}, headers=headers)
            assert r.status_code == 200
            for _ in range(50):
                snap = c.get(f"/api/v1/runs/{run_id}", headers=headers).json()
                if snap["status"] == "completed":
                    break
                time.sleep(0.02)
            else:
                raise AssertionError("未完成")
            full = c.get(f"/api/v1/runs/{run_id}/events", headers=headers).text
            full_ids = [int(m) for m in re.findall(r"^id: (\d+)$", full, re.M)]
            assert cursor in full_ids
            replayed = c.get(
                f"/api/v1/runs/{run_id}/events",
                headers={**headers, "Last-Event-ID": str(cursor)}).text
            replayed_ids = [int(m) for m in re.findall(r"^id: (\d+)$",
                                                       replayed, re.M)]
            assert replayed_ids and all(i > cursor for i in replayed_ids)
            assert "event: done" in replayed


class TestLegacyAdapterBoundary:
    def test_legacy_routes_not_served_by_canonical_app(self, client):
        r = client.post("/api/agent/chat-stream", json={"message": "hi"})
        assert r.status_code == 404

    def test_old_v1_prefix_not_served(self, client):
        """临时前缀 ``/v1`` 退出 canonical；旧路径不再被服务。"""
        for method, path in (
            ("GET", "/v1/threads"),
            ("POST", "/v1/threads"),
            ("GET", "/v1/docs"),
            ("GET", "/v1/openapi.json"),
        ):
            r = client.request(method, path)
            assert r.status_code == 404, (method, path, r.status_code)

    def test_old_session_id_rejected_as_canonical(self, client):
        r = client.get("/api/v1/threads/session-123",
                       headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 422


# ── Agent API 完整度与健康检查 ──────────────────────────────


def _append_message(deps, thread_id, sequence, *, role="user",
                    content="hi", provenance=None):
    """直接经 repo 追加 transcript 消息（API 无写入端点，append-only）。"""
    from Agent.core.contracts import new_message_id
    from Agent.threads import MessageRole, TranscriptMessage
    return deps.transcript_repo.append(TranscriptMessage(
        message_id=new_message_id(), thread_id=thread_id,
        sequence=sequence, role=MessageRole(role), content=content,
        provenance=provenance,
    ))


class TestThreadTitleUpdate:
    """用户手动重命名：服务端持久、owner 隔离、自动标题优先权依据。"""

    def test_patch_title_persists_and_wins_in_list(self):
        app, trepo = _build_app_and_repo()
        with TestClient(app) as c:
            tid = _create_thread(c)
            _append_message(app.state.deps, tid, 1, content="帮我规划宝鸡两日游")
            r = c.patch(f"/api/v1/threads/{tid}",
                        json={"title": "  我的宝鸡非遗行  "},
                        headers=SessionIdentityProviderStub.headers("u1"))
            assert r.status_code == 200, r.text
            assert r.json()["title"] == "我的宝鸡非遗行"
            meta = trepo.get(tid)
            assert meta.display_metadata["title"] == "我的宝鸡非遗行"
            assert meta.display_metadata["title_source"] == "user"
            listed = c.get("/api/v1/threads",
                           headers=SessionIdentityProviderStub.headers("u1")).json()
            row = next(t for t in listed["threads"] if t["thread_id"] == tid)
            # 手动命名优先于首条消息摘要
            assert row["title"] == "我的宝鸡非遗行"

    def test_patch_title_owner_isolation_and_validation(self):
        app, trepo = _build_app_and_repo()
        with TestClient(app) as c:
            tid = _create_thread(c)
            other = c.patch(f"/api/v1/threads/{tid}", json={"title": "越权改名"},
                            headers=SessionIdentityProviderStub.headers("intruder"))
            assert other.status_code in {403, 404}
            assert trepo.get(tid).display_metadata.get("title") is None
            no_session = c.patch(f"/api/v1/threads/{tid}", json={"title": "未登录"})
            assert no_session.status_code == 401
            for bad in ("", "   ", "x" * 121):
                r = c.patch(f"/api/v1/threads/{tid}", json={"title": bad},
                            headers=SessionIdentityProviderStub.headers("u1"))
                assert r.status_code == 422, (bad, r.text)
            extra = c.patch(f"/api/v1/threads/{tid}", json={"title": "有效", "x": 1},
                            headers=SessionIdentityProviderStub.headers("u1"))
            assert extra.status_code == 422

    def test_patch_title_deleted_thread_rejected(self):
        app, trepo = _build_app_and_repo()
        with TestClient(app) as c:
            tid = _create_thread(c)
        with TestClient(app) as c:
            deleted = c.delete(f"/api/v1/threads/{tid}",
                               headers=SessionIdentityProviderStub.headers("u1"))
            assert deleted.status_code in {200, 202}
            r = c.patch(f"/api/v1/threads/{tid}", json={"title": "改名"},
                        headers=SessionIdentityProviderStub.headers("u1"))
            assert r.status_code in {404, 409}


class TestThreadList:
    """GET /threads（ 历史列表语义）：仅本人未删除 Thread，
 ``(updated_at, thread_id)`` 倒序稳定排序 + keyset 分页（limit/cursor
 校验统一 422）；owner 隔离由 ``list_page(user_id)`` 下推承载。"""

    @staticmethod
    def _seed(trepo, user_id, *, updated_at, thread_id=None,
              status=ThreadStatus.ACTIVE):
        meta = ThreadMetadata(
            thread_id=thread_id or new_thread_id(), user_id=user_id,
            status=status,
            created_at=updated_at - timedelta(hours=1),
            updated_at=updated_at,
            deleted_at=utc_now() if status is ThreadStatus.DELETED else None,
        )
        trepo.create(meta)
        return meta

    def test_list_threads_only_own(self, client):
        own = {_create_thread(client) for _ in range(2)}
        other = _create_thread(client, user_id="owner")
        r = client.get("/api/v1/threads",
                       headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 200
        listed = {t["thread_id"] for t in r.json()["threads"]}
        assert listed == own
        assert other not in listed

    def test_list_threads_empty(self, client):
        r = client.get("/api/v1/threads",
                       headers=SessionIdentityProviderStub.headers("u_new"))
        assert r.status_code == 200
        assert r.json()["threads"] == []
        assert r.json()["next_cursor"] is None

    def test_list_threads_requires_session(self, client):
        r = client.get("/api/v1/threads")
        assert r.status_code == 401
        assert r.json()["code"] == ErrorCode.UNAUTHENTICATED.value

    def test_list_threads_rejects_actor_header(self, client):
        r = client.get("/api/v1/threads",
                       headers={"X-Actor-User-Id": "u1"})
        assert r.status_code == 422
        assert r.json()["code"] == ErrorCode.VALIDATION_ERROR.value

    def test_list_threads_excludes_deleted_and_get_is_revoked(
        self, client,
    ):
        """DELETED 不出现在列表；单条 GET 是访问撤销（404），不是内容读取。"""
        app, trepo = _build_app_and_repo()
        keep = self._seed(trepo, "u1", updated_at=utc_now())
        gone = self._seed(
            trepo, "u1", updated_at=utc_now(),
            status=ThreadStatus.DELETED,
        )
        with TestClient(app) as c:
            r = c.get("/api/v1/threads",
                      headers=SessionIdentityProviderStub.headers("u1"))
            assert r.status_code == 200
            listed = {t["thread_id"] for t in r.json()["threads"]}
            assert listed == {keep.thread_id}
            assert gone.thread_id not in listed
            r2 = c.get(f"/api/v1/threads/{gone.thread_id}",
                       headers=SessionIdentityProviderStub.headers("u1"))
            assert r2.status_code == 404
            assert r2.json()["code"] == "THREAD_NOT_FOUND"

    def test_list_threads_recent_activity_first_with_tie_break(self, client):
        """稳定排序：updated_at 倒序，并列时 thread_id 倒序。"""
        app, trepo = _build_app_and_repo()
        t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
        older = self._seed(trepo, "u1", updated_at=t0)
        newer = self._seed(trepo, "u1", updated_at=t0 + timedelta(hours=1))
        tie_a = self._seed(
            trepo, "u1", updated_at=t0 + timedelta(hours=2),
            thread_id="00000000-0000-0000-0000-000000000001",
        )
        tie_b = self._seed(
            trepo, "u1", updated_at=t0 + timedelta(hours=2),
            thread_id="00000000-0000-0000-0000-000000000002",
        )
        with TestClient(app) as c:
            r = c.get("/api/v1/threads",
                      headers=SessionIdentityProviderStub.headers("u1"))
            assert r.status_code == 200
            listed = [t["thread_id"] for t in r.json()["threads"]]
            assert listed == [
                tie_b.thread_id, tie_a.thread_id,
                newer.thread_id, older.thread_id,
            ]

    def test_list_threads_response_includes_updated_at(self, client):
        app, trepo = _build_app_and_repo()
        meta = self._seed(trepo, "u1", updated_at=utc_now())
        with TestClient(app) as c:
            r = c.get("/api/v1/threads",
                      headers=SessionIdentityProviderStub.headers("u1"))
            row = next(t for t in r.json()["threads"]
                       if t["thread_id"] == meta.thread_id)
            assert row["updated_at"] == meta.updated_at.isoformat()

    def test_list_threads_title_is_first_user_message_short_summary(self):
        """会话列表标题来自既有 Transcript 首条用户消息（24 字摘要）。"""
        app, trepo = _build_app_and_repo()
        meta = self._seed(trepo, "u1", updated_at=utc_now())
        _append_message(
            app.state.deps, meta.thread_id, 1,
            content="  帮我规划  西安三日非遗行程，重点看皮影戏和木版年画  ",
        )
        _append_message(
            app.state.deps, meta.thread_id, 2,
            role="assistant", content="好的，我先确认出发地。",
        )
        empty = self._seed(trepo, "u1", updated_at=utc_now())
        with TestClient(app) as c:
            rows = {
                t["thread_id"]: t
                for t in c.get(
                    "/api/v1/threads",
                    headers=SessionIdentityProviderStub.headers("u1"),
                ).json()["threads"]
            }
        # 连续空白压成一个空格后截断 24 字；不请求模型命名。
        assert rows[meta.thread_id]["title"] == (
            "帮我规划 西安三日非遗行程，重点看皮影戏和木版年"
        )
        assert rows[empty.thread_id]["title"] is None

    def test_list_threads_pagination_walk_no_duplicate_no_miss(self, client):
        app, trepo = _build_app_and_repo()
        t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
        metas = [
            self._seed(trepo, "u1", updated_at=t0 + timedelta(minutes=i))
            for i in range(7)
        ]
        expected = [
            m.thread_id for m in sorted(
                metas, key=lambda m: (m.updated_at, m.thread_id), reverse=True,
            )
        ]
        seen, cursor = [], None
        with TestClient(app) as c:
            for _ in range(10):
                params = {"limit": 3}
                if cursor is not None:
                    params["cursor"] = cursor
                r = c.get("/api/v1/threads", params=params,
                          headers=SessionIdentityProviderStub.headers("u1"))
                assert r.status_code == 200
                body = r.json()
                seen.extend(t["thread_id"] for t in body["threads"])
                cursor = body["next_cursor"]
                if cursor is None:
                    break
        assert seen == expected
        assert len(seen) == len(set(seen))

    def test_list_threads_next_cursor_points_at_last_row(self, client):
        app, trepo = _build_app_and_repo()
        t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
        metas = [
            self._seed(trepo, "u1", updated_at=t0 + timedelta(minutes=i))
            for i in range(3)
        ]
        ordered = sorted(
            metas, key=lambda m: (m.updated_at, m.thread_id), reverse=True,
        )
        with TestClient(app) as c:
            r = c.get("/api/v1/threads", params={"limit": 2},
                      headers=SessionIdentityProviderStub.headers("u1"))
            body = r.json()
            assert [t["thread_id"] for t in body["threads"]] == [
                ordered[0].thread_id, ordered[1].thread_id,
            ]
            keyset = decode_thread_cursor(body["next_cursor"])
            assert keyset[1] == ordered[1].thread_id  # 基于本页最后一条

    @pytest.mark.parametrize("bad_limit", ["0", "101", "abc", "-1"])
    def test_list_threads_limit_out_of_range_422(self, client, bad_limit):
        # Query 参数校验统一走 API 422 形状（与 body 校验一致）
        r = client.get("/api/v1/threads", params={"limit": bad_limit},
                       headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 422, bad_limit
        body = r.json()
        assert body["code"] == ErrorCode.VALIDATION_ERROR.value
        assert "detail" not in body

    @pytest.mark.parametrize(
        "cursor",
        ["", "   ", "not-base64!!", "AAAA", "e30", "Z" * 600],
    )
    def test_list_threads_malformed_cursor_422(self, client, cursor):
        r = client.get("/api/v1/threads", params={"cursor": cursor},
                       headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 422
        assert r.json()["code"] == ErrorCode.VALIDATION_ERROR.value

    def test_list_threads_non_utc_offset_cursor_paginates_identically(self):
        """API 层反例：同一瞬间 +08:00 cursor 与 UTC cursor 结果一致。"""
        import base64
        import json

        app, trepo = _build_app_and_repo()
        t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
        metas = [
            self._seed(trepo, "u1", updated_at=t0 + timedelta(minutes=i))
            for i in range(4)
        ]
        ordered = sorted(
            metas, key=lambda m: (m.updated_at, m.thread_id), reverse=True,
        )
        with TestClient(app) as c:
            headers = SessionIdentityProviderStub.headers("u1")
            first = c.get("/api/v1/threads", params={"limit": 2},
                          headers=headers).json()
            cursor = first["next_cursor"]
            r_utc = c.get("/api/v1/threads",
                          params={"limit": 2, "cursor": cursor}, headers=headers)
            updated_at, thread_id = decode_thread_cursor(cursor)
            payload = json.dumps({
                "updated_at": updated_at.astimezone(
                    timezone(timedelta(hours=8))
                ).isoformat(),
                "thread_id": thread_id,
            })
            offset_cursor = base64.b64encode(
                payload.encode("utf-8")
            ).decode("ascii")
            r_offset = c.get("/api/v1/threads",
                             params={"limit": 2, "cursor": offset_cursor},
                             headers=headers)
        assert r_utc.status_code == r_offset.status_code == 200
        assert r_offset.json() == r_utc.json()   # 页内容与 next_cursor 均一致
        assert [t["thread_id"] for t in r_utc.json()["threads"]] == [
            ordered[2].thread_id, ordered[3].thread_id,
        ]

    def test_list_threads_cursor_does_not_leak_other_users(self, client):
        """用户不得借他人 Thread 位置的 cursor 越权读取或推断他人数据。"""
        app, trepo = _build_app_and_repo()
        t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
        # "owner" 为 stub 已注册的另一用户（u2 未注册，认证层不可达）
        other = self._seed(
            trepo, "owner", updated_at=t0 + timedelta(hours=5),
        )
        cursor_other = encode_thread_cursor(other.updated_at, other.thread_id)
        own = [
            self._seed(trepo, "u1", updated_at=t0 + timedelta(minutes=i))
            for i in range(2)
        ]
        with TestClient(app) as c:
            r = c.get("/api/v1/threads", params={"cursor": cursor_other},
                      headers=SessionIdentityProviderStub.headers("u1"))
            assert r.status_code == 200
            listed = [t["thread_id"] for t in r.json()["threads"]]
            assert other.thread_id not in listed
            assert set(listed) <= {m.thread_id for m in own}
            assert all(
                t["user_id"] == "u1" for t in r.json()["threads"]
            )


class TestTranscriptEndpoint:
    """GET /threads/{thread_id}/transcript：有序完整 Transcript + 传输层
 cursor 分页（after/limit 切片；领域 repo 协议不变）。"""

    def _seed(self, client, count=5, user_id="u1"):
        tid = _create_thread(client, user_id=user_id)
        deps = client.app.state.deps
        for i in range(1, count + 1):
            _append_message(deps, tid, i, content=f"m{i}")
        return tid

    def test_transcript_full_order(self, client):
        tid = self._seed(client, count=3)
        r = client.get(f"/api/v1/threads/{tid}/transcript",
                       headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 200
        body = r.json()
        assert body["thread_id"] == tid
        assert [m["sequence"] for m in body["messages"]] == [1, 2, 3]
        assert [m["content"] for m in body["messages"]] == ["m1", "m2", "m3"]
        assert body["messages"][0]["role"] == "user"
        assert body["messages"][0]["message_id"]
        assert body["next_after"] is None

    def test_transcript_owner_isolation(self, client):
        tid = self._seed(client)
        r = client.get(f"/api/v1/threads/{tid}/transcript",
                       headers=SessionIdentityProviderStub.headers("intruder"))
        assert r.status_code == 403
        assert r.json()["code"] == ErrorCode.THREAD_FORBIDDEN.value

    def test_transcript_not_found(self, client):
        r = client.get("/api/v1/threads/00000000-0000-0000-0000-000000000001/transcript",
                       headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 404
        assert r.json()["code"] == ErrorCode.THREAD_NOT_FOUND.value

    def test_transcript_requires_session(self, client):
        tid = self._seed(client)
        r = client.get(f"/api/v1/threads/{tid}/transcript")
        assert r.status_code == 401

    def test_transcript_empty(self, client):
        tid = _create_thread(client)
        r = client.get(f"/api/v1/threads/{tid}/transcript",
                       headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 200
        assert r.json()["messages"] == []
        assert r.json()["next_after"] is None

    def test_transcript_pagination(self, client):
        tid = self._seed(client, count=5)
        headers = SessionIdentityProviderStub.headers("u1")
        # 第一页：limit=2 → seq [1,2]，next_after=2
        r1 = client.get(f"/api/v1/threads/{tid}/transcript",
                        params={"after": 0, "limit": 2}, headers=headers)
        assert [m["sequence"] for m in r1.json()["messages"]] == [1, 2]
        assert r1.json()["next_after"] == 2
        # 第二页：after=2 → [3,4]，next_after=4
        r2 = client.get(f"/api/v1/threads/{tid}/transcript",
                        params={"after": 2, "limit": 2}, headers=headers)
        assert [m["sequence"] for m in r2.json()["messages"]] == [3, 4]
        assert r2.json()["next_after"] == 4
        # 末页：after=4 → [5]，已到末尾 next_after=None
        r3 = client.get(f"/api/v1/threads/{tid}/transcript",
                        params={"after": 4, "limit": 2}, headers=headers)
        assert [m["sequence"] for m in r3.json()["messages"]] == [5]
        assert r3.json()["next_after"] is None

    def test_transcript_after_beyond_end(self, client):
        tid = self._seed(client, count=2)
        r = client.get(f"/api/v1/threads/{tid}/transcript",
                       params={"after": 100},
                       headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 200
        assert r.json()["messages"] == []
        assert r.json()["next_after"] is None

    def test_transcript_limit_validation(self, client):
        tid = self._seed(client)
        headers = SessionIdentityProviderStub.headers("u1")
        for params in ({"limit": 0}, {"limit": 201},
                       {"limit": "abc"}, {"after": -1}):
            r = client.get(f"/api/v1/threads/{tid}/transcript",
                           params=params, headers=headers)
            # Query 校验统一 API 422 形状
            assert r.status_code == 422, params
            assert r.json()["code"] == ErrorCode.VALIDATION_ERROR.value

    def test_transcript_includes_provenance(self, client):
        tid = _create_thread(client)
        deps = client.app.state.deps
        _append_message(deps, tid, 1, content="m1",
                        provenance={"source": "test"})
        r = client.get(f"/api/v1/threads/{tid}/transcript",
                       headers=SessionIdentityProviderStub.headers("u1"))
        assert r.json()["messages"][0]["provenance"] == {"source": "test"}

    @pytest.mark.parametrize('show', [True, False])
    def test_historical_thinking_follows_display_switch_without_mutating_storage(self, client, show):
        from dataclasses import replace
        tid = _create_thread(client)
        deps = client.app.state.deps
        client.app.state.deps = replace(deps, show_thinking=show)
        _append_message(deps, tid, 1, role='assistant', content='最终答案',
            provenance={'presentation': {'version': 1, 'commentary': [],
                'tools': [], 'thinking': '合成公开思考',
                'thinking_duration_ms': 183000}})
        response = client.get(f'/api/v1/threads/{tid}/transcript',
            headers=SessionIdentityProviderStub.headers('u1'))
        assert response.status_code == 200
        view = response.json()['messages'][0]
        assert ('thinking' in view['provenance']['presentation']) is show
        assert ('thinking_duration_ms' in view['provenance']['presentation']) is show
        assert view['content'] == '最终答案'
        assert deps.transcript_repo.list_messages(tid)[0].provenance['presentation']['thinking'] == '合成公开思考'

    @pytest.mark.parametrize('same_thread', [True, False])
    def test_old_public_process_is_projected_only_from_its_own_run(self, client, same_thread):
        from types import SimpleNamespace
        from Agent.core.contracts import RuntimeEvent
        from Agent.threads import TranscriptMessage
        tid = _create_thread(client)
        deps = client.app.state.deps
        rid = new_run_id()
        original = '查证说明。最终答案。'
        deps.transcript_repo.append(TranscriptMessage(message_id='legacy', thread_id=tid,
            sequence=1, role='assistant', content=original, run_id=rid,
            provenance={'kind': 'visible_output', 'output_end': len(original), 'run_status': 'completed'}))
        async def snapshot(_):
            return SimpleNamespace(thread_id=tid if same_thread else 'another-thread')
        async def public_events(_):
            return [RuntimeEvent(run_id=rid, thread_id=tid, type=kind, event_id=index+1,
                payload=payload) for index, (kind, payload) in enumerate([
                ('content_delta', {'text': '查证说明。'}),
                ('tool_call', {'name': 'query_heritage', 'tool_call_id': 'lookup'}),
                ('content_delta', {'text': '最终答案。'})])]
        deps.harness.get_run = snapshot
        deps.harness.stream_run = public_events
        response = client.get(f'/api/v1/threads/{tid}/transcript',
            headers=SessionIdentityProviderStub.headers('u1'))
        assert response.status_code == 200
        view = response.json()['messages'][0]
        assert view['content'] == original
        assert ('presentation' in view['provenance']) is same_thread
        assert 'presentation' not in deps.transcript_repo.list_messages(tid)[0].provenance


class _FakeProbe:
    """readiness probe 测试替身（符合 api_v1/health.ReadinessProbe 协议）。"""

    def __init__(self, name="fake_dep", healthy=True, detail="ok"):
        self._name, self._healthy, self._detail = name, healthy, detail

    def check(self):
        from Agent.core.contracts import ProbeOutcome
        return ProbeOutcome(name=self._name, healthy=self._healthy,
                            detail=self._detail)


class _BoomProbe:
    """check 抛异常的探针（探针契约要求自兜底；聚合层必须再兜一层）。"""

    name = "boom_dep"

    def check(self):
        raise RuntimeError("boom")


class _BadOutcomeProbe:
    """返回值不符合 ProbeOutcome 契约的探针。"""

    name = "bad_outcome_dep"

    def check(self):
        return "not-an-outcome"


class TestHealthProbes:
    """三探针（live/ready/diagnostics）认证边界与失败语义。"""

    def test_health_live_anonymous(self, client):
        r = client.get("/api/v1/health/live")
        assert r.status_code == 200
        assert r.json() == {"status": "live"}

    def test_health_live_ignores_actor_header(self, client):
        """匿名端点不解析身份：携带已退出契约的 header 不构成 422
 （该 header 在匿名端点无意义，不产生身份后门）。"""
        r = client.get("/api/v1/health/live",
                       headers={"X-Actor-User-Id": "u1"})
        assert r.status_code == 200

    def test_health_ready_no_declared_probes(self, client):
        """无声明依赖（probes 空）→ ready 且 checks 如实为空。"""
        r = client.get("/api/v1/health/ready")
        assert r.status_code == 200
        assert r.json() == {"status": "ready", "checks": []}

    def test_health_ready_all_healthy(self):
        with TestClient(_build_app(readiness_probes=(
            _FakeProbe("dep_a"), _FakeProbe("dep_b"),
        ))) as c:
            r = c.get("/api/v1/health/ready")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ready"
        assert [c["name"] for c in body["checks"]] == ["dep_a", "dep_b"]

    def test_health_ready_failure_503(self):
        with TestClient(_build_app(readiness_probes=(
            _FakeProbe("dep_a"), _FakeProbe("dep_b", healthy=False),
        ))) as c:
            r = c.get("/api/v1/health/ready")
        assert r.status_code == 503
        body = r.json()
        assert body["status"] == "not_ready"
        assert [c["healthy"] for c in body["checks"]] == [True, False]

    def test_health_ready_raising_probe_does_not_500(self):
        with TestClient(_build_app(readiness_probes=(_BoomProbe(),))) as c:
            r = c.get("/api/v1/health/ready")
        assert r.status_code == 503
        assert r.json()["checks"][0]["name"] == "boom_dep"
        assert r.json()["checks"][0]["healthy"] is False

    def test_health_ready_bad_outcome_probe(self):
        with TestClient(_build_app(readiness_probes=(_BadOutcomeProbe(),))) as c:
            r = c.get("/api/v1/health/ready")
        assert r.status_code == 503
        assert r.json()["checks"][0]["healthy"] is False

    def test_health_diagnostics_requires_auth(self, client):
        r = client.get("/api/v1/health/diagnostics")
        assert r.status_code == 401
        assert r.json()["code"] == ErrorCode.UNAUTHENTICATED.value

    def test_health_diagnostics_rejects_actor_header(self, client):
        r = client.get("/api/v1/health/diagnostics",
                       headers={"X-Actor-User-Id": "u1"})
        assert r.status_code == 422

    def test_health_diagnostics_content(self):
        with TestClient(_build_app(readiness_probes=(
            _FakeProbe("dep_a", detail="ok"),
        ))) as c:
            r = c.get("/api/v1/health/diagnostics",
                      headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ready"
        assert body["checks"] == [{"name": "dep_a", "healthy": True,
                                   "detail": "ok"}]
        # 装配摘要：依赖位 → 类型名（架构信息，非敏感数据）
        assert body["dependencies"]["harness"] == "InMemoryHeritageHarness"
        assert body["dependencies"]["readiness_probes"] == "1"
        payload = str(body)
        for forbidden in ("password", "mysql://", "secret", "token"):
            assert forbidden not in payload.lower(), forbidden

    def test_health_diagnostics_reflects_failure_status(self):
        with TestClient(_build_app(readiness_probes=(
            _FakeProbe("dep_a", healthy=False),
        ))) as c:
            r = c.get("/api/v1/health/diagnostics",
                      headers=SessionIdentityProviderStub.headers("u1"))
        # diagnostics 是受保护查询端点：HTTP 200 + payload 内 status 反映
        # not_ready（探针探测语义只属 /health/ready）。
        assert r.status_code == 200
        assert r.json()["status"] == "not_ready"
