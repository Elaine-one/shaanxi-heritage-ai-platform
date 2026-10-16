# -*- coding: utf-8 -*-
"""B07-C5 API 端到端：内存组合根经 HTTP 启动的 Run，新版独立知识检索的
evidence 经 ContextAssembler 进入模型上下文（预算受控、带 provenance）；
检索失败按三态②统一 KNOWLEDGE_DEGRADED 安全 FAILED；Profile 白名单经
组合根注入后生效——证明接线经完整 HTTP 路径可用。

B07-C5.2 追加：真实本地 BGE（bge-small-zh）+ synthetic 中文语料的 HTTP
e2e——真实语义嵌入 evidence 经完整 HTTP Run 进入模型上下文。

身份经 :class:`SessionIdentityProviderStub`（与既有 api 测试一致）。
"""

import asyncio
import json
import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from Agent.api_v1 import CanonicalDeps, create_app
from Agent.core.contracts import (
    ContextSource,
    HarnessDependencies,
    InMemoryRuntimeEventStore,
    RunStatus,
    for_testing,
)
from Agent.domain import InMemoryArtifactService, InMemoryPlanRepository
from Agent.knowledge import (
    CorpusKnowledgeRetriever,
    InMemoryVectorIndex,
    KnowledgeChunk,
    KnowledgeEvidence,
    LocalBgeEmbeddingProvider,
    RetrievalRequest,
    RetrievalResult,
    RetrievalMode,
)
from Agent.runtime import (
    AgentProfilePolicy,
    InMemoryHeritageHarness,
    ModelResponse,
    StaticToolCatalog,
    ToolExecutor,
    default_context_assembler,
    default_transcript_resolver,
    heritage_qa_policy,
)
from Agent.threads import (
    InMemoryThreadRepository,
    InMemoryTranscriptRepository,
    MemoryRecoveryStore,
    MessageRole,
)
from _identity_stub import SessionIdentityProviderStub


class CapturingModel:
    """记录每步 ModelRequest 的确定性模型。"""

    def __init__(self):
        self.requests = []

    async def step(self, request):
        self.requests.append(request)
        return ModelResponse(content="已引用知识回答。", done=True, token_usage=1)


class FixedKnowledgeRetrieval:
    """固定 evidence 的检索替身：记录收到的 RetrievalRequest。"""

    def __init__(self, *, evidence=(  # type: ignore[misc]
        KnowledgeEvidence(
            source_type="vector",
            heritage_id="h-1",
            content="皮影戏起源于汉代，兴于唐宋。",
            provenance={"chunk_id": "c-1", "doc_id": "d-1"},
            score=0.9,
        ),
    )):
        self._evidence = tuple(evidence)
        self.received: list[RetrievalRequest] = []

    async def retrieve(self, request: RetrievalRequest) -> RetrievalResult:
        self.received.append(request)
        return RetrievalResult(
            evidence=self._evidence, requested_mode=request.mode
        )


class BoomKnowledgeRetrieval:
    async def retrieve(self, request: RetrievalRequest) -> RetrievalResult:
        raise RuntimeError("vector backend down; /internal/secret")


def _build(
    *,
    knowledge_retrieval=None,
    profile_policy=None,
    model=None,
):
    """构建 app（B07-C5 组合根注入位）并返回关键对象。"""
    model = model or CapturingModel()
    executor = ToolExecutor([], default_timeout_seconds=10)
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
        checkpoint_provider=rs._provider,
        knowledge_retrieval=knowledge_retrieval,
        profile_policy=profile_policy,
    )
    harness = InMemoryHeritageHarness(
        deps=deps_h, thread_repo=trepo, transcript_repo=tr,
        recovery_store=rs, model=model, executor=executor,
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


def _start_run(client, tid, user_input="皮影戏起源"):
    r = client.post(
        f"/api/v1/threads/{tid}/runs",
        json={"user_input": user_input},
        headers=SessionIdentityProviderStub.headers("u1"),
    )
    assert r.status_code == 201, r.text
    return r.json()["run_id"]


def _create_thread(client):
    r = client.post(
        "/api/v1/threads", json={"display_metadata": {}},
        headers=SessionIdentityProviderStub.headers("u1"),
    )
    assert r.status_code == 201, r.text
    return r.json()["thread_id"]


class TestApiKnowledgeE2E:
    def test_evidence_reaches_model_via_http_run(self):
        retriever = FixedKnowledgeRetrieval()
        app, trepo, tr, model = _build(knowledge_retrieval=retriever)
        with TestClient(app) as client:
            tid = _create_thread(client)
            run_id = _start_run(client, tid)
            snap = _poll_run(client, run_id)
        assert snap["status"] == RunStatus.COMPLETED.value
        assert len(model.requests) == 1
        context = model.requests[0].context
        knowledge_sections = [
            s for s in context.sections
            if s["source"] == ContextSource.KNOWLEDGE
        ]
        assert knowledge_sections, "KNOWLEDGE 段缺失"
        assert "皮影戏起源于汉代，兴于唐宋。" in knowledge_sections[0]["text"]
        assert knowledge_sections[0]["provenance"]["evidence"] == ("h-1",)
        # 检索 query 仅来自 user_input（strip）。
        assert retriever.received[0].query == "皮影戏起源"
        assert retriever.received[0].mode == RetrievalMode.VECTOR

    def test_retriever_failure_fails_run_with_safe_message(self):
        app, trepo, tr, model = _build(
            knowledge_retrieval=BoomKnowledgeRetrieval()
        )
        with TestClient(app) as client:
            tid = _create_thread(client)
            run_id = _start_run(client, tid)
            snap = _poll_run(client, run_id)
        assert snap["status"] == RunStatus.FAILED.value
        # API 响应体不含内部异常细节（backend down / 内部路径不回显）。
        assert "secret" not in str(snap)
        assert "backend down" not in str(snap)
        assert not model.requests  # 检索失败不得到达模型
        # transcript 无 assistant 输出（失败运行不产生回答）。
        assert all(
            m.role is not MessageRole.ASSISTANT
            for m in tr.list_messages(tid)
        )

    def test_qa_profile_narrows_tools_and_requires_knowledge(self):
        # 问答 Profile：空工具白名单 + 知识检索必需。
        policy = heritage_qa_policy()
        app, trepo, tr, model = _build(
            knowledge_retrieval=FixedKnowledgeRetrieval(),
            profile_policy=policy,
        )
        with TestClient(app) as client:
            tid = _create_thread(client)
            run_id = _start_run(client, tid)
            snap = _poll_run(client, run_id)
        assert snap["status"] == RunStatus.COMPLETED.value
        assert model.requests[0].allowed_tools == ()

    def test_qa_profile_without_knowledge_retrieval_fails_run(self):
        app, trepo, tr, model = _build(profile_policy=heritage_qa_policy())
        with TestClient(app) as client:
            tid = _create_thread(client)
            run_id = _start_run(client, tid)
            snap = _poll_run(client, run_id)
        assert snap["status"] == RunStatus.FAILED.value
        assert not model.requests

    def test_workbench_policy_keeps_default_capabilities(self):
        # 通用 Profile（白名单 None）不收紧：allowed_tools 语义不变（空目录
        # → 空集），Run 正常完成。
        policy = AgentProfilePolicy(
            profile_id="workbench-default", permitted_tool_names=None,
            knowledge_retrieval_enabled=False,
        )
        app, trepo, tr, model = _build(
            knowledge_retrieval=FixedKnowledgeRetrieval(),
            profile_policy=policy,
        )
        with TestClient(app) as client:
            tid = _create_thread(client)
            run_id = _start_run(client, tid)
            snap = _poll_run(client, run_id)
        assert snap["status"] == RunStatus.COMPLETED.value
        assert model.requests[0].allowed_tools == ()
        context = model.requests[0].context
        knowledge_sections = [
            s for s in context.sections if s["source"] == ContextSource.KNOWLEDGE
        ]
        # P4 修正：workbench 策略显式关闭装配期知识检索——即使检索器在位也
        # 不注入 evidence（真机缺陷：规划对话每轮挂弱相关来源 chips，ask_user
        # 恢复还以答案为 query 再查一次）。知识问答的来源由检索工具路径投影
        # （graph_loop 的 RAG 工具 sources 投影），策略启用档不受影响。
        assert knowledge_sections == []

    def test_sources_event_projected_in_http_stream(self):
        """B07-C17：会话 Run 组装成功后投影 ``sources`` 帧（字段白名单）。"""
        retriever = FixedKnowledgeRetrieval()
        app, trepo, tr, model = _build(knowledge_retrieval=retriever)
        with TestClient(app) as client:
            tid = _create_thread(client)
            run_id = _start_run(client, tid)
            snap = _poll_run(client, run_id)
            assert snap["status"] == RunStatus.COMPLETED.value
            stream = client.get(
                f"/api/v1/runs/{run_id}/events",
                headers=SessionIdentityProviderStub.headers("u1"),
            ).text
        assert "event: sources" in stream
        frames = re.findall(r"^event: sources\ndata: (.+)$", stream, re.M)
        assert len(frames) == 1  # 每 Run 至多一条
        payload = json.loads(frames[0])
        items = payload["sources"]
        assert items == [{
            "source_type": "vector",
            "heritage_id": "h-1",
            "doc_id": "d-1",
            "chunk_id": "c-1",
            "score": 0.9,
        }]  # 具名白名单全集：缺席可选字段省略，无 content/provenance 透传

    def test_sources_event_absent_when_zero_evidence(self):
        """零命中不投影：检索成功但无 evidence → 流中无 sources 帧。"""
        app, trepo, tr, model = _build(
            knowledge_retrieval=FixedKnowledgeRetrieval(evidence=())
        )
        with TestClient(app) as client:
            tid = _create_thread(client)
            run_id = _start_run(client, tid)
            snap = _poll_run(client, run_id)
            assert snap["status"] == RunStatus.COMPLETED.value
            stream = client.get(
                f"/api/v1/runs/{run_id}/events",
                headers=SessionIdentityProviderStub.headers("u1"),
            ).text
        assert "event: sources" not in stream


# ── B07-C5.2：真实本地 BGE HTTP e2e ────────────────────────────────────

_BGE_MODEL_DIR = Path(__file__).resolve().parents[2] / "data" / "models" / "bge-small-zh"
requires_bge = pytest.mark.skipif(
    not _BGE_MODEL_DIR.is_dir(), reason=f"本地 bge-small-zh 模型不存在: {_BGE_MODEL_DIR}"
)

# synthetic 夹具语料（非真实语料导入；语义排序证明在 contract 层固化，
# 此处仅验证接线，故用单条）。
_API_CORPUS = [
    KnowledgeChunk(
        chunk_id="c-py", doc_id="d-py", chunk_index=0,
        content="皮影戏是用兽皮或纸板做成的人物剪影，艺人在白色幕布后面"
                "操纵影人，配合灯光与唱腔表演民间故事。",
        metadata={"scope": "public", "heritage_id": "h-py", "title": "皮影戏"},
    ),
]


@pytest.fixture(scope="module")
def bge_retriever():
    """模块级真实 BGE 检索器（模型加载一次；seed 仅用测试临时内存索引）。"""
    provider = LocalBgeEmbeddingProvider(_BGE_MODEL_DIR)
    index = InMemoryVectorIndex()
    vectors = asyncio.run(provider.embed_documents([c.content for c in _API_CORPUS]))
    asyncio.run(index.add(_API_CORPUS, vectors))
    yield CorpusKnowledgeRetriever(embedding_provider=provider, index=index)
    provider.close()


@requires_bge
class TestApiBgeKnowledgeE2E:
    def test_bge_evidence_reaches_model_via_http_run(self, bge_retriever):
        """真实 BGE synthetic evidence 经完整 HTTP Run 进入模型上下文；
        检索 query 仅由 user_input（strip）构成、mode 为 vector。"""

        class Recording:
            def __init__(self, inner):
                self._inner = inner
                self.received = []

            async def retrieve(self, request):
                self.received.append(request)
                return await self._inner.retrieve(request)

        recording = Recording(bge_retriever)
        app, trepo, tr, model = _build(knowledge_retrieval=recording)
        with TestClient(app) as client:
            tid = _create_thread(client)
            run_id = _start_run(client, tid, user_input="幕布后面灯光操纵影人表演故事")
            snap = _poll_run(client, run_id)
        assert snap["status"] == RunStatus.COMPLETED.value
        assert len(model.requests) == 1
        context = model.requests[0].context
        knowledge = next(
            s for s in context.sections if s["source"] == ContextSource.KNOWLEDGE
        )
        assert "皮影戏" in knowledge["text"]
        assert knowledge["provenance"] == {"evidence": ("h-py",)}
        assert recording.received[0].query == "幕布后面灯光操纵影人表演故事"
        assert recording.received[0].mode == RetrievalMode.VECTOR
