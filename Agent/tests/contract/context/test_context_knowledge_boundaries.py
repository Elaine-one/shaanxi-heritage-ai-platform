# -*- coding: utf-8 -*-
"""上下文与知识边界回归测试：

1. MappingProxyType 外部底层字典修改不泄漏（freeze 必须复制内容而非保留 proxy）；
2. 完整 Transcript 正文伪装为引用必须被拒绝（MessageReference/SummaryReference 收窄）；
3. Context 公共导出面完整。
"""

from types import MappingProxyType

import pytest
from pydantic import ValidationError

from Agent.core.contracts import (
    AssemblyBudget,
    ContextAssembler,
    ContextOutput,
    ContextRequest,
    ContextSource,
    HarnessDependencies,
    MessageReference,
    SummaryReference,
    for_testing,
    new_artifact_id,
    new_plan_id,
    new_run_id,
    new_thread_id,
)
from Agent.core.contracts.immutable import freeze_immutable_value
from Agent.context.v1_context import PriorityContextAssembler
from Agent.knowledge import KnowledgeEvidence

from Agent.tests.contract._runtime_fakes import SeededTranscriptContext


def _msg_id(suffix: str = "u") -> str:
    return f"msg-{new_run_id()}-{suffix}"


class TestMappingProxyExternalLeak:
    """MappingProxyType 输入必须复制内容，外部底层 dict 修改不得泄漏。"""

    def test_harness_dependencies_extras_mappingproxy(self):
        source = {"nested": {"x": 1}}
        deps = HarnessDependencies(
            limits=for_testing(),
            extras=MappingProxyType(source),
        )
        source["nested"]["x"] = 2          # 外部修改底层 dict
        assert deps.extras["nested"]["x"] == 1, "MappingProxyType 外部修改泄漏"
        with pytest.raises(TypeError):
            deps.extras["nested"]["x"] = 3

    def test_freeze_mappingproxy_copies_content(self):
        source = {"a": {"b": [1, 2]}}
        frozen = freeze_immutable_value(MappingProxyType(source))
        source["a"]["b"].append(3)         # 外部修改底层 list
        assert frozen["a"]["b"] == (1, 2), "嵌套内容外部修改泄漏"

    def test_freeze_already_frozen_is_value_semantic(self):
        source = {"x": 1}
        once = freeze_immutable_value(MappingProxyType(source))
        source["x"] = 99                   # 修改原始 dict
        twice = freeze_immutable_value(once)
        assert twice["x"] == 1, "已冻结值再次冻结后内容错误"

    def test_knowledge_evidence_provenance_mappingproxy(self):
        prov_source = {"meta": {"seq": 1}}
        ev = KnowledgeEvidence(
            source_type="vector", content="x", score=0.5,
            provenance=MappingProxyType(prov_source),
        )
        prov_source["meta"]["seq"] = 2
        assert ev.provenance["meta"]["seq"] == 1, "provenance MappingProxyType 泄漏"
        # JSON roundtrip 仍可用
        dumped = ev.model_dump(mode="json")
        assert dumped["provenance"]["meta"]["seq"] == 1


class TestTranscriptPayloadRejected:
    """完整 Transcript 正文伪装为引用必须被拒绝。"""

    PAYLOAD = "用户：这是完整历史正文；助手：这是完整历史回复。"

    def _budget(self):
        return AssemblyBudget(total_tokens=10000, per_source_tokens={})

    def test_payload_as_message_ref_rejected(self):
        with pytest.raises(ValidationError):
            ContextRequest(
                thread_id=new_thread_id(), user_input="x",
                recent_window_refs=[self.PAYLOAD], budget=self._budget(),
            )

    def test_payload_as_summary_reference_rejected(self):
        with pytest.raises(ValidationError):
            SummaryReference(
                thread_id=new_thread_id(), from_sequence=1, to_sequence=2,
                summary_id=self.PAYLOAD,
            )

    def test_arbitrary_text_ref_rejected(self):
        with pytest.raises(ValidationError):
            MessageReference(thread_id=new_thread_id(), message_id="任意自然语言段落")

    def test_non_canonical_message_ref_thread_rejected(self):
        with pytest.raises(ValidationError):
            MessageReference(thread_id="not-a-thread", message_id=_msg_id("1"))

    def test_non_canonical_plan_id_rejected(self):
        with pytest.raises(ValidationError):
            ContextRequest(
                thread_id=new_thread_id(), user_input="x",
                plan_id="plan-x", budget=self._budget(),
            )


class TestCanonicalReferencesWork:
    """合法 canonical 引用可组装；同 Thread 授权窗口
 正文经 resolver 进入模型输入，伪造引用仍被契约拒绝。"""

    def _budget(self):
        return AssemblyBudget(total_tokens=10000, per_source_tokens={})

    def test_legit_refs_assemble_reference_only(self):
        """合法引用通过装配校验；正文不进初装配输出。"""
        seeded = SeededTranscriptContext(thread_id=new_thread_id())
        ref = seeded.append("user", "第一轮历史正文")
        sref = SummaryReference(
            thread_id=seeded.thread_id, from_sequence=1, to_sequence=20,
            summary_id=new_artifact_id(),
        )
        req = ContextRequest(
            thread_id=seeded.thread_id, user_input="你好",
            actor_user_id=seeded.actor_user_id,
            recent_window_refs=[ref],
            summary_reference=sref,
            plan_id=new_plan_id(),
            budget=self._budget(),
        )
        out = PriorityContextAssembler(
            system_instruction="sys", transcript_resolver=seeded.resolver(),
        ).assemble(req)
        assert "第一轮历史正文" not in out.ordered_text
        assert ref.message_id not in out.ordered_text
        # JSON roundtrip 仍通过校验（refs 是 ContextRequest 的持久形态）
        dumped = req.model_dump(mode="json")
        rebuilt = ContextRequest.model_validate(dumped)
        assert rebuilt.thread_id == req.thread_id
        assert [r.message_id for r in rebuilt.recent_window_refs] == [ref.message_id]


class TestThreadOwnerIsolation:
    """跨 Thread 引用必须被拒绝（Transcript 隔离与 Context 所有者边界）。"""

    def _budget(self):
        return AssemblyBudget(total_tokens=10000, per_source_tokens={})

    def test_noncanonical_context_thread_rejected(self):
        with pytest.raises(ValidationError):
            ContextRequest(
                thread_id="noncanonical-thread", user_input="x", budget=self._budget(),
            )

    def test_cross_thread_message_rejected(self):
        tid_a, tid_b = new_thread_id(), new_thread_id()
        m_b = MessageReference(thread_id=tid_b, message_id=_msg_id("1"))
        with pytest.raises(ValidationError, match="不一致"):
            ContextRequest(
                thread_id=tid_a, user_input="x",
                recent_window_refs=[m_b], budget=self._budget(),
            )

    def test_cross_thread_summary_rejected(self):
        tid_a, tid_b = new_thread_id(), new_thread_id()
        sref_b = SummaryReference(
            thread_id=tid_b, from_sequence=1, to_sequence=20,
            summary_id=new_artifact_id(),
        )
        with pytest.raises(ValidationError, match="不一致"):
            ContextRequest(
                thread_id=tid_a, user_input="x",
                summary_reference=sref_b, budget=self._budget(),
            )

    def test_same_thread_multiple_refs_accepted(self):
        seeded = SeededTranscriptContext(thread_id=new_thread_id())
        m1 = seeded.append("user", "第一句授权正文")
        m2 = seeded.append("assistant", "第二句授权正文")
        sref = SummaryReference(
            thread_id=seeded.thread_id, from_sequence=1, to_sequence=20,
            summary_id=new_artifact_id(),
        )
        req = ContextRequest(
            thread_id=seeded.thread_id, user_input="你好",
            actor_user_id=seeded.actor_user_id,
            recent_window_refs=[m1, m2], summary_reference=sref,
            budget=self._budget(),
        )
        out = PriorityContextAssembler(
            system_instruction="sys", transcript_resolver=seeded.resolver(),
        ).assemble(req)
        # 同 Thread 多引用通过 owner 校验；正文引用声明不进入初装配输出
        assert "第一句授权正文" not in out.ordered_text
        assert "第二句授权正文" not in out.ordered_text


class TestContextPublicExports:
    """五个 Context 类型均可从 Agent.core.contracts 直接导入。"""

    def test_five_context_types_importable(self):
        from Agent.core.contracts import (  # noqa: F401
            AssemblyBudget as AB,
            ContextAssembler as CA,
            ContextOutput as CO,
            ContextRequest as CR,
            ContextSource as CS,
        )
        assert AB is not None and CA is not None and CO is not None
        assert CR is not None and CS is not None
