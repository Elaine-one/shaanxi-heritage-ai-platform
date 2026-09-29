# -*- coding: utf-8 -*-
"""Run 状态机与单 Thread 并发守卫测试（正式规格 §5 / §11）。

覆盖：合法/非法状态转换、terminal 幂等、THREAD_BUSY、cancel 幂等。
"""

import pytest

from Agent.core.contracts import ErrorCode, RunStatus
from Agent.runtime import (
    HarnessRuntimeError,
    InvalidTransitionError,
    RunStateMachine,
    ThreadRunGuard,
)


class TestRunStateMachine:
    """§5 合法/非法转换。"""

    def test_legal_queued_to_running(self):
        sm = RunStateMachine()
        sm.transition(RunStatus.RUNNING)
        assert sm.current is RunStatus.RUNNING

    def test_legal_running_to_waiting(self):
        sm = RunStateMachine()
        sm.transition(RunStatus.RUNNING)
        sm.transition(RunStatus.WAITING_FOR_USER)
        assert sm.current is RunStatus.WAITING_FOR_USER

    def test_legal_waiting_to_running_resume(self):
        sm = RunStateMachine()
        sm.transition(RunStatus.RUNNING)
        sm.transition(RunStatus.WAITING_FOR_USER)
        sm.transition(RunStatus.RUNNING)  # resume
        assert sm.current is RunStatus.RUNNING

    def test_legal_queued_to_cancelled(self):
        sm = RunStateMachine()
        sm.transition(RunStatus.CANCELLED)
        assert sm.is_terminal

    @pytest.mark.parametrize(
        "start,target",
        [
            (RunStatus.QUEUED, RunStatus.COMPLETED),        # 跳跃
            (RunStatus.QUEUED, RunStatus.FAILED),
            (RunStatus.WAITING_FOR_USER, RunStatus.COMPLETED),  # 必须先 resume
            (RunStatus.COMPLETED, RunStatus.RUNNING),       # terminal 后
            (RunStatus.COMPLETED, RunStatus.CANCELLED),
            (RunStatus.FAILED, RunStatus.RUNNING),
            (RunStatus.CANCELLED, RunStatus.RUNNING),
        ],
    )
    def test_illegal_transitions_rejected(self, start, target):
        sm = RunStateMachine()
        if start is not RunStatus.QUEUED:
            sm.transition(RunStatus.RUNNING) if start is RunStatus.RUNNING else None
        # 构造到 start 状态（QUEUED 是初始态，无前置步骤）
        path = {
            RunStatus.QUEUED: [],
            RunStatus.RUNNING: [RunStatus.RUNNING],
            RunStatus.WAITING_FOR_USER: [RunStatus.RUNNING, RunStatus.WAITING_FOR_USER],
            RunStatus.COMPLETED: [RunStatus.RUNNING, RunStatus.COMPLETED],
            RunStatus.FAILED: [RunStatus.RUNNING, RunStatus.FAILED],
            RunStatus.CANCELLED: [RunStatus.CANCELLED],
        }[start]
        for step in path:
            sm.transition(step)
        with pytest.raises(InvalidTransitionError) as exc:
            sm.transition(target)
        assert exc.value.code is ErrorCode.RUN_ALREADY_FINISHED

    def test_terminal_idempotent_same_state(self):
        sm = RunStateMachine()
        sm.transition(RunStatus.CANCELLED)
        # 幂等：取消后再取消同一状态，不视为转换
        assert sm.transition(RunStatus.CANCELLED) is RunStatus.CANCELLED
        assert sm.is_terminal


class TestThreadRunGuard:
    """§11 单 Thread 并发守卫。"""

    def test_acquire_single_ok(self):
        guard = ThreadRunGuard()
        guard.acquire("t1", "r1")
        assert guard.is_occupied("t1")
        assert guard.owner_run("t1") == "r1"

    def test_second_run_same_thread_busy(self):
        guard = ThreadRunGuard()
        guard.acquire("t1", "r1")
        with pytest.raises(HarnessRuntimeError) as exc:
            guard.acquire("t1", "r2")
        assert exc.value.code is ErrorCode.THREAD_BUSY

    def test_release_idempotent(self):
        guard = ThreadRunGuard()
        guard.acquire("t1", "r1")
        guard.release("t1", "r1")
        guard.release("t1", "r1")  # 幂等
        assert not guard.is_occupied("t1")

    def test_release_wrong_owner_does_not_release(self):
        guard = ThreadRunGuard()
        guard.acquire("t1", "r1")
        guard.release("t1", "r2")  # 非本人不越权释放
        assert guard.is_occupied("t1")
        assert guard.owner_run("t1") == "r1"

    def test_parallel_acquire_isolation(self):
        guard = ThreadRunGuard()
        guard.acquire("t1", "r1")
        guard.acquire("t2", "r2")  # 不同 Thread 互不影响
        assert guard.owner_run("t1") == "r1"
        assert guard.owner_run("t2") == "r2"
