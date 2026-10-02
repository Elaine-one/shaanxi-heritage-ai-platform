# -*- coding: utf-8 -*-
"""B03 核验修正测试：后台 Task 生命周期与取消竞态、Recovery 损坏传播。

使用 ``pytest.mark.asyncio`` 单一事件循环，避免多次独立 ``asyncio.run()``
启动后台 Task 后假等待。``GateModel`` 让 Run 可精确控制暂停/释放，稳定
复现取消竞态；损坏 Recovery 测试验证 ``recover_thread`` 显式失败。
"""

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest

from Agent.core.contracts import (
    ErrorCode,
    HarnessDependencies,
    InMemoryCheckpointProvider,
    InMemoryRuntimeEventStore,
    RunStatus,
    ThreadStatus,
    for_testing,
    new_thread_id,
    utc_now,
)
from Agent.runtime import (
    HarnessRuntimeError,
    InMemoryHeritageHarness,
    InteractionRequest,
    ModelResponse,
    ResumeInteractionCommand,
    StartRunCommand,
    ToolExecutor,
    default_context_assembler,
    default_transcript_resolver,
    interaction_expired,
)
from Agent.threads import (
    InMemoryThreadRepository,
    InMemoryTranscriptRepository,
    MemoryRecoveryStore,
    RecoveryState,
    ThreadMetadata,
)

from _runtime_fakes import FakeModel, catalog_for_executor, make_tool

pytestmark = pytest.mark.asyncio


class GateModel(FakeModel):
    """可控暂停的 fake model：step 挂起直到 release，释放后可选择中断。

    用于复现"Run 尚在运行时取消"的稳定窗口：step 挂起在 ``await self._release``
    时，``cancel_run`` 的 cooperative 等待不会立即结束，因此可断言旧 Task
    未停时同 Thread 新 Run 仍返回 THREAD_BUSY。
    """

    def __init__(self, *, interrupt_on_release: bool = True) -> None:
        super().__init__([])
        self.entered = asyncio.Event()
        self._release = asyncio.Event()
        self.step_count = 0
        self.interrupt_on_release = interrupt_on_release

    def release(self) -> None:
        """放行当前挂起的 step。"""
        self._release.set()

    async def step(self, request):
        self.step_count += 1
        self.entered.set()
        await self._release.wait()
        if self.interrupt_on_release:
            # 模拟模型被中断（cancel 后 loop 检查点抛 CancelledError）。
            raise asyncio.CancelledError()
        return ModelResponse(content="done", done=True, token_usage=1)


class NormalDoneGateModel(FakeModel):
    """取消后释放时"正常返回 done=True"的可控 fake。

    复现关键竞态窗口：cancel_run 已置取消标记，但 model 随后不抛
    CancelledError，而是正常返回 ``ModelResponse(done=True)``——若 loop 在
    done 投影前不检查取消，Run 会被错误落为 COMPLETED。
    """

    def __init__(self) -> None:
        super().__init__([])
        self.entered = asyncio.Event()
        self._release = asyncio.Event()
        self.step_count = 0

    def release(self) -> None:
        self._release.set()

    async def step(self, request):
        self.step_count += 1
        self.entered.set()
        await self._release.wait()
        # 正常返回 done=True（不抛 CancelledError）
        return ModelResponse(content="正常完成文本", done=True, token_usage=1)


class ResumeGateModel(FakeModel):
    """第一段返回 interaction、第二段挂起（供 resume 后台 task 取消测试）。"""

    def __init__(self) -> None:
        super().__init__([
            ModelResponse(request_interaction=True, interaction_prompt="确认？",
                          interaction_options=["是"], token_usage=1),
        ])
        self.entered = asyncio.Event()
        self._release = asyncio.Event()
        self.step_count = 0

    def release(self) -> None:
        self._release.set()

    async def step(self, request):
        self.step_count += 1
        if self.step_count == 1:
            # 第一段：返回 interaction（脚本首项）
            return await super().step(request)
        # 第二段：挂起直到 release，取消后正常返回 done=True
        self.entered.set()
        await self._release.wait()
        return ModelResponse(content="resume-完成", done=True, token_usage=1)


def _build_harness(model, tools=None):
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
    return harness, thread_repo, transcript_repo


def _seed_thread(thread_repo, *, user_id="u1"):
    tid = new_thread_id()
    thread_repo.create(ThreadMetadata(thread_id=tid, user_id=user_id))
    return tid


class TestTaskCancellationRace:
    """取消竞态：guard 只在旧 Task 真正停止后释放。"""

    async def test_cancel_keeps_guard_until_task_stops(self):
        model = GateModel()
        harness, trepo, _ = _build_harness(model)
        tid = _seed_thread(trepo)

        handle = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="慢任务", actor_user_id="u1",
        ))
        await model.entered.wait()  # run 正在 running，后台 task 挂起

        # 发起 cancel（cooperative 等待 task 停止）
        cancel_future = asyncio.create_task(harness.cancel_run(handle.run_id, "u1"))
        await asyncio.sleep(0.01)

        # 旧 Task 未停：同 Thread 新 Run 必须 THREAD_BUSY
        with pytest.raises(HarnessRuntimeError) as exc:
            await harness.start_run(StartRunCommand(
                thread_id=tid, user_input="第二个", actor_user_id="u1",
            ))
        assert exc.value.code is ErrorCode.THREAD_BUSY

        # 释放 gate：task 结束，cancel 完成，guard 释放
        model.release()
        snapshot = await cancel_future
        assert snapshot.status is RunStatus.CANCELLED

        # 旧 Task 已停：第二个 Run 可启动
        second = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="恢复后", actor_user_id="u1",
        ))
        assert second.thread_id == tid
        await model.entered.wait()  # 等待第二个 run 进入 running
        model.release()             # 放行第二个 run

    async def test_cancel_idempotent(self):
        model = GateModel()
        harness, trepo, _ = _build_harness(model)
        tid = _seed_thread(trepo)
        handle = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="x", actor_user_id="u1",
        ))
        await model.entered.wait()

        cancel_future = asyncio.create_task(harness.cancel_run(handle.run_id, "u1"))
        model.release()
        snap1 = await cancel_future
        assert snap1.status is RunStatus.CANCELLED

        # 幂等：再取消返回现状（不报错）
        snap2 = await harness.cancel_run(handle.run_id, "u1")
        assert snap2.status is RunStatus.CANCELLED

    async def test_cancel_terminal_returns_current(self):
        """terminal Run 再取消：幂等返回现状（COMPLETED），不重新执行。"""
        model = FakeModel([
            ModelResponse(content="完成", token_usage=1),
            ModelResponse(done=True, token_usage=1),
        ])
        harness, trepo, _ = _build_harness(model)
        tid = _seed_thread(trepo)
        handle = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="x", actor_user_id="u1",
        ))
        # 等待 run 完成
        for _ in range(50):
            if (await harness.get_run(handle.run_id)).status in (
                RunStatus.COMPLETED, RunStatus.FAILED,
            ):
                break
            await asyncio.sleep(0.01)
        snap = await harness.cancel_run(handle.run_id, "u1")
        assert snap.status is RunStatus.COMPLETED

    async def test_no_unretrieved_task_exception(self):
        """旧 Task 异常必须被收集/归一化，不得 'Task exception was never retrieved'。"""
        model = GateModel()
        harness, trepo, _ = _build_harness(model)
        tid = _seed_thread(trepo)
        handle = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="x", actor_user_id="u1",
        ))
        await model.entered.wait()
        model.release()
        # 等 run 终结
        for _ in range(50):
            if (await harness.get_run(handle.run_id)).status is RunStatus.CANCELLED:
                break
            await asyncio.sleep(0.01)
        snap = await harness.get_run(handle.run_id)
        assert snap.status is RunStatus.CANCELLED
        # 无未处理异常：done 回调已消费 task.exception；此处显式再取一次不抛
        task = harness._runs[handle.run_id].task
        if task is not None:
            task.exception()


class TestWaitingUserGuardAndResume:
    """waiting_for_user 占用 guard；resume 使用同一 Run；resume task 遵循取消规则。"""

    async def test_waiting_holds_guard_and_resume_same_run(self):
        model = FakeModel([
            ModelResponse(request_interaction=True, interaction_prompt="确认？",
                          interaction_options=["是"], token_usage=1),
            ModelResponse(content="好的", token_usage=1),
            ModelResponse(done=True, token_usage=1),
        ])
        harness, trepo, _ = _build_harness(model)
        tid = _seed_thread(trepo)
        handle = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="规划", actor_user_id="u1",
        ))
        # 等待 waiting_for_user
        for _ in range(50):
            snap = await harness.get_run(handle.run_id)
            if snap.status is RunStatus.WAITING_FOR_USER:
                break
            await asyncio.sleep(0.01)
        assert snap.status is RunStatus.WAITING_FOR_USER

        # waiting 仍占用 guard
        with pytest.raises(HarnessRuntimeError) as exc:
            await harness.start_run(StartRunCommand(
                thread_id=tid, user_input="第二", actor_user_id="u1",
            ))
        assert exc.value.code is ErrorCode.THREAD_BUSY

        # 合法 resume：同一 Run
        resumed = await harness.resume_interaction(ResumeInteractionCommand(
            interaction_id=snap.interaction.interaction_id,
            answer="是", actor_user_id="u1",
        ))
        assert resumed.run_id == handle.run_id

    async def test_resume_task_cancel_respects_guard(self):
        """真实覆盖 resume 后台 Task 的取消生命周期。

        复现：resume 创建的后台 task 进入挂起；取消后（cooperative 等待）
        该 task 在"正常返回 done=True"的竞态下必须落为 CANCELLED（而非
        COMPLETED），guard 在 task 停止前保持占用，task 停止后才可启动新 Run。
        """
        model = ResumeGateModel()
        harness, trepo, _ = _build_harness(model)
        tid = _seed_thread(trepo)
        handle = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="规划", actor_user_id="u1",
        ))
        for _ in range(50):
            snap = await harness.get_run(handle.run_id)
            if snap.status is RunStatus.WAITING_FOR_USER:
                break
            await asyncio.sleep(0.01)
        interaction_id = snap.interaction.interaction_id

        # resume 创建后台 task（同一 Run，纳入生命周期）
        resumed = await harness.resume_interaction(ResumeInteractionCommand(
            interaction_id=interaction_id, answer="是", actor_user_id="u1",
        ))
        assert resumed.run_id == handle.run_id
        # resume 后再次进入 running（不再 waiting）
        snap_after = await harness.get_run(handle.run_id)
        assert snap_after.status is RunStatus.RUNNING

        # 等待 resume 后台 task 挂起（第二段 step）
        await model.entered.wait()

        # 取消：cooperative 等待 task 停止
        cancel_future = asyncio.create_task(harness.cancel_run(handle.run_id, "u1"))
        await asyncio.sleep(0.01)
        # 旧 resume task 未停：第二个 Run 必须 THREAD_BUSY
        with pytest.raises(HarnessRuntimeError) as exc:
            await harness.start_run(StartRunCommand(
                thread_id=tid, user_input="第二个", actor_user_id="u1",
            ))
        assert exc.value.code is ErrorCode.THREAD_BUSY

        # 放行 resume task（正常返回 done=True）→ 必须落为 CANCELLED
        model.release()
        snap_cancelled = await cancel_future
        assert snap_cancelled.status is RunStatus.CANCELLED

        # task 已停：第二个 Run 可启动
        second = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="恢复后", actor_user_id="u1",
        ))
        assert second.thread_id == tid
        # 清理第二个 run 的后台 task
        second_task = harness._runs[second.run_id].task
        if second_task is not None:
            second_task.cancel()
            try:
                await second_task
            except asyncio.CancelledError:
                pass
        # 无未处理 Task 异常
        task = harness._runs[handle.run_id].task
        if task is not None:
            task.exception()


class TestRecoveryCorruptionPropagation:
    """Recovery 数据损坏不得静默吞掉（B02 所有权规则 + B03 统一错误）。"""

    def _seed_corrupt(self, harness, tid):
        # 直接往底层 provider 写入键 A / owner B 的损坏状态
        provider = harness._recovery_store._provider
        owner_b = new_thread_id()
        provider.save(tid, {"recovery": RecoveryState(thread_id=owner_b).model_dump(mode="json")})
        return owner_b

    async def test_recover_thread_raises_checkpoint_failure_on_corrupt(self):
        harness, trepo, _ = _build_harness(FakeModel([]))
        tid = _seed_thread(trepo)
        self._seed_corrupt(harness, tid)
        with pytest.raises(HarnessRuntimeError) as exc:
            await harness.recover_thread(tid, "u1")
        assert exc.value.code is ErrorCode.CHECKPOINT_FAILURE
        assert exc.value.error.details == {
            "thread_id": tid,
            "damage": "thread_ownership_mismatch",
        }

    async def test_recover_thread_normal_returns_snapshot(self):
        model = FakeModel([
            ModelResponse(content="完成", token_usage=1),
            ModelResponse(done=True, token_usage=1),
        ])
        harness, trepo, _ = _build_harness(model)
        tid = _seed_thread(trepo)
        await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="x", actor_user_id="u1",
        ))
        for _ in range(50):
            snap = await harness.recover_thread(tid, "u1")
            if snap.recovery_state is not None:
                break
            await asyncio.sleep(0.01)
        assert snap.thread_id == tid
        assert snap.status is ThreadStatus.ACTIVE
        assert snap.recovery_state is not None
        assert snap.recovery_state.thread_id == tid

    async def test_recover_thread_unknown_thread_still_not_found(self):
        harness, _, _ = _build_harness(FakeModel([]))
        with pytest.raises(HarnessRuntimeError) as exc:
            await harness.recover_thread(new_thread_id(), "u1")
        assert exc.value.code is ErrorCode.THREAD_NOT_FOUND

    async def test_recover_thread_wrong_owner_still_forbidden(self):
        harness, trepo, _ = _build_harness(FakeModel([]))
        tid = _seed_thread(trepo, user_id="owner")
        with pytest.raises(HarnessRuntimeError) as exc:
            await harness.recover_thread(tid, "intruder")
        assert exc.value.code is ErrorCode.THREAD_FORBIDDEN


class TestCancelPriorityAfterNormalModelDone:
    """取消优先级：cancel 后模型"正常返回 done=True"也必须落为 CANCELLED。"""

    async def test_cancel_after_normal_done_is_cancelled(self):
        """核心竞态：取消后模型正常完成，不得落为 COMPLETED。"""
        model = NormalDoneGateModel()
        harness, trepo, tr = _build_harness(model)
        tid = _seed_thread(trepo)
        handle = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="慢任务", actor_user_id="u1",
        ))
        await model.entered.wait()  # run 在 running，模型挂起

        # 发起 cancel（cooperative 等待 task 停止）
        cancel_future = asyncio.create_task(harness.cancel_run(handle.run_id, "u1"))
        await asyncio.sleep(0.01)

        # (a) 取消等待期间：第二个同 Thread Run 必须 THREAD_BUSY
        with pytest.raises(HarnessRuntimeError) as exc:
            await harness.start_run(StartRunCommand(
                thread_id=tid, user_input="第二个", actor_user_id="u1",
            ))
        assert exc.value.code is ErrorCode.THREAD_BUSY

        # (b) 放行模型（正常返回 done=True）→ 最终必须 CANCELLED，而非 COMPLETED
        model.release()
        snapshot = await cancel_future
        assert snapshot.status is RunStatus.CANCELLED

        # (c) 不得写入"成功完成"语义的 assistant transcript（无正常完成文本）
        assistant_msgs = [
            m for m in tr.list_messages(tid)
            if getattr(m, "role", None).value == "assistant"
        ]
        assert not any(
            (m.content or "") == "正常完成文本" for m in assistant_msgs
        ), "取消的 Run 不得写入正常完成语义的 assistant transcript"

        # (d) task 已停：第二个同 Thread Run 可启动
        second = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="恢复后", actor_user_id="u1",
        ))
        assert second.thread_id == tid
        # 清理第二个 run 的后台 task
        second_task = harness._runs[second.run_id].task
        if second_task is not None:
            second_task.cancel()
            try:
                await second_task
            except asyncio.CancelledError:
                pass

        # (e) 无未处理 Task 异常 / InvalidTransitionError
        task = harness._runs[handle.run_id].task
        if task is not None:
            task.exception()  # done 回调已消费；此处再取一次不应抛

    async def test_cancel_after_tool_await_return_is_cancelled(self):
        """工具 await 返回后的取消窗口：工具执行完成后才置取消，仍落 CANCELLED。

        工具在其返回前通过闭包把 RunRecord.cancelled 置 True（模拟"工具结果
        刚回来、同时收到取消"），触发 loop 在"工具执行返回后"的检查点。
        """
        from Agent.runtime import ToolCallRequest

        run_ref: dict = {"record": None}

        async def tool_that_signals_cancel(**kwargs):
            run_ref["record"].cancelled = True  # 传达取消标志给 loop 的 is_cancelled
            return {"ok": True}

        model = FakeModel([
            ModelResponse(tool_calls=[
                ToolCallRequest(tool_call_id="c1", name="signal_cancel"),
            ], token_usage=1),
            ModelResponse(done=True, token_usage=1),
        ])
        harness, trepo, _ = _build_harness(
            model, tools=[make_tool("signal_cancel", tool_that_signals_cancel)],
        )
        tid = _seed_thread(trepo)
        handle = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="x", actor_user_id="u1",
        ))
        run_ref["record"] = harness._runs[handle.run_id]  # 工具执行前绑定 RunRecord

        # 等 run 结束（工具返回后取消标志已置 → 应 CANCELLED）
        for _ in range(50):
            snap = await harness.get_run(handle.run_id)
            if snap.status in (RunStatus.COMPLETED, RunStatus.CANCELLED, RunStatus.FAILED):
                break
            await asyncio.sleep(0.01)
        assert snap.status is RunStatus.CANCELLED, f"工具返回后取消应落 CANCELLED，实际 {snap.status}"


class TestStreamEventsSeam:
    """B06 SSE 所需的 stream_events AsyncIterator seam 回归（B03 边界）。"""

    async def _completed_run(self, harness, trepo):
        tid = _seed_thread(trepo)
        handle = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="x", actor_user_id="u1",
        ))
        for _ in range(50):
            if (await harness.get_run(handle.run_id)).status is RunStatus.COMPLETED:
                break
            await asyncio.sleep(0.01)
        return handle


    async def test_stream_events_monotonic_and_terminal(self):
        from Agent.core.contracts import EventType
        model = FakeModel([
            ModelResponse(content="a", token_usage=1),
            ModelResponse(done=True, token_usage=1),
        ])
        harness, trepo, _ = _build_harness(model=model)
        handle = await self._completed_run(harness, trepo)
        ids = []
        async for ev in harness.stream_events(handle.run_id):
            ids.append(ev.event_id)
            if ev.type is EventType.DONE:
                break
        assert ids == sorted(ids) and ids
        assert max(ids) == ids[-1]  # 升序

    async def test_stream_events_replay_from_cursor(self):
        from Agent.core.contracts import EventType
        model = FakeModel([
            ModelResponse(content="a", token_usage=1),
            ModelResponse(done=True, token_usage=1),
        ])
        harness, trepo, _ = _build_harness(model=model)
        handle = await self._completed_run(harness, trepo)
        after = None
        async for ev in harness.stream_events(handle.run_id):
            after = ev.event_id
            if ev.type is EventType.DONE:
                break
        assert after is not None
        replayed = [e.event_id async for e in harness.stream_events(
            handle.run_id, after_event_id=after)]
        assert replayed == []  # 游标后无新事件（已 terminal 且无 live tail）


class TestResumeRunConsistencySeam:
    """B06 需要的 resume run_id 一致性 seam 回归（B03 边界）。"""

    async def test_resume_with_wrong_run_id_rejected(self):
        from Agent.runtime import ModelResponse as MR

        class InteractionModel:
            async def step(self, request):
                return MR(request_interaction=True, interaction_prompt="确认？",
                          interaction_options=["是"], token_usage=1)

        harness, trepo, _ = _build_harness(model=InteractionModel())
        tid = _seed_thread(trepo)
        handle = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="规划", actor_user_id="u1",
        ))
        for _ in range(50):
            snap = await harness.get_run(handle.run_id)
            if snap.status is RunStatus.WAITING_FOR_USER:
                break
            await asyncio.sleep(0.01)
        from Agent.core.contracts import new_run_id as _nrid
        interaction_id = snap.interaction.interaction_id
        other_run = _nrid()
        with pytest.raises(HarnessRuntimeError) as exc:
            await harness.resume_interaction(ResumeInteractionCommand(
                interaction_id=interaction_id, answer="是",
                actor_user_id="u1", run_id=other_run,
            ))
        assert exc.value.code is ErrorCode.INVALID_RESUME

    async def test_resume_with_matching_run_id_ok(self):
        from Agent.runtime import ModelResponse as MR

        class InteractionThenDoneModel:
            def __init__(self):
                self._step = 0

            async def step(self, request):
                self._step += 1
                if self._step == 1:
                    return MR(request_interaction=True, interaction_prompt="确认？",
                              interaction_options=["是"], token_usage=1)
                return MR(done=True, token_usage=1)

        harness, trepo, _ = _build_harness(model=InteractionThenDoneModel())
        tid = _seed_thread(trepo)
        handle = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="规划", actor_user_id="u1",
        ))
        for _ in range(50):
            snap = await harness.get_run(handle.run_id)
            if snap.status is RunStatus.WAITING_FOR_USER:
                break
            await asyncio.sleep(0.01)
        interaction_id = snap.interaction.interaction_id
        resumed = await harness.resume_interaction(ResumeInteractionCommand(
            interaction_id=interaction_id, answer="是",
            actor_user_id="u1", run_id=handle.run_id,
        ))
        assert resumed.run_id == handle.run_id

    async def test_cross_owner_resume_forbidden_no_leak(self):
        """跨 owner + 路径 Run 不一致：必须**先**抛 THREAD_FORBIDDEN，且不泄露身份。

        复现：interaction B 属于 userB 的 Run B；intruder 携带自己的 Run A 路径
        + interaction B。旧实现先比较 run_id → INVALID_RESUME，且 details 公开
        ``interaction_run_id``（真实 Run B 身份）。修正后授权先于路径一致性检查，
        无权即抛 THREAD_FORBIDDEN；details/message 不得含 run_id、
        interaction_run_id、command_run_id、thread_id、interaction 或状态，
        且不得改动 interaction/Run 状态/guard/task。
        """
        from Agent.runtime import ModelResponse as MR

        class AlwaysInteractionModel:
            async def step(self, request):
                return MR(request_interaction=True, interaction_prompt="确认？",
                          interaction_options=["是"], token_usage=1)

        harness, trepo, _ = _build_harness(model=AlwaysInteractionModel())
        tid_b = _seed_thread(trepo, user_id="userB")
        handle_b = await harness.start_run(StartRunCommand(
            thread_id=tid_b, user_input="规划", actor_user_id="userB",
        ))
        tid_a = _seed_thread(trepo, user_id="intruder")
        handle_a = await harness.start_run(StartRunCommand(
            thread_id=tid_a, user_input="入侵", actor_user_id="intruder",
        ))
        for _ in range(50):
            snap_b = await harness.get_run(handle_b.run_id)
            snap_a = await harness.get_run(handle_a.run_id)
            if (snap_b.status is RunStatus.WAITING_FOR_USER
                    and snap_a.status is RunStatus.WAITING_FOR_USER):
                break
            await asyncio.sleep(0.01)
        assert snap_b.status is RunStatus.WAITING_FOR_USER
        assert snap_a.status is RunStatus.WAITING_FOR_USER
        interaction_b = snap_b.interaction.interaction_id
        task_b_before = harness._runs[handle_b.run_id].task
        task_a_before = harness._runs[handle_a.run_id].task

        with pytest.raises(HarnessRuntimeError) as exc:
            await harness.resume_interaction(ResumeInteractionCommand(
                interaction_id=interaction_b, answer="是",
                actor_user_id="intruder", run_id=handle_a.run_id,
            ))
        # 授权先于路径一致性：THREAD_FORBIDDEN，而非 INVALID_RESUME
        assert exc.value.code is ErrorCode.THREAD_FORBIDDEN
        details = exc.value.error.details or {}
        assert details == {}, "无权时 details 必须为空"
        text = exc.value.error.message + repr(details)
        assert handle_b.run_id not in text, "不得泄露 Run B ID"
        assert handle_a.run_id not in text, "不得泄露 command Run A ID"
        assert tid_b not in text and tid_a not in text, "不得泄露 thread_id"
        assert interaction_b not in text, "message 不得确认 interaction 存在"
        assert "interaction_run_id" not in text
        # 状态不变：两 Run 仍 waiting，interaction 未消费，未创建新 task
        snap_b2 = await harness.get_run(handle_b.run_id)
        snap_a2 = await harness.get_run(handle_a.run_id)
        assert snap_b2.status is RunStatus.WAITING_FOR_USER
        assert snap_a2.status is RunStatus.WAITING_FOR_USER
        assert harness._runs[handle_b.run_id].interaction is not None, "interaction 未被消费"
        assert harness._runs[handle_b.run_id].task is task_b_before, "未创建新 task"
        assert harness._runs[handle_a.run_id].task is task_a_before, "未创建新 task"

    async def test_same_owner_cross_run_state_unchanged(self):
        """同 owner + 路径 Run 不一致：INVALID_RESUME，两 Run 状态不变、无新 task、
        details 最小化（不返回实际 Run ID / 无关内部对象）。"""
        from Agent.runtime import ModelResponse as MR

        class AlwaysInteractionModel:
            async def step(self, request):
                return MR(request_interaction=True, interaction_prompt="确认？",
                          interaction_options=["是"], token_usage=1)

        harness, trepo, _ = _build_harness(model=AlwaysInteractionModel())
        tid_a = _seed_thread(trepo, user_id="u1")
        tid_b = _seed_thread(trepo, user_id="u1")
        handle_a = await harness.start_run(StartRunCommand(
            thread_id=tid_a, user_input="规划A", actor_user_id="u1",
        ))
        handle_b = await harness.start_run(StartRunCommand(
            thread_id=tid_b, user_input="规划B", actor_user_id="u1",
        ))
        for _ in range(50):
            snap_a = await harness.get_run(handle_a.run_id)
            snap_b = await harness.get_run(handle_b.run_id)
            if (snap_a.status is RunStatus.WAITING_FOR_USER
                    and snap_b.status is RunStatus.WAITING_FOR_USER):
                break
            await asyncio.sleep(0.01)
        assert snap_a.status is RunStatus.WAITING_FOR_USER
        assert snap_b.status is RunStatus.WAITING_FOR_USER
        interaction_b = snap_b.interaction.interaction_id
        task_b_before = harness._runs[handle_b.run_id].task
        task_a_before = harness._runs[handle_a.run_id].task

        with pytest.raises(HarnessRuntimeError) as exc:
            await harness.resume_interaction(ResumeInteractionCommand(
                interaction_id=interaction_b, answer="是",
                actor_user_id="u1", run_id=handle_a.run_id,
            ))
        assert exc.value.code is ErrorCode.INVALID_RESUME
        details = exc.value.error.details or {}
        text = exc.value.error.message + repr(details)
        assert handle_b.run_id not in text, "已授权后也不返回实际 Run B ID"
        assert "interaction_run_id" not in text
        # details 最小化：只回显调用方自身输入
        assert set(details) == {"interaction_id", "command_run_id"}, details
        assert details["interaction_id"] == interaction_b
        assert details["command_run_id"] == handle_a.run_id
        # 两 Run 状态不变、interaction 未消费、无新 task
        snap_a2 = await harness.get_run(handle_a.run_id)
        snap_b2 = await harness.get_run(handle_b.run_id)
        assert snap_a2.status is RunStatus.WAITING_FOR_USER
        assert snap_b2.status is RunStatus.WAITING_FOR_USER
        assert harness._runs[handle_b.run_id].interaction is not None, "interaction 未被消费"
        assert harness._runs[handle_b.run_id].task is task_b_before, "未创建新 task"
        assert harness._runs[handle_a.run_id].task is task_a_before, "未创建新 task"


class TestInteractionExpiry:
    """§6 expiry policy：字段既已声明就必须真的生效。

    内存 harness 与持久 harness 共用 ``interaction_expired``，本类验证内存侧
    的接线（resume 在授权与路径校验之后、任何状态改写之前判定过期）。
    """

    @staticmethod
    def _interaction_model():
        class AlwaysInteractionModel:
            async def step(self, request):
                return ModelResponse(request_interaction=True,
                                     interaction_prompt="确认？",
                                     interaction_options=["是"], token_usage=1)

        return AlwaysInteractionModel()

    async def _waiting(self):
        harness, trepo, _ = _build_harness(model=self._interaction_model())
        tid = _seed_thread(trepo)
        handle = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="规划", actor_user_id="u1",
        ))
        for _ in range(50):
            snapshot = await harness.get_run(handle.run_id)
            if snapshot.status is RunStatus.WAITING_FOR_USER:
                break
            await asyncio.sleep(0.01)
        assert snapshot.status is RunStatus.WAITING_FOR_USER
        return harness, handle, snapshot.interaction.interaction_id

    def _set_expiry(self, harness, run_id, expiry_at):
        record = harness._runs[run_id]
        record.interaction = replace(record.interaction, expiry_at=expiry_at)

    async def test_expired_interaction_rejected_without_state_change(self):
        harness, handle, interaction_id = await self._waiting()
        self._set_expiry(harness, handle.run_id, utc_now() - timedelta(seconds=1))
        task_before = harness._runs[handle.run_id].task
        with pytest.raises(HarnessRuntimeError) as exc:
            await harness.resume_interaction(ResumeInteractionCommand(
                interaction_id=interaction_id, answer="是", actor_user_id="u1",
            ))
        assert exc.value.code is ErrorCode.INTERACTION_EXPIRED
        snapshot = await harness.get_run(handle.run_id)
        assert snapshot.status is RunStatus.WAITING_FOR_USER, "过期拒绝不得推进状态"
        assert harness._runs[handle.run_id].interaction is not None, "不得消费交互"
        assert harness._runs[handle.run_id].task is task_before, "不得创建恢复 task"

    async def test_no_expiry_policy_never_expires(self):
        """``expiry_at`` 为空 = 不自动过期，即当前所有装配点的取值。"""
        harness, handle, interaction_id = await self._waiting()
        assert harness._runs[handle.run_id].interaction.expiry_at is None
        await harness.resume_interaction(ResumeInteractionCommand(
            interaction_id=interaction_id, answer="是", actor_user_id="u1",
        ))
        for _ in range(50):
            snapshot = await harness.get_run(handle.run_id)
            if snapshot.status is not RunStatus.WAITING_FOR_USER:
                break
            await asyncio.sleep(0.01)
        assert snapshot.status is not RunStatus.WAITING_FOR_USER


def test_interaction_expired_normalises_naive_timestamps():
    """朴素时间按 UTC 归一化后比较：aware 与 naive 相减会直接抛 TypeError。"""
    from datetime import datetime

    base = InteractionRequest.create(
        run_id="r1", thread_id="t1", type="confirm", prompt="确认？",
    )
    assert interaction_expired(base) is False
    past_naive = datetime.utcnow() - timedelta(seconds=5)
    assert interaction_expired(replace(base, expiry_at=past_naive)) is True
    future_naive = datetime.utcnow() + timedelta(hours=1)
    assert interaction_expired(replace(base, expiry_at=future_naive)) is False
