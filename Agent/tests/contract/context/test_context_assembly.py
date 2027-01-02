# -*- coding: utf-8 -*-
"""Context Assembly 契约测试。

覆盖：来源 owner 边界与禁止字段、预算/确定性裁剪、provenance、优先级
组装、上下文不泄露敏感对象、引用收窄（MessageReference/SummaryReference）。
"""

import pytest
from pydantic import ValidationError

from Agent.core.contracts import (
    AssemblyBudget,
    ContextAssembler,
    ContextOutput,
    ContextRequest,
    ContextSource,
    SummaryReference,
    TranscriptResolutionError,
    new_artifact_id,
    new_plan_id,
    new_revision_id,
    new_thread_id,
)
from Agent.context.v1_context import PriorityContextAssembler
from Agent.personalization import UserMemoryFact

from Agent.tests.contract._runtime_fakes import SeededTranscriptContext


def _tid() -> str:
    return new_thread_id()


def _sref(tid: str, from_seq: int = 1, to_seq: int = 20) -> SummaryReference:
    return SummaryReference(
        thread_id=tid, from_sequence=from_seq,
        to_sequence=to_seq, summary_id=new_artifact_id(),
    )


class TestContextRequestForbidden:
    """ContextRequest 禁止字段：extra=forbid 拒绝敏感对象。"""

    @pytest.mark.parametrize(("actor", "source", "message"), [
        (None, "previous", "m1"), ("u2", "previous", "m1"),
        ("u1", None, "m1"), ("u1", "previous", None),
        ("u1", " ", "m1"), ("u1", "previous", " "),
    ])
    def test_rejects_memory_without_matching_owner_and_source(self, actor, source, message):
        fact = UserMemoryFact(
            fact_id="f1", user_id="u1", content="偏好摄影",
            source_thread_id=source, source_message_id=message,
        )
        with pytest.raises(ValidationError, match="memory_facts"):
            ContextRequest(thread_id=_tid(), actor_user_id=actor, memory_facts=[fact],
                           budget=AssemblyBudget(total_tokens=100, per_source_tokens={}))

    def test_forbidden_fields_rejected(self):
        budget = AssemblyBudget(total_tokens=100, per_source_tokens={})
        with pytest.raises(ValidationError):
            ContextRequest(
                thread_id=_tid(), user_input="x", budget=budget,
                http_request="request",   # 禁止
            )
        with pytest.raises(ValidationError):
            ContextRequest(
                thread_id=_tid(), user_input="x", budget=budget,
                service_client="client",  # 禁止
            )
        with pytest.raises(ValidationError):
            ContextRequest(
                thread_id=_tid(), user_input="x", budget=budget,
                retrieval_cache={},        # 禁止
            )

    def test_minimal_request_ok(self):
        budget = AssemblyBudget(total_tokens=100, per_source_tokens={})
        tid = _tid()
        req = ContextRequest(thread_id=tid, user_input="x", budget=budget)
        assert req.thread_id == tid


class TestContextOwnerBoundary:
    """各来源 owner：recent_window 只承载引用（正文不在初装配预渲染）。

    初装配不读取/渲染 Transcript 窗口，避免每 Run 多一次窗口读取；
    最终窗口正文由 ConversationContextModel 每步从
    Transcript owner 重建（owner/摘要一致性校验在该层，
    见 ``test_conversation_context.py``）。resolver 单元契约见
    ``test_transcript_resolver.py``。
    """

    def test_recent_window_stays_reference_only(self):
        budget = AssemblyBudget(total_tokens=500, per_source_tokens={})
        seeded = SeededTranscriptContext(thread_id=_tid())
        seeded.append("user", "第一轮用户输入")
        seeded.append("assistant", "第一轮助手回答")
        req = ContextRequest(
            thread_id=seeded.thread_id, user_input="hi",
            actor_user_id=seeded.actor_user_id,
            recent_window_refs=list(seeded.refs),
            summary_reference=_sref(seeded.thread_id),
            budget=budget,
        )
        resolver = seeded.resolver()
        out = PriorityContextAssembler(
            system_instruction="sys", transcript_resolver=resolver,
        ).assemble(req)
        # 初装配不读 Transcript、不产出窗口正文段
        assert not any(
            s["source"] == ContextSource.TRANSCRIPT_WINDOW.value
            for s in out.sections
        )
        assert all("第一轮" not in str(s.get("text") or "") for s in out.sections)

        class _Counting:
            calls = 0

            def resolve(self, *, thread_id, actor_user_id, references):
                self.calls += 1
                return []

        counting = _Counting()
        PriorityContextAssembler(
            system_instruction="sys", transcript_resolver=counting,
        ).assemble(req)
        assert counting.calls == 0  # 每 Run 额外的 transcript 读取消除

    def test_recovery_only_references(self):
        budget = AssemblyBudget(total_tokens=500, per_source_tokens={})
        tid = _tid()
        pid = new_plan_id()
        rid = new_revision_id()
        sref = _sref(tid)
        req = ContextRequest(
            thread_id=tid, user_input="x",
            plan_id=pid, revision_id=rid,
            summary_reference=sref, budget=budget,
        )
        seeded = SeededTranscriptContext(thread_id=tid)
        out = PriorityContextAssembler(
            system_instruction="sys", transcript_resolver=seeded.resolver(),
        ).assemble(req)
        rec = next(s for s in out.sections if s["source"] == ContextSource.RECOVERY.value)
        assert pid in rec["text"]
        assert rec["provenance"]["plan_id"] == pid
        # summary 只渲染 identity，不渲染正文
        assert sref.thread_id in rec["text"]
        assert "ref-1" not in rec["text"]


class TestBudgetAndTrimming:
    """预算/确定性裁剪与优先级降级。"""

    def test_deterministic_priority_order(self):
        budget = AssemblyBudget(total_tokens=100000, per_source_tokens={})
        req = ContextRequest(
            thread_id=_tid(), user_input="输入",
            skill_catalogue="- travel-planning：规划行程",
            plan_id=new_plan_id(), budget=budget,
        )
        seeded = SeededTranscriptContext(thread_id=req.thread_id)
        out = PriorityContextAssembler(
            system_instruction="系统指令", transcript_resolver=seeded.resolver(),
        ).assemble(req)
        order = [s["source"] for s in out.sections]
        # 优先级：system > user_input > skill 目录 > recovery
        assert order.index(ContextSource.SYSTEM_INSTRUCTION.value) < \
            order.index(ContextSource.USER_INPUT.value) < \
            order.index(ContextSource.SKILL_CATALOGUE.value) < \
            order.index(ContextSource.RECOVERY.value)

    def test_total_budget_drops_low_priority_sources(self):
        # 极小预算：只保留 system + user_input，低优先级被整体丢弃
        budget = AssemblyBudget(total_tokens=2, per_source_tokens={})
        seeded = SeededTranscriptContext(thread_id=_tid())
        ref = seeded.append("user", "窗口正文")
        req = ContextRequest(
            thread_id=seeded.thread_id, user_input="x",
            actor_user_id=seeded.actor_user_id,
            active_skill_refs=["travel-planning"],
            recent_window_refs=[ref],
            budget=budget,
        )
        out = PriorityContextAssembler(
            system_instruction="s", transcript_resolver=seeded.resolver(),
        ).assemble(req)
        assert out.total_tokens <= 2
        assert ContextSource.TRANSCRIPT_WINDOW.value in out.dropped_sources

    def test_per_source_cap_trims_but_keeps_source(self):
        budget = AssemblyBudget(
            total_tokens=100000,
            per_source_tokens={ContextSource.USER_MEMORY: 1},
        )
        req = ContextRequest(
            thread_id=_tid(), user_input="x", actor_user_id="u1",
            memory_facts=[
                UserMemoryFact(fact_id="f1", user_id="u1", content="很长的一段用户偏好内容" * 20,
                               source_thread_id="previous", source_interaction_id="ix"),
            ],
            budget=budget,
        )
        seeded = SeededTranscriptContext(thread_id=req.thread_id)
        out = PriorityContextAssembler(
            system_instruction="sys", transcript_resolver=seeded.resolver(),
        ).assemble(req)
        assert ContextSource.USER_MEMORY.value in out.trimmed_sources
        mem = next(s for s in out.sections if s["source"] == ContextSource.USER_MEMORY.value)
        assert mem["text"]  # 仍在（被截断），未整体丢弃

    def test_empty_input_skip_section(self):
        budget = AssemblyBudget(total_tokens=1000, per_source_tokens={})
        req = ContextRequest(
            thread_id=_tid(), user_input="",
            active_skill_refs=[], plan_id=None, budget=budget,
        )
        seeded = SeededTranscriptContext(thread_id=req.thread_id)
        out = PriorityContextAssembler(
            system_instruction="sys", transcript_resolver=seeded.resolver(),
        ).assemble(req)
        sources = [s["source"] for s in out.sections]
        assert ContextSource.USER_INPUT.value not in sources  # 空输入跳过
        assert ContextSource.SYSTEM_INSTRUCTION.value in sources


class TestOutputContract:
    """ContextOutput：有序、token 统计、不写第二真相源。"""

    def test_output_immutable_and_json_clean(self):
        budget = AssemblyBudget(total_tokens=1000, per_source_tokens={})
        tid = _tid()
        req = ContextRequest(thread_id=tid, user_input="x", budget=budget)
        seeded = SeededTranscriptContext(thread_id=tid)
        out = PriorityContextAssembler(
            system_instruction="sys", transcript_resolver=seeded.resolver(),
        ).assemble(req)
        dumped = out.model_dump(mode="json")
        assert dumped["thread_id"] == tid
        assert out.ordered_text  # 可拼接为 model input
        # frozen：不可修改
        with pytest.raises(ValidationError):
            out.total_tokens = 999

    def test_window_refs_are_audit_only_not_full_transcript(self):
        """初装配只保留引用声明；窗口外/内正文都不进入初装配输出——
        Context 不是第二 Transcript 真相源（正文投影归每步窗口重建）。"""
        budget = AssemblyBudget(total_tokens=100000, per_source_tokens={})
        seeded = SeededTranscriptContext(thread_id=_tid())
        r1 = seeded.append("user", "user说：窗口内第一句")
        r2 = seeded.append("assistant", "assistant说：窗口内第二句")
        seeded.append("user", "窗口外第三句：不应出现")
        req = ContextRequest(
            thread_id=seeded.thread_id, user_input="x",
            actor_user_id=seeded.actor_user_id,
            recent_window_refs=[r1, r2],
            budget=budget,
        )
        out = PriorityContextAssembler(
            system_instruction="sys", transcript_resolver=seeded.resolver(),
        ).assemble(req)
        full = out.ordered_text
        # 初装配输出不含任何 Transcript 正文（窗口内/外都不出现）
        assert "窗口内第一句" not in full
        assert "窗口内第二句" not in full
        assert "窗口外第三句" not in full


class _InconsistentResolver:
    """产出与引用不一致的 resolver（resolver 单元替身，供一致性反例）。"""

    def __init__(self, result):
        self._result = result
        self.calls = 0

    def resolve(self, *, thread_id, actor_user_id, references):
        self.calls += 1
        return self._result


class TestTranscriptWindowReferenceContract:
    """窗口引用在初装配只作声明；正文解析与一致性守卫不在初装配执行，
    resolver 自身的 owner/一致性 fail-closed 契约见
    ``test_transcript_resolver.py``。"""

    def _request(self, seeded, refs, *, actor_user_id="unset", budget=None):
        return ContextRequest(
            thread_id=seeded.thread_id, user_input="x",
            actor_user_id=(
                seeded.actor_user_id
                if actor_user_id == "unset" else actor_user_id
            ),
            recent_window_refs=refs,
            budget=budget or AssemblyBudget(
                total_tokens=100000, per_source_tokens={},
            ),
        )

    def _seeded_with_two(self):
        seeded = SeededTranscriptContext(thread_id=_tid())
        r1 = seeded.append("user", "第一句正文")
        r2 = seeded.append("assistant", "第二句正文")
        return seeded, [r1, r2]

    def test_refs_do_not_trigger_resolver_even_when_inconsistent(self):
        """初装配不再消费 resolver：产出是否一致不在装配路径上。"""
        seeded, refs = self._seeded_with_two()
        resolver = _InconsistentResolver([])  # 缺失返回（旧路径会 fail-closed）
        out = PriorityContextAssembler(
            system_instruction="", transcript_resolver=resolver,
        ).assemble(self._request(seeded, refs))
        assert resolver.calls == 0
        assert not any(s["source"] == ContextSource.TRANSCRIPT_WINDOW.value
                       for s in out.sections if s.get("text"))
