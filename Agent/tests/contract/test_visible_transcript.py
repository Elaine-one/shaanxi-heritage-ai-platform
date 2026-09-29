"""Visible prose survives interactive pauses and failed/cancelled runs."""
import asyncio
from types import SimpleNamespace

from Agent.core.contracts import EventType, RunStatus
from Agent.runtime.transcript_output import persist_visible_output
from Agent.threads import InMemoryTranscriptRepository
from Agent.runtime import ModelResponse
from Agent.runtime.types import StartRunCommand, ResumeInteractionCommand
from test_persistent_harness import (
    _build_harness, _seed_thread, _start_and_wait_status, _resume_and_wait,
)


def test_interaction_body_and_answer_survive_resume_without_duplicate():
    async def scenario():
        harness, _, threads, transcript, _ = _build_harness([
            ModelResponse(content="武汉明天有雨。", request_interaction=True,
                          interaction_prompt="继续规划吗？", token_usage=1),
            ModelResponse(content="好的，继续。", done=True, token_usage=1),
        ])
        tid = _seed_thread(threads)
        handle, snapshot = await _start_and_wait_status(
            harness, StartRunCommand(thread_id=tid, user_input="天气？", actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER,
        )
        assert [m.content for m in transcript.list_messages(tid)] == [
            "天气？", "武汉明天有雨。", "继续规划吗？",
        ]
        await _resume_and_wait(harness, ResumeInteractionCommand(
            interaction_id=snapshot.interaction.interaction_id, answer="继续",
            actor_user_id="u1", run_id=handle.run_id,
        ))
        assert [m.content for m in transcript.list_messages(tid)] == [
            "天气？", "武汉明天有雨。", "继续规划吗？", "继续", "好的，继续。",
        ]
        await harness.aclose()
    asyncio.run(scenario())


def test_partial_stream_cancelled_is_persisted_once():
    transcript = InMemoryTranscriptRepository()
    run = SimpleNamespace(run_id="r", thread_id="t")
    events = SimpleNamespace(list_events=lambda _: [
        SimpleNamespace(type=EventType.CONTENT_DELTA, payload={"text": "已查到天气"})
    ])
    for _ in range(2):
        persist_visible_output(transcript=transcript, events=events, run=run,
                               status=RunStatus.CANCELLED, content="")
    messages = transcript.list_messages("t")
    assert len(messages) == 1 and messages[0].content == "已查到天气"
    assert messages[0].provenance["run_status"] == "cancelled"


def test_domain_tool_failure_keeps_actionable_code_and_does_not_retry():
    from Agent.core.contracts import ErrorCode, ToolDescriptor
    from Agent.runtime import HarnessRuntimeError, ToolExecutor
    from Agent.runtime.model import ToolCallRequest
    from Agent.runtime.tools import AsyncTool
    calls = []

    async def edit():
        calls.append(1)
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.PLANNING_DRAFT_CONFLICT, message="请先读取最新版本",
        )

    executor = ToolExecutor([AsyncTool(ToolDescriptor(
        name="edit", description="edit", input_schema={"type": "object"},
        timeout_seconds=1, retryable=True, idempotent=True,
    ), edit)], default_timeout_seconds=1)
    result = asyncio.run(executor.execute_one(
        ToolCallRequest(tool_call_id="call", name="edit", arguments={}), retry_limit=2,
    ))
    assert result.error_code is ErrorCode.PLANNING_DRAFT_CONFLICT
    assert result.error_message == "请先读取最新版本" and not result.retryable
    assert calls == [1]
