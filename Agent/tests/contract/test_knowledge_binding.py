# -*- coding: utf-8 -*-
"""B07-C5：Run 期知识检索接线契约测试（正式规格 §7.3 失败三态）。

固化事实（批次验收条件）：
- 三态①：检索器未装配（None）→ evidence 留空、Run 正常完成；空输入跳过
  检索（不调用检索）；
- 三态②：检索器调用异常 / 返回非 RetrievalResult / evidence 结构非法
  （非 KnowledgeEvidence、空 heritage_id、分数错序、重复项）→ Run FAILED，
  错误码 KNOWLEDGE_DEGRADED、message 固定文案不携带内部细节，无部分写入；
- 三态③：零命中或仅未授权 scope → 空 evidence 注入、Run 正常完成；
- 降级结果（status=degraded）带剩余可用 evidence → 注入剩余并继续；
- 检索 query 仅由当前 user_input 构造（strip，不含历史正文）；
- Profile 策略启用知识检索但检索器未装配 → Run FAILED（fail-closed）；
- evidence 经 ContextRequest → PriorityContextAssembler（KNOWLEDGE source）
  按 AssemblyBudget 预算进入模型输入；预算不足时丢弃且如实记录；
- Agent Profile 工具白名单只收紧不放宽；非 AgentProfilePolicy 形态
  fail-closed；``HarnessDependencies.describe`` 暴露 profile_policy 键。

全部使用内存实现与确定性 fake，不触碰真实外部服务。
"""

from __future__ import annotations

import pytest

from Agent.core.contracts import (
    ContextSource,
    ErrorCode,
    HarnessDependencies,
    InMemoryRuntimeEventStore,
    RunStatus,
    for_testing,
    new_thread_id,
)
from Agent.knowledge import (
    EvidenceStatus,
    HashingEmbeddingProvider,
    InMemoryVectorIndex,
    KnowledgeChunk,
    KnowledgeEvidence,
    RetrievalMode,
    RetrievalRequest,
    RetrievalResult,
)
from Agent.runtime import (
    AgentProfilePolicy,
    HarnessRuntimeError,
    InMemoryHeritageHarness,
    ModelResponse,
    StartRunCommand,
    StaticToolCatalog,
    build_context_request,
    resolve_allowed_tools,
    retrieve_run_knowledge,
)
from Agent.runtime.context_binding import _KNOWLEDGE_FAILURE_MESSAGE
from Agent.runtime.profile import (
    DEFAULT_WORKBENCH_PROFILE_ID,
    HERITAGE_QA_PROFILE_ID,
    default_workbench_policy,
    heritage_qa_policy,
)
from Agent.threads import InMemoryTranscriptRepository, MessageRole

from _runtime_fakes import FakeModel, make_descriptor
from test_context_capability_binding import (
    _append_history,
    _seed_thread,
    _wait_terminal,
    _wired_harness,
)

pytestmark = pytest.mark.asyncio

_KNOWLEDGE_CODE = ErrorCode.KNOWLEDGE_DEGRADED.value


def _chunk(chunk_id, content, *, scope="public", heritage_id=None):
    metadata = {"scope": scope, "title": "皮影戏"}
    if heritage_id is not None:
        metadata["heritage_id"] = heritage_id
    return KnowledgeChunk(
        chunk_id=chunk_id, doc_id="d1", chunk_index=0,
        content=content, metadata=metadata,
    )


class RecordingRetriever:
    """确定性检索替身：hashing 嵌入 + 内存向量索引，记录收到的请求。

    ``fail_backends`` 非空时返回 degraded 状态 + 剩余可用 evidence（三态
    降级路径）；否则查询内存索引并只放行 scope=public 的 chunk。
    """

    def __init__(self, chunks=(), fail_backends=()):
        self._embedding = HashingEmbeddingProvider()
        self._index = InMemoryVectorIndex()
        self._chunks = list(chunks)
        self._vectors = [
            self._embedding._embed_one(chunk.content) for chunk in self._chunks
        ]
        self._fail_backends = tuple(fail_backends)
        self.received_requests: list[RetrievalRequest] = []
        self.call_count = 0

    async def seed(self) -> None:
        if self._chunks:
            await self._index.add(self._chunks, self._vectors)

    async def retrieve(self, request: RetrievalRequest) -> RetrievalResult:
        self.received_requests.append(request)
        self.call_count += 1
        if self._fail_backends:
            return RetrievalResult(
                evidence=(
                    KnowledgeEvidence(
                        source_type="vector",
                        heritage_id="h-remaining",
                        content="剩余可用证据内容",
                        provenance={"chunk_id": "c-remaining"},
                        score=0.5,
                        status=EvidenceStatus.DEGRADED,
                    ),
                ),
                status=EvidenceStatus.DEGRADED,
                degraded_backends=self._fail_backends,
                requested_mode=request.mode,
            )
        query = request.query.strip()
        if not query:
            return RetrievalResult(evidence=(), requested_mode=request.mode)
        vector = await self._embedding.embed_query(query)
        hits = await self._index.query(vector, top_k=max(1, request.top_k))
        evidence = tuple(
            KnowledgeEvidence(
                source_type="vector",
                heritage_id=hit.chunk.metadata.get("heritage_id"),
                content=hit.chunk.content,
                provenance={
                    "chunk_id": hit.chunk.chunk_id,
                    "doc_id": hit.chunk.doc_id,
                },
                score=hit.score,
            )
            for hit in hits
            if hit.chunk.metadata.get("scope") == "public"
        )
        return RetrievalResult(evidence=evidence, requested_mode=request.mode)


def _knowledge_section(context):
    """从 ContextOutput.sections 中取 KNOWLEDGE 段（无则返回空串）。"""
    for section in context.sections:
        if section["source"] == ContextSource.KNOWLEDGE:
            return section["text"]
    return ""


# ── 三态：retrieve_run_knowledge 单元 ───────────────────────────────────


class TestRetrieveRunKnowledgeThreeStates:
    async def test_state1_no_retriever_returns_empty(self):
        result = await retrieve_run_knowledge(
            knowledge_retrieval=None, profile_policy=None,
            user_input="皮影戏是什么", thread_id="t", actor_user_id="u1",
        )
        assert result == ()

    async def test_state1_blank_input_skips_retrieval(self):
        retriever = RecordingRetriever(
            chunks=[_chunk("c-1", "皮影戏是国家级非物质文化遗产")]
        )
        await retriever.seed()
        result = await retrieve_run_knowledge(
            knowledge_retrieval=retriever, profile_policy=None,
            user_input="   \t ", thread_id="t", actor_user_id="u1",
        )
        assert result == ()
        assert retriever.call_count == 0  # 空输入不调用检索

    async def test_state2_retriever_exception_fail_closed(self):
        class Boom:
            async def retrieve(self, request):
                raise RuntimeError("vector backend down; /secret/path")

        with pytest.raises(HarnessRuntimeError) as exc_info:
            await retrieve_run_knowledge(
                knowledge_retrieval=Boom(), profile_policy=None,
                user_input="皮影戏", thread_id="t", actor_user_id="u1",
            )
        assert exc_info.value.error.code.value == _KNOWLEDGE_CODE
        assert exc_info.value.error.message == _KNOWLEDGE_FAILURE_MESSAGE
        assert "secret" not in exc_info.value.error.message

    async def test_state2_foreign_harness_error_normalized(self):
        """检索器抛出非 KNOWLEDGE_DEGRADED 的 HarnessRuntimeError（异常
        实现/依赖层混入）→ 同样归一化为 KNOWLEDGE_DEGRADED 固定文案，
        不透传错误语义混乱的 code 与非固定 message。"""
        class Foreign:
            async def retrieve(self, request):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.TOOL_ERROR,
                    message="tool exploded; /internal/secret",
                )

        with pytest.raises(HarnessRuntimeError) as exc_info:
            await retrieve_run_knowledge(
                knowledge_retrieval=Foreign(), profile_policy=None,
                user_input="皮影戏", thread_id="t", actor_user_id="u1",
            )
        assert exc_info.value.error.code.value == _KNOWLEDGE_CODE
        assert exc_info.value.error.message == _KNOWLEDGE_FAILURE_MESSAGE
        assert "secret" not in exc_info.value.error.message

    async def test_state2_knowledge_error_idempotent_passthrough(self):
        """检索器自身抛 KNOWLEDGE_DEGRADED → 幂等透传（不二次包装）。"""
        original = HarnessRuntimeError.from_error(
            code=ErrorCode.KNOWLEDGE_DEGRADED,
            message=_KNOWLEDGE_FAILURE_MESSAGE,
        )

        class Degraded:
            async def retrieve(self, request):
                raise original

        with pytest.raises(HarnessRuntimeError) as exc_info:
            await retrieve_run_knowledge(
                knowledge_retrieval=Degraded(), profile_policy=None,
                user_input="皮影戏", thread_id="t", actor_user_id="u1",
            )
        assert exc_info.value is original

    async def test_state2_non_result_return_fail_closed(self):
        class Weird:
            async def retrieve(self, request):
                return ["not-a-result"]

        with pytest.raises(HarnessRuntimeError) as exc_info:
            await retrieve_run_knowledge(
                knowledge_retrieval=Weird(), profile_policy=None,
                user_input="皮影戏", thread_id="t", actor_user_id="u1",
            )
        assert exc_info.value.code == _KNOWLEDGE_CODE

    async def test_state2_illegal_evidence_items_fail_closed(self):
        real = KnowledgeEvidence(
            source_type="vector", content="c", provenance={}, score=0.5
        )

        async def _assert_rejects(evidence):
            bad = RetrievalResult(
                evidence=evidence, requested_mode=RetrievalMode.VECTOR
            )

            class Fixed:
                async def retrieve(self, request):
                    return bad

            with pytest.raises(HarnessRuntimeError) as exc_info:
                await retrieve_run_knowledge(
                    knowledge_retrieval=Fixed(), profile_policy=None,
                    user_input="皮影戏", thread_id="t", actor_user_id="u1",
                )
            assert exc_info.value.code == _KNOWLEDGE_CODE

        await _assert_rejects(["not-evidence"])  # 非 KnowledgeEvidence
        await _assert_rejects([real.model_copy(update={"heritage_id": ""})])
        await _assert_rejects([  # 分数错序（约定降序）
            real.model_copy(update={"score": 0.1}),
            real.model_copy(update={"score": 0.9}),
        ])
        high = real.model_copy(update={"score": 0.9})
        await _assert_rejects([high, high])  # 重复项

    async def test_state3_zero_hits_continue(self):
        retriever = RecordingRetriever(
            chunks=[_chunk("c-1", "皮影戏是国家级非物质文化遗产")]
        )
        await retriever.seed()
        # 查询词与语料无公共字符 bigram → 零命中（确定性）。
        result = await retrieve_run_knowledge(
            knowledge_retrieval=retriever, profile_policy=None,
            user_input="玄武岩火山地貌成因", thread_id="t", actor_user_id="u1",
        )
        assert result == ()

    async def test_state3_scope_filtered_to_empty_continues(self):
        retriever = RecordingRetriever(
            chunks=[_chunk("c-int", "皮影戏内部资料", scope="internal")]
        )
        await retriever.seed()
        result = await retrieve_run_knowledge(
            knowledge_retrieval=retriever, profile_policy=None,
            user_input="皮影戏内部资料", thread_id="t", actor_user_id="u1",
        )
        assert result == ()  # 唯一命中的 chunk scope 未授权 → 诚实空

    async def test_hits_returned_with_provenance(self):
        retriever = RecordingRetriever(
            chunks=[_chunk("c-1", "皮影戏是国家级非物质文化遗产", heritage_id="h-1")]
        )
        await retriever.seed()
        result = await retrieve_run_knowledge(
            knowledge_retrieval=retriever, profile_policy=None,
            user_input="皮影戏", thread_id="t", actor_user_id="u1",
        )
        assert len(result) == 1
        assert result[0].heritage_id == "h-1"
        assert result[0].content == "皮影戏是国家级非物质文化遗产"
        assert result[0].provenance["chunk_id"] == "c-1"

    async def test_query_built_only_from_user_input(self):
        retriever = RecordingRetriever(
            chunks=[_chunk("c-1", "皮影戏是国家级非物质文化遗产")]
        )
        await retriever.seed()
        await retrieve_run_knowledge(
            knowledge_retrieval=retriever, profile_policy=None,
            user_input="  皮影戏  ", thread_id="tid-x", actor_user_id="u-9",
        )
        assert len(retriever.received_requests) == 1
        request = retriever.received_requests[0]
        assert request.query == "皮影戏"  # strip，不含历史/其他来源
        assert request.mode == RetrievalMode.VECTOR
        assert request.thread_id == "tid-x"
        assert request.user_id == "u-9"

    async def test_degraded_with_remaining_evidence_injected(self):
        retriever = RecordingRetriever(fail_backends=("graph",))
        result = await retrieve_run_knowledge(
            knowledge_retrieval=retriever, profile_policy=None,
            user_input="皮影戏", thread_id="t", actor_user_id="u1",
        )
        assert len(result) == 1
        assert result[0].status == EvidenceStatus.DEGRADED


# ── Profile 策略与知识检索的交叉 ────────────────────────────────────────


class TestPolicyKnowledgeGate:
    async def test_policy_enabled_without_retriever_fails_closed(self):
        with pytest.raises(HarnessRuntimeError) as exc_info:
            await retrieve_run_knowledge(
                knowledge_retrieval=None, profile_policy=heritage_qa_policy(),
                user_input="皮影戏", thread_id="t", actor_user_id="u1",
            )
        assert exc_info.value.code == _KNOWLEDGE_CODE

    async def test_policy_disabled_without_retriever_continues(self):
        result = await retrieve_run_knowledge(
            knowledge_retrieval=None,
            profile_policy=default_workbench_policy(),
            user_input="皮影戏", thread_id="t", actor_user_id="u1",
        )
        assert result == ()

    async def test_policy_disabled_with_retriever_skips_retrieval(self):
        """P4 修正：策略显式关闭时即使检索器在位也跳过装配期检索。

        真机缺陷：检索器在位即无条件检索，default 工作台（策略 False）对
        任意消息（含规划闲聊）都投影弱相关 sources；ask_user 恢复还以答案
        为 query 再查一次。知识问答的来源由检索工具路径投影。
        """
        retriever = RecordingRetriever(
            chunks=[_chunk("c-1", "皮影戏是国家级非物质文化遗产")]
        )
        await retriever.seed()
        result = await retrieve_run_knowledge(
            knowledge_retrieval=retriever,
            profile_policy=default_workbench_policy(),
            user_input="皮影戏", thread_id="t", actor_user_id="u1",
        )
        assert result == ()
        assert retriever.call_count == 0  # 策略关闭不调用检索

    async def test_non_policy_shape_rejected(self):
        with pytest.raises(HarnessRuntimeError):
            await retrieve_run_knowledge(
                knowledge_retrieval=None,
                profile_policy={"profile_id": "fake"},  # 非法形态
                user_input="x", thread_id="t", actor_user_id="u1",
            )


# ── Harness e2e（内存路径） ─────────────────────────────────────────────


class TestHarnessKnowledgeE2E:
    async def test_evidence_reaches_model_context(self):
        retriever = RecordingRetriever(
            chunks=[_chunk("c-1", "皮影戏起源于汉代，兴于唐宋", heritage_id="h-1")]
        )
        await retriever.seed()
        captured = []

        def on_step(request):
            captured.append(request)

        model = FakeModel(
            [ModelResponse(content="皮影戏起源于汉代。", done=True)],
            on_step=on_step,
        )
        harness, thread_repo, *_ = _wired_harness(
            model=model, deps_overrides={"knowledge_retrieval": retriever}
        )
        tid = _seed_thread(thread_repo)
        handle = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="皮影戏起源", actor_user_id="u1"))
        snapshot = await _wait_terminal(harness, handle.run_id)
        assert snapshot.status == RunStatus.COMPLETED
        assert len(captured) == 1
        context = captured[0].context
        assert "皮影戏起源于汉代，兴于唐宋" in _knowledge_section(context)
        knowledge = next(
            s for s in context.sections
            if s["source"] == ContextSource.KNOWLEDGE
        )
        assert knowledge["provenance"] == {"evidence": ("h-1",)}

    async def test_retriever_exception_fails_run_without_partial_writes(self):
        class Boom:
            async def retrieve(self, request):
                raise RuntimeError("backend down")

        harness, thread_repo, transcript_repo, *_ = _wired_harness(
            deps_overrides={"knowledge_retrieval": Boom()}
        )
        tid = _seed_thread(thread_repo)
        handle = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="皮影戏", actor_user_id="u1"))
        snapshot = await _wait_terminal(harness, handle.run_id)
        assert snapshot.status == RunStatus.FAILED
        assert snapshot.error_code.value == _KNOWLEDGE_CODE
        assert snapshot.error_message == _KNOWLEDGE_FAILURE_MESSAGE
        # 无部分写入：没有 assistant 回复写入 Transcript。
        assert all(
            m.role is not MessageRole.ASSISTANT
            for m in transcript_repo.list_messages(tid)
        )

    async def test_zero_hits_run_completes_with_empty_knowledge(self):
        retriever = RecordingRetriever(
            chunks=[_chunk("c-1", "皮影戏是国家级非物质文化遗产")]
        )
        await retriever.seed()
        captured = []

        def on_step(request):
            captured.append(request)

        model = FakeModel(
            [ModelResponse(content="没有找到相关资料。", done=True)],
            on_step=on_step,
        )
        harness, thread_repo, *_ = _wired_harness(
            model=model, deps_overrides={"knowledge_retrieval": retriever}
        )
        tid = _seed_thread(thread_repo)
        handle = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="玄武岩火山地貌成因", actor_user_id="u1"))
        snapshot = await _wait_terminal(harness, handle.run_id)
        assert snapshot.status == RunStatus.COMPLETED
        assert _knowledge_section(captured[0].context) == ""

    async def test_tiny_spend_budget_does_not_change_input_allocation(self):
        retriever = RecordingRetriever(
            chunks=[_chunk("c-1", "皮影戏起源于汉代，兴于唐宋", heritage_id="h-1")]
        )
        await retriever.seed()
        captured = []
        tiny_limits = for_testing().model_copy(update={"model_token_budget": 8})

        def on_step(request):
            captured.append(request)

        model = FakeModel(
            [ModelResponse(content="回答。", done=True)], on_step=on_step,
        )
        harness, thread_repo, *_ = _wired_harness(
            model=model,
            deps_overrides={
                "knowledge_retrieval": retriever,
                "limits": tiny_limits,
            },
        )
        tid = _seed_thread(thread_repo)
        handle = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="皮影戏起源", actor_user_id="u1"))
        snapshot = await _wait_terminal(harness, handle.run_id)
        assert snapshot.status == RunStatus.COMPLETED
        context = captured[0].context
        # Run 累计费用并不是输入层配额，不能以小费用额度静默丢掉证据。
        # 真正的输入容量裁剪由 ContextAssembler 的 AssemblyBudget 单独验证。
        assert _knowledge_section(context) == "皮影戏起源于汉代，兴于唐宋"
        assert ContextSource.KNOWLEDGE.value not in context.dropped_sources

    async def test_policy_enabled_without_retriever_fails_run(self):
        harness, thread_repo, *_ = _wired_harness(
            deps_overrides={"profile_policy": heritage_qa_policy()}
        )
        tid = _seed_thread(thread_repo)
        handle = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="皮影戏", actor_user_id="u1"))
        snapshot = await _wait_terminal(harness, handle.run_id)
        assert snapshot.status == RunStatus.FAILED
        assert snapshot.error_code.value == _KNOWLEDGE_CODE


# ── Profile 白名单（resolve_allowed_tools） ─────────────────────────────


def _descriptor(name, *, risk="low"):
    d = make_descriptor(name)
    return d.model_copy(update={"risk_level": risk})


class TestProfileToolWhitelist:
    def _catalog(self, *names):
        return StaticToolCatalog([_descriptor(n) for n in names])

    def test_whitelist_narrows_never_widens(self):
        catalog = self._catalog("tool-a", "tool-b", "tool-c")
        policy = AgentProfilePolicy(
            profile_id="p", permitted_tool_names=frozenset({"tool-b", "ghost"})
        )
        allowed = resolve_allowed_tools(
            tool_catalog=catalog, permission_provider=None,
            actor_user_id="u1", profile_policy=policy,
        )
        assert allowed == ("tool-b",)  # 目录外名字不会因白名单凭空出现

    def test_whitelist_none_keeps_default(self):
        catalog = self._catalog("tool-a", "tool-b")
        policy = AgentProfilePolicy(profile_id="p", permitted_tool_names=None)
        allowed = resolve_allowed_tools(
            tool_catalog=catalog, permission_provider=None,
            actor_user_id="u1", profile_policy=policy,
        )
        assert allowed == ("tool-a", "tool-b")

    def test_empty_whitelist_means_no_tools(self):
        catalog = self._catalog("tool-a")
        allowed = resolve_allowed_tools(
            tool_catalog=catalog, permission_provider=None,
            actor_user_id="u1", profile_policy=heritage_qa_policy(),
        )
        assert allowed == ()

    def test_high_risk_still_excluded_under_permissive_whitelist(self):
        catalog = StaticToolCatalog(
            [_descriptor("tool-a"), _descriptor("tool-hi", risk="high")]
        )
        policy = AgentProfilePolicy(
            profile_id="p", permitted_tool_names=frozenset({"tool-a", "tool-hi"})
        )
        allowed = resolve_allowed_tools(
            tool_catalog=catalog, permission_provider=None,
            actor_user_id="u1", profile_policy=policy,
        )
        assert allowed == ("tool-a",)  # 白名单不放宽既有 risk 过滤

    def test_non_policy_shape_rejected(self):
        with pytest.raises(HarnessRuntimeError):
            resolve_allowed_tools(
                tool_catalog=self._catalog("tool-a"), permission_provider=None,
                actor_user_id="u1", profile_policy="not-a-policy",
            )


class TestProfileModelsAndDeps:
    def test_policy_frozen_and_normalized(self):
        policy = AgentProfilePolicy(
            profile_id="p", permitted_tool_names=["a", "a", "b"]
        )
        assert policy.permitted_tool_names == frozenset({"a", "b"})
        with pytest.raises(Exception):
            policy.profile_id = "x"  # type: ignore[misc]
        with pytest.raises(ValueError):
            AgentProfilePolicy(profile_id="  ")

    def test_builtin_policies(self):
        workbench = default_workbench_policy()
        assert workbench.profile_id == DEFAULT_WORKBENCH_PROFILE_ID
        assert workbench.permitted_tool_names is None
        assert workbench.knowledge_retrieval_enabled is False
        qa = heritage_qa_policy()
        assert qa.profile_id == HERITAGE_QA_PROFILE_ID
        assert qa.permitted_tool_names == frozenset()
        assert qa.knowledge_retrieval_enabled is True

    def test_deps_profile_policy_describe(self):
        deps = HarnessDependencies(limits=for_testing())
        assert deps.describe()["profile_policy"] is False
        deps = HarnessDependencies(
            limits=for_testing(), profile_policy=heritage_qa_policy()
        )
        assert deps.describe()["profile_policy"] is True
        assert deps.require("profile_policy") is not None


# ── build_context_request knowledge_evidence 透传 ──────────────────────


class TestBuildContextRequestKnowledgeEvidence:
    def _request(self, **kwargs):
        repo = InMemoryTranscriptRepository()
        tid = new_thread_id()
        _append_history(repo, tid, "历史正文")
        return build_context_request(
            thread_id=tid, actor_user_id="u1", user_input="当前输入",
            transcript_repo=repo, plan_repo=None, limits=for_testing(),
            **kwargs,
        )

    def test_valid_evidence_passed_through(self):
        ev = KnowledgeEvidence(
            source_type="vector", heritage_id="h-1", content="皮影戏",
            provenance={"chunk_id": "c-1"}, score=0.9,
        )
        request = self._request(knowledge_evidence=[ev])
        assert list(request.knowledge_evidence) == [ev]

    def test_illegal_evidence_object_rejected(self):
        with pytest.raises(HarnessRuntimeError) as exc_info:
            self._request(knowledge_evidence=[{"content": "fake"}])
        assert exc_info.value.code == ErrorCode.VALIDATION_ERROR.value
