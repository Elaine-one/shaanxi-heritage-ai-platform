# -*- coding: utf-8 -*-
"""prepare 定稿投影句柄契约：句柄消费、stale 回退与双跑复用。

不变量：同一模型步内 transcript 读取 / 摘要 digest 计算 / 技能正文读取
在 prepare+step 双跑复用下只执行 1 次；无句柄、指纹失效或超投影预算时，
各回退路径完整执行完整投影流程。
"""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

from Agent.context.prepared import (
    PreparedContext, projection_fingerprint, spliced_history,
)
from Agent.core.contracts import ContextOutput
from Agent.threads.memory_repository import InMemoryThreadRepository, InMemoryTranscriptRepository
from Agent.threads.models import ThreadMetadata, TranscriptMessage
from Agent.threads.context_checkpoint import (
    ConversationSummary, InMemoryConversationSummaryStore, SummaryContent,
    SummaryItem, transcript_digest,
)
from Agent.runtime.loop.model_history import system_note_entry, tool_exchange_entry
from Agent.runtime.models.model import ModelRequest, ModelResponse, ToolCallRequest
from Agent.runtime.models.model_accounting import ModelBudget
from Agent.runtime.session.conversation_context import (
    ConversationContextModel, ConversationContextPolicy,
)
from Agent.runtime.session import conversation_context as conversation_context_module
from Agent.runtime.session.planning_model import PlanningStateModel
from Agent.runtime.tooling.tools import ToolResult


class CountingTranscript:
    """list_messages 计数包装（同一模型步 prepare+step 双跑证据）。"""

    def __init__(self, repo):
        self._repo = repo
        self.list_calls = 0

    def list_messages(self, thread_id):
        self.list_calls += 1
        return self._repo.list_messages(thread_id)


class CountingSkills:
    """技能正文读取计数（RunContextManager._skills 的 load_skill 路径）。"""

    def __init__(self):
        self.load_calls = 0

    def catalogue(self):
        return []

    def load(self, name):
        self.load_calls += 1
        return SimpleNamespace(name=name, body=f"技能正文-{name}", resources=[])

    def read_resource(self, name, resource):
        self.load_calls += 1
        return f"技能资源-{name}-{resource}"


class RecordingProvider:
    """最内层 provider：捕获收到的请求（含 measure_input 供压缩计量）。"""

    def __init__(self):
        self.requests = []

    def measure_input(self, request):
        return SimpleNamespace(
            input_tokens=len(request.context.ordered_text) + 200,
            window_tokens=100000, output_tokens=1024)

    async def step(self, request):
        self.requests.append(request)
        return ModelResponse(content="ok", done=True, token_usage=1)


def _thread_fixture(messages=3):
    threads = InMemoryThreadRepository()
    transcript = InMemoryTranscriptRepository()
    tid, actor = str(uuid4()), "u1"
    threads.create(ThreadMetadata(thread_id=tid, user_id=actor))
    for i in range(1, messages + 1):
        transcript.append(TranscriptMessage(
            thread_id=tid, message_id=str(uuid4()), sequence=i,
            role="user" if i % 2 else "assistant",
            content=f"历史消息-{i}。", run_id=None))
    return threads, transcript, tid, actor


def _install_summary_head(store, transcript, tid, actor, *, through=2):
    """向模型实际读取的摘要 store 预装真实 head（digest 校验真实发生）。"""
    messages = list(transcript.list_messages(tid))
    head = ConversationSummary(
        summary_id=str(uuid4()), thread_id=tid, owner_user_id=actor,
        created_run_id=str(uuid4()), through_sequence=through,
        source_digest=transcript_digest(messages[:through], version=2),
        digest_version=2,
        content=SummaryContent(items=(SummaryItem(
            kind="goal", text="目标：三天宝鸡行程", source_sequences=[1]),)),
    )
    assert store.install(head, expected_summary_id=None)
    return head


def _sections_view(request):
    """投影 sections 的可比较视图（source/prompt_kind/text 三元组）。"""
    view = []
    for section in request.context.sections:
        source = section.get("source")
        provenance = section.get("provenance") or {}
        view.append((str(getattr(source, "value", source)),
                     provenance.get("prompt_kind"),
                     str(section.get("text") or "")))
    return view


def _raw_history():
    """Run 内原生历史：一次普通工具轮 + 一次 load_skill（触发技能投影）。"""
    research = tool_exchange_entry(content="", calls=[ToolCallRequest(
        "c1", "query_heritage", {"region": "宝鸡"})],
        results=[ToolResult("c1", "query_heritage", True, {"items": "资料"})])
    skill = tool_exchange_entry(content="", calls=[ToolCallRequest(
        "c2", "load_skill", {"name": "export-preview"})],
        results=[ToolResult("c2", "load_skill", True,
                            {"name": "export-preview", "body": "完整流程正文"})])
    return [research, skill]


def _stack(threads, transcript_repo, skills, *, guidance_calls, summary_store=None):
    provider = RecordingProvider()
    store = summary_store or InMemoryConversationSummaryStore(threads, transcript_repo)
    model = ConversationContextModel(
        provider, thread_repo=threads, transcript_repo=transcript_repo,
        summary_store=store,
        skill_loader=skills,
        policy=ConversationContextPolicy(history_tokens=4000, recent_tokens=600,
                                         chunk_tokens=2000))
    def guidance(thread_id, actor_user_id):
        guidance_calls.append((thread_id, actor_user_id))
        return "规划状态引导（每步一次）"
    wrapped = PlanningStateModel(model, guidance)
    return wrapped, provider, store


def _base_request(tid, actor, raw, notes, *, checkpoint=None):
    context = ContextOutput(thread_id=tid, sections=[
        {"source": "system_instruction", "text": "静态核已在此注入前的初装配",
         "provenance": {"kind": "core"}}], total_tokens=10)
    return ModelRequest(
        thread_id=tid, run_id="r1", actor_user_id=actor, context=context,
        user_input="当前问题", model_history=tuple(raw + notes),
        raw_history_length=len(raw), allowed_tools=("read_execution_history",),
        context_checkpoint=dict(checkpoint or {}),
        budget=ModelBudget(100000, 1024, lambda receipt: None),
        auxiliary_usage=None, remaining_model_steps=10)


def test_fast_path_skips_second_projection_and_splices_wrap_notes(monkeypatch):
    threads, transcript, tid, actor = _thread_fixture()
    counting_transcript = CountingTranscript(transcript)
    counting_skills = CountingSkills()
    guidance_calls: list = []
    wrapped, provider, model_store = _stack(
        threads, counting_transcript, counting_skills, guidance_calls=guidance_calls)

    digest_calls = []
    real_digest = conversation_context_module.transcript_digest
    def counting_digest(messages, *, version=2):
        digest_calls.append(version)
        return real_digest(messages, version=version)
    monkeypatch.setattr(conversation_context_module, "transcript_digest", counting_digest)

    # 预装真实摘要 head：digest 校验（head 与原文一致性）真实发生，
    # "2→1" 才对应真实工作量，而非跳过校验的空计数。
    _install_summary_head(model_store, counting_transcript, tid, actor)
    raw = _raw_history()
    prepare_notes = [system_note_entry("prepare 任务注记")]
    wrap_notes = prepare_notes + [system_note_entry("wrap 动态注记（budget nudge）")]
    prepare_request = _base_request(tid, actor, raw, prepare_notes)
    lists_before = counting_transcript.list_calls  # head 安装自身也会读列表
    handle = asyncio.run(wrapped.prepare_context(prepare_request))
    assert isinstance(handle, PreparedContext)
    assert handle.under_limit  # 小历史：投影恒等分支
    assert counting_transcript.list_calls - lists_before == 1  # prepare 恰一次
    assert len(guidance_calls) == 1
    assert counting_skills.load_calls == 1
    # head 一致性校验在 prepare 恰好发生一次（下文 step 快路径不再发生）。
    baseline_digest = len(digest_calls)
    assert baseline_digest == 1

    # wrap 请求：注记后缀不同（内核动态注记）、context_prepared=True、
    # 句柄经 KernelContext → ModelRequest.prepared_projection 装配。
    step_request = replace(prepare_request,
                           model_history=tuple(raw + wrap_notes),
                           context_prepared=True,
                           prepared_projection=handle)
    response = asyncio.run(wrapped.step(step_request))
    assert response.done is True

    # 双跑消除：同一模型步内 transcript 读取 / digest 计算 / 技能读取 /
    # guidance 读取都不再发生第二次（有 head 时 digest 为真计数）。
    assert counting_transcript.list_calls == lists_before + 1
    assert len(digest_calls) == baseline_digest
    assert counting_skills.load_calls == 1
    assert len(guidance_calls) == 1

    inner = provider.requests[-1]
    # 投影产物：静态核 + reminders + 窗口 + 技能资产（来自定稿句柄）。
    def _source_value(section):
        source = section.get("source")
        return str(getattr(source, "value", source))
    sources = [_source_value(s) for s in inner.context.sections]
    assert "transcript_window" in sources
    texts = "\n".join(str(s.get("text") or "") for s in inner.context.sections)
    assert "规划状态引导（每步一次）" in texts
    # 技能资产取自 skill_loader（权威正文），非历史工具结果正文。
    assert "技能正文-export-preview" in texts
    # model_history：raw 前缀投影 + wrap 注记后缀（精确拼接，含 wrap 独有注记）。
    assert inner.model_history[-1] == wrap_notes[-1]
    assert inner.model_history[-2] == wrap_notes[0]
    assert any(entry.get("kind") == "system_note" and "省略" not in str(entry.get("content"))
               for entry in inner.model_history) or len(inner.model_history) >= 2
    # 计费/通道字段以 step 请求为准。
    assert inner.user_input == "当前问题"
    assert inner.context_prepared is True


def test_digest_computed_twice_without_handle_and_once_with(monkeypatch):
    """计数对照：有摘要 head 时，无句柄全量路径 digest 计算 2 次，
    句柄快路径 1 次（prepare 一次、step 零次）——2→1 有内容证据。"""

    def _run(*, with_handle):
        threads, transcript, tid, actor = _thread_fixture()
        counting_transcript = CountingTranscript(transcript)
        guidance_calls: list = []
        wrapped, provider, model_store = _stack(
            threads, counting_transcript, CountingSkills(),
            guidance_calls=guidance_calls)
        calls = []
        real_digest = conversation_context_module.transcript_digest

        def counting_digest(messages, *, version=2):
            calls.append(version)
            return real_digest(messages, version=version)
        monkeypatch.setattr(conversation_context_module, "transcript_digest",
                            counting_digest)
        _install_summary_head(model_store, counting_transcript, tid, actor)
        raw = _raw_history()
        notes = [system_note_entry("注记")]
        prepare_request = _base_request(tid, actor, raw, notes)
        handle = asyncio.run(wrapped.prepare_context(prepare_request))
        step_request = replace(prepare_request,
                               model_history=tuple(raw + notes),
                               context_prepared=True,
                               prepared_projection=handle if with_handle else None)
        asyncio.run(wrapped.step(step_request))
        return len(calls)

    assert _run(with_handle=False) == 2  # 全量路径：prepare+step 各校验一次
    assert _run(with_handle=True) == 1   # 快路径：step 零次


def test_no_handle_falls_back_to_full_projection():
    """无句柄（恢复/首次/阶段回执重放）：完整投影路径（现状行为）。"""
    threads, transcript, tid, actor = _thread_fixture()
    counting_transcript = CountingTranscript(transcript)
    guidance_calls: list = []
    wrapped, provider, _store = _stack(threads, counting_transcript, CountingSkills(),
                                       guidance_calls=guidance_calls)
    raw = _raw_history()
    notes = [system_note_entry("注记")]
    step_request = replace(_base_request(tid, actor, raw, notes),
                           model_history=tuple(raw + notes),
                           context_prepared=True, prepared_projection=None)
    asyncio.run(wrapped.step(step_request))
    # 完整路径：投影在 step 内完整重跑（与现状一致）。
    assert counting_transcript.list_calls == 1
    assert len(guidance_calls) == 1
    inner = provider.requests[-1]
    sources = [str(getattr(s.get("source"), "value", s.get("source")))
               for s in inner.context.sections]
    assert "transcript_window" in sources


def test_stale_fingerprint_falls_back(monkeypatch):
    """指纹失效（历史被工具结算追加/force 压缩改写 checkpoint）：回退。"""
    threads, transcript, tid, actor = _thread_fixture()
    counting_transcript = CountingTranscript(transcript)
    guidance_calls: list = []
    wrapped, provider, _store = _stack(threads, counting_transcript, CountingSkills(),
                                       guidance_calls=guidance_calls)
    raw = _raw_history()
    notes = [system_note_entry("注记")]
    prepare_request = _base_request(tid, actor, raw, notes)
    handle = asyncio.run(wrapped.prepare_context(prepare_request))

    # 历史追加了一条（新工具轮）→ raw 前缀 digest 变化。
    new_raw = raw + [tool_exchange_entry(content="", calls=[ToolCallRequest(
        "c3", "query_heritage", {"region": "西安"})],
        results=[ToolResult("c3", "query_heritage", True, {"items": "新资料"})])]
    stale = replace(prepare_request,
                    model_history=tuple(new_raw + notes),
                    raw_history_length=len(new_raw),
                    context_prepared=True, prepared_projection=handle)
    asyncio.run(wrapped.step(stale))
    assert counting_transcript.list_calls == 2  # step 走了完整投影
    inner = provider.requests[-1]
    assert any(entry.get("kind") == "tool_exchange" and
               entry["calls"][0]["tool_call_id"] == "c3"
               for entry in (inner.model_history or ()))


def test_force_prepare_refreshes_handle_for_retry():
    """溢出重试：force prepare 产出新句柄；重试请求消费（后缀一致 → 精确）。"""
    threads, transcript, tid, actor = _thread_fixture()
    guidance_calls: list = []
    wrapped, provider, _store = _stack(threads, transcript, CountingSkills(),
                                       guidance_calls=guidance_calls)
    raw = _raw_history()
    wrap_notes = [system_note_entry("wrap 注记")]
    wrap_request = _base_request(tid, actor, raw, wrap_notes, checkpoint={})
    wrap_request = replace(wrap_request, context_prepared=True)
    refreshed = asyncio.run(wrapped.prepare_context(wrap_request, force=True))
    assert isinstance(refreshed, PreparedContext)
    # 重试的请求就是 wrap 请求本体：指纹与后缀全一致。
    retry = replace(wrap_request, prepared_projection=refreshed)
    asyncio.run(wrapped.step(retry))
    assert len(provider.requests) == 1
    assert provider.requests[0].model_history[-1] == wrap_notes[0]


def test_over_limit_history_falls_back_to_full_projection():
    """prepare 时历史超投影预算（已走省略分支）：句柄 under_limit=False → 回退。"""
    threads, transcript, tid, actor = _thread_fixture()
    guidance_calls: list = []
    wrapped, provider, _store = _stack(threads, transcript, CountingSkills(),
                                       guidance_calls=guidance_calls)
    big = tool_exchange_entry(content="", calls=[ToolCallRequest(
        "big", "query_heritage", {"region": "宝鸡"})],
        results=[ToolResult("big", "query_heritage", True,
                            {"items": "大段研究正文" * 4000})])
    raw = [big] + _raw_history()
    notes = [system_note_entry("注记")]
    prepare_request = replace(
        _base_request(tid, actor, raw, notes),
        model_history=tuple(raw + notes))
    handle = asyncio.run(wrapped.prepare_context(prepare_request))
    assert isinstance(handle, PreparedContext)
    assert handle.under_limit is False  # 超投影预算（非恒等分支）
    step_request = replace(prepare_request,
                           model_history=tuple(raw + notes),
                           context_prepared=True, prepared_projection=handle)
    asyncio.run(wrapped.step(step_request))
    assert provider.requests[-1].model_history is not None


def test_rejected_handle_fallback_preserves_planning_projection():
    """句柄被拒回退时必须补做 planning 投影，不能丢失核心段。

    两类真实触发（over-limit 长历史；budget_tight/save-window 收紧工具面 →
    指纹失配）：最终请求必须含 system_core/dynamic_reminder 段，且 sections
    与无句柄全量路径逐段等价。
    """
    def _scenario(*, big_history, step_allowed_tools):
        threads, transcript, tid, actor = _thread_fixture()
        guidance_calls: list = []
        wrapped, provider, _store = _stack(threads, transcript, CountingSkills(),
                                           guidance_calls=guidance_calls)
        raw = _raw_history()
        if big_history:
            raw = [tool_exchange_entry(content="", calls=[ToolCallRequest(
                "big", "query_heritage", {"region": "宝鸡"})],
                results=[ToolResult("big", "query_heritage", True,
                                    {"items": "大段研究正文" * 4000})])] + raw
        notes = [system_note_entry("注记")]
        prepare_request = _base_request(tid, actor, raw, notes)
        wrap_request = replace(prepare_request,
                               model_history=tuple(raw + notes),
                               context_prepared=True,
                               allowed_tools=step_allowed_tools,
                               prepared_projection=None)
        # 对照：无句柄全量路径
        asyncio.run(wrapped.step(wrap_request))
        baseline = _sections_view(provider.requests[-1])
        assert baseline  # 全量路径产出了投影

        handle = asyncio.run(wrapped.prepare_context(prepare_request))
        assert isinstance(handle, PreparedContext)
        asyncio.run(wrapped.step(replace(wrap_request,
                                         prepared_projection=handle)))
        rejected = provider.requests[-1]
        view = _sections_view(rejected)
        # planning 投影段在场（回退路径不得丢失核心段）。
        kinds = [prompt_kind for _source, prompt_kind, _text in view]
        assert "system_core" in kinds
        assert "dynamic_reminder" in kinds
        texts = "\n".join(text for _source, _kind, text in view)
        assert "规划状态引导（每步一次）" in texts
        # 与无句柄全量路径逐段等价。
        assert view == baseline

    _scenario(big_history=True, step_allowed_tools=("read_execution_history",))
    _scenario(big_history=False, step_allowed_tools=())  # 工具面收紧 → 指纹失配


def test_spliced_history_semantics():
    prepared_suffix = ({"kind": "system_note", "content": "a"},)
    tail = ({"kind": "tool_exchange"}, {"kind": "assistant"})
    prepared = PreparedContext(
        request=SimpleNamespace(model_history=tail + prepared_suffix),
        fingerprint="f", notes_suffix=prepared_suffix,
        under_limit=True, character_limit=10_000)

    class _Req:
        model_history = None
        raw_history_length = 2

    req = _Req()
    # 后缀一致 → 原样复用
    req.model_history = tail + prepared_suffix
    assert spliced_history(prepared, req) == prepared.request.model_history
    # 后缀不同且不超预算 → 精确拼接
    wrap_suffix = prepared_suffix + ({"kind": "system_note", "content": "b"},)
    req.model_history = tail + wrap_suffix
    assert spliced_history(prepared, req) == tail + wrap_suffix
    # 超预算 → None（回退）
    prepared_small = replace(prepared, character_limit=1)
    assert spliced_history(prepared_small, req) is None


def test_fingerprint_changes_with_projection_inputs():
    threads, transcript, tid, actor = _thread_fixture()
    raw = _raw_history()
    base = _base_request(tid, actor, raw, [])
    reference = projection_fingerprint(base, archive_reader=True)
    assert reference == projection_fingerprint(base, archive_reader=True)
    assert reference != projection_fingerprint(base, archive_reader=False)
    assert reference != projection_fingerprint(replace(base, run_id="r2"),
                                               archive_reader=True)
    assert reference != projection_fingerprint(
        replace(base, raw_history_length=len(raw) - 1), archive_reader=True)
    assert reference != projection_fingerprint(
        replace(base, context_checkpoint={"run_summary": {"through_entry": 1}}),
        archive_reader=True)
    assert reference != projection_fingerprint(
        replace(base, task_key="report"), archive_reader=True)
    # guidance_mode 是决定规划 guidance 是否注入的投影输入，
    # 变化必须使指纹失效（否则换任务声明后会复用旧引导的投影）。
    assert reference != projection_fingerprint(
        replace(base, guidance_mode="none"), archive_reader=True)
