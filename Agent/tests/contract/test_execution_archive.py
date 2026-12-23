"""Native archive survives without a graph saver; private protocol stays private."""
import asyncio
import json

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from Agent.core.contracts import ContextOutput, EventType, InMemoryRuntimeEventStore, RunStatus, for_testing
from Agent.runtime import ControlledLoop, ModelResponse, RuntimeEventProjector, ToolExecutor, HarnessRuntimeError
from Agent.runtime.models.model import ToolCallRequest
from Agent.core.contracts.execution_archive import InMemoryExecutionArchive, archive_error, chain, EMPTY_DIGEST, entry_digest, validate_metadata
from Agent.runtime.execution.run_context import ExecutionHistoryReader
from Agent.runtime.checkpointing.tool_journal import InMemoryToolExecutionJournal
from Agent.runtime.loop.loop import checkpoint_thread_id
from Agent.tools.execution_history import build_execution_history_reader


SCOPE = dict(run_id="run", thread_id="thread", actor_user_id="owner")


def test_archive_prefix_is_append_only_and_pages_are_independent_copies():
    archive = InMemoryExecutionArchive()
    entries = [{"kind": "assistant", "content": "一"}, {"kind": "assistant", "content": "二"}]
    head = archive.sync(**SCOPE, entries=entries)
    assert archive.sync(**SCOPE, entries=entries[:1]) == head
    assert archive.sync(**SCOPE, entries=entries) == head
    page = archive.page(**SCOPE, start_index=0, limit=1)
    page.entries[0]["content"] = "修改副本"
    assert archive.page(**SCOPE, start_index=0, limit=1).entries[0]["content"] == "一"
    with pytest.raises(HarnessRuntimeError) as error:
        archive.sync(**SCOPE, entries=[{"kind": "assistant", "content": "改写"}])
    assert error.value.error.details["reason"] == "archive_conflict"
    with pytest.raises(HarnessRuntimeError):
        archive.page(**{**SCOPE, "actor_user_id": "other"}, start_index=0, limit=1)


def test_archive_metadata_rejects_noncontiguous_indices_even_with_valid_chain():
    digest = entry_digest('{}')
    first = chain(EMPTY_DIGEST, digest)
    second = chain(first, digest)
    with pytest.raises(HarnessRuntimeError):
        validate_metadata([(1, digest, first), (1, digest, second)], 2, second)


def test_loop_archives_tool_rounds_and_reader_survives_checkpoint_deletion():
    async def scenario():
        archive, journal, saver = InMemoryExecutionArchive(), InMemoryToolExecutionJournal(), InMemorySaver()
        events, calls = InMemoryRuntimeEventStore(), []
        class Model:
            async def step(self, request):
                calls.append(True)
                if len(calls) == 1:
                    return ModelResponse(content="模型第一段", done=False, token_usage=7,
                        continuation={"reasoning_content": "synthetic-private"})
                if len(calls) == 2:
                    return ModelResponse(tool_calls=[ToolCallRequest("read", "read_execution_history", {"limit": 1})], token_usage=7)
                assert request.pending_tool_results[0].content["entries"]
                assert "synthetic-private" not in json.dumps(request.pending_tool_results[0].content)
                return ModelResponse(content="最终回答", done=True, token_usage=7)
        try:
            result = await ControlledLoop(model=Model(), executor=ToolExecutor([build_execution_history_reader()], 10),
                projector=RuntimeEventProjector(events), limits=for_testing(), is_cancelled=lambda: False,
                actor_user_id="owner", checkpointer=saver, tool_journal=journal, execution_archive=archive).run(
                    run_id="run", thread_id="thread", user_input="测试", context=ContextOutput(thread_id="thread", sections=[], total_tokens=0))
            assert result.status is RunStatus.COMPLETED and len(calls) == 3
            count = archive.page(**SCOPE, start_index=0, limit=10).head.count
            assert count >= 3
            await saver.adelete_thread(checkpoint_thread_id("run"))
            reader = ExecutionHistoryReader([], **SCOPE, archive=archive)
            value = reader.read(**SCOPE, start_index=0, limit=10)
            assert value["total_entries"] == count and "模型第一段" in json.dumps(value, ensure_ascii=False)
            assert "synthetic-private" not in json.dumps(value)
        finally:
            await journal.aclose()
    asyncio.run(scenario())


def test_archive_failure_preserves_usage_and_cannot_become_done():
    async def scenario():
        class BrokenArchive(InMemoryExecutionArchive):
            def sync(self, **kwargs):
                if kwargs["entries"]:
                    raise OSError("private storage detail")
                return super().sync(**kwargs)
        class Model:
            async def step(self, request):
                return ModelResponse(content="已付费结果", done=True, token_usage=7)
        journal, events = InMemoryToolExecutionJournal(), InMemoryRuntimeEventStore()
        try:
            result = await ControlledLoop(model=Model(), executor=ToolExecutor([], 10),
                projector=RuntimeEventProjector(events), limits=for_testing(), is_cancelled=lambda: False,
                actor_user_id="owner", tool_journal=journal, execution_archive=BrokenArchive()).run(
                    run_id="run", thread_id="thread", user_input="测试", context=ContextOutput(thread_id="thread", sections=[], total_tokens=0))
            assert result.status is RunStatus.FAILED and result.total_tokens == 7
            assert result.error.error.details["reason"] == "archive_write_failed"
            assert not any(event.type is EventType.DONE for event in events.list_events("run"))
            assert "private storage detail" not in str([event.payload for event in events.list_events("run")])
        finally:
            await journal.aclose()
    asyncio.run(scenario())


def test_ahead_archive_without_completed_stage_proof_never_calls_model():
    async def scenario():
        archive, journal = InMemoryExecutionArchive(), InMemoryToolExecutionJournal()
        archive.sync(**SCOPE, entries=[{"kind": "assistant", "content": "已提交但节点结果未知"}])
        class Model:
            async def step(self, request): pytest.fail("An unknown stage cannot be generated again")
        try:
            result = await ControlledLoop(model=Model(), executor=ToolExecutor([], 10),
                projector=RuntimeEventProjector(InMemoryRuntimeEventStore()), limits=for_testing(), is_cancelled=lambda: False,
                actor_user_id="owner", tool_journal=journal, execution_archive=archive).run(
                    run_id="run", thread_id="thread", user_input="测试", context=ContextOutput(thread_id="thread", sections=[], total_tokens=0))
            assert result.status is RunStatus.FAILED and result.total_tokens == 0
            assert result.error.error.details["reason"] == "archive_ahead"
            assert archive.page(**SCOPE, start_index=0, limit=1).head.count == 1
        finally:
            await journal.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("originally_archived", [False, True])
def test_waiting_checkpoint_requires_original_archive_or_preserves_legacy_mode(originally_archived):
    async def scenario():
        archive, journal, saver, calls = InMemoryExecutionArchive(), InMemoryToolExecutionJournal(), InMemorySaver(), []
        class Model:
            async def step(self, request):
                calls.append(True)
                if len(calls) == 1:
                    return ModelResponse(request_interaction=True, interaction_prompt="请确认", token_usage=7)
                return ModelResponse(content="已确认", done=True, token_usage=7)
        def loop(port):
            return ControlledLoop(model=Model(), executor=ToolExecutor([], 10),
                projector=RuntimeEventProjector(InMemoryRuntimeEventStore()), limits=for_testing(), is_cancelled=lambda: False,
                actor_user_id="owner", tool_journal=journal, checkpointer=saver, execution_archive=port)
        try:
            result = await loop(archive if originally_archived else None).run(run_id="run", thread_id="thread",
                user_input="测试", context=ContextOutput(thread_id="thread", sections=[], total_tokens=0))
            assert result.status is RunStatus.WAITING_FOR_USER
            if originally_archived:
                with pytest.raises(HarnessRuntimeError) as error:
                    await loop(None).run(run_id="run", thread_id="thread", user_input="", resume_answer="确认")
                assert error.value.error.details["reason"] == "archive_unavailable" and len(calls) == 1
            else:
                result = await loop(archive).run(run_id="run", thread_id="thread", user_input="", resume_answer="确认")
                assert result.status is RunStatus.COMPLETED
                with pytest.raises(HarnessRuntimeError) as error:
                    archive.page(**SCOPE, start_index=0, limit=1)
                assert error.value.error.details["reason"] == "archive_missing"
        finally:
            await journal.aclose()
    asyncio.run(scenario())


def test_archive_commit_after_wall_clock_expiry_does_not_fail_completed_run(monkeypatch):
    """归档提交耗时越过墙钟：已完成的模型结果必须保留，不能被翻成 FAILED。

    真实验收 2026-12-19：正文已提示可「继续」，归档提交后的时限复查却把
    Run 映射为 failed 并丢失终态/恢复契约。墙钟由下一次模型调用前闸门
    负责体面收尾；归档提交本身成功即保留结果。
    """
    from datetime import timedelta
    # A：归档同步的时钟源在内核 execution 模块。
    from Agent.core.contracts import utc_now as _utc_now
    from Agent.runtime.loop.agent_kernel import execution as kernel_execution

    async def scenario():
        clock = [_utc_now()]
        monkeypatch.setattr(kernel_execution, "utc_now", lambda: clock[0])
        class Archive(InMemoryExecutionArchive):
            def sync(self, **kwargs):
                result = super().sync(**kwargs)
                if kwargs["entries"]:
                    clock[0] += timedelta(hours=1)
                return result
        class Model:
            async def step(self, request):
                return ModelResponse(content="原结果", done=True, token_usage=7)
        journal, archive = InMemoryToolExecutionJournal(), Archive()
        try:
            result = await ControlledLoop(model=Model(), executor=ToolExecutor([], 10),
                projector=RuntimeEventProjector(InMemoryRuntimeEventStore()), limits=for_testing(), is_cancelled=lambda: False,
                actor_user_id="owner", tool_journal=journal, execution_archive=archive).run(
                    run_id="run", thread_id="thread", user_input="测试", context=ContextOutput(thread_id="thread", sections=[], total_tokens=0))
            assert result.status is RunStatus.COMPLETED and result.total_tokens == 7
            assert result.content == "原结果"
            assert archive.page(**SCOPE, start_index=0, limit=1).head.count == 1
        finally:
            await journal.aclose()
    asyncio.run(scenario())
