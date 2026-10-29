# -*- coding: utf-8 -*-
"""Context Assembly 契约测试（正式规格 §7.1 / D-08）。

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

from _runtime_fakes import SeededTranscriptContext


def _tid() -> str:
    return new_thread_id()


def _sref(tid: str, from_seq: int = 1, to_seq: int = 20) -> SummaryReference:
    return SummaryReference(
        thread_id=tid, from_sequence=from_seq,
        to_sequence=to_seq, summary_id=new_artifact_id(),
    )


class TestContextRequestForbidden:
    """ContextRequest 禁止字段：extra=forbid 拒绝敏感对象。"""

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
    """各来源 owner：recent_window 经 resolver 只取显式引用的授权正文
    （B07-C4 修正批次：窗口正文进入模型输入，引用/预算语义不变）。"""

    def test_recent_window_resolves_authorized_history_text(self):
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
        out = PriorityContextAssembler(
            system_instruction="sys", transcript_resolver=seeded.resolver(),
        ).assemble(req)
        window = next(s for s in out.sections if s["source"] == ContextSource.TRANSCRIPT_WINDOW.value)
        # 同 Thread 授权历史正文以受控形式进入模型输入
        assert "第一轮用户输入" in window["text"]
        assert "第一轮助手回答" in window["text"]
        # role / sequence / message_id provenance 保留
        assert "user (seq=1" in window["text"]
        assert "assistant (seq=2" in window["text"]
        assert window["provenance"]["message_refs"] == tuple(
            r.message_id for r in seeded.refs
        )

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
            thread_id=_tid(), user_input="x",
            memory_facts=[
                UserMemoryFact(fact_id="f1", user_id="u1", content="很长的一段用户偏好内容" * 20),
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

    def test_window_text_is_authorized_projection_not_full_transcript(self):
        """（B07-C4 修正批次重写）授权窗口正文进入模型输入；窗口外正文
        不进入——Context 仍不是第二 Transcript 真相源。"""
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
        # 仅显式引用窗口内的授权正文进入
        assert "窗口内第一句" in full
        assert "窗口内第二句" in full
        # 窗口外历史正文不进入（resolver 只解析显式 refs）
        assert "窗口外第三句" not in full


class _InconsistentResolver:
    """产出与引用不一致的 resolver（一致性 fail-closed 反例替身）。"""

    def __init__(self, result):
        self._result = result
        self.calls = 0

    def resolve(self, *, thread_id, actor_user_id, references):
        self.calls += 1
        return self._result


class TestTranscriptWindowResolutionGuard:
    """（B07-C4 修正批次）resolver 产出一致性 fail-closed 与预算裁剪。"""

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

    def test_resolver_missing_output_rejected(self):
        seeded, refs = self._seeded_with_two()
        resolver = _InconsistentResolver([])  # 缺失返回
        asm = PriorityContextAssembler(
            system_instruction="", transcript_resolver=resolver,
        )
        with pytest.raises(TranscriptResolutionError):
            asm.assemble(self._request(seeded, refs))
        assert resolver.calls == 1

    def test_resolver_mismatched_order_rejected(self):
        seeded, refs = self._seeded_with_two()
        real = seeded.resolver().resolve(
            thread_id=seeded.thread_id,
            actor_user_id=seeded.actor_user_id,
            references=refs,
        )
        resolver = _InconsistentResolver(list(reversed(real)))
        asm = PriorityContextAssembler(
            system_instruction="", transcript_resolver=resolver,
        )
        with pytest.raises(TranscriptResolutionError):
            asm.assemble(self._request(seeded, refs))

    def test_resolver_foreign_object_rejected(self):
        seeded, refs = self._seeded_with_two()
        resolver = _InconsistentResolver([object(), object()])
        asm = PriorityContextAssembler(
            system_instruction="", transcript_resolver=resolver,
        )
        with pytest.raises(TranscriptResolutionError):
            asm.assemble(self._request(seeded, refs))

    def test_missing_actor_rejected_before_resolver_call(self):
        seeded, refs = self._seeded_with_two()
        resolver = _InconsistentResolver([])
        asm = PriorityContextAssembler(
            system_instruction="", transcript_resolver=resolver,
        )
        with pytest.raises(TranscriptResolutionError):
            asm.assemble(self._request(seeded, refs, actor_user_id=None))
        assert resolver.calls == 0  # 未触碰 resolver 即 fail-closed

    def test_window_text_respects_per_source_budget(self):
        """窗口正文受 per_source 预算约束：截断记录 trimmed，不超预算。"""
        seeded, refs = self._seeded_with_two()
        budget = AssemblyBudget(
            total_tokens=100000,
            per_source_tokens={ContextSource.TRANSCRIPT_WINDOW: 5},
        )
        out = PriorityContextAssembler(
            system_instruction="", transcript_resolver=seeded.resolver(),
        ).assemble(self._request(seeded, refs, budget=budget))
        assert ContextSource.TRANSCRIPT_WINDOW.value in out.trimmed_sources
        window = next(s for s in out.sections
                      if s["source"] == ContextSource.TRANSCRIPT_WINDOW.value)
        assert window["text"]  # 仍在（被截断），未整体丢弃
        assert out.total_tokens <= budget.total_tokens

    @pytest.mark.parametrize("long_answer_last", [False, True])
    def test_old_long_answer_cannot_remove_the_latest_user_correction(self, long_answer_last):
        seeded = SeededTranscriptContext(thread_id=_tid())
        first = seeded.append("user", "希望玩七天")
        correction = "改为第六天返回西安，第七天在家休息"
        ordered = ([('user', correction), ('assistant', '长回答' * 6000)] if long_answer_last
                   else [('assistant', '长回答' * 6000), ('user', correction)])
        refs = [first] + [seeded.append(role, body) for role, body in ordered]
        request = self._request(seeded, refs, budget=AssemblyBudget(total_tokens=10000,
            per_source_tokens={ContextSource.TRANSCRIPT_WINDOW: 200}))
        output = PriorityContextAssembler(system_instruction="", transcript_resolver=seeded.resolver()).assemble(request)
        window = next(section for section in output.sections if section["source"] == ContextSource.TRANSCRIPT_WINDOW.value)
        assert correction in window["text"]
        assert "长回答" not in window["text"]
        omitted = refs[-1 if long_answer_last else 1].message_id
        assert omitted in window["provenance"]["omitted_message_refs"]
        assert omitted not in window["provenance"]["message_refs"]
        assert ContextSource.TRANSCRIPT_WINDOW.value in output.trimmed_sources
        assert output.total_tokens <= 201
        # 只改变模型输入；原始授权解析仍返回完整旧回答。
        raw = seeded.resolver().resolve(thread_id=seeded.thread_id,
            actor_user_id=seeded.actor_user_id, references=refs)
        assert any(message.content == '长回答' * 6000 for message in raw)
