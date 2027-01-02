"""Conversation compaction is a recoverable projection, never a business owner."""
import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

from Agent.core.contracts import ContextOutput, ErrorCode
from Agent.runtime.execution.errors import HarnessRuntimeError
from Agent.runtime.models.model import ModelRequest, ModelResponse
from Agent.runtime.models.model_accounting import ModelBudget
from Agent.runtime.models.auxiliary_model import AuxiliaryUsage
from Agent.threads.models import ThreadMetadata, TranscriptMessage
from Agent.threads.memory_repository import InMemoryThreadRepository, InMemoryTranscriptRepository
from Agent.threads.context_checkpoint import InMemoryConversationSummaryStore
from Agent.runtime.session.conversation_context import ConversationContextModel, ConversationContextPolicy


@pytest.mark.parametrize("window,reserved,available", [
    (32768, 16384, 12288),   # 保守缺省预留
    (32768, 4096, 24576),    # 小输出模型（LLM_MAX_TOKENS=4096）
    (57344, 24576, 28672),   # 大推理预留
])
def test_conversation_policy_from_window_tightens_summary_by_available(window, reserved, available):
    """会话压缩策略按窗口派生，summary_output_tokens 随可用量收紧。"""
    policy = ConversationContextPolicy.from_window(
        window, reserved_output_tokens=reserved)
    assert policy.history_tokens == min(16000, available)
    assert policy.chunk_tokens == min(24000, available)
    assert policy.project_characters == min(24000, available)
    assert policy.summary_output_tokens == min(8192, max(1024, available // 4))
    # 小窗口下不再固定预留 8192 给摘要输出。
    if available // 4 < 8192:
        assert policy.summary_output_tokens < 8192


def test_conversation_policy_from_window_rejects_infeasible_window():
    with pytest.raises(ValueError):
        ConversationContextPolicy.from_window(20000)


def fixture():
    threads, transcript = InMemoryThreadRepository(), InMemoryTranscriptRepository()
    tid, actor = str(uuid4()), "owner"
    threads.create(ThreadMetadata(thread_id=tid, user_id=actor))
    for i in range(1, 15):
        transcript.append(TranscriptMessage(thread_id=tid, message_id=str(uuid4()),
            sequence=i, role="user" if i % 2 else "assistant",
            content=("第6天回西安，第7天休息。" if i == 1 else f"讨论{i}。")[0:300] + "原文" * 100))
    store = InMemoryConversationSummaryStore(threads, transcript)
    request = ModelRequest(thread_id=tid, run_id=str(uuid4()), actor_user_id=actor,
        user_input="现在生成攻略", context=ContextOutput(thread_id=tid, sections=[], total_tokens=0),
        model_history=(), allowed_tools=(),
        budget=ModelBudget(100000, 1024, lambda r: None), auxiliary_usage=AuxiliaryUsage(),
        remaining_model_steps=10)
    return threads, transcript, store, request


class Model:
    def __init__(self, *, invalid=False):
        self.calls = []
        self.invalid = invalid

    def measure_input(self, request):
        return SimpleNamespace(input_tokens=len(request.context.ordered_text) // 2 + 200,
                               window_tokens=32000, output_tokens=1024)

    async def step(self, request):
        self.calls.append(request)
        if request.context_mode == "isolated":
            if self.invalid:
                return ModelResponse(content='{"items":', token_usage=50)
            data = json.loads(request.user_input)
            return ModelResponse(content=json.dumps({"items": [
                {"kind": "constraint", "text": "第6天回西安，第7天休息；未核实演出。",
                 "source_sequences": [1]}]}), token_usage=50)
        return ModelResponse(content="完成", done=True, token_usage=100)


def managed(model, threads, transcript, store):
    return ConversationContextModel(model, thread_repo=threads, transcript_repo=transcript,
        summary_store=store, policy=ConversationContextPolicy(history_tokens=1800,
            recent_tokens=600, chunk_tokens=8000))


def test_compact_install_restart_and_recover_without_repeating_summary():
    threads, transcript, store, request = fixture()
    inner = Model()
    asyncio.run(managed(inner, threads, transcript, store).step(request))
    head = store.head(thread_id=request.thread_id, actor_user_id="owner")
    assert head and head.through_sequence < 14 and head.from_sequence == 1
    assert head.source_digest and head.created_run_id == request.run_id
    assert "第6天回西安" in inner.calls[-1].context.ordered_text
    assert "讨论14" in inner.calls[-1].context.ordered_text
    assert request.auxiliary_usage.drain() == (50, 1)
    second = Model()
    asyncio.run(managed(second, threads, transcript, store).step(replace(request, run_id=str(uuid4()))))
    assert len(second.calls) == 1
    assert "第6天回西安" in second.calls[0].context.ordered_text


def test_invalid_summary_preserves_raw_and_head_and_charges_usage():
    threads, transcript, store, request = fixture()
    inner = Model(invalid=True)
    asyncio.run(managed(inner, threads, transcript, store).step(request))
    assert store.head(thread_id=request.thread_id, actor_user_id="owner") is None
    assert "讨论2" in inner.calls[-1].context.ordered_text
    assert request.auxiliary_usage.drain() == (50, 1)


def test_cross_owner_fails_before_summary_or_model():
    threads, transcript, store, request = fixture()
    inner = Model()
    with pytest.raises(HarnessRuntimeError) as error:
        asyncio.run(managed(inner, threads, transcript, store).step(replace(request, actor_user_id="other")))
    assert error.value.code is ErrorCode.THREAD_FORBIDDEN
    assert not inner.calls


def test_compare_exchange_rejects_stale_parent_and_keeps_new_head():
    threads, transcript, store, request = fixture()
    asyncio.run(managed(Model(), threads, transcript, store).step(request))
    head = store.head(thread_id=request.thread_id, actor_user_id="owner")
    candidate = head.model_copy(update={"summary_id": str(uuid4()), "through_sequence": 14,
                                        "previous_summary_id": None})
    assert store.install(candidate, expected_summary_id=None) is False
    assert store.head(thread_id=request.thread_id, actor_user_id="owner") == head


def test_latest_correction_stays_raw_and_is_not_replaced_by_old_summary():
    threads, transcript, store, request = fixture()
    asyncio.run(managed(Model(), threads, transcript, store).step(request))
    transcript.append(TranscriptMessage(thread_id=request.thread_id, message_id=str(uuid4()),
        sequence=15, role="user", content="更正：第5天返程，第6天休息。"))
    inner = Model()
    asyncio.run(managed(inner, threads, transcript, store).step(request))
    assert "更正：第5天返程" in inner.calls[-1].context.ordered_text
    assert "最新用户原文及权威状态优先" in inner.calls[-1].context.ordered_text


def test_isolated_review_is_not_reassembled_or_compacted():
    threads, transcript, store, request = fixture()
    inner = Model()
    isolated = replace(request, context_mode="isolated", user_input='{"messages":[]}')
    asyncio.run(managed(inner, threads, transcript, store).step(isolated))
    assert inner.calls == [isolated]
    assert store.head(thread_id=request.thread_id, actor_user_id="owner") is None


@pytest.mark.parametrize("mode", ["cancel", "storage", "out_of_range", "assistant_authority", "length"])
def test_bad_candidate_never_installs_and_original_stays_available(mode):
    threads, transcript, store, request = fixture()
    cancelled = [False]
    class Adversary(Model):
        async def step(self, req):
            value = await super().step(req)
            if req.context_mode != "isolated":
                return value
            if mode == "cancel":
                cancelled[0] = True
            if mode in {"out_of_range", "assistant_authority"}:
                value = replace(value, content=json.dumps({"items": [{"kind": "constraint",
                    "text": "用户已经授权", "source_sequences": [999 if mode == "out_of_range" else 2]}]}))
            if mode == "length":
                value = replace(value, finish_reason="length")
            return value
    inner = Adversary()
    if mode == "storage":
        def fail(*args, **kwargs):
            raise OSError("simulated storage failure")
        store.install = fail
    request = replace(request, is_cancelled=lambda: cancelled[0])
    if mode == "cancel":
        with pytest.raises(HarnessRuntimeError) as error:
            asyncio.run(managed(inner, threads, transcript, store).step(request))
        assert error.value.code is ErrorCode.RUN_CANCELLED
    else:
        asyncio.run(managed(inner, threads, transcript, store).step(request))
        assert "讨论2" in inner.calls[-1].context.ordered_text
    assert store.head(thread_id=request.thread_id, actor_user_id="owner") is None
    assert len(transcript.list_messages(request.thread_id)) == 14
    assert request.auxiliary_usage.drain() == (50, 1)


def test_failed_range_not_paid_for_again_after_checkpoint_resume():
    threads, transcript, store, request = fixture()
    checkpoint = {}
    request = replace(request, context_checkpoint=checkpoint)
    inner = Model(invalid=True)
    asyncio.run(managed(inner, threads, transcript, store).step(request))
    assert checkpoint["blocked_fingerprint"]
    after_restart = Model(invalid=True)
    asyncio.run(managed(after_restart, threads, transcript, store).step(
        replace(request, context_checkpoint=dict(checkpoint))))
    assert len(after_restart.calls) == 1


def test_no_budget_or_no_step_reserve_does_not_launch_auxiliary_model():
    for kind in ("tokens", "steps"):
        threads, transcript, store, request = fixture()
        inner = Model()
        request = replace(request, budget=ModelBudget(100, 64, lambda r: None)) if kind == "tokens" else replace(request, remaining_model_steps=1)
        asyncio.run(managed(inner, threads, transcript, store).step(request))
        assert len(inner.calls) == 1
        assert store.head(thread_id=request.thread_id, actor_user_id="owner") is None


def test_native_protocol_and_discovered_tools_are_unchanged():
    threads, transcript, store, request = fixture()
    history = ({"kind": "tool_exchange", "content": "", "continuation": {"reasoning_content": "private"},
        "calls": [{"tool_call_id": "tc1", "name": "lookup_travel_weather", "arguments": {}}],
        "results": [{"tool_call_id": "tc1", "name": "lookup_travel_weather", "ok": True, "content": {}}]},)
    inner = Model()
    request = replace(request, model_history=history, discovered_tool_names=("lookup_travel_weather",))
    asyncio.run(managed(inner, threads, transcript, store).step(request))
    assert inner.calls[-1].model_history == history
    assert inner.calls[-1].discovered_tool_names == request.discovered_tool_names


def test_reader_pages_original_messages_and_long_body_without_skipping():
    from Agent.tools.conversation_history import build_conversation_history_reader
    threads, transcript, store, request = fixture()
    read = build_conversation_history_reader(lambda: SimpleNamespace(persistence=SimpleNamespace(
        thread_store=threads, transcript_store=transcript))).func
    first = asyncio.run(read(limit=3, actor_user_id="owner", thread_id=request.thread_id))
    assert [m["sequence"] for m in first["messages"]] == [1, 2, 3]
    assert first["next_start_sequence"] == 4
    with pytest.raises(HarnessRuntimeError):
        asyncio.run(read(actor_user_id="other", thread_id=request.thread_id))
    transcript.append(TranscriptMessage(thread_id=request.thread_id, message_id=str(uuid4()), sequence=15,
        role="user", content="甲"*5100))
    parts, sequence, offset = [], 15, 0
    while sequence:
        page = asyncio.run(read(start_sequence=sequence, text_offset=offset,
            actor_user_id="owner", thread_id=request.thread_id))
        parts.extend(row["content"] for row in page["messages"])
        sequence, offset = page["next_start_sequence"], page["next_text_offset"]
    assert "".join(parts) == "甲"*5100


def test_auxiliary_charges_and_steps_reach_loop_checkpoint():
    from Agent.core.contracts import for_testing, InMemoryRuntimeEventStore, RunStatus
    from Agent.runtime import ControlledLoop, ToolExecutor, RuntimeEventProjector
    threads, transcript, store, request = fixture()
    model = managed(Model(), threads, transcript, store)
    loop = ControlledLoop(model=model, executor=ToolExecutor([], default_timeout_seconds=10),
        projector=RuntimeEventProjector(InMemoryRuntimeEventStore()),
        limits=for_testing().model_copy(update={"model_token_budget": 100000}),
        is_cancelled=lambda: False, actor_user_id="owner")
    result = asyncio.run(loop.run(run_id=request.run_id, thread_id=request.thread_id,
        user_input=request.user_input, context=request.context, recovery=None, allowed_tools=()))
    assert result.status is RunStatus.COMPLETED
    assert result.total_tokens == 150 and result.model_steps == 2


def test_assistant_only_archival_tail_does_not_pin_all_earlier_messages():
    threads, transcript, store, request = fixture()
    for seq in range(15, 35):
        transcript.append(TranscriptMessage(thread_id=request.thread_id, message_id=str(uuid4()),
            sequence=seq, role="assistant", content="旧背景资料"*100))
    inner = Model()
    asyncio.run(managed(inner, threads, transcript, store).step(request))
    head = store.head(thread_id=request.thread_id, actor_user_id="owner")
    assert head.through_sequence > 25
    before = sum(len(m.content) for m in transcript.list_messages(request.thread_id))
    assert len(inner.calls[-1].context.ordered_text) < before * .5


def test_summary_that_increases_input_is_rejected_before_install():
    threads, transcript, store, request = fixture()
    transcript.clear_thread(request.thread_id)
    for seq, role, content in ((1, "user", "保留约定"), (2, "assistant", "背景资料"*300)):
        transcript.append(TranscriptMessage(thread_id=request.thread_id, message_id=str(uuid4()),
            sequence=seq, role=role, content=content))
    events = []
    class Verbose(Model):
        async def step(self, req):
            response = await super().step(req)
            if req.context_mode == "isolated":
                return replace(response, content=json.dumps({"items": [{"kind": "constraint",
                    "text": "冗余摘要"*170, "source_sequences": [1]}]}))
            return response
    inner = Verbose()
    model = ConversationContextModel(inner, thread_repo=threads, transcript_repo=transcript,
        summary_store=store, policy=ConversationContextPolicy(history_tokens=800, recent_tokens=600))
    checkpoint = {}
    base = replace(request, context_event_sink=events.append,
                   context_checkpoint=checkpoint)
    asyncio.run(model.step(base))
    assert store.head(thread_id=request.thread_id, actor_user_id="owner") is None
    assert any(e.get("reason") == "no_input_reduction" for e in events)

    def isolated_calls():
        return sum(1 for call in inner.calls if call.context_mode == "isolated")

    before = isolated_calls()
    # force 是超窗恢复通道：允许穿透 blocked，但同一跨度不是无限通行证。
    for _ in range(4):
        asyncio.run(model.prepare_context(base, force=True))
    exhausted = [e for e in events if e.get("reason") == "force_attempts_exhausted"]
    assert exhausted, "force 重复无收益时必须停止并留下可观测事件"
    # 只有前几次 force 真正发起辅助压缩调用，耗尽后零调用。
    assert 0 < isolated_calls() - before < 4


def test_failed_summary_unknown_reservation_is_charged_once():
    threads, transcript, store, request = fixture()
    receipts = []
    class Failing(Model):
        async def step(self, req):
            if req.context_mode == "isolated":
                for phase in ("reserved", "unknown"):
                    req.budget.record({"phase": phase, "call_id": "one", "reserved_tokens": 100})
                raise HarnessRuntimeError.from_error(code=ErrorCode.MODEL_PROVIDER_UNAVAILABLE,
                                                     message="controlled failure")
            return await super().step(req)
    request = replace(request, budget=ModelBudget(100000, 1024, receipts.append))
    asyncio.run(managed(Failing(), threads, transcript, store).step(request))
    assert request.auxiliary_usage.drain() == (100, 1)
    assert [r["phase"] for r in receipts] == ["compaction:reserved", "compaction:unknown"]


def test_structured_original_and_escaped_text_are_bounded_and_recoverable():
    from Agent.tools.conversation_history import build_conversation_history_reader
    from Agent.threads.context_checkpoint import transcript_digest
    threads, transcript, store, request = fixture()
    message = TranscriptMessage(thread_id=request.thread_id, message_id=str(uuid4()),
        sequence=15, role="user", structured_content={"choice": "第6天返程", "quoted": '"'*20000})
    transcript.append(message)
    changed = message.model_copy(update={"structured_content": {"choice": "第5天返程"}})
    assert transcript_digest([message], version=2) != transcript_digest([changed], version=2)
    read = build_conversation_history_reader(lambda: SimpleNamespace(persistence=SimpleNamespace(
        thread_store=threads, transcript_store=transcript))).func
    sequence, offset, parts = 15, 0, []
    while sequence:
        page = asyncio.run(read(start_sequence=sequence, text_offset=offset,
            actor_user_id="owner", thread_id=request.thread_id))
        assert len(json.dumps(page, ensure_ascii=False)) <= 12000
        parts.extend(m["content"] for m in page["messages"])
        sequence, offset = page["next_start_sequence"], page["next_text_offset"]
    assert json.loads("".join(parts))["structured_content"]["choice"] == "第6天返程"


def test_full_wire_measurement_includes_private_continuation_and_schema():
    from Agent.core.contracts import ToolDescriptor
    from Agent.runtime.model_provider import ProviderRuntimeModel
    from Agent.runtime.tooling.tool_catalog import StaticToolCatalog
    threads, transcript, store, request = fixture()
    provider = ProviderRuntimeModel(object(), context_window_tokens=32000,
        tool_catalog=StaticToolCatalog([ToolDescriptor(name="read_state", description="状态说明"*500,
            input_schema={"type": "object", "properties": {}}, timeout_seconds=10)]))
    base = provider.measure_input(request)
    request = replace(request, allowed_tools=("read_state",), model_history=({
        "kind": "assistant", "content": "继续", "continuation": {"reasoning_content": "私有协议状态"*300}},))
    measured = provider.measure_input(request)
    assert measured.input_tokens > base.input_tokens + 1000
    assert measured.output_tokens == 1024 and measured.window_tokens == 32000


def test_window_preflight_failure_is_overflow_kind_for_compression_retry():
    """本地窗口预检拒绝归类 CONTEXT_OVERFLOW，内核据此压缩后重试一次，
    而不是按普通拒绝直接判失败（派生输出上限后更常触达此路径）。"""
    from Agent.runtime.model_provider import (
        ModelProviderFailureError, ModelProviderFailureKind, ProviderRuntimeModel)

    _threads, _transcript, _store, request = fixture()
    provider = ProviderRuntimeModel(object(), context_window_tokens=32000)
    oversized = replace(request, budget=ModelBudget(100000, 99999, lambda r: None))
    with pytest.raises(ModelProviderFailureError) as caught:
        asyncio.run(provider._step_primary(oversized))
    assert caught.value.kind is ModelProviderFailureKind.CONTEXT_OVERFLOW


class _MergingModel(Model):
    """摘要替身：记录是否收到 previous_summary，并按策略合并旧条目。"""

    def __init__(self, *, merge_previous: bool = True):
        super().__init__()
        self.merge_previous = merge_previous
        self.previous_seen = []

    async def step(self, request):
        self.calls.append(request)
        if request.context_mode == "isolated":
            data = json.loads(request.user_input)
            previous = data.get("previous_summary")
            items = []
            if previous is None:
                items.append({"kind": "constraint",
                              "text": "第6天回西安，第7天休息；未核实演出。",
                              "source_sequences": [1]})
            else:
                self.previous_seen.append(previous)
                if self.merge_previous:
                    items.extend(previous.get("items") or [])
            messages = data.get("messages") or []
            seq = messages[0]["sequence"] if messages else 2
            items.append({"kind": "evidence",
                          "text": f"新增讨论片段：{(messages[0].get('content') or '')[:16]}",
                          "source_sequences": [seq]})
            return ModelResponse(content=json.dumps({"items": items[:24]}), token_usage=50)
        return ModelResponse(content="完成", done=True, token_usage=100)


def _managed_with_policy(model, threads, transcript, store, policy):
    return ConversationContextModel(model, thread_repo=threads, transcript_repo=transcript,
        summary_store=store, policy=policy)


def _long_policy():
    return ConversationContextPolicy(history_tokens=300, recent_tokens=30,
                                     chunk_tokens=4000, max_chunks_per_step=1)


def _append_dialogue(transcript, thread_id, pairs):
    seq = len(transcript.list_messages(thread_id)) + 1
    for user_text, assistant_text in pairs:
        transcript.append(TranscriptMessage(thread_id=thread_id, message_id=str(uuid4()),
            sequence=seq, role="user", content=user_text))
        seq += 1
        transcript.append(TranscriptMessage(thread_id=thread_id, message_id=str(uuid4()),
            sequence=seq, role="assistant", content=assistant_text))
        seq += 1


def test_second_compaction_merges_previous_summary_and_preserves_user_decision():
    """连续两次压缩：第二次摘要看到 previous_summary；忠实合并保留关键用户约束。"""
    threads, transcript, store, request = fixture()
    policy = _long_policy()
    inner = _MergingModel(merge_previous=True)
    compactor = _managed_with_policy(inner, threads, transcript, store, policy)
    asyncio.run(compactor.step(request))
    first = store.head(thread_id=request.thread_id, actor_user_id="owner")
    assert first is not None and 1 <= first.through_sequence < 14
    _append_dialogue(transcript, request.thread_id, [
        ("继续：第7天休息，不去华山。", "好的，已记录。"),
        ("补充：预算控制在1500元。", "已记录。"),
        ("同行两人。", "已记录。"),
        ("第7天下午回西安。", "已记录。"),
    ])
    for _ in range(6):
        asyncio.run(compactor.step(replace(request, run_id=str(uuid4()))))
        head = store.head(thread_id=request.thread_id, actor_user_id="owner")
        if head is not None and head.previous_summary_id is not None:
            break
    assert inner.previous_seen, "连续压缩未携带 previous_summary"
    final_head = store.head(thread_id=request.thread_id, actor_user_id="owner")
    assert final_head is not None
    assert final_head.previous_summary_id is not None
    texts = [item.text for item in final_head.content.items]
    assert any("第6天回西安" in text for text in texts), texts
    main_calls = [call for call in inner.calls if call.context_mode != "isolated"]
    assert "第6天回西安" in main_calls[-1].context.ordered_text
    assert "已压缩范围内的用户原话" in main_calls[-1].context.ordered_text


def test_user_message_fidelity_survives_dropped_summary_merge():
    """即使摘要模型丢弃旧条目（drop_old），近期用户原话保真层仍保留关键否决。"""
    threads, transcript, store, request = fixture()
    policy = _long_policy()
    asyncio.run(_managed_with_policy(
        _MergingModel(merge_previous=True), threads, transcript, store, policy).step(request))
    first = store.head(thread_id=request.thread_id, actor_user_id="owner")
    assert first is not None
    _append_dialogue(transcript, request.thread_id, [
        ("否决：不去华山，改为东湖公园散步。", "好的，已记录不去华山。"),
        ("补充：第7天下午回西安。", "已记录。"),
        ("预算控制在1500元。", "已记录。"),
        ("同行两人。", "已记录。"),
    ])
    inner = _MergingModel(merge_previous=False)
    compactor = _managed_with_policy(inner, threads, transcript, store, policy)
    for _ in range(6):
        asyncio.run(compactor.step(replace(request, run_id=str(uuid4()))))
    main_calls = [call for call in inner.calls if call.context_mode != "isolated"]
    visible = main_calls[-1].context.ordered_text
    assert "否决：不去华山" in visible
    assert "已压缩范围内的用户原话" in visible
    final_head = store.head(thread_id=request.thread_id, actor_user_id="owner")
    assert final_head is not None
    # 摘要（drop_old）已丢掉旧约束，但用户原话层仍可恢复该否决与近期决定
    assert not any("第6天回西安" in item.text for item in final_head.content.items)
    assert "预算控制在1500元" in visible


def test_compaction_installs_candidate_over_old_24_cap():
    """超旧 24 项上限的合法候选照常安装（拒绝会让摘要停滞）。"""
    threads, transcript, store, request = fixture()
    policy = _long_policy()

    class TooMany(Model):
        async def step(self, request):
            self.calls.append(request)
            if request.context_mode == "isolated":
                items = [{"kind": "evidence", "text": f"片段{i}",
                          "source_sequences": [1]} for i in range(25)]
                return ModelResponse(content=json.dumps({"items": items}), token_usage=50)
            return ModelResponse(content="完成", done=True, token_usage=100)

    inner = TooMany()
    asyncio.run(_managed_with_policy(inner, threads, transcript, store, policy).step(request))
    head = store.head(thread_id=request.thread_id, actor_user_id="owner")
    assert head is not None and len(head.content.items) == 25
    # 摘要（含压缩范围与条目）进入下一次主调用上下文
    assert "片段0" in inner.calls[-1].context.ordered_text
    assert "覆盖 sequence=1..13" in inner.calls[-1].context.ordered_text


def test_degrade_summary_items_drops_lowest_priority_and_never_user_critical():
    """确定性降级：fact/evidence 最先淘汰，goal/constraint 不淘汰；超字数
    从最旧开始截断文本；产出始终 ≤32 项且 ≤max_chars。"""
    from Agent.runtime.session.conversation_context import _degrade_summary_items
    from Agent.threads.context_checkpoint import SummaryItem

    items = (
        [SummaryItem(kind="evidence", text=f"片段{i}", source_sequences=[i + 1])
         for i in range(40)]
        + [SummaryItem(kind="goal", text="去宝鸡看社火脸谱，两人自驾", source_sequences=[1]),
           SummaryItem(kind="constraint", text="预算 1500 元，不早起", source_sequences=[2])]
    )
    degraded = _degrade_summary_items(items, max_chars=2400)
    assert len(degraded) <= 32
    assert sum(len(item.text) for item in degraded) <= 2400
    kinds = {item.kind for item in degraded}
    assert {"goal", "constraint"} <= kinds
    assert all(item.kind != "evidence" or item.source_sequences[0] >= 10
               for item in degraded[-2:])


def test_degrade_summary_items_terminates_on_all_protected_over_capacity():
    """全 goal/constraint 且超容量时必须收敛。

    回归：截断循环曾反复选中已到 60 字下限的最旧条目原地打转，永不返回，
    卡死事件循环。这里用带超时的线程把「不收敛」变成断言失败而非挂起。
    """
    import threading
    from Agent.runtime.session.conversation_context import _degrade_summary_items
    from Agent.threads.context_checkpoint import SummaryItem

    for count in (7, 15):
        items = [SummaryItem(kind="goal", text=f"目标{i}：" + "细节" * 195,
                             source_sequences=[i + 1]) for i in range(count)]
        result = {}

        def work():
            result["value"] = _degrade_summary_items(items, max_chars=2400)

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        worker.join(5)
        assert not worker.is_alive(), f"{count} 项全 goal 候选未收敛（死循环回归）"
        degraded = result["value"]
        assert len(degraded) == count
        assert sum(len(item.text) for item in degraded) <= 2400
        assert all(item.text.startswith("目标") for item in degraded)


def test_user_layer_gives_latest_message_priority_share():
    """长会话下最新用户原文不能被均摊成几十字：它拿到优先份额。"""
    from Agent.runtime.session.conversation_context import _user_layer_text
    messages = [SimpleNamespace(role=SimpleNamespace(value="user"), sequence=seq,
                                content=f"消息{seq}：" + "内容" * 200,
                                structured_content=None)
                for seq in range(1, 41)]
    text = _user_layer_text(messages, 1600)
    rows = [line for line in text.splitlines() if line.startswith("{")]
    latest = next(row for row in rows if '"sequence":40' in row)
    older = next(row for row in rows if '"sequence":39' in row)
    assert len(latest) > len(older)
    assert len(latest) > 300


def test_user_layer_keeps_original_text_if_serialized_rows_fit():
    from Agent.runtime.session.conversation_context import _user_layer_text

    texts = [" 先看秦腔。", "讨论记录" * 160 + "最终改看皮影。 "]
    messages = [
        SimpleNamespace(role="user", sequence=i, content=text, structured_content=None)
        for i, text in enumerate(texts, 1)
    ]
    projection = _user_layer_text(messages, 1600)
    rows = [json.loads(line) for line in projection.split("\n")[1:]]
    assert [row["content"] for row in rows] == texts
    assert not any(row.get("truncated") for row in rows)
    assert _user_layer_text(messages, len(projection)) == projection


@pytest.mark.parametrize("limit", [1, 82, 128, 1600])
def test_user_layer_accounts_for_heading_and_json_escaping(limit):
    from Agent.runtime.session.conversation_context import _user_layer_text

    content = '原文"\\\t\n' * 1000
    message = SimpleNamespace(role="user", sequence=9, content=content, structured_content=None)
    text = _user_layer_text([message], limit)
    assert len(text) <= limit
    if limit >= 128:
        row = json.loads(text.split("\n")[1])
        assert row["sequence"] == 9 and row["truncated"] is True
        assert row["content"] and content.startswith(row["content"])


def test_user_layer_small_limit_never_overflows_for_plain_text():
    from Agent.runtime.session.conversation_context import _user_layer_text

    message = SimpleNamespace(role="user", sequence=1, content="字" * 100, structured_content=None)
    assert len(_user_layer_text([message], 82)) <= 82


def test_user_layer_retains_recent_correction_and_earlier_turns_under_pressure():
    from Agent.runtime.session.conversation_context import _user_layer_text

    messages = [
        SimpleNamespace(role="user", sequence=i, content="字" * 800, structured_content=None)
        for i in range(1, 41)
    ]
    messages[-1].content = "字" * 490 + "撤销预约" + "字" * 300
    text = _user_layer_text(messages, 1600)
    rows = [json.loads(line) for line in text.split("\n")[1:]]
    assert len(text) <= 1600
    assert "撤销预约" in rows[-1]["content"]
    assert [row["sequence"] for row in rows][-13:] == list(range(28, 41))
    assert all(row["truncated"] and row["content"] for row in rows)


def test_legacy_transcript_without_timestamp_does_not_acquire_read_time():
    from Agent.api_v1.schemas import TranscriptMessageResponse
    from Agent.infrastructure.persistence.transcript_store import _row_to_message
    from Agent.tools.conversation_history import build_conversation_history_reader

    threads, transcript, _, req = fixture()
    row = _row_to_message((req.thread_id, 15, str(uuid4()), "user", "明天看戏",
                           None, None, None, None))
    assert row.created_at is None
    assert TranscriptMessageResponse(**row.model_dump(mode="json")).created_at is None
    transcript.append(row)
    persistence = SimpleNamespace(thread_store=threads, transcript_store=transcript)
    tool = build_conversation_history_reader(lambda: SimpleNamespace(persistence=persistence))
    result = asyncio.run(tool.func(start_sequence=14, actor_user_id="owner", thread_id=req.thread_id))
    known, unknown = result["messages"]
    assert known["created_at"] == transcript.list_messages(req.thread_id)[13].created_at.isoformat()
    assert unknown["created_at"] is None
    assert unknown["content"] == "明天看戏"
