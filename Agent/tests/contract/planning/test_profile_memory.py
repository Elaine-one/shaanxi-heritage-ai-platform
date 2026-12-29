# -*- coding: utf-8 -*-
"""跨会话偏好长期记忆：Ask 明确偏好 → 已验证需求 → 长期记忆回归。

覆盖：
- 真实 Harness Ask 恢复后，模型经 update_draft 写入 special_requests，
  期间 Ask 文本不自动落草稿，长期记忆带 interaction/thread 来源写入；
- 新建 Thread 读取同一用户记忆并进入模型上下文；
- 用户隔离、来源 Thread 删除回收、同字段覆盖更新；
- 模型推断/暂置/撤销/自由消息不写入；pace/interests 与规划需求写入不退化。
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone

import pytest
from types import SimpleNamespace

from langgraph.store.memory import InMemoryStore

from Agent.core.contracts import (
    HarnessDependencies, InMemoryRuntimeEventStore, RunStatus, for_testing,
    new_thread_id,
)
from Agent.domain.planning_draft.planning import TravelPlanningCoordinator
from Agent.orchestration.planning_interaction import build_interaction_answer_sink
from Agent.personalization.store_memory import BaseStoreUserMemory
from Agent.runtime import (
    InMemoryHeritageHarness, ModelResponse, ResumeInteractionCommand,
    StartRunCommand, ToolExecutor, default_context_assembler,
    default_transcript_resolver,
)
from Agent.runtime.lifecycle.thread_deletion import ThreadDeletionCoordinator
from Agent.runtime.session.context_binding import (
    assemble_run_context, build_context_request, load_user_memory_facts,
)
from Agent.threads import InMemoryTranscriptRepository, InMemoryThreadRepository, ThreadMetadata
from Agent.tools.agent_tools import build_start_planning_tool, build_update_draft_tool
from Agent.tests.contract._runtime_fakes import (
    FakeModel, catalog_for_executor, tool_call,
)
from Agent.tests.contract.runtime.test_agent_tools import FakeDraftStore

_TODAY = date(2026, 12, 19)


def _draft(thread_id: str, actor: str = "u1"):
    return TravelPlanningCoordinator.create_draft(
        draft_id="draft-1", thread_id=thread_id, actor_user_id=actor,
        favorites=(), selected_ids=(), today=_TODAY,
    )


def _ask_context(answer: str, interaction_id: str, *,
                 message: str = "帮我规划行程") -> dict:
    return {
        "_today": _TODAY.isoformat(),
        "_user_evidence": [
            {"kind": "message", "text": message},
            {"kind": "ask_answer", "question_id": "special",
             "field": "special_requests",
             "prompt": "有什么饮食或行动上的特殊要求？",
             "answer": answer, "interaction_id": interaction_id,
             "answered_at": datetime.now(timezone.utc).isoformat()},
        ],
    }


class _HarnessStub:
    def __init__(self, interaction):
        self._interaction = interaction

    async def get_run(self, run_id):
        return SimpleNamespace(interaction=self._interaction)


async def _write_special_request(
    memory: BaseStoreUserMemory, *, actor: str, thread_id: str,
    answer: str, interaction_id: str, answered_at: str | None = None,
) -> tuple[dict, FakeDraftStore]:
    store = FakeDraftStore(_draft(thread_id, actor))
    tool = build_update_draft_tool(
        lambda: store, user_memory_resolver=lambda: memory)
    context = _ask_context(answer, interaction_id)
    if answered_at:
        context["_user_evidence"][-1]["answered_at"] = answered_at
    out = await tool.func(
        draft_id="draft-1",
        fields={"special_requests": {"value": answer, "quote": answer, "remember": True}},
        actor_user_id=actor,
        execution_context=context,
    )
    return out, store


def test_ask_resume_then_verified_update_writes_special_memory():
    """真实 Harness：Ask 明示特殊偏好，模型 update_draft 验证后写长期记忆。"""
    async def run():
        memory = BaseStoreUserMemory(InMemoryStore())
        thread_id = new_thread_id()
        draft = _draft(thread_id)
        store = FakeDraftStore(draft)
        model = FakeModel([
            ModelResponse(
                request_interaction=True,
                interaction_prompt="有什么饮食或行动上的特殊要求？",
                interaction_field="special_requests",
                interaction_allow_free_text=True,
                token_usage=1,
            ),
            ModelResponse(tool_calls=[tool_call(
                "upd-1", "update_draft", draft_id="draft-1",
                fields={"special_requests": {
                    "value": "不吃辣", "quote": "不吃辣", "remember": True}},
            )], token_usage=1),
            ModelResponse(content="已记录你的特殊要求。", done=True, token_usage=1),
        ])
        # 绑定真实工具：Ask 文本不自动写草稿，模型提交明确的长期偏好命题后写记忆。
        executor = ToolExecutor(
            [build_update_draft_tool(
                lambda: store, user_memory_resolver=lambda: memory)],
            default_timeout_seconds=10,
        )
        thread_repo = InMemoryThreadRepository()
        transcript_repo = InMemoryTranscriptRepository()
        recovery_store = __import__(
            "Agent.threads", fromlist=["MemoryRecoveryStore"]
        ).MemoryRecoveryStore()
        thread_repo.create(ThreadMetadata(thread_id=thread_id, user_id="u1"))
        deps = HarnessDependencies(
            limits=for_testing(),
            event_store=InMemoryRuntimeEventStore(),
            tool_catalog=catalog_for_executor(executor),
            context_assembler=default_context_assembler(
                transcript_resolver=default_transcript_resolver(
                    thread_repo=thread_repo,
                    transcript_repo=transcript_repo,
                )
            ),
            model_factory=None,
            checkpoint_provider=recovery_store._provider,
        )
        harness = InMemoryHeritageHarness(
            deps=deps, thread_repo=thread_repo,
            transcript_repo=transcript_repo,
            recovery_store=recovery_store, model=model, executor=executor,
        )
        handle = await harness.start_run(StartRunCommand(
            thread_id=thread_id, user_input="帮我规划行程", actor_user_id="u1"))
        snapshot = None
        for _ in range(200):
            snapshot = await harness.get_run(handle.run_id)
            if snapshot.status is RunStatus.WAITING_FOR_USER:
                break
            await asyncio.sleep(0.01)
        assert snapshot.status is RunStatus.WAITING_FOR_USER
        interaction_id = snapshot.interaction.interaction_id
        await harness.resume_interaction(ResumeInteractionCommand(
            interaction_id=interaction_id, answer="不吃辣",
            actor_user_id="u1", run_id=handle.run_id))
        final = None
        for _ in range(300):
            final = await harness.get_run(handle.run_id)
            if final.status in (RunStatus.COMPLETED, RunStatus.FAILED):
                break
            await asyncio.sleep(0.01)
        assert final.status is RunStatus.COMPLETED
        assert store._draft.requirements.entries["special_requests"] == {
            "value": "不吃辣", "source": "user_input"}
        facts = await memory.get_facts("u1")
        assert [fact.content for fact in facts] == ["特殊限制：不吃辣"]
        assert facts[0].source_interaction_id == interaction_id
        assert facts[0].source_thread_id == thread_id
        assert facts[0].source_message_id is None
        assert facts[0].has_provenance is True

    asyncio.run(run())


def test_ask_sink_does_not_auto_write_open_text_or_memory():
    """Ask 文本字段取消自动落库：sink 不写草稿、不写记忆，交由模型验证。"""
    async def run():
        memory = BaseStoreUserMemory(InMemoryStore())
        thread_id = "th-ask-only"
        store = FakeDraftStore(_draft(thread_id))
        sink = build_interaction_answer_sink(store, user_memory=memory)
        interaction = SimpleNamespace(
            field="special_requests", thread_id=thread_id,
            interaction_id="ix-1", prompt="特殊要求？", options=[],
        )
        await sink(_HarnessStub(interaction), "run-1", "不吃辣", "u1")
        assert store._draft.requirements.value_of("special_requests") is None
        assert await memory.get_facts("u1") == []

    asyncio.run(run())


def test_start_planning_after_ask_writes_special_memory():
    """Ask 先于草稿创建时，模型 start_planning 命题写入同时沉淀记忆。"""
    async def run():
        memory = BaseStoreUserMemory(InMemoryStore())
        store = FakeDraftStore(None)
        tool = build_start_planning_tool(
            lambda: store, user_memory_resolver=lambda: memory)
        context = _ask_context("我长期需要无障碍路线", "ix-start")
        context["planning_favorites"] = {
            "actor_user_id": "u1", "status": "available", "items": ()}
        out = await tool.func(
            actor_user_id="u1", thread_id="th-start",
            fields={"special_requests": {
                "value": "我长期需要无障碍路线", "quote": "我长期需要无障碍路线", "remember": True}},
            execution_context=context,
        )
        assert out["ok"] is True and out["created"] is True
        assert store._draft.requirements.entries["special_requests"] == {
            "value": "我长期需要无障碍路线", "source": "user_input"}
        facts = await memory.get_facts("u1")
        assert [fact.content for fact in facts] == ["特殊限制：我长期需要无障碍路线"]
        assert facts[0].source_interaction_id == "ix-start"
        assert facts[0].source_thread_id == "th-start"

    asyncio.run(run())


def test_special_memory_recalled_in_new_thread():
    """同一用户新建 Thread：长期记忆经 USER_MEMORY 上下文正常召回。"""
    async def run():
        memory = BaseStoreUserMemory(InMemoryStore())
        out, _store = await _write_special_request(
            memory, actor="u1", thread_id="th-src",
            answer="不吃辣", interaction_id="ix-recall",
        )
        assert out["ok"] is True
        facts = await load_user_memory_facts(
            user_memory=memory, actor_user_id="u1")
        assert [fact.content for fact in facts] == ["特殊限制：不吃辣"]
        thread_repo = InMemoryThreadRepository()
        transcript_repo = InMemoryTranscriptRepository()
        new_thread = new_thread_id()
        thread_repo.create(ThreadMetadata(thread_id=new_thread, user_id="u1"))
        request = build_context_request(
            thread_id=new_thread, actor_user_id="u1",
            user_input="帮我安排行程", transcript_repo=transcript_repo,
            plan_repo=None, limits=for_testing(), memory_facts=facts,
        )
        assembler = default_context_assembler(
            transcript_resolver=default_transcript_resolver(
                thread_repo=thread_repo, transcript_repo=transcript_repo))
        output = assemble_run_context(
            context_assembler=assembler, request=request)
        memory_sections = [
            section for section in output.sections
            if "user_memory" in str(section.get("source", ""))
        ]
        assert memory_sections
        assert "特殊限制：不吃辣" in str(memory_sections[0].get("text", ""))

    asyncio.run(run())


def test_special_memory_isolated_between_users():
    async def run():
        memory = BaseStoreUserMemory(InMemoryStore())
        await _write_special_request(
            memory, actor="u1", thread_id="th-u1",
            answer="不吃辣", interaction_id="ix-u1",
        )
        await _write_special_request(
            memory, actor="u2", thread_id="th-u2",
            answer="素食", interaction_id="ix-u2",
        )
        assert [fact.content for fact in await memory.get_facts("u1")] == [
            "特殊限制：不吃辣"]
        assert [fact.content for fact in await memory.get_facts("u2")] == [
            "特殊限制：素食"]

    asyncio.run(run())


def test_special_memory_overwrites_and_retracts_with_source_thread():
    async def run():
        memory = BaseStoreUserMemory(InMemoryStore())
        await _write_special_request(
            memory, actor="u1", thread_id="th-src",
            answer="不吃辣", interaction_id="ix-old", answered_at="2026-12-19T16:00:00Z",
        )
        await _write_special_request(
            memory, actor="u1", thread_id="th-src",
            answer="不吃辣不吃海鲜", interaction_id="ix-new", answered_at="2026-12-19T17:00:00Z",
        )
        facts = await memory.get_facts("u1")
        assert len(facts) == 1
        assert facts[0].content == "特殊限制：不吃辣不吃海鲜"
        assert facts[0].source_interaction_id == "ix-new"
        owners = SimpleNamespace(
            run_store=SimpleNamespace(
                list_by_thread=lambda tid: (
                    [SimpleNamespace(user_id="u1", actor_user_id=None)]
                    if tid == "th-src" else []
                )
            ),
            user_memory=memory,
        )
        coordinator = SimpleNamespace(_owners=owners)
        steps: dict = {}
        failed = await ThreadDeletionCoordinator._retract_memory(
            coordinator, "th-src", steps)
        assert failed is False
        assert steps["memory_facts"] == {"retracted": 1}
        assert await memory.get_facts("u1") == []

    asyncio.run(run())


def test_non_verified_sources_do_not_write_special_memory():
    """模型推断/暂置/撤销/自由消息不固化为长期偏好。"""
    async def run():
        memory = BaseStoreUserMemory(InMemoryStore())
        store = FakeDraftStore(_draft("th-free"))
        tool = build_update_draft_tool(
            lambda: store, user_memory_resolver=lambda: memory)
        free = await tool.func(
            draft_id="draft-1",
            fields={"special_requests": {
                "value": "不安排购物", "quote": "不安排购物"}},
            actor_user_id="u1",
            execution_context={"_today": _TODAY.isoformat(),
                               "_user_input": "不安排购物"},
        )
        assert free["ok"] is True
        assert store._draft.requirements.entries["special_requests"] == {
            "value": "不安排购物", "source": "user_input"}
        assert await memory.get_facts("u1") == []
        inferred = await tool.func(
            draft_id="draft-1", fields={},
            assumptions={"special_requests": {"value": "少走路"}},
            actor_user_id="u1",
            execution_context={"_today": _TODAY.isoformat(),
                               "_user_input": "帮我安排"},
        )
        assert inferred["ok"] is True
        assert await memory.get_facts("u1") == []
        deferred = await tool.func(
            draft_id="draft-1", fields={},
            defer={"special_requests": {"quote": "特殊要求先不定", "expected_value": "不安排购物"}},
            actor_user_id="u1",
            execution_context=_ask_context("特殊要求先不定", "ix-defer"),
        )
        assert deferred["ok"] is True
        assert deferred["deferred"] == ["special_requests"]
        withdrawn = await tool.func(
            draft_id="draft-1", fields={},
            withdraw={"special_requests": {"quote": "特殊要求不要了", "expected_value": None}},
            actor_user_id="u1",
            execution_context=_ask_context("特殊要求不要了", "ix-withdraw"),
        )
        assert withdrawn["ok"] is True
        assert await memory.get_facts("u1") == []

    asyncio.run(run())


def test_pace_interests_and_planning_requirement_writes_unchanged():
    async def run():
        memory = BaseStoreUserMemory(InMemoryStore())
        store = FakeDraftStore(_draft("th-reg"))
        sink = build_interaction_answer_sink(store, user_memory=memory)
        await sink(
            _HarnessStub(SimpleNamespace(
                field="pace", thread_id="th-reg", interaction_id="ix-pace",
                prompt="节奏？", options=["轻松悠闲", "劳逸结合"],
            )), "run-1", "轻松悠闲", "u1")
        await sink(
            _HarnessStub(SimpleNamespace(
                field="interests", thread_id="th-reg", interaction_id="ix-int",
                prompt="偏好？", options=[],
            )), "run-1", "摄影、手作工艺", "u1")
        entries = store._draft.requirements.entries
        assert entries["pace"] == {"value": "relaxed", "source": "choice_card"}
        assert entries["interests"]["value"] == ("photography", "crafts")
        facts = await memory.get_facts("u1")
        assert {fact.content for fact in facts} == {
            "主题偏好：摄影、手作工艺", "节奏偏好：轻松悠闲"}
        tool = build_update_draft_tool(
            lambda: store, user_memory_resolver=lambda: memory)
        context = _ask_context("不吃辣", "ix-special", message="帮我规划4天")
        context["_user_evidence"].append({"kind": "message", "text": "玩4天"})
        out = await tool.func(
            draft_id="draft-1",
            fields={
                "special_requests": {"value": "不吃辣", "quote": "不吃辣", "remember": True},
                "travel_days": {"value": 4, "quote": "玩4天",
                                "kind": "day_count"},
            },
            actor_user_id="u1", execution_context=context,
        )
        assert out["ok"] is True
        req = store._draft.requirements
        assert req.value_of("special_requests") == "不吃辣"
        assert req.value_of("travel_days") == 4
        facts = await memory.get_facts("u1")
        assert {fact.content for fact in facts} == {
            "特殊限制：不吃辣", "主题偏好：摄影、手作工艺", "节奏偏好：轻松悠闲"}

    asyncio.run(run())


def test_memory_uses_only_the_selected_bounded_answer_and_preserves_existing_fact():
    async def run():
        memory = BaseStoreUserMemory(InMemoryStore())
        store = FakeDraftStore(_draft("th-a"))
        tool = build_update_draft_tool(lambda: store, user_memory_resolver=lambda: memory)

        async def update(ctx, claim):
            return await tool.func(
                draft_id="draft-1", actor_user_id="u1", thread_id="th-a",
                fields={"special_requests": claim}, execution_context=ctx)

        original = _ask_context("一直不吃辣，" + "附" * 230, "source")
        original["_user_evidence"][-1]["answered_at"] = "2026-12-20T08:00:00Z"
        original["_user_evidence"].insert(1, {
            "kind": "ask_answer", "answer": "", "field": "special_requests"})
        claim = {"quote": "一直不吃辣", "value": "一直不吃辣", "remember": True}
        out = await update(original, claim)
        assert out["provenance"] == {"special_requests": 1}
        fact, = await memory.get_facts("u1")
        assert fact.content == "特殊限制：一直不吃辣"
        assert fact.source_interaction_id == "source"
        await update(_ask_context("仅这次少走路", "trip"),
                     {"quote": "仅这次少走路", "value": "仅这次少走路"})
        assert store._draft.requirements.value_of("special_requests") == "仅这次少走路"
        assert await memory.get_facts("u1") == [fact]

        second = _ask_context("少走路，少爬山", "old")
        second["_user_evidence"].append(dict(kind="ask_answer", field="",
            answer="这次只想少走路", interaction_id="new",
            answered_at=datetime.now(timezone.utc).isoformat()))
        out = await update(second, {"quote": "少走路", "value": "少走路", "remember": True})
        assert out["provenance"] == {"special_requests": 2}
        assert await memory.get_facts("u1") == [fact]
        later = _ask_context("一向不吃海鲜", "other")
        later["_user_evidence"][-1]["answered_at"] = "2026-12-20T09:00:00Z"
        await update(later, dict(quote="一向不吃海鲜", value="一向不吃海鲜", remember=True))
        await update(original, claim)
        latest, = await memory.get_facts("u1")
        assert latest.source_interaction_id == "other"
        for action in ("defer", "withdraw"):
            text = "特殊要求先不定" if action == "defer" else "撤销暂置"
            result = await tool.func(
                draft_id="draft-1", fields={}, actor_user_id="u1",
                thread_id="th-a", execution_context=_ask_context(text, action),
                **{action: {"special_requests": {
                    "quote": text, "expected_value": "一直不吃辣" if action == "defer" else None}}})
            assert result["changed"] and not result.get("rejected")
            assert await memory.get_facts("u1") == [latest]
    asyncio.run(run())


def test_update_rejects_same_owner_other_thread_before_writing():
    from Agent.core.contracts import ErrorCode, HarnessRuntimeError

    async def run():
        memory = BaseStoreUserMemory(InMemoryStore())
        draft = _draft("th-b")
        store = FakeDraftStore(draft)
        tool = build_update_draft_tool(lambda: store, user_memory_resolver=lambda: memory)
        with pytest.raises(HarnessRuntimeError) as caught:
            await tool.func(draft_id="draft-1", actor_user_id="u1", thread_id="th-a",
                fields={"special_requests": dict(value="一直不吃辣", quote="一直不吃辣", remember=True)},
                execution_context=_ask_context("一直不吃辣", "ix"))
        assert caught.value.code == ErrorCode.THREAD_FORBIDDEN
        assert store._draft is draft
        assert await memory.get_facts("u1") == []
    asyncio.run(run())
