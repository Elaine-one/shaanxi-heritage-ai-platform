"""Visible prose survives interactive pauses and failed/cancelled runs."""
import asyncio
from types import SimpleNamespace

from Agent.core.contracts import ErrorCode, EventType, RunStatus
from Agent.runtime.presentation.transcript_output import (
    failure_notice_text, persist_failure_notice, persist_visible_output,
)
from Agent.threads import InMemoryTranscriptRepository
from Agent.runtime import HarnessRuntimeError, ModelResponse
from Agent.runtime.execution.types import StartRunCommand, ResumeInteractionCommand
from Agent.tests.contract.persistence.test_persistent_harness import (
    _build_harness, _seed_thread, _start_and_wait_status, _resume_and_wait,
)


def test_report_draft_invalid_failure_notice_is_specific():
    """新增终止码必须有面向用户的固定文案，不能回退到裸错误码。"""
    text = failure_notice_text("REPORT_DRAFT_INVALID")
    assert "先补充行程再重新生成" in text
    assert "REPORT_DRAFT_INVALID" not in text


def test_unknown_failure_notice_hides_error_code():
    """兜底文案不回显错误码（码留在诊断记录）。"""
    text = failure_notice_text("SOME_INTERNAL_CODE")
    assert "SOME_INTERNAL_CODE" not in text
    assert "已记录的内容不会丢失" in text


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
    from Agent.runtime.models.model import ToolCallRequest
    from Agent.runtime.tooling.tools import AsyncTool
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


def test_success_is_never_committed_before_visible_output_is_stored():
    async def scenario():
        harness, runs, threads, transcript, _ = _build_harness([
            ModelResponse(content="必须先保存的回复", done=True, token_usage=1)])
        tid = _seed_thread(threads)
        transition = runs.transition
        def checked(run_id, **kwargs):
            if kwargs.get("target_status") is RunStatus.COMPLETED:
                assert any(m.run_id == run_id and m.content == "必须先保存的回复"
                           for m in transcript.list_messages(tid))
            return transition(run_id, **kwargs)
        runs.transition = checked
        _, snapshot = await _start_and_wait_status(harness,
            StartRunCommand(thread_id=tid, user_input="你好", actor_user_id="u1"), RunStatus.COMPLETED)
        assert snapshot.status is RunStatus.COMPLETED
        await harness.aclose()
    asyncio.run(scenario())


def test_output_persistence_failure_is_failed_and_original_public_events_survive():
    async def scenario():
        harness, _, threads, transcript, _ = _build_harness([
            ModelResponse(content="不能丢失的回复", done=True, token_usage=1)])
        tid = _seed_thread(threads)
        append = transcript.append
        def fail_assistant(message):
            if message.role.value == "assistant":
                raise RuntimeError("模拟存储失败，不应泄露")
            return append(message)
        transcript.append = fail_assistant
        handle, snapshot = await _start_and_wait_status(harness,
            StartRunCommand(thread_id=tid, user_input="你好", actor_user_id="u1"), RunStatus.FAILED)
        assert snapshot.error_code.value == "TOOL_ERROR"
        saved_events = await harness.stream_run(handle.run_id)
        assert any(e.type is EventType.ERROR and e.payload.get("reason") == "output_persistence_failed"
                   for e in saved_events)
        assert any(e.type is EventType.CONTENT_DELTA and e.payload.get("text") == "不能丢失的回复" for e in saved_events)
        assert "模拟存储失败" not in str([e.payload for e in saved_events])
        assert not any(e.type is EventType.DONE for e in saved_events)
        await harness.aclose()
    asyncio.run(scenario())


def test_internal_vocabulary_is_redacted_in_transcript_and_events():
    async def scenario():
        harness, _, threads, transcript, _ = _build_harness([
            ModelResponse(
                # 首句是正常内容（不被当叙述丢弃），内部词汇在后面照常替换。
                content="三条主线如下。我会读取工作稿和技能说明，再把行程写入工作稿。",
                done=True, token_usage=1,
            ),
        ])
        tid = _seed_thread(threads)
        handle, snapshot = await _start_and_wait_status(
            harness,
            StartRunCommand(thread_id=tid, user_input="帮我安排行程", actor_user_id="u1"),
            RunStatus.COMPLETED,
        )
        content = [m.content for m in transcript.list_messages(tid)
                   if m.role.value == "assistant"]
        assert content and "技能" not in "".join(content)
        assert "工作稿" not in "".join(content)
        assert "当前行程" in "".join(content)
        events = await harness.stream_run(handle.run_id)
        streamed = "".join(
            str(event.payload.get("text") or "")
            for event in events if event.type is EventType.CONTENT_DELTA
        )
        assert "技能" not in streamed and "工作稿" not in streamed
        await harness.aclose()
    asyncio.run(scenario())


def test_failure_notice_is_one_fixed_system_message():
    transcript = InMemoryTranscriptRepository()
    run = SimpleNamespace(run_id="r-fail", thread_id="t-fail")
    for _ in range(2):
        persist_failure_notice(transcript=transcript, run=run,
                               status=RunStatus.FAILED,
                               error_code="RUN_LIMIT_EXCEEDED")
    messages = transcript.list_messages("t-fail")
    assert len(messages) == 1
    assert messages[0].role.value == "system"
    assert messages[0].provenance == {
        "kind": "run_failure", "run_status": "failed",
        "error_code": "RUN_LIMIT_EXCEEDED",
    }
    assert "执行上限" in messages[0].content
    # ：旧文案"最后一条输入未生效"被需求保存事实否定；
    # "新开对话继续"会让用户失去当前上下文，均移除。
    assert "最后一条输入未生效" not in messages[0].content
    assert "新开对话" not in messages[0].content
    # 执行轮次/错误码不进用户文案。
    assert "步数" not in messages[0].content
    assert "工具轮" not in messages[0].content
    assert "RUN_LIMIT_EXCEEDED" not in messages[0].content
    assert "还没有完成" in messages[0].content


def test_failure_notice_carries_failure_phase_process_summary():
    from datetime import datetime, timedelta, timezone
    from Agent.core.contracts import RuntimeEvent

    base = datetime(2026, 12, 15, 10, 4, 45, tzinfo=timezone.utc)
    rows = [
        RuntimeEvent(run_id="r", thread_id="t", event_id=1,
                     type=EventType.CONTENT_DELTA, timestamp=base,
                     payload={"text": "问题"}),
        RuntimeEvent(run_id="r", thread_id="t", event_id=2,
                     type=EventType.INTERACTION_REQUEST,
                     timestamp=base + timedelta(seconds=5), payload={}),
        RuntimeEvent(run_id="r", thread_id="t", event_id=3,
                     type=EventType.TOOL_CALL,
                     timestamp=base + timedelta(seconds=86),
                     payload={"tool_call_id": "c1",
                              "name": "query_heritage_graph"}),
        RuntimeEvent(run_id="r", thread_id="t", event_id=4,
                     type=EventType.TOOL_RESULT,
                     timestamp=base + timedelta(seconds=87),
                     payload={"tool_call_id": "c1", "ok": True}),
        RuntimeEvent(run_id="r", thread_id="t", event_id=5,
                     type=EventType.ERROR,
                     timestamp=base + timedelta(seconds=445),
                     payload={"code": "RUN_LIMIT_EXCEEDED"}),
    ]
    store = SimpleNamespace(list_events=lambda _run_id: rows)
    transcript = InMemoryTranscriptRepository()
    run = SimpleNamespace(run_id="r", thread_id="t")
    persist_failure_notice(transcript=transcript, run=run,
                           status=RunStatus.FAILED,
                           error_code="RUN_LIMIT_EXCEEDED", events=store)
    notice = transcript.list_messages("t")[0]
    presentation = notice.provenance["presentation"]
    assert presentation["status"] == "failed"
    assert list(presentation["commentary"]) == []
    assert presentation["elapsed_ms"] == 359000
    assert [dict(item) for item in presentation["tools"]] == [{
        "id": "c1", "name": "query_heritage_graph", "status": "completed",
    }]


def test_failed_run_leaves_a_failure_notice_in_transcript():
    class FailingModel:
        async def step(self, request):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.RUN_LIMIT_EXCEEDED,
                message="测试：达到单次上限",
            )

    async def scenario():
        harness, _, threads, transcript, _ = _build_harness(model=FailingModel())
        tid = _seed_thread(threads)
        await _start_and_wait_status(
            harness,
            StartRunCommand(thread_id=tid, user_input="请生成攻略", actor_user_id="u1"),
            RunStatus.FAILED,
        )
        notices = [m for m in transcript.list_messages(tid)
                   if (m.provenance or {}).get("kind") == "run_failure"]
        assert len(notices) == 1
        assert notices[0].provenance["error_code"] == "RUN_LIMIT_EXCEEDED"
        assert notices[0].run_id
        assert "执行上限" in notices[0].content
        assert "RUN_LIMIT_EXCEEDED" not in notices[0].content
        await harness.aclose()
    asyncio.run(scenario())
