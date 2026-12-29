# -*- coding: utf-8 -*-
""" API 端到端：内存组合根经 HTTP 启动的 Run，模型输入必须经过
ContextAssembler 组装（context 非 None）且模型可见工具集来自 ToolCatalog
capability 过滤（allowed_tools 非 None）——证明接线不是只存在于直接构造
Harness 的测试中。

身份经 :class:`SessionIdentityProviderStub`（与既有 api 测试一致）。
"""

import time

import pytest
from fastapi.testclient import TestClient

from Agent.api_v1 import CanonicalDeps, create_app
from Agent.context.v1_context import PriorityContextAssembler
from Agent.core.contracts import (
    HarnessDependencies,
    InMemoryRuntimeEventStore,
    RunStatus,
    for_testing,
)
from Agent.domain import InMemoryArtifactService, InMemoryPlanRepository
from Agent.runtime.session.conversation_context import ConversationContextModel
from Agent.runtime import (
    InMemoryHeritageHarness,
    ModelResponse,
    StaticToolCatalog,
    ToolExecutor,
    default_context_assembler,
    default_transcript_resolver,
)
from Agent.runtime.tooling.tools import AsyncTool
from Agent.threads import (
    InMemoryThreadRepository,
    InMemoryTranscriptRepository,
    MemoryRecoveryStore,
    MessageRole,
    ThreadMetadata,
    TranscriptMessage,
)
from Agent.threads.context_checkpoint import InMemoryConversationSummaryStore
from _identity_stub import SessionIdentityProviderStub

from Agent.core.contracts import new_message_id, new_thread_id


class CapturingModel:
    """记录每步 ModelRequest 的确定性模型（一步工具 + 一步完成）。"""

    def __init__(self, *, call_tool=True):
        self.requests = []
        self._call_tool = call_tool

    async def step(self, request):
        self.requests.append(request)
        if self._call_tool and len(self.requests) == 1:
            from Agent.runtime import ToolCallRequest
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="tc-1", name="echo", arguments={"k": "v"},
            )], token_usage=1)
        return ModelResponse(content="完成", done=True, token_usage=1)


async def _echo(**kwargs):
    return {"echoed": kwargs}


def _descriptor(name):
    from Agent.core.contracts import ToolDescriptor
    return ToolDescriptor(
        name=name, description=f"测试工具 {name}",
        input_schema={"type": "object"}, timeout_seconds=10,
    )


def _build():
    """构建 app 并返回 (client 依赖的全部 repo, 捕获模型)。"""
    model = CapturingModel()
    executor = ToolExecutor(
        [AsyncTool(descriptor=_descriptor("echo"), func=_echo)],
        default_timeout_seconds=10,
    )
    trepo = InMemoryThreadRepository()
    tr = InMemoryTranscriptRepository()
    rs = MemoryRecoveryStore()
    deps_h = HarnessDependencies(
        limits=for_testing(), event_store=InMemoryRuntimeEventStore(),
        tool_catalog=StaticToolCatalog([_descriptor("echo")]),
        context_assembler=default_context_assembler(
            transcript_resolver=default_transcript_resolver(
                thread_repo=trepo, transcript_repo=tr,
            )
        ),
        checkpoint_provider=rs._provider,
    )
    # 与生产装配同构：模型经会话投影层包装（每步从 Transcript owner 重建
    # 窗口；初装配只承载引用声明）。
    run_model = ConversationContextModel(
        model, thread_repo=trepo, transcript_repo=tr,
        summary_store=InMemoryConversationSummaryStore(trepo, tr),
    )
    harness = InMemoryHeritageHarness(
        deps=deps_h, thread_repo=trepo, transcript_repo=tr,
        recovery_store=rs, model=run_model, executor=executor,
    )
    plan_repo = InMemoryPlanRepository()
    stub = SessionIdentityProviderStub()
    stub.add_user("u1")
    deps = CanonicalDeps(
        harness=harness, thread_repo=trepo, transcript_repo=tr,
        plan_repo=plan_repo, artifact_service=InMemoryArtifactService(plan_repo),
        identity_provider=stub,
    )
    return create_app(deps), trepo, tr, model


@pytest.fixture
def client():
    app, trepo, tr, model = _build()
    with TestClient(app) as c:
        yield c, trepo, tr, model


def _poll_run(client, run_id):
    deadline = time.time() + 10
    while time.time() < deadline:
        r = client.get(f"/api/v1/runs/{run_id}",
                       headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 200, r.text
        snap = r.json()
        if snap["status"] in (RunStatus.COMPLETED.value, RunStatus.FAILED.value):
            return snap
        time.sleep(0.05)
    raise AssertionError("Run 未在预期时间内到达终态")


class TestApiE2EContextCapabilityBinding:
    def test_http_run_model_receives_context_and_allowed_tools(self, client):
        c, trepo, tr, model = client
        r = c.post("/api/v1/threads", json={"display_metadata": {}},
                   headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code == 201, r.text
        tid = r.json()["thread_id"]

        # 既有历史（经 HTTP seed 不可行，直接写入 Transcript owner——
        # 测试双实现的合法 owner 通道）。
        tr.append(TranscriptMessage(
            message_id=new_message_id(), thread_id=tid, sequence=1,
            role=MessageRole.USER, content="历史正文标记", run_id=None,
        ))

        r = c.post(f"/api/v1/threads/{tid}/runs", json={"user_input": "当前问题"},
                   headers=SessionIdentityProviderStub.headers("u1"))
        assert r.status_code in (201, 202), r.text
        run_id = r.json()["run_id"]
        snap = _poll_run(c, run_id)
        assert snap["status"] == RunStatus.COMPLETED.value, snap

        assert model.requests, "模型未被调用"
        request = model.requests[0]
        assert request.context is not None, \
            "HTTP 启动的 Run 模型输入未经 ContextAssembler"
        assert request.context.thread_id == tid
        assert "当前问题" in request.context.ordered_text
        # 同 Thread 授权历史正文经 resolver 进入模型输入
        assert "历史正文标记" in request.context.ordered_text
        assert request.allowed_tools == ("echo",)

    def test_http_run_completed_transcript_and_events_present(self, client):
        """接线不破坏既有 HTTP 语义：Run 完成、assistant 内容落 Transcript。"""
        c, trepo, tr, model = client
        r = c.post("/api/v1/threads", json={"display_metadata": {}},
                   headers=SessionIdentityProviderStub.headers("u1"))
        tid = r.json()["thread_id"]
        r = c.post(f"/api/v1/threads/{tid}/runs", json={"user_input": "你好"},
                   headers=SessionIdentityProviderStub.headers("u1"))
        run_id = r.json()["run_id"]
        snap = _poll_run(c, run_id)
        assert snap["status"] == RunStatus.COMPLETED.value
        roles = [m.role for m in tr.list_messages(tid)]
        assert any(str(role.value).lower() == "assistant" for role in roles)
