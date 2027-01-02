# -*- coding: utf-8 -*-
"""使用模拟传输验证模型服务的端到端装配。

链路：Agent API → Session 认证 → Thread/Run → Context（含授权同 Thread
Transcript 正文）+ Knowledge evidence → allowed tools → ``ProviderRuntimeModel``
（脚本化 ``ModelProvider`` 替身）→ ControlledLoop → RuntimeEvent/SSE →
Transcript/错误语义。

覆盖：
- 授权 context（同 Thread Transcript 正文）与知识 evidence 进入模型输入；
- 跨 Thread 隔离（模型看不到其他 Thread 的内容）；
- allowed tools 之外的工具调用不执行（capability 过滤 → 统一禁用回填）；
- 目录内工具真实执行并回填；
- provider 失败（不可用/认证失败/重试耗尽）→ Run FAILED、错误码与固定
 安全 message、不写虚假 assistant 成功 Transcript；
- 可重试失败重试后成功（重试经 ProviderRuntimeModel 统一控制）；
- interaction 请求与 resume；
- done 前取消 → CANCELLED（取消优先于完成态投影）；
- event_id 单调性由事件 owner（store/projector）分配。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from Agent.api_v1 import CanonicalDeps, create_app
from Agent.core.contracts import (
    ErrorCode,
    HarnessDependencies,
    InMemoryRuntimeEventStore,
    ToolDescriptor,
    for_testing,
)
from Agent.domain import InMemoryArtifactService, InMemoryPlanRepository
from Agent.knowledge.protocols import (
    EvidenceStatus,
    KnowledgeEvidence,
    RetrievalResult,
)
from Agent.runtime import (
    AsyncTool,
    InMemoryHeritageHarness,
    StaticToolCatalog,
    ToolExecutor,
    default_context_assembler,
    default_transcript_resolver,
)
from Agent.runtime.model_provider import (
    ModelCallResult,
    ModelInteractionRequest,
    ModelProviderFailureError,
    ModelProviderFailureKind,
    ModelToolCall,
    ModelTokenUsage,
    ProviderRuntimeModel,
)
from Agent.runtime.session.conversation_context import ConversationContextModel
from Agent.threads import (
    InMemoryThreadRepository,
    InMemoryTranscriptRepository,
    MemoryRecoveryStore,
)
from Agent.threads.context_checkpoint import InMemoryConversationSummaryStore
from _identity_stub import SessionIdentityProviderStub

pytestmark = pytest.mark.asyncio


# ── 测试替身 ─────────────────────────────────────────────────────────────


class FakeProvider:
    """脚本化 ``ModelProvider`` 替身：捕获 ``ModelCallRequest`` 并按脚本
 返回 ``ModelCallResult`` 或抛 ``ModelProviderFailureError``。"""

    def __init__(self, script):
        self._script = list(script)
        self.requests = []

    async def complete(self, request):
        self.requests.append(request)
        item = self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        return replace(item, usage=item.usage or ModelTokenUsage(10, 5, 15))

    def stream(self, request):
        raise NotImplementedError  # e2e 走非流式；流式协议由 contract 覆盖

    async def aclose(self):
        pass


class SlowProvider:
    """首步长 sleep 的 provider（供取消收敛场景留出协作窗口）。"""

    def __init__(self, first_step_seconds: float = 1.5):
        self._first = first_step_seconds
        self.calls = 0

    async def complete(self, request):
        self.calls += 1
        if self.calls == 1:
            await asyncio.sleep(self._first)
            return ModelCallResult(content="第一步", finish_reason="stop", usage=ModelTokenUsage(10, 5, 15))
        return ModelCallResult(content="done", finish_reason="stop", usage=ModelTokenUsage(10, 5, 15))

    def stream(self, request):
        raise NotImplementedError

    async def aclose(self):
        pass


class FixedKnowledgeRetrieval:
    """固定 evidence 的知识检索替身（仅确定性行为）。"""

    def __init__(self, content: str):
        self._content = content
        self.queries: list[str] = []

    async def retrieve(self, request):
        self.queries.append(request.query)
        return RetrievalResult(evidence=(
            KnowledgeEvidence(
                source_type="vector",
                content=self._content,
                provenance={"collection": "test"},
                score=1.0,
                status=EvidenceStatus.FRESH,
                explanation="测试固定命中",
            ),
        ))


def _make_tool():
    """``safe_tool``：记录执行并回显参数（无权限要求、low risk）。"""
    executions: list[dict] = []

    async def safe_tool(**kwargs):
        executions.append(dict(kwargs))
        return {"echo": kwargs}

    descriptor = ToolDescriptor(
        name="safe_tool", description="测试安全工具",
        input_schema={"type": "object"}, timeout_seconds=5,
    )
    return AsyncTool(descriptor=descriptor, func=safe_tool), executions


def _build_app(model, *, knowledge=None):
    """构建带 provider 模型 + 工具目录 + 知识检索的 FastAPI 应用。"""
    tool, executions = _make_tool()
    trepo = InMemoryThreadRepository()
    tr = InMemoryTranscriptRepository()
    rs = MemoryRecoveryStore()
    catalog = StaticToolCatalog([tool.descriptor])
    deps_h = HarnessDependencies(
        limits=for_testing(), event_store=InMemoryRuntimeEventStore(),
        tool_catalog=catalog,
        context_assembler=default_context_assembler(
            transcript_resolver=default_transcript_resolver(
                thread_repo=trepo, transcript_repo=tr,
            )
        ),
        model_factory=None,
        checkpoint_provider=rs._provider,
        knowledge_retrieval=knowledge,
    )
    # 与生产装配同构：模型经会话投影层包装（每步从 Transcript owner 重建
    # 窗口；初装配只承载引用声明）。
    run_model = ConversationContextModel(
        model, thread_repo=trepo, transcript_repo=tr,
        summary_store=InMemoryConversationSummaryStore(trepo, tr),
    )
    harness = InMemoryHeritageHarness(
        deps=deps_h, thread_repo=trepo, transcript_repo=tr,
        recovery_store=rs, model=run_model, executor=ToolExecutor(
            [tool], default_timeout_seconds=10,
        ),
    )
    stub = SessionIdentityProviderStub()
    stub.add_user("u1")
    deps = CanonicalDeps(
        harness=harness, thread_repo=trepo, transcript_repo=tr,
        plan_repo=InMemoryPlanRepository(),
        artifact_service=InMemoryArtifactService(InMemoryPlanRepository()),
        identity_provider=stub,
    )
    return create_app(deps), harness, executions


def _text_of(messages) -> str:
    return "\n".join(m.content for m in messages)


# ── 成功链路 ─────────────────────────────────────────────────────────────


class TestProviderE2ESuccess:
    def test_context_transcript_and_evidence_reach_model_input(self):
        """同 Thread 授权 Transcript 正文与知识 evidence 进入模型输入。"""
        provider = FakeProvider([
            ModelCallResult(content="第一次回答", finish_reason="stop",
                            usage=ModelTokenUsage(1, 2, 3)),
            ModelCallResult(content="第二次回答", finish_reason="stop",
                            usage=ModelTokenUsage(1, 2, 3)),
        ])
        knowledge = FixedKnowledgeRetrieval("知识证据-ALCHEMY")
        app, _, _ = _build_app(
            ProviderRuntimeModel(provider, context_window_tokens=100000, max_retries=1,
                                 retry_backoff_seconds=0.001),
            knowledge=knowledge,
        )
        with TestClient(app) as client:
            headers = SessionIdentityProviderStub.headers("u1")
            tid = client.post("/api/v1/threads", headers=headers).json()[
                "thread_id"]
            r1 = client.post(f"/api/v1/threads/{tid}/runs",
                             json={"user_input": "第一个问题"},
                             headers=headers)
            assert r1.status_code == 201, r1.text
            run_id = r1.json()["run_id"]
            deadline = time.monotonic() + 8
            while True:
                snap = client.get(f"/api/v1/runs/{run_id}",
                                  headers=headers).json()
                if snap["status"] == "completed":
                    break
                assert time.monotonic() < deadline, snap
                time.sleep(0.05)

            r2 = client.post(f"/api/v1/threads/{tid}/runs",
                             json={"user_input": "第二个问题"},
                             headers=headers)
            assert r2.status_code == 201, r2.text
            run_id2 = r2.json()["run_id"]
            deadline = time.monotonic() + 8
            while True:
                snap = client.get(f"/api/v1/runs/{run_id2}",
                                  headers=headers).json()
                if snap["status"] == "completed":
                    break
                assert time.monotonic() < deadline, snap
                time.sleep(0.05)

        # 第二次调用的模型输入包含：用户输入、同 Thread 上轮回答、知识 evidence
        assert len(provider.requests) == 2
        second = _text_of(provider.requests[1].messages)
        assert "第二个问题" in second
        assert "第一次回答" in second
        assert "知识证据-ALCHEMY" in second
        # 检索 query 只由当前 user_input 构成
        assert knowledge.queries[-1] == "第二个问题"

    def test_cross_thread_isolation(self):
        """Thread A 的内容不出现在 Thread B 的模型输入中。"""
        provider = FakeProvider([
            ModelCallResult(content="秘密A", finish_reason="stop"),
            ModelCallResult(content="B 回答", finish_reason="stop"),
        ])
        app, _, _ = _build_app(ProviderRuntimeModel(provider, context_window_tokens=100000))
        with TestClient(app) as client:
            headers = SessionIdentityProviderStub.headers("u1")
            tid_a = client.post("/api/v1/threads", headers=headers).json()[
                "thread_id"]
            tid_b = client.post("/api/v1/threads", headers=headers).json()[
                "thread_id"]
            for tid, question in ((tid_a, "问A"), (tid_b, "问B")):
                r = client.post(f"/api/v1/threads/{tid}/runs",
                                json={"user_input": question},
                                headers=headers)
                assert r.status_code == 201, r.text
                run_id = r.json()["run_id"]
                deadline = time.monotonic() + 8
                while True:
                    snap = client.get(f"/api/v1/runs/{run_id}",
                                      headers=headers).json()
                    if snap["status"] == "completed":
                        break
                    assert time.monotonic() < deadline, snap
                    time.sleep(0.05)

        second = _text_of(provider.requests[1].messages)
        assert "问B" in second
        assert "秘密A" not in second
        assert "问A" not in second

    def test_catalog_tool_executes_and_result_backfills(self):
        """目录内工具真实执行；结果按 tool_call_id 回填下一模型调用。"""
        provider = FakeProvider([
            ModelCallResult(tool_calls=(ModelToolCall(
                tool_call_id="call-1", name="safe_tool",
                arguments={"q": "兵马俑"}),), finish_reason="tool_calls"),
            ModelCallResult(content="最终回答", finish_reason="stop"),
        ])
        app, _, executions = _build_app(ProviderRuntimeModel(provider, context_window_tokens=100000))
        with TestClient(app) as client:
            headers = SessionIdentityProviderStub.headers("u1")
            tid = client.post("/api/v1/threads", headers=headers).json()[
                "thread_id"]
            r = client.post(f"/api/v1/threads/{tid}/runs",
                            json={"user_input": "查一下"},
                            headers=headers)
            run_id = r.json()["run_id"]
            deadline = time.monotonic() + 8
            while True:
                snap = client.get(f"/api/v1/runs/{run_id}",
                                  headers=headers).json()
                if snap["status"] == "completed":
                    break
                assert time.monotonic() < deadline, snap
                time.sleep(0.05)
            # SSE 事件：TOOL_CALL 与 TOOL_RESULT 事件 id 严格递增（owner 分配）
            events = client.get(f"/api/v1/runs/{run_id}/events",
                                headers=headers).text
        assert "event: tool_call" in events
        assert "event: tool_result" in events
        second = provider.requests[1]
        assert [m.role for m in second.messages] == [
            "assistant", "tool", "user"] or any(
            m.role == "tool" and m.tool_call_id == "call-1"
            for m in second.messages)
        tool_messages = [m for m in second.messages if m.role == "tool"]
        assistant_tool_rounds = [
            m for m in second.messages if m.role == "assistant" and m.tool_calls
        ]
        assert len(assistant_tool_rounds) == 1
        assert len(assistant_tool_rounds[0].tool_calls) == 1
        assert dict(assistant_tool_rounds[0].tool_calls[0].arguments) == {
            "q": "兵马俑"
        }
        assert len(tool_messages) == 1
        assert tool_messages[0].tool_call_id == "call-1"
        assert "echo" in tool_messages[0].content
        # 工具真实执行了一次
        assert len(executions) == 1
        assert executions[0] == {"q": "兵马俑"}
        # SSE 事件 id 单调（owner 分配；provider 不携带 event_id）
        import re as _re
        ids = [int(x) for x in _re.findall(r"^id: (\d+)$", events, _re.M)]
        assert ids == sorted(ids) and ids

    def test_disallowed_tool_call_not_executed(self):
        """allowed 集合外的模型工具调用不执行、统一禁用结果回填。"""
        provider = FakeProvider([
            ModelCallResult(tool_calls=(ModelToolCall(
                tool_call_id="call-x", name="rogue_tool",
                arguments={"evil": True}),), finish_reason="tool_calls"),
            ModelCallResult(content="改用文字回答", finish_reason="stop"),
        ])
        app, _, executions = _build_app(ProviderRuntimeModel(provider, context_window_tokens=100000))
        with TestClient(app) as client:
            headers = SessionIdentityProviderStub.headers("u1")
            tid = client.post("/api/v1/threads", headers=headers).json()[
                "thread_id"]
            r = client.post(f"/api/v1/threads/{tid}/runs",
                            json={"user_input": "试试越权"},
                            headers=headers)
            run_id = r.json()["run_id"]
            deadline = time.monotonic() + 8
            while True:
                snap = client.get(f"/api/v1/runs/{run_id}",
                                  headers=headers).json()
                if snap["status"] == "completed":
                    break
                assert time.monotonic() < deadline, snap
                time.sleep(0.05)

        second = provider.requests[1]
        tool_messages = [m for m in second.messages if m.role == "tool"]
        assistant_tool_rounds = [
            m for m in second.messages if m.role == "assistant" and m.tool_calls
        ]
        assert len(assistant_tool_rounds) == 1
        assert dict(assistant_tool_rounds[0].tool_calls[0].arguments) == {
            "evil": True
        }
        assert len(tool_messages) == 1
        assert tool_messages[0].tool_call_id == "call-x"
        # 统一禁用语义：越权调用从未执行（不到达 executor），回填为拒绝结果
        assert executions == []
        assert "工具不可用" in tool_messages[0].content
        # 最终 Run 仍正常完成，assistant 内容进入 Transcript
        with TestClient(app) as client:
            msgs = client.get(f"/api/v1/threads/{tid}/transcript",
                              headers=headers).json()["messages"]
        assert any(m["role"] == "assistant"
                   and m["content"] == "改用文字回答" for m in msgs)


class TestProviderE2EInteraction:
    def test_interaction_via_provider_then_resume(self):
        provider = FakeProvider([
            ModelCallResult(
                content="请确认",
                interaction=__import__("Agent.runtime.model_provider",
                                       fromlist=["ModelInteractionRequest"]
                                       ).ModelInteractionRequest(
                    prompt="需要确认目的地", options=("西安", "咸阳")),
                finish_reason="stop"),
            ModelCallResult(content="好的，去西安", finish_reason="stop"),
        ])
        app, _, _ = _build_app(ProviderRuntimeModel(provider, context_window_tokens=100000))
        with TestClient(app) as client:
            headers = SessionIdentityProviderStub.headers("u1")
            tid = client.post("/api/v1/threads", headers=headers).json()[
                "thread_id"]
            r = client.post(f"/api/v1/threads/{tid}/runs",
                            json={"user_input": "规划"},
                            headers=headers)
            run_id = r.json()["run_id"]
            deadline = time.monotonic() + 8
            while True:
                snap = client.get(f"/api/v1/runs/{run_id}",
                                  headers=headers).json()
                if snap["status"] == "waiting_for_user":
                    break
                assert time.monotonic() < deadline, snap
                time.sleep(0.05)
            assert snap["interaction_id"]
            r2 = client.post(
                f"/api/v1/runs/{run_id}/interactions/"
                f"{snap['interaction_id']}/resume",
                json={"answer": "西安"}, headers=headers)
            assert r2.status_code == 200, r2.text
            deadline = time.monotonic() + 8
            while True:
                snap = client.get(f"/api/v1/runs/{run_id}",
                                  headers=headers).json()
                if snap["status"] == "completed":
                    break
                assert time.monotonic() < deadline, snap
                time.sleep(0.05)
        # interaction 通过 provider 结果映射产生（interaction 投影语义不变）
        first = provider.requests[0]
        assert any(m.role == "user" for m in first.messages)


# ── 失败与取消 ───────────────────────────────────────────────────────────


class TestProviderE2EFailures:
    def _run_and_wait(self, client, headers, user_input="问题"):
        tid = client.post("/api/v1/threads", headers=headers).json()[
            "thread_id"]
        r = client.post(f"/api/v1/threads/{tid}/runs",
                        json={"user_input": user_input}, headers=headers)
        assert r.status_code == 201, r.text
        run_id = r.json()["run_id"]
        deadline = time.monotonic() + 8
        while True:
            snap = client.get(f"/api/v1/runs/{run_id}", headers=headers).json()
            if snap["status"] in ("failed", "completed", "cancelled"):
                events = client.get(f"/api/v1/runs/{run_id}/events",
                                    headers=headers).text
                return tid, snap, events
            assert time.monotonic() < deadline, snap
            time.sleep(0.05)

    def test_unavailable_provider_marks_run_failed(self):
        provider = FakeProvider([
            ModelProviderFailureError(ModelProviderFailureKind.UNAVAILABLE),
        ])
        app, _, _ = _build_app(ProviderRuntimeModel(provider, context_window_tokens=100000, max_retries=0))
        with TestClient(app) as client:
            headers = SessionIdentityProviderStub.headers("u1")
            tid, snap, events = self._run_and_wait(client, headers)
        assert snap["status"] == "failed"
        # error 事件携带统一错误码与固定安全 message（SSE 出口不回显内部细节）
        assert "event: error" in events
        assert ErrorCode.MODEL_PROVIDER_UNAVAILABLE.value in events
        assert "模型服务暂时不可用，请稍后重试" in events
        assert "event: done" not in events
        # 无虚假 assistant 成功 Transcript
        with TestClient(app) as client:
            msgs = client.get(f"/api/v1/threads/{tid}/transcript",
                              headers=headers).json()["messages"]
        assert all(m["role"] != "assistant" for m in msgs)

    def test_auth_failure_maps_rejected_without_retry(self):
        provider = FakeProvider([
            ModelProviderFailureError(ModelProviderFailureKind.AUTH_FAILED),
        ])
        app, _, _ = _build_app(ProviderRuntimeModel(provider, context_window_tokens=100000, max_retries=5))
        with TestClient(app) as client:
            headers = SessionIdentityProviderStub.headers("u1")
            tid, snap, events = self._run_and_wait(client, headers)
        assert snap["status"] == "failed"
        assert ErrorCode.MODEL_PROVIDER_REJECTED.value in events
        assert "模型服务认证失败" in events
        assert len(provider.requests) == 1  # 不可重试：只调用一次

    def test_retry_exhaustion_reports_unavailable(self):
        class AlwaysUnavailable(FakeProvider):
            async def complete(self, request):
                self.requests.append(request)
                raise ModelProviderFailureError(
                    ModelProviderFailureKind.UNAVAILABLE)

        provider = AlwaysUnavailable([])
        app, _, _ = _build_app(ProviderRuntimeModel(
            provider, context_window_tokens=100000, max_retries=2, retry_backoff_seconds=0.001))
        with TestClient(app) as client:
            headers = SessionIdentityProviderStub.headers("u1")
            tid, snap, events = self._run_and_wait(client, headers)
        assert snap["status"] == "failed"
        assert ErrorCode.MODEL_PROVIDER_UNAVAILABLE.value in events
        assert len(provider.requests) == 3  # 首次 + 2 次重试

    def test_retryable_failure_then_success(self):
        provider = FakeProvider([
            ModelProviderFailureError(ModelProviderFailureKind.TIMEOUT),
            ModelCallResult(content="重试后成功", finish_reason="stop"),
        ])
        app, _, _ = _build_app(ProviderRuntimeModel(
            provider, context_window_tokens=100000, max_retries=2, retry_backoff_seconds=0.001))
        with TestClient(app) as client:
            headers = SessionIdentityProviderStub.headers("u1")
            tid, snap, events = self._run_and_wait(client, headers)
            msgs = client.get(f"/api/v1/threads/{tid}/transcript",
                              headers=headers).json()["messages"]
        assert snap["status"] == "completed"
        assert "event: error" not in events
        assert any(m["role"] == "assistant"
                   and m["content"] == "重试后成功" for m in msgs)
        assert len(provider.requests) == 2

    def test_cancel_before_done(self):
        """done 前取消 → CANCELLED（取消优先于完成态投影），无成功投影。"""
        app, _, _ = _build_app(ProviderRuntimeModel(SlowProvider(1.5), context_window_tokens=100000))
        with TestClient(app) as client:
            headers = SessionIdentityProviderStub.headers("u1")
            tid = client.post("/api/v1/threads", headers=headers).json()[
                "thread_id"]
            r = client.post(f"/api/v1/threads/{tid}/runs",
                            json={"user_input": "会被取消"},
                            headers=headers)
            run_id = r.json()["run_id"]
            deadline = time.monotonic() + 8
            while True:
                snap = client.get(f"/api/v1/runs/{run_id}",
                                  headers=headers).json()
                if snap["status"] == "running":
                    break
                assert time.monotonic() < deadline, snap
                time.sleep(0.05)
            r2 = client.post(f"/api/v1/runs/{run_id}/cancel", json={},
                             headers=headers)
            assert r2.status_code == 200, r2.text
            assert r2.json()["status"] == "cancelled"
            # 取消的 Run 不投影 assistant 成功消息
            msgs = client.get(f"/api/v1/threads/{tid}/transcript",
                              headers=headers).json()["messages"]
        assert all(m["role"] != "assistant" for m in msgs)
