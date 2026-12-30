# -*- coding: utf-8 -*-
""" API 端到端：内存组合根经 HTTP 启动的 Run，新版独立知识检索的
evidence 经 ContextAssembler 进入模型上下文（预算受控、带 provenance）；
检索失败按三态②统一 KNOWLEDGE_DEGRADED 安全 FAILED；Profile 白名单经
组合根注入后生效——证明接线经完整 HTTP 路径可用。

 追加：真实本地 BGE（bge-small-zh）+ synthetic 中文语料的 HTTP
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
from Agent.orchestration.knowledge_answer import KnowledgeAnswerPolicy, KnowledgeAnswerService
from Agent.runtime.models.model_capabilities import ModelCapabilities
from Agent.runtime.model_provider import (
    ModelCallResult,
    ModelProviderFailureError,
    ModelProviderFailureKind,
    ProviderRuntimeModel,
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
        if request.context_mode == "isolated":
            evidence = json.loads(request.user_input)["evidence"]
            text = "answered\n已引用知识回答。[1]" if evidence else "not_found\n请补充要查询的非遗项目。"
            return ModelResponse(content=text, done=True, token_usage=1)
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
    answer_policy=None,
):
    """构建 app（ 组合根注入位）并返回关键对象。"""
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
        knowledge_answer=(KnowledgeAnswerService(
            knowledge_retrieval, model, policy=answer_policy)
                          if knowledge_retrieval is not None else None),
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


class TestWebsiteKnowledgeAnswer:
    def test_streams_model_deltas_and_uses_previous_turn_for_a_followup(self):
        class StreamingModel(CapturingModel):
            async def step(self, request):
                self.requests.append(request)
                request.stream_sink("ans")
                request.stream_sink("wered\n**唱腔**")
                await asyncio.sleep(0)
                request.stream_sink("使用碗碗腔 [1]。")
                return ModelResponse(content="answered\n**唱腔**使用碗碗腔 [1]。", done=True, streamed=True)

        retriever = FixedKnowledgeRetrieval(evidence=(KnowledgeEvidence(
            source_type="vector", heritage_id="heritage-12", content="华州皮影使用碗碗腔。",
            provenance={"title": "华州皮影", "chunk_id": "c-1", "scope": "public"}, score=0.9,
        ),))
        model = StreamingModel()
        app, _, _, _ = _build(knowledge_retrieval=retriever, model=model)
        turn = {"question": "华州皮影", "answer": "华州皮影有自己的唱腔。"}
        with TestClient(app) as client:
            answer = client.post("/api/v1/knowledge/answer", headers={"Accept": "text/event-stream"},
                                 json={"question": "它用的是什么唱腔？", "previous_turns": [turn]})

        assert answer.headers["content-type"].startswith("text/event-stream")
        assert answer.headers["x-accel-buffering"] == "no"
        frames = [frame.splitlines() for frame in answer.text.strip().split("\n\n")]
        assert [lines[0] for lines in frames] == ["event: content_delta", "event: content_delta", "event: done"]
        assert json.loads(frames[0][1][6:]) == {"delta": "**唱腔**"}
        assert json.loads(frames[-1][1][6:])["sources"][0]["title"] == "华州皮影"
        assert retriever.received[0].query == "华州皮影\n它用的是什么唱腔？"
        payload = json.loads(model.requests[0].user_input)
        assert payload["previous_turns"] == [turn]
        assert payload["evidence"][0]["text"] == "华州皮影使用碗碗腔。"
        assert not model.requests[0].allowed_tools

    def test_streamed_deltas_match_final_answer_with_blank_line_and_markdown(self):
        class StreamingModel(CapturingModel):
            async def step(self, request):
                self.requests.append(request)
                request.stream_sink("answered\n\n")
                request.stream_sink("## 一、分类\n\n")
                request.stream_sink("- **路鼓**：行进表演 [1]。\n")
                return ModelResponse(
                    content="answered\n\n## 一、分类\n\n- **路鼓**：行进表演 [1]。\n",
                    done=True, streamed=True,
                )

        retriever = FixedKnowledgeRetrieval(evidence=(KnowledgeEvidence(
            source_type="vector", heritage_id="heritage-1", content="路鼓：行进表演。",
            provenance={"title": "安塞腰鼓", "chunk_id": "c-1", "scope": "public"}, score=0.9,
        ),))
        app, _, _, _ = _build(knowledge_retrieval=retriever, model=StreamingModel())
        with TestClient(app) as client:
            answer = client.post("/api/v1/knowledge/answer", headers={"Accept": "text/event-stream"},
                                 json={"question": "安塞腰鼓的表演形式", "previous_turns": []})

        frames = [frame.splitlines() for frame in answer.text.strip().split("\n\n")]
        deltas = "".join(
            json.loads(lines[1][6:])["delta"]
            for lines in frames if lines[0] == "event: content_delta"
        )
        done = json.loads(next(lines for lines in frames if lines[0] == "event: done")[1][6:])
        assert deltas == done["answer"] == "## 一、分类\n\n- **路鼓**：行进表演 [1]。"

    def test_new_topic_does_not_reuse_previous_question_for_retrieval(self):
        """新主题问题只按当前问题检索，不把上一轮问题拼入造成证据被旧主题占据。"""
        retriever = FixedKnowledgeRetrieval(evidence=())
        app, _, _, model = _build(knowledge_retrieval=retriever)
        turn = {"question": "安塞腰鼓的历史是什么？", "answer": "安塞腰鼓是传统舞蹈。"}
        with TestClient(app) as client:
            reply = client.post("/api/v1/knowledge/answer", json={
                "question": "碗碗腔与弦板腔有什么区别？", "previous_turns": [turn]})
        assert reply.status_code == 200, reply.text
        assert retriever.received[0].query == "碗碗腔与弦板腔有什么区别？"
        payload = json.loads(model.requests[0].user_input)
        # 生成阶段仍能看到上一轮对话以理解自然追问；仅检索查询不混入旧主题。
        assert payload["previous_turns"] == [turn]

    @pytest.mark.parametrize("has_evidence", [False, True])
    def test_model_resolves_conversation_without_returning_sources(self, has_evidence):
        class ConversationModel(CapturingModel):
            async def step(self, request):
                self.requests.append(request)
                return ModelResponse(content="conversation\n欢迎，有什么想聊的？", done=True)

        evidence = KnowledgeEvidence(
            source_type="vector", heritage_id="heritage-12", content="华州皮影资料。",
            provenance={"title": "华州皮影", "scope": "public"}, score=0.9,
        )
        retriever = FixedKnowledgeRetrieval(evidence=(evidence,) if has_evidence else ())
        model = ConversationModel()
        app, _, _, _ = _build(knowledge_retrieval=retriever, model=model)
        with TestClient(app) as client:
            reply = client.post("/api/v1/knowledge/answer", json={"question": "打扰了，可以聊聊吗？"})
        assert reply.json() == {"status": "conversation", "answer": "欢迎，有什么想聊的？", "sources": []}
        assert bool(json.loads(model.requests[0].user_input)["evidence"]) is has_evidence

    @pytest.mark.parametrize("doc_id,kind", [("policies-31", "policy"), ("news-31", "news"),
                                              ("news-31/other", None)])
    def test_article_citations_use_only_published_document_identity(self, doc_id, kind):
        retriever = FixedKnowledgeRetrieval(evidence=(KnowledgeEvidence(
            source_type="vector", heritage_id=None, content="示例资料",
            provenance={"title": "示例", "doc_id": doc_id, "scope": "public"}, score=0.9,
        ),))
        app, *_ = _build(knowledge_retrieval=retriever)
        with TestClient(app) as client:
            response = client.post("/api/v1/knowledge/answer", json={"question": "示例"})
        source = response.json()["sources"][0]
        assert source["project_id"] is None and source["article_type"] == kind
        assert source["article_id"] == ("31" if kind else None)

    def test_uses_retrieved_sources_and_leaves_the_workbench_empty(self):
        retriever = FixedKnowledgeRetrieval(evidence=(KnowledgeEvidence(
            source_type="vector", heritage_id="heritage-12", content="华州皮影采用雕刻好的影人。",
            provenance={"title": "华州皮影", "chunk_id": "c-1", "scope": "public"}, score=0.9,
        ),))
        app, _, _, model = _build(knowledge_retrieval=retriever)
        headers = SessionIdentityProviderStub.headers("u1")
        with TestClient(app) as client:
            answer = client.post("/api/v1/knowledge/answer",
                                 json={"question": "  华州皮影  "})
            threads = client.get("/api/v1/threads", headers=headers)
        assert answer.status_code == 200, answer.text
        assert answer.headers["cache-control"] == "no-store"
        assert answer.json()["sources"] == [{
            "number": 1, "title": "华州皮影",
            "excerpt": "华州皮影采用雕刻好的影人。", "project_id": "12",
            "article_type": None, "article_id": None,
        }]
        assert threads.json()["threads"] == []
        assert retriever.received[0].query == "华州皮影"
        assert retriever.received[0].user_id is None
        assert len(model.requests) == 1
        request = model.requests[0]
        assert request.allowed_tools == ()
        assert request.context_mode == "isolated"
        assert json.loads(request.user_input)["evidence"][0]["text"] == "华州皮影采用雕刻好的影人。"

    @pytest.mark.parametrize("retrieval, expected", [
        (FixedKnowledgeRetrieval(evidence=()), 200),
        (BoomKnowledgeRetrieval(), 503),
        (None, 503),
    ])
    def test_distinguishes_no_evidence_from_retrieval_failure(self, retrieval, expected):
        app, _, _, model = _build(knowledge_retrieval=retrieval)
        with TestClient(app) as client:
            response = client.post("/api/v1/knowledge/answer", json={"question": "问题"},
                                   headers=SessionIdentityProviderStub.headers("u1"))
        assert response.status_code == expected
        assert "internal/secret" not in response.text
        if expected == 200:
            assert response.json()["status"] == "not_found"
            assert not response.json()["sources"]
            assert len(model.requests) == 1
        else:
            assert response.json()["code"] == "KNOWLEDGE_DEGRADED"
            assert not model.requests

    def test_rejects_invalid_input_before_retrieval(self):
        retriever = FixedKnowledgeRetrieval()
        app, _, _, _ = _build(knowledge_retrieval=retriever)
        endpoint = "/api/v1/knowledge/answer"
        with TestClient(app) as client:
            assert client.post(endpoint, json={"question": "  "}).status_code == 422
            assert client.post(endpoint, json={"question": "问" * 501}).status_code == 422
            assert client.post(endpoint, json={"question": "正常", "scope": "private"}).status_code == 422
        assert not retriever.received

    def test_public_answer_excludes_non_public_evidence(self):
        retriever = FixedKnowledgeRetrieval(evidence=(
            KnowledgeEvidence(source_type="vector", content="未公开资料", score=0.9,
                              provenance={"scope": "private"}),
            KnowledgeEvidence(source_type="vector", content="没有访问标记", score=0.8),
        ))
        app, _, _, model = _build(knowledge_retrieval=retriever)
        with TestClient(app) as client:
            response = client.post("/api/v1/knowledge/answer", json={"question": "华州皮影"})
        assert response.json()["status"] == "not_found"
        assert not response.json()["sources"]
        assert json.loads(model.requests[0].user_input)["evidence"] == []

    def test_rejects_a_factual_model_answer_when_no_public_evidence_exists(self):
        class UngroundedModel(CapturingModel):
            async def step(self, request):
                request.stream_sink("answered\n未经证实的内容。")
                return ModelResponse(content="answered\n未经证实的内容。", done=True, streamed=True)

        app, _, _, _ = _build(knowledge_retrieval=FixedKnowledgeRetrieval(evidence=()),
                              model=UngroundedModel())
        with TestClient(app) as client:
            response = client.post("/api/v1/knowledge/answer", headers={"Accept": "text/event-stream"},
                                   json={"question": "问题"})
        assert "event: error" in response.text
        assert "event: content_delta" not in response.text
        assert "未经证实" not in response.text

    def test_public_answer_rate_limit_applies_before_retrieval(self, monkeypatch):
        from Agent.orchestration import knowledge_answer

        clock = [0.0]
        monkeypatch.setattr(knowledge_answer, "monotonic", lambda: clock[0])
        retriever = FixedKnowledgeRetrieval(evidence=())
        app, _, _, _ = _build(knowledge_retrieval=retriever)
        endpoint = "/api/v1/knowledge/answer"
        with TestClient(app) as client:
            for _ in range(6):
                assert client.post(endpoint, json={"question": "问题"}).status_code == 200
            limited = client.post(endpoint, json={"question": "问题"})
            assert limited.status_code == 429
            assert limited.json()["code"] == "KNOWLEDGE_RATE_LIMITED"
            assert len(retriever.received) == 6
            clock[0] = 60.0
            assert client.post(endpoint, json={"question": "问题"}).status_code == 200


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
        # workbench 策略显式关闭装配期知识检索——即使检索器在位也
        # 不注入 evidence（真实缺陷：规划对话每轮挂弱相关来源 chips，ask_user
        # 恢复还以答案为 query 再查一次）。知识问答的来源由检索工具路径投影
        # （graph_loop 的 RAG 工具 sources 投影），策略启用档不受影响。
        assert knowledge_sections == []

    def test_sources_event_projected_in_http_stream(self):
        """会话 Run 组装成功后投影 ``sources`` 帧（字段白名单）。"""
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


# ── 真实本地 BGE HTTP e2e ────────────────────────────────────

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


# ── 模型适配与调用治理：问答失败语义与能力预算 ─────────────────────

_PUBLIC_EVIDENCE = KnowledgeEvidence(
    source_type="vector", heritage_id="heritage-12",
    content="安塞腰鼓以集体表演为主，鼓点刚健。",
    provenance={"title": "安塞腰鼓", "chunk_id": "c-1", "scope": "public"},
    score=0.9,
)


class TestWebsiteKnowledgeCitations:
    _records = (
        KnowledgeEvidence(source_type="vector", score=0.9, content="名录编号Ⅳ―21，公布于2016年4月1日。",
                          provenance={"title": "公开资料", "scope": "public", "doc_id": "heritage-7-lists"}),
        KnowledgeEvidence(source_type="vector", score=0.8, content="个人编号02-0143，登记日期2020-04-02。",
                          provenance={"title": "公开资料", "scope": "public", "doc_id": "heritage-7-p1"}),
    )

    def _reply(self, content, *, stream=(), evidence=(_PUBLIC_EVIDENCE,), match_status="matched",
               question="表演形式是什么？", alternatives=(), history=()):
        class Retrieval:
            async def retrieve(self, request):
                return RetrievalResult(
                    evidence=evidence, match_status=match_status,
                    alternative_project_ids=alternatives,
                    no_match=match_status == "no_match",
                )

        class Model(CapturingModel):
            async def step(self, request):
                self.requests.append(request)
                for part in stream:
                    request.stream_sink(part)
                return ModelResponse(content=content, done=True, streamed=bool(stream))

        app, _, _, model = _build(knowledge_retrieval=Retrieval(), model=Model())
        with TestClient(app) as client:
            response = client.post(
                "/api/v1/knowledge/answer", json={"question": question, "previous_turns": history},
                headers={"Accept": "text/event-stream"} if stream else {},
            )
        return response, json.loads(model.requests[0].user_input)

    @pytest.mark.parametrize("content", [
        "answered\n没有出处。", "answered\n[1]", "answered\n回答。[0]",
        "answered\n回答。[1][99]", "answered\n回答。[1][01]", "answered\n回答。[1][2",
        "answered\n回答。[1,2]", "answered\n回答。[1](https://example.test)",
        "answered\n回答。\u0060[1]\u0060", "answered\n回答。\n\n~~~\n[1]\n~~~",
        "conversation\n你好。[1]", "not_found\n请补充信息。[2]",
    ])
    def test_rejects_invalid_or_invisible_citations(self, content):
        response, _ = self._reply(content)
        assert response.status_code == 502
        assert response.json()["details"] == {"reason": "invalid_citation"}
        assert response.json()["code"] == "MODEL_PROVIDER_REJECTED"

    def test_clarification_can_cite_context_without_becoming_an_answer(self):
        stream = ("not_found\n资料仅介绍了集体表演。", "[1]", " 请补充要查的演出日期。")
        response, _ = self._reply("".join(stream), stream=stream)
        frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert frames[-1]["status"] == "not_found"
        assert [s["number"] for s in frames[-1]["sources"]] == [1]
        assert "".join(frame["delta"] for frame in frames[:-1]) == frames[-1]["answer"]

    def test_general_explanation_is_distinct_from_a_platform_answer(self):
        text = "general\n口耳相传指人们通过讲述和聆听传下知识。"
        response, _ = self._reply(text, evidence=(), match_status="no_match")
        assert response.json() == {"status": "general", "answer": text.splitlines()[1], "sources": []}
        for body in ("民间故事。[1]", "项目名录编号是Ⅳ-21。"):
            response, _ = self._reply("general\n" + body, evidence=self._records)
            assert response.status_code == 502
        response, _ = self._reply("not_found\n项目编号是Ⅳ-21，不清楚场次。")
        assert response.json()["details"] == {"reason": "citation_value_mismatch"}

    def test_combined_citations_keep_each_source_and_stream_boundary(self):
        parts = ("answered\n个人编号02-0143，项目编号Ⅳ-21。", "[２", "， ", "1]", " 可核对。")
        for stream in ((), parts):
            response, _ = self._reply("".join(parts), evidence=self._records, stream=stream)
            if stream:
                frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
                result = frames[-1]
                assert "".join(frame["delta"] for frame in frames[:-1]) == result["answer"]
            else:
                result = response.json()
            assert result["answer"].endswith("。[2][1] 可核对。")
            assert [s["number"] for s in result["sources"]] == [1, 2]
        for marker in ("[1,99]", "[１,０２]", "[1,2](url)", "[1,0]", "[1,2,]"):
            response, _ = self._reply("answered\n项目说明。" + marker, evidence=self._records)
            assert response.status_code == 502

    def test_fifth_source_is_available_within_existing_text_budget(self):
        records = tuple(_PUBLIC_EVIDENCE.model_copy(update={"content": str(i) + "艺" * 1700})
                        for i in range(6))
        response, payload = self._reply("answered\n资料说明。[5]", evidence=records)
        assert len(payload["evidence"]) == 5
        assert sum(len(e["text"]) for e in payload["evidence"]) <= 4800
        assert response.json()["sources"][0]["excerpt"] == payload["evidence"][4]["text"]

    @pytest.mark.parametrize("body", [
        "项目编号为Ⅳ-2。[1]",
        "名录编号为Ⅳ - 2。\n见资料[1]。",
        "参照资料[1]，编号为Ⅳ-2。",
        "公布日期为2016年4月1日。[1] 编号为Ⅳ-2。",
        "个人编号为02-0144。[2]",
        "公布日期为2016年4月1日。[2] 登记日期为2020年4月2日。[1]",
        "个人编号为02-0143。[1]\n名录编号为IV-21。[2]",
    ])
    def test_values_must_be_present_in_the_cited_passage(self, body):
        response, _ = self._reply("answered\n" + body, evidence=self._records)
        assert response.status_code == 502
        assert response.json()["details"] == {"reason": "citation_value_mismatch"}

    def test_clarification_must_not_invent_a_cited_identifier(self):
        response, _ = self._reply("not_found\n现有资料只列出Ⅳ-2。[1] 请补充具体场次。", evidence=self._records)
        assert response.status_code == 502
        assert response.json()["details"] == {"reason": "citation_value_mismatch"}

    @pytest.mark.parametrize("separator", [" ", "\u00a0", "、"])
    def test_stream_waits_for_adjacent_sources_before_rejecting_their_combined_values(self, separator):
        parts = ("answered\n名录号 **IV—21**、个人编号 02-0143。", "[1]", separator, "[2]")
        response, _ = self._reply("".join(parts), stream=parts, evidence=self._records)
        frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert frames[-1]["status"] == "answered"
        assert [s["number"] for s in frames[-1]["sources"]] == [1, 2]
        assert "".join(frame["delta"] for frame in frames[:-1]) == frames[-1]["answer"]
        assert f"[1]{separator}[2]" in frames[-1]["answer"]

    def test_misattributed_value_cannot_finish_or_publish_a_source_marker(self):
        parts = ("answered\n个人编号为02-0143。", "[", "1", "]")
        response, _ = self._reply("".join(parts), stream=parts, evidence=self._records)
        assert "event: error" in response.text and "citation_value_mismatch" in response.text
        assert "[1]" not in response.text and "event: done" not in response.text

    def test_date_spelling_and_correction_of_user_supplied_number_are_allowed(self):
        response, _ = self._reply(
            "answered\n不是Ⅳ-22，名录编号为 IV-21，公布于2016-04-01。[1]\n登记日期为2020 年 4 月 2 日。[2]",
            evidence=self._records, question="名录编号是Ⅳ-22吗？什么时候公布、登记的？",
        )
        assert response.status_code == 200
        assert response.json()["status"] == "answered"

    def test_explicit_topic_change_stops_old_identifier_reuse_across_later_turns(self):
        old = {"question": "旧项目编号是 IV-22 吗？", "answer": "暂未核实。"}
        switch = {"question": "换个话题，安塞腰鼓是什么？", "answer": "一种鼓舞。"}
        for question, history, expected in (
            (switch["question"], [old], []), ("它的编号呢？", [old, switch], [switch]),
        ):
            response, payload = self._reply("answered\n编号为 IV-22。[1]", question=question, history=history)
            assert payload["previous_turns"] == expected
            assert response.json()["details"]["reason"] == "citation_value_mismatch"

    def test_month_followed_by_count_is_not_a_full_date(self):
        month = self._records[0].model_copy(update={"content": "2018年9月，有12人参加。"})
        response, _ = self._reply("answered\n2018年9月12人参加。[1]", evidence=(month,))
        assert response.status_code == 200

    def test_slash_date_can_support_a_chinese_date(self):
        source = self._records[0].model_copy(update={"content": "公布日期为2016/04/01。"})
        response, _ = self._reply("answered\n公布于2016年4月1日。[1]", evidence=(source,))
        assert response.status_code == 200

    def test_only_cited_sources_keep_original_numbers_and_model_text(self):
        long_text = "背景。" * 150 + "实际表演形式。" + "其他资料。" * 320
        policy = KnowledgeEvidence(
            source_type="vector", score=0.8, content=long_text,
            provenance={"doc_id": "policies-19", "scope": "public", "title": "资料"},
        )
        content = "answered\n**表演形式**。[2] 见资料。[2]"
        response, payload = self._reply(content, evidence=(_PUBLIC_EVIDENCE, policy))
        assert response.status_code == 200
        assert response.json()["sources"] == [{
            "number": 2, "title": "资料", "excerpt": long_text[:1600],
            "article_type": "policy", "article_id": "19", "project_id": None,
        }]
        assert payload["evidence"][1]["text"] == response.json()["sources"][0]["excerpt"]

    @pytest.mark.parametrize("status", ["ambiguous", "no_match"])
    def test_candidate_evidence_does_not_authorize_a_definitive_answer(self, status):
        content = "answered\n未经确认。[1]"
        response, _ = self._reply(content, stream=(content,), match_status=status)
        assert "event: error" in response.text
        assert "event: content_delta" not in response.text
        assert "event: done" not in response.text
        response, _ = self._reply("not_found\n请确认具体项目。", match_status=status)
        assert response.json() == {"status": "not_found", "answer": "请确认具体项目。", "sources": []}

    def test_shared_name_allows_a_sourced_comparison_but_not_a_one_sided_claim(self):
        other = KnowledgeEvidence(
            source_type="vector", score=0.8, heritage_id="heritage-13", content="乙地鼓舞为独舞。",
            provenance={"scope": "public", "title": "乙地鼓舞"},
        )
        options = dict(evidence=(_PUBLIC_EVIDENCE, other), match_status="ambiguous",
                       alternatives=("heritage-12", "heritage-13"), question="两地的鼓舞各怎么演？")
        parts = ("answered\n安塞腰鼓以集体表演为主。[1]", "乙地鼓舞为独舞。[2]")
        response, payload = self._reply("".join(parts), **options)
        assert payload["retrieval_feedback"]["can_compare"] is True
        assert response.json()["status"] == "answered"
        stream, _ = self._reply("".join(parts), stream=parts, **options)
        frames = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
        assert frames[-1] == response.json()
        assert "".join(frame["delta"] for frame in frames[:-1]) == frames[-1]["answer"]

        one_side = parts[0] + "[1]"
        rejected, _ = self._reply(one_side, **options)
        assert rejected.json()["details"]["reason"] == "invalid_citation"
        stream, _ = self._reply(one_side, stream=(one_side,), **options)
        assert "event: error" in stream.text and "event: content_delta" not in stream.text

        options["evidence"] = (_PUBLIC_EVIDENCE, other.model_copy(update={"provenance": {"scope": "private"}}))
        clarification, payload = self._reply("not_found\n你指哪个地区？", **options)
        assert payload["retrieval_feedback"]["can_compare"] is False
        assert clarification.json()["status"] == "not_found"
        rejected, _ = self._reply(parts[0], **options)
        assert rejected.json()["details"]["reason"] == "invalid_answer"

    def test_whitespace_only_public_evidence_cannot_support_a_claim(self):
        blank = _PUBLIC_EVIDENCE.model_copy(update={"content": "\n  "})
        response, payload = self._reply("answered\n未经确认。[1]", evidence=(blank,))
        assert payload["evidence"] == []
        assert payload["retrieval_feedback"]["match_status"] == "no_match"
        assert response.status_code == 502

    def test_no_match_cannot_cite_discarded_candidates(self):
        response, payload = self._reply("not_found\n候选项目。[1]", match_status="no_match")
        assert payload["evidence"] == []
        assert response.status_code == 502
        assert response.json()["details"] == {"reason": "invalid_citation"}

    def test_split_out_of_bounds_marker_never_reaches_stream(self):
        stream = ("answered\n表演形式。", "[", "9", "9", "]")
        response, _ = self._reply("".join(stream), stream=stream)
        assert "event: error" in response.text and "invalid_citation" in response.text
        assert "event: done" not in response.text
        assert "表演形式。" in response.text
        assert "[" not in response.text and "]" not in response.text

    def test_stream_and_terminal_content_must_agree(self):
        response, _ = self._reply("answered\n已确认。[1]", stream=("not_found\n缺少资料。",))
        assert "event: error" in response.text and "inconsistent_stream" in response.text
        assert "event: done" not in response.text

    def test_adjacent_markers_arrive_intact_and_match_done(self):
        second = KnowledgeEvidence(
            source_type="vector", score=0.8, content="以集体表演为主。",
            provenance={"doc_id": "news-2", "scope": "public", "title": "报道"},
        )
        stream = ("answered\n集体表演。", "[", "2", "][", "1", "]")
        response, _ = self._reply("".join(stream), stream=stream, evidence=(_PUBLIC_EVIDENCE, second))
        frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert frames[:-1] == [{"delta": "集体表演。"}, {"delta": "[2][1]"}]
        assert frames[-1]["answer"] == "集体表演。[2][1]"
        assert [item["number"] for item in frames[-1]["sources"]] == [1, 2]


class TestWebsiteKnowledgeAnswerFailureSemantics:
    def test_truncated_answer_is_a_length_limit_not_service_unavailable(self):
        class TruncatedModel(CapturingModel):
            async def step(self, request):
                self.requests.append(request)
                return ModelResponse(
                    content="answered\n安塞腰鼓的表演特点包括",
                    done=True, finish_reason="length", token_usage=2048)

        app, _, _, _ = _build(
            knowledge_retrieval=FixedKnowledgeRetrieval(evidence=(_PUBLIC_EVIDENCE,)),
            model=TruncatedModel())
        with TestClient(app) as client:
            response = client.post(
                "/api/v1/knowledge/answer", json={"question": "安塞腰鼓有哪些表演特点"})
        assert response.status_code == 409, response.text
        body = response.json()
        assert body["code"] == "RUN_LIMIT_EXCEEDED"
        assert "长度上限" in body["message"]
        assert body["details"] == {"reason": "output_truncated"}

    def test_sse_error_frame_carries_distinct_reason_without_internal_text(self):
        class TruncatedModel(CapturingModel):
            async def step(self, request):
                self.requests.append(request)
                return ModelResponse(
                    content="answered\n部分内容", done=True,
                    finish_reason="length", token_usage=2048)

        app, _, _, _ = _build(
            knowledge_retrieval=FixedKnowledgeRetrieval(evidence=(_PUBLIC_EVIDENCE,)),
            model=TruncatedModel())
        with TestClient(app) as client:
            response = client.post(
                "/api/v1/knowledge/answer",
                headers={"Accept": "text/event-stream"},
                json={"question": "安塞腰鼓有哪些表演特点"})
        assert "event: error" in response.text
        frame = next(
            json.loads(line[len("data: "):])
            for line in response.text.splitlines()
            if line.startswith("data: ") and "RUN_LIMIT_EXCEEDED" in line)
        assert frame["code"] == "RUN_LIMIT_EXCEEDED"
        assert frame["details"] == {"reason": "output_truncated"}
        assert "长度上限" in frame["message"]
        assert "traceback" not in response.text.lower()
        assert "reasoning" not in response.text.lower()

    def test_task_timeout_is_distinguished_from_provider_unavailable(self):
        class SlowModel(CapturingModel):
            async def step(self, request):
                self.requests.append(request)
                await asyncio.sleep(0.2)
                return ModelResponse(content="answered\n迟到的回答", done=True)

        app, _, _, _ = _build(
            knowledge_retrieval=FixedKnowledgeRetrieval(evidence=(_PUBLIC_EVIDENCE,)),
            model=SlowModel(),
            answer_policy=KnowledgeAnswerPolicy(task_timeout_seconds=0.05))
        with TestClient(app) as client:
            response = client.post(
                "/api/v1/knowledge/answer", json={"question": "安塞腰鼓有哪些表演特点"})
        assert response.status_code == 409, response.text
        body = response.json()
        assert body["code"] == "RUN_LIMIT_EXCEEDED"
        assert "超时" in body["message"]
        assert body["details"] == {"reason": "task_deadline"}

    def test_rate_limited_provider_error_has_distinct_safe_message(self):
        class RateLimitedModel(CapturingModel):
            async def step(self, request):
                raise ModelProviderFailureError(
                    ModelProviderFailureKind.UNAVAILABLE, reason="rate_limited")

        app, _, _, _ = _build(
            knowledge_retrieval=FixedKnowledgeRetrieval(evidence=(_PUBLIC_EVIDENCE,)),
            model=RateLimitedModel())
        with TestClient(app) as client:
            response = client.post(
                "/api/v1/knowledge/answer", json={"question": "安塞腰鼓有哪些表演特点"})
        assert response.status_code == 503, response.text
        body = response.json()
        assert body["code"] == "MODEL_PROVIDER_UNAVAILABLE"
        assert body["retryable"] is True
        assert body["message"] == "模型服务请求繁忙，请稍后重试"
        assert body["details"] == {"reason": "rate_limited"}

    def test_auth_failure_maps_to_rejected_with_auth_message(self):
        class AuthFailedModel(CapturingModel):
            async def step(self, request):
                raise ModelProviderFailureError(
                    ModelProviderFailureKind.AUTH_FAILED)

        app, _, _, _ = _build(
            knowledge_retrieval=FixedKnowledgeRetrieval(evidence=(_PUBLIC_EVIDENCE,)),
            model=AuthFailedModel())
        with TestClient(app) as client:
            response = client.post(
                "/api/v1/knowledge/answer", json={"question": "安塞腰鼓有哪些表演特点"})
        assert response.status_code == 502, response.text
        body = response.json()
        assert body["code"] == "MODEL_PROVIDER_REJECTED"
        assert body["retryable"] is False
        assert "认证失败" in body["message"]

    def test_missing_usage_fails_closed_without_fake_success(self):
        class NoUsageProvider:
            async def complete(self, request):
                return ModelCallResult(
                    content="answered\n不应交付", finish_reason="stop", usage=None)

            def stream(self, request):
                raise NotImplementedError

            async def aclose(self):
                pass

        model = ProviderRuntimeModel(
            NoUsageProvider(), context_window_tokens=100000, max_retries=0)
        app, _, _, _ = _build(
            knowledge_retrieval=FixedKnowledgeRetrieval(evidence=(_PUBLIC_EVIDENCE,)),
            model=model)
        with TestClient(app) as client:
            response = client.post(
                "/api/v1/knowledge/answer", json={"question": "安塞腰鼓有哪些表演特点"})
        assert response.status_code == 502, response.text
        body = response.json()
        assert body["code"] == "MODEL_PROVIDER_REJECTED"
        assert "用量" in body["message"]

    def test_context_window_preflight_rejects_insufficient_window(self):
        class UnusedProvider:
            async def complete(self, request):
                raise AssertionError("预检失败不得到达 provider")

            def stream(self, request):
                raise AssertionError("预检失败不得到达 provider")

            async def aclose(self):
                pass

        model = ProviderRuntimeModel(
            UnusedProvider(), context_window_tokens=1000, max_retries=0)
        app, _, _, _ = _build(
            knowledge_retrieval=FixedKnowledgeRetrieval(evidence=(_PUBLIC_EVIDENCE,)),
            model=model)
        with TestClient(app) as client:
            response = client.post(
                "/api/v1/knowledge/answer", json={"question": "安塞腰鼓有哪些表演特点"})
        assert response.status_code == 502, response.text
        body = response.json()
        assert body["code"] == "MODEL_PROVIDER_REJECTED"
        assert "上下文窗口" in body["message"]

    def test_reasoning_capability_expands_provider_budget_not_business_content(self):
        class CapabilityModel(CapturingModel):
            capabilities = ModelCapabilities(
                context_window_tokens=960000,
                reasoning_output=True,
                reasoning_reserve_tokens=8192,
                reasoning_effort="high",
                request_timeout_seconds=120,
            )

            async def step(self, request):
                self.requests.append(request)
                return ModelResponse(
                    content="answered\n安塞腰鼓以集体表演为主。[1]", done=True,
                    token_usage=12)

        app, _, _, model = _build(
            knowledge_retrieval=FixedKnowledgeRetrieval(evidence=(_PUBLIC_EVIDENCE,)),
            model=CapabilityModel())
        with TestClient(app) as client:
            response = client.post(
                "/api/v1/knowledge/answer", json={"question": "安塞腰鼓有哪些表演特点"})
        assert response.status_code == 200, response.text
        request = model.requests[0]
        policy = KnowledgeAnswerPolicy()
        expected_output = policy.content_output_tokens + 8192
        assert request.budget.max_output_tokens == expected_output
        assert request.budget.remaining_tokens == policy.max_input_tokens + expected_output
        # 任务时限由模型请求超时推导，且不超过任务 ceiling（90s）。
        assert 0 < request.remaining_wall_clock_seconds <= policy.task_timeout_ceiling_seconds

    def test_policy_timeout_derives_from_model_request_timeout_with_ceiling(self):
        class ModelWithTimeout:
            def __init__(self, timeout):
                self.capabilities = ModelCapabilities(request_timeout_seconds=timeout)

        policy = KnowledgeAnswerPolicy()
        assert policy.resolved_timeout_seconds(ModelWithTimeout(60)) == 60.0
        assert policy.resolved_timeout_seconds(ModelWithTimeout(120)) == 90.0
        assert policy.resolved_timeout_seconds(ModelWithTimeout(300)) == 90.0

    def test_invalid_timeout_policy_does_not_leak_active_slots(self):
        service = KnowledgeAnswerService(
            FixedKnowledgeRetrieval(evidence=(_PUBLIC_EVIDENCE,)),
            CapturingModel(),
            policy=KnowledgeAnswerPolicy(task_timeout_seconds=0))
        with pytest.raises(ValueError):
            asyncio.run(service.answer(question="安塞腰鼓有哪些表演特点"))
        assert service._active == 0
        assert len(service._started_at) == 0

    def test_incomplete_answer_is_rejected_not_reported_unavailable(self):
        class IncompleteModel(CapturingModel):
            async def step(self, request):
                self.requests.append(request)
                return ModelResponse(
                    content="answered\n尚未写完", done=False, token_usage=5)

        app, _, _, _ = _build(
            knowledge_retrieval=FixedKnowledgeRetrieval(evidence=(_PUBLIC_EVIDENCE,)),
            model=IncompleteModel())
        with TestClient(app) as client:
            response = client.post(
                "/api/v1/knowledge/answer", json={"question": "安塞腰鼓有哪些表演特点"})
        assert response.status_code == 502, response.text
        body = response.json()
        assert body["code"] == "MODEL_PROVIDER_REJECTED"
        assert body["details"] == {"reason": "incomplete_answer"}
