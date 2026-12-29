# -*- coding: utf-8 -*-
"""HeritageHarness 集成测试（正式规格 §4/§6）。

覆盖：start_run/get_run/cancel_run/resume_interaction/recover_thread、
THREAD_BUSY、幂等 cancel、同 Run resume、Transcript/Recovery 边界与
checkpoint 所有权。使用 fake model/tool，不触碰真实外部服务。
"""

import asyncio

import pytest

from Agent.core.contracts import (
    ErrorCode,
    HarnessDependencies,
    InMemoryRuntimeEventStore,
    RunStatus,
    ThreadStatus,
    for_testing,
    new_thread_id,
)
from Agent.runtime import (
    HarnessRuntimeError,
    InMemoryHeritageHarness,
    ModelResponse,
    StartRunCommand,
    ToolExecutor,
    default_context_assembler,
    default_transcript_resolver,
)
from Agent.threads import (
    InMemoryThreadRepository,
    InMemoryTranscriptRepository,
    MemoryRecoveryStore,
    MessageRole,
    RecoveryState,
    ThreadMetadata,
)

from Agent.tests.contract._runtime_fakes import FakeModel, catalog_for_executor, make_tool


async def _noop(**kwargs):
    return {"ok": True}


def _build_harness(model=None, tools=None, *, user_memory=None):
    model = model or FakeModel([
        ModelResponse(content="回答", token_usage=5),
        ModelResponse(done=True, token_usage=5),
    ])
    thread_repo = InMemoryThreadRepository()
    transcript_repo = InMemoryTranscriptRepository()
    recovery_store = MemoryRecoveryStore()
    executor = ToolExecutor(tools or [], default_timeout_seconds=10)
    deps = HarnessDependencies(
        limits=for_testing(),
        event_store=InMemoryRuntimeEventStore(),
        tool_catalog=catalog_for_executor(executor),
        context_assembler=default_context_assembler(
            transcript_resolver=default_transcript_resolver(
                thread_repo=thread_repo, transcript_repo=transcript_repo,
            )
        ),
        model_factory=None,
        user_memory=user_memory,
        checkpoint_provider=recovery_store._provider,
    )
    harness = InMemoryHeritageHarness(
        deps=deps,
        thread_repo=thread_repo,
        transcript_repo=transcript_repo,
        recovery_store=recovery_store,
        model=model,
        executor=executor,
    )
    return harness, thread_repo, transcript_repo, recovery_store


def _seed_thread(thread_repo, *, user_id="u1"):
    tid = new_thread_id()
    thread_repo.create(ThreadMetadata(thread_id=tid, user_id=user_id))
    return tid


class TestHarnessLifecycle:
    def test_delete_retracts_only_memory_from_owned_thread(self):
        from Agent.personalization import InMemoryUserMemory, UserMemoryFact

        async def run():
            memory = InMemoryUserMemory()
            harness, threads, _, _ = _build_harness(user_memory=memory)
            source, other = _seed_thread(threads), _seed_thread(threads)
            for number, tid in enumerate((source, other)):
                await memory.put_fact(UserMemoryFact(
                    user_id="u1", fact_id=f"f{number}", content="摄影",
                    source_thread_id=tid, source_interaction_id=f"ix{number}"))
            with pytest.raises(HarnessRuntimeError) as error:
                await harness.delete_thread(source, "intruder")
            assert error.value.code is ErrorCode.THREAD_FORBIDDEN
            deleted = await harness.delete_thread(source, "u1")
            assert deleted.cleanup_complete
            assert deleted.steps["memory_facts"] == {"retracted": 1}
            assert [f.source_thread_id for f in await memory.get_facts("u1")] == [other]
            assert (await harness.delete_thread(source, "u1")).cleanup_complete

        asyncio.run(run())

    def test_delete_memory_failure_is_retryable_after_revocation(self):
        from unittest.mock import AsyncMock

        async def run():
            memory = AsyncMock()
            memory.retract_thread_facts.side_effect = [RuntimeError("private"), 1]
            harness, threads, _, _ = _build_harness(user_memory=memory)
            tid = _seed_thread(threads)
            failed = await harness.delete_thread(tid, "u1")
            assert failed.access_revoked and not harness.is_thread_active(tid)
            assert failed.phase == "blocked" and not failed.cleanup_complete
            assert failed.blocked_reason == "owner_cleanup_failed"
            assert "private" not in str(failed)
            assert (await harness.delete_thread(tid, "u1")).cleanup_complete

        asyncio.run(run())

    def test_active_run_cannot_race_memory_retraction(self):
        from Agent.personalization import InMemoryUserMemory, UserMemoryFact
        from Agent.tests.contract._runtime_fakes import GatedModel

        async def run():
            memory = InMemoryUserMemory()
            model = GatedModel(ModelResponse(content="完成", done=True))
            harness, threads, _, _ = _build_harness(model=model, user_memory=memory)
            tid = _seed_thread(threads)
            handle = await harness.start_run(StartRunCommand(
                thread_id=tid, actor_user_id="u1", user_input="帮我规划"))
            await asyncio.wait_for(model.entered.wait(), 5)
            blocked = await harness.delete_thread(tid, "u1")
            assert blocked.blocked_reason == "execution_still_active"
            assert not blocked.cleanup_complete
            await memory.put_fact(UserMemoryFact(
                fact_id="f1", user_id="u1", content="摄影",
                source_interaction_id="ix1", source_thread_id=tid))
            model.gate.set()
            await harness.cancel_run(handle.run_id, "u1")
            assert (await harness.delete_thread(tid, "u1")).cleanup_complete
            assert await memory.get_facts("u1") == []

        asyncio.run(run())

    def test_start_get_run_lifecycle(self):
        harness, trepo, _, _ = _build_harness()
        tid = _seed_thread(trepo)

        async def _scenario():
            # 后台执行 task 与 start_run 必须同 loop（ 起循环体含
            # 真实 await 点，跨 asyncio.run 驱动会随旧 loop 关闭被取消）。
            handle = await harness.start_run(
                StartRunCommand(thread_id=tid, user_input="你好", actor_user_id="u1"),
            )
            await asyncio.sleep(0.05)  # 等待后台 loop 完成
            return handle, await harness.get_run(handle.run_id)

        handle, snap = asyncio.run(_scenario())
        assert handle.thread_id == tid
        assert snap.status in (RunStatus.RUNNING, RunStatus.COMPLETED)
        assert snap.thread_id == tid

    def test_run_not_found(self):
        harness, _, _, _ = _build_harness()
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(harness.get_run("no-such-run"))
        assert exc.value.code is ErrorCode.RUN_NOT_FOUND

    def test_thread_not_found(self):
        harness, _, _, _ = _build_harness()
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(harness.start_run(
                StartRunCommand(thread_id="missing", user_input="x", actor_user_id="u1"),
            ))
        assert exc.value.code is ErrorCode.THREAD_NOT_FOUND

    def test_thread_forbidden_wrong_owner(self):
        harness, trepo, _, _ = _build_harness()
        tid = _seed_thread(trepo, user_id="owner")
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(harness.start_run(
                StartRunCommand(thread_id=tid, user_input="x", actor_user_id="intruder"),
            ))
        assert exc.value.code is ErrorCode.THREAD_FORBIDDEN

    def test_thread_deleted_rejected(self):
        harness, trepo, _, _ = _build_harness()
        tid = new_thread_id()
        meta = ThreadMetadata(thread_id=tid, user_id="u1")
        meta.mark_deleted()
        trepo.create(meta)
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(harness.start_run(
                StartRunCommand(thread_id=tid, user_input="x", actor_user_id="u1"),
            ))
        assert exc.value.code is ErrorCode.THREAD_NOT_FOUND


class TestConcurrencyGuard:
    def test_second_run_same_thread_busy(self):
        """同 Thread 并发第二个 Run 必须 THREAD_BUSY。"""
        model = FakeModel([
            ModelResponse(request_interaction=True, interaction_prompt="等待确认", token_usage=1),
        ])
        harness, trepo, _, _ = _build_harness(model=model)
        tid = _seed_thread(trepo)

        async def _scenario():
            await harness.start_run(
                StartRunCommand(thread_id=tid, user_input="第一", actor_user_id="u1"),
            )
            # 等待进入 waiting_for_user（占线程）
            await asyncio.sleep(0.05)
            return await harness.start_run(
                StartRunCommand(thread_id=tid, user_input="第二", actor_user_id="u1"),
            )

        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(_scenario())
        assert exc.value.code is ErrorCode.THREAD_BUSY

    def test_different_threads_concurrent_ok(self):
        harness, trepo, _, _ = _build_harness()
        t1 = _seed_thread(trepo)
        t2 = _seed_thread(trepo)
        h1 = asyncio.run(harness.start_run(
            StartRunCommand(thread_id=t1, user_input="a", actor_user_id="u1"),
        ))
        h2 = asyncio.run(harness.start_run(
            StartRunCommand(thread_id=t2, user_input="b", actor_user_id="u1"),
        ))
        assert h1.thread_id == t1 and h2.thread_id == t2


class TestCancellation:
    def test_cancel_idempotent(self):
        # 用挂起模型保证 Run 未 terminal，cancel 才能生效。
        model = FakeModel([
            ModelResponse(request_interaction=True, interaction_prompt="挂起", token_usage=1),
        ])
        harness, trepo, _, _ = _build_harness(model=model)
        tid = _seed_thread(trepo)
        handle = asyncio.run(harness.start_run(
            StartRunCommand(thread_id=tid, user_input="x", actor_user_id="u1"),
        ))
        asyncio.run(asyncio.sleep(0.05))
        snap1 = asyncio.run(harness.cancel_run(handle.run_id, "u1"))
        assert snap1.status is RunStatus.CANCELLED
        # 幂等：再取消不报错，返回现状
        snap2 = asyncio.run(harness.cancel_run(handle.run_id, "u1"))
        assert snap2.status is RunStatus.CANCELLED

    def test_cancel_terminal_returns_current(self):
        """terminal Run 再取消：不重新执行，幂等返回现状（COMPLETED）。"""
        harness, trepo, _, _ = _build_harness()
        tid = _seed_thread(trepo)

        async def _scenario():
            handle = await harness.start_run(
                StartRunCommand(thread_id=tid, user_input="x", actor_user_id="u1"),
            )
            # 轮询等待后台 loop 到达终态（固定 sleep 在负载高时不够用）。
            for _ in range(100):
                snap = await harness.get_run(handle.run_id)
                if snap.status in (RunStatus.COMPLETED, RunStatus.FAILED,
                                 RunStatus.CANCELLED):
                    break
                await asyncio.sleep(0.01)
            return await harness.cancel_run(handle.run_id, "u1")

        snap = asyncio.run(_scenario())
        assert snap.status is RunStatus.COMPLETED  # 已完成的 Run 不被取消改写

    def test_cancel_releases_guard(self):
        harness, trepo, _, _ = _build_harness()
        tid = _seed_thread(trepo)
        handle = asyncio.run(harness.start_run(
            StartRunCommand(thread_id=tid, user_input="x", actor_user_id="u1"),
        ))
        asyncio.run(harness.cancel_run(handle.run_id, "u1"))
        # 取消后同 Thread 可再启动新 Run
        second = asyncio.run(harness.start_run(
            StartRunCommand(thread_id=tid, user_input="y", actor_user_id="u1"),
        ))
        assert second.run_id != handle.run_id


class TestResumeInteraction:
    def test_resume_same_run_after_interaction(self):
        """resume 不新建普通 Run：返回同一 run_id。"""
        model = FakeModel([
            ModelResponse(request_interaction=True, interaction_prompt="确认出发？",
                          interaction_options=["是", "否"], token_usage=1),
            ModelResponse(content="好的", token_usage=2),
            ModelResponse(done=True, token_usage=2),
        ])
        harness, trepo, _, _ = _build_harness(model=model)
        tid = _seed_thread(trepo)

        async def _scenario():
            handle = await harness.start_run(
                StartRunCommand(thread_id=tid, user_input="规划", actor_user_id="u1"),
            )
            # 轮询等待后台 loop 进入挂起态，而非固定 sleep——后者在负载高时
            # 不够用（时序竞态，曾被无关改动的微秒级时序变化击穿）。
            snap = None
            for _ in range(100):
                snap = await harness.get_run(handle.run_id)
                if snap.status is RunStatus.WAITING_FOR_USER:
                    break
                await asyncio.sleep(0.01)
            return handle, snap

        handle, snap = asyncio.run(_scenario())
        assert snap.status is RunStatus.WAITING_FOR_USER
        assert snap.interaction is not None
        interaction_id = snap.interaction.interaction_id

        # 正式恢复同一 interaction（不新建普通 Run）
        from Agent.runtime import ResumeInteractionCommand
        resumed = asyncio.run(harness.resume_interaction(
            ResumeInteractionCommand(
                interaction_id=interaction_id,
                answer="是",
                actor_user_id="u1",
            ),
        ))
        assert resumed.run_id == handle.run_id, "resume 必须回到同一 Run"

    def test_single_question_structured_evidence_excludes_prompt(self):
        from Agent.runtime import ResumeInteractionCommand
        from Agent.tests.contract._runtime_fakes import tool_call

        captured = {}

        async def capture(execution_context=None, **kwargs):
            captured.update(execution_context or {})
            return {"ok": True}

        model = FakeModel([
            ModelResponse(
                request_interaction=True,
                interaction_prompt="几个人出行（例如2人或3人）？",
                interaction_field="companion_count",
                interaction_options=["2", "3"], token_usage=1),
            ModelResponse(tool_calls=[tool_call("cap", "capture")], token_usage=1),
            ModelResponse(content="已记录", done=True, token_usage=1),
        ])
        harness, trepo, _, _ = _build_harness(
            model=model, tools=[make_tool("capture", capture)])
        tid = _seed_thread(trepo)

        async def _scenario():
            handle = await harness.start_run(
                StartRunCommand(thread_id=tid, user_input="帮我规划", actor_user_id="u1"),
            )
            snapshot = None
            for _ in range(100):
                snapshot = await harness.get_run(handle.run_id)
                if snapshot.status is RunStatus.WAITING_FOR_USER:
                    break
                await asyncio.sleep(0.01)
            await harness.resume_interaction(ResumeInteractionCommand(
                interaction_id=snapshot.interaction.interaction_id, answer="2",
                actor_user_id="u1", run_id=handle.run_id))
            for _ in range(100):
                final = await harness.get_run(handle.run_id)
                if final.status in (RunStatus.COMPLETED, RunStatus.FAILED):
                    break
                await asyncio.sleep(0.01)
            return final

        final = asyncio.run(_scenario())
        assert final.status is RunStatus.COMPLETED
        record = captured["_user_evidence"][-1]
        assert record["field"] == "companion_count"
        assert record["answer"] == "2"
        assert record["prompt"] == "几个人出行（例如2人或3人）？"

    def test_resume_unknown_interaction_rejected(self):
        from Agent.runtime import ResumeInteractionCommand
        harness, trepo, _, _ = _build_harness()
        tid = _seed_thread(trepo)
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(harness.resume_interaction(
                ResumeInteractionCommand(
                    interaction_id="missing", answer="是", actor_user_id="u1",
                ),
            ))
        assert exc.value.code is ErrorCode.INTERACTION_NOT_FOUND


class TestRecoveryAndTranscript:
    def test_start_appends_user_message_to_transcript(self):
        harness, trepo, tr, _ = _build_harness()
        tid = _seed_thread(trepo)
        asyncio.run(harness.start_run(
            StartRunCommand(thread_id=tid, user_input="你好呀", actor_user_id="u1"),
        ))
        asyncio.run(asyncio.sleep(0.05))
        messages = tr.list_messages(tid)
        assert any(m.role is MessageRole.USER and m.content == "你好呀" for m in messages)

    def test_recovery_state_written_without_full_transcript(self):
        harness, trepo, tr, recovery_store = _build_harness()
        tid = _seed_thread(trepo)
        asyncio.run(harness.start_run(
            StartRunCommand(thread_id=tid, user_input="规划", actor_user_id="u1"),
        ))
        asyncio.run(asyncio.sleep(0.05))
        recovery = recovery_store.load(tid)
        assert recovery is not None
        assert recovery.thread_id == tid
        # 不包含完整 Transcript：recent_message_window 只存 message_id 引用（冻结后为 tuple）
        assert isinstance(recovery.recent_message_window, tuple)
        assert all(mid.startswith("msg-") for mid in recovery.recent_message_window)
        # 不保存 auth/request 等禁止字段（extra=forbid 已保证）

    def test_recover_thread_returns_snapshot(self):
        harness, trepo, _, _ = _build_harness()
        tid = _seed_thread(trepo)
        asyncio.run(harness.start_run(
            StartRunCommand(thread_id=tid, user_input="x", actor_user_id="u1"),
        ))
        asyncio.run(asyncio.sleep(0.05))
        snap = asyncio.run(harness.recover_thread(tid, "u1"))
        assert snap.thread_id == tid
        assert snap.status is ThreadStatus.ACTIVE
