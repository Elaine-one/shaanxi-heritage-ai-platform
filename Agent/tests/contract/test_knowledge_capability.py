# -*- coding: utf-8 -*-
"""Knowledge / Skill / Personalization / Observability 契约测试（§7.2-7.3 / D-17/D-20/D-21）。

覆盖：evidence 字段与 provenance、空检索/失败/降级语义、skill discovery
稳定排序与不可变 descriptor、user memory provenance、observability noop。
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
from Agent.prompts.skills_v1 import BuiltinSkill, InMemorySkillLoader, SkillLoader
from Agent.core.contracts import RuntimeEvent, EventType


class TestKnowledgeEvidence:
    """证据字段与 provenance（§7.3 / D-21）。"""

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
    """空检索 / 降级 / 模式过滤。"""

    def _corpus(self):
        return [
            KnowledgeEvidence(source_type="vector", heritage_id="h1",
                              content="皮影戏是陕西非遗", score=0.9),
            KnowledgeEvidence(source_type="graph", heritage_id="h2",
                              content="秦腔起源于陕西", score=0.8),
        ]

    def test_hybrid_returns_both_and_fresh(self):
        kr = InMemoryKnowledgeRetrieval(self._corpus())
        result = asyncio.run(kr.retrieve(RetrievalRequest(query="陕西")))
        assert {e.heritage_id for e in result.evidence} == {"h1", "h2"}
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
        """单 backend 失败必须 degraded，不得伪装完整 hybrid 成功（§7.3）。"""
        kr = InMemoryKnowledgeRetrieval(
            self._corpus(), fail_backends={"vector"},
        )
        result = asyncio.run(kr.retrieve(RetrievalRequest(query="")))
        assert result.status is EvidenceStatus.DEGRADED
        assert result.degraded_backends == ("vector",)
        # 仍保留可用 graph evidence
        assert {e.source_type for e in result.evidence} == {"graph"}

    def test_vector_only_mode_filters_graph(self):
        kr = InMemoryKnowledgeRetrieval(self._corpus())
        result = asyncio.run(kr.retrieve(
            RetrievalRequest(query="", mode=RetrievalMode.VECTOR),
        ))
        assert all(e.source_type == "vector" for e in result.evidence)


class TestSkillDiscovery:
    """Skill discovery：稳定排序、不可变 descriptor、最小 active set。"""

    def test_default_manifest_four_skills(self):
        loader = InMemorySkillLoader()
        names = [s.name for s in loader.list_skills()]
        assert names == sorted(names)
        assert {"travel-planning", "plan-revision",
                "heritage-knowledge", "export-preview"} == set(names)

    def test_select_minimal_active_set(self):
        loader = InMemorySkillLoader()
        sel = loader.select("帮我规划一条旅游路线")
        assert "travel-planning" in sel.active
        assert sel.active == tuple(sorted(sel.active))  # 稳定排序（冻结为 tuple）
        assert "export-preview" not in sel.active  # 不相关 skill 不激活

    def test_inactive_skill_instruction_not_loadable_by_default(self):
        loader = InMemorySkillLoader()
        # 未激活时 select 不返回其指令；仅 load(name) 可按需获取（渐进披露）
        sel = loader.select("今天天气如何")
        assert sel.active == ()

    def test_skill_descriptor_immutable(self):
        skill = BuiltinSkill(name="travel-planning", version="1.0.0",
                             applicability="规划", instruction="指令")
        with pytest.raises(ValidationError):
            skill.name = "other"

    def test_skill_protocol_conformance(self):
        assert isinstance(InMemorySkillLoader(), SkillLoader)


class TestUserMemoryProvenance:
    """UserMemoryFact 必须携带 provenance（D-17）。"""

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
