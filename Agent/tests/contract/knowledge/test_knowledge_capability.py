# -*- coding: utf-8 -*-
"""Knowledge / Skill / Personalization / Observability 契约测试。

覆盖：evidence 字段与 provenance、空检索/失败/降级语义、user memory
provenance、observability noop。技能发现与加载见 ``test_skills_wiring.py``
（技能为文件系统资产，选择权归模型）。
"""

import asyncio

import pytest
from pydantic import ValidationError

from Agent.knowledge import (
    EvidenceStatus,
    InMemoryKnowledgeRetrieval,
    KnowledgeEvidence,
    RetrievalMode,
    RetrievalRequest,
)
from Agent.observability import NoopObservability, Observability
from Agent.personalization import InMemoryUserMemory, UserMemory, UserMemoryFact
from Agent.core.contracts import RuntimeEvent, EventType


class TestKnowledgeEvidence:
    """证据字段与 provenance。"""

    def test_evidence_fields(self):
        ev = KnowledgeEvidence(
            source_type="vector", heritage_id="h1",
            content="皮影戏", score=0.9,
            provenance={"collection": "heritage_knowledge"},
        )
        assert ev.status is EvidenceStatus.FRESH
        assert ev.score == 0.9

    def test_evidence_immutable(self):
        ev = KnowledgeEvidence(source_type="graph", content="x", score=0.5)
        with pytest.raises(ValidationError):
            ev.score = 0.1

    def test_evidence_requires_content(self):
        with pytest.raises(ValidationError):
            KnowledgeEvidence(source_type="vector", content="", score=0.5)


class TestKnowledgeRetrievalSemantics:
    """空检索 / 降级 / VECTOR 单一模式（生产无多后端融合检索）。"""

    def _corpus(self):
        return [
            KnowledgeEvidence(source_type="vector", heritage_id="h1",
                              content="皮影戏是陕西非遗", score=0.9),
            KnowledgeEvidence(source_type="graph", heritage_id="h2",
                              content="秦腔起源于陕西", score=0.8),
        ]

    def test_default_mode_is_vector_and_only_vector_sources_retrieved(self):
        """协议默认模式 = VECTOR；替身与生产一致只返回 vector 来源。

        GRAPH/HYBRID 是未实现占位枚举（生产检索器拒绝），不存在
        "默认语料+图谱融合检索"。
        """
        assert RetrievalRequest().mode is RetrievalMode.VECTOR
        kr = InMemoryKnowledgeRetrieval(self._corpus())
        result = asyncio.run(kr.retrieve(RetrievalRequest(query="陕西")))
        assert result.requested_mode is RetrievalMode.VECTOR
        assert {e.heritage_id for e in result.evidence} == {"h1"}
        assert result.status is EvidenceStatus.FRESH

    def test_empty_query_returns_top_k(self):
        kr = InMemoryKnowledgeRetrieval(self._corpus())
        result = asyncio.run(kr.retrieve(RetrievalRequest(query="", top_k=1)))
        assert len(result.evidence) == 1
        assert result.evidence[0].heritage_id == "h1"  # 按 score 降序

    def test_empty_result(self):
        kr = InMemoryKnowledgeRetrieval([])
        result = asyncio.run(kr.retrieve(RetrievalRequest(query="无")))
        assert result.is_empty
        assert result.status is EvidenceStatus.FRESH

    def test_backend_failure_degraded_not_silent(self):
        """backend 失败必须显式 degraded 并列出失败 backend。

        生产检索器单后端故障 fail-closed（KNOWLEDGE_DEGRADED）；degraded
        字段是协议保留位，由替身构造场景防止契约漂移——即使故障后无剩余
        可用 evidence，也不得伪装成干净的空成功。
        """
        kr = InMemoryKnowledgeRetrieval(
            self._corpus(), fail_backends={"vector"},
        )
        result = asyncio.run(kr.retrieve(RetrievalRequest(query="")))
        assert result.status is EvidenceStatus.DEGRADED
        assert result.degraded_backends == ("vector",)
        assert result.is_empty


# 技能发现（原 TestSkillDiscovery）已随技能改为**文件系统资产**而迁往
# ``test_skills_wiring.py``：目录扫描、稳定排序、正文与资源按需加载、越界防护
# 都在那边守卫。旧用例测的是「按关键词选最小 active set」——该机制已删除
# （选择权归模型是规范做法），故不再保留。


class TestUserMemoryProvenance:
    """UserMemoryFact 必须携带 provenance。"""

    def test_fact_with_provenance(self):
        fact = UserMemoryFact(
            fact_id="f1", user_id="u1", content="偏好自驾",
            source_message_id="m1", source_thread_id="t1",
        )
        assert fact.has_provenance is True
        assert fact.confidence == 0.5
        assert fact.version == 1

    def test_fact_without_provenance_flagged(self):
        fact = UserMemoryFact(fact_id="f1", user_id="u1", content="x")
        assert fact.has_provenance is False

    def test_memory_put_get_roundtrip(self):
        mem = InMemoryUserMemory()
        asyncio.run(mem.put_fact(UserMemoryFact(
            fact_id="f1", user_id="u1", content="偏好自驾",
            source_message_id="m1", source_thread_id="t1",
        )))
        facts = asyncio.run(mem.get_facts("u1"))
        assert len(facts) == 1
        assert facts[0].content == "偏好自驾"

    def test_user_isolation(self):
        mem = InMemoryUserMemory()
        asyncio.run(mem.put_fact(UserMemoryFact(
            fact_id="f1", user_id="u1", content="a",
            source_message_id="m1", source_thread_id="t1",
        )))
        asyncio.run(mem.put_fact(UserMemoryFact(
            fact_id="f2", user_id="u2", content="b",
            source_message_id="m2", source_thread_id="t2",
        )))
        assert len(asyncio.run(mem.get_facts("u2"))) == 1

    def test_protocol_conformance(self):
        assert isinstance(InMemoryUserMemory(), UserMemory)


class TestObservability:
    """Observability 协议：默认 noop，不产生遥测副作用（Langfuse 未引入）。"""

    def test_noop_conforms_to_protocol(self):
        obs = NoopObservability()
        assert isinstance(obs, Observability)
        event = RuntimeEvent(
            run_id="r1", thread_id="t1", type=EventType.DONE,
        )
        obs.record_event(event)  # 不抛、不写遥测
        obs.record_run("r1", "t1", "completed")


class TestRagToolReadsRetrievalFromCanonicalDeps:
    """RAG 工具必须能从**真实**的 ``CanonicalComposition.deps`` 取到检索器。

 关键点：``search_heritage_knowledge`` 读
 ``composition.deps.knowledge_retrieval``，而 ``CanonicalComposition.deps``
 的类型是 ``CanonicalDeps``（**不是** ``HarnessDependencies``）——若
 ``CanonicalDeps`` 上没有对应字段，``getattr`` 会取到 None，
 **知识检索会返回 KNOWLEDGE_DEGRADED**。若替身把 ``.deps`` 造成
 ``HarnessDependencies`` 形状，会掩盖真实装配结构不匹配，
 故本测试必须用真实组装。

 本测试用**真实的 CanonicalDeps**（而非 SimpleNamespace）构造，
 字段被改名/移除即判红。
 """

    def _deps(self, retrieval):
        from types import SimpleNamespace
        from Agent.api_v1.deps import CanonicalDeps

        stub = SimpleNamespace()
        return CanonicalDeps(
            harness=stub, thread_repo=stub, transcript_repo=stub,
            plan_repo=stub, artifact_service=stub, identity_provider=stub,
            knowledge_retrieval=retrieval,
        )

    def _tool(self, retrieval):
        from Agent.tools.knowledge_tools import build_rag_read_tools
        composition = type("C", (), {})()
        composition.deps = self._deps(retrieval)
        return build_rag_read_tools(lambda: composition).tools[0]

    def test_canonical_deps_declares_the_field(self):
        """字段必须存在：工具按名读取它，缺字段即触发降级。"""
        deps = self._deps(None)
        assert hasattr(deps, "knowledge_retrieval"), (
            "CanonicalDeps 缺 knowledge_retrieval——RAG 工具会恒取到 None"
        )

    def test_tool_returns_evidence_when_retrieval_is_assembled(self):
        tool = self._tool(InMemoryKnowledgeRetrieval())
        result = asyncio.run(tool.func(
            "安塞腰鼓", actor_user_id="u1", thread_id="t1",
        ))
        assert "status" in result and "evidence" in result

    def test_tool_reports_degraded_when_retrieval_absent(self):
        """未装配 = 如实降级（不是伪造空结果，也不是崩溃）。"""
        from Agent.runtime import HarnessRuntimeError
        from Agent.core.contracts import ErrorCode

        tool = self._tool(None)
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(tool.func("安塞腰鼓", actor_user_id="u1", thread_id="t1"))
        assert exc.value.code is ErrorCode.KNOWLEDGE_DEGRADED

    def test_tool_reports_degraded_when_retriever_raises(self):
        """检索器运行中抛错 = 结构化 KNOWLEDGE_DEGRADED（原始异常不外泄）。"""
        from Agent.runtime import HarnessRuntimeError
        from Agent.core.contracts import ErrorCode

        class Boom:
            async def retrieve(self, request):
                raise RuntimeError("index connection lost; /internal/secret")

        tool = self._tool(Boom())
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(tool.func("安塞腰鼓", actor_user_id="u1", thread_id="t1"))
        assert exc.value.code is ErrorCode.KNOWLEDGE_DEGRADED
        assert "internal/secret" not in str(exc.value)
