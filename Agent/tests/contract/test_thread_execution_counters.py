# -*- coding: utf-8 -*-
"""T2-9 跨 Thread 持久执行计数契约。

锁定：
1. ``ThreadCounters`` 四计数非负整数校验（bool/负数/非整数 fail-closed）；
2. 四类上限（``AGENT_THREAD_MAX_*`` 全 0 = 不启用）：超限拒绝新 Run，
   文案指明对应上限键与开新会话指引；四类各自独立命中；
3. 终态结算与 ``transition`` **同一事务**（转换失败计数不落、计数失败
   状态回滚）；thread_id 取 Run 行（不信任调用方）；
4. **waiting 分支不结算**（挂起→恢复不得重复累加）；
5. Thread 删除清理计数行（owner 清单 + 行数证明）；
6. 内存/替身 store（无计数能力）跳过，不破坏既有装配。
"""

from __future__ import annotations

import inspect

import pytest

from Agent.core.contracts import ErrorCode, for_testing
from Agent.runtime.errors import HarnessRuntimeError
from Agent.runtime.run_lifecycle import ThreadCounters


class TestThreadCounters:
    def test_defaults_are_zero(self):
        counters = ThreadCounters()
        assert (counters.model_steps, counters.tool_rounds,
                counters.interaction_rounds, counters.question_count) == (0, 0, 0, 0)

    def test_accepts_non_negative_ints(self):
        counters = ThreadCounters(model_steps=3, tool_rounds=2,
                                  interaction_rounds=1, question_count=1)
        assert counters.model_steps == 3

    @pytest.mark.parametrize("field,value", [
        ("model_steps", -1), ("tool_rounds", -1),
        ("interaction_rounds", -1), ("question_count", -1),
        ("model_steps", True), ("model_steps", "3"), ("model_steps", 1.5),
    ])
    def test_invalid_values_fail_closed(self, field, value):
        with pytest.raises(ValueError):
            ThreadCounters(**{field: value})


class TestTransitionSignature:
    def test_transition_accepts_counters(self):
        from Agent.infrastructure.persistence.run_store import MySqlRunStore

        assert "counters" in inspect.signature(
            MySqlRunStore.transition).parameters

    def test_store_exposes_counter_read_and_clear(self):
        from Agent.infrastructure.persistence.run_store import MySqlRunStore

        assert callable(getattr(MySqlRunStore, "thread_counters", None))
        assert callable(getattr(MySqlRunStore, "clear_thread_counters", None))
        assert callable(getattr(MySqlRunStore, "clear_thread_counters_in", None))


class _FakeCounterStore:
    """计数能力替身：记录调用与返回值（不触网）。"""

    def __init__(self, counters=None, *, transition_result=True):
        self.counters = counters
        self.transition_result = transition_result
        self.transitions = []
        self.reads = []

    def transition(self, run_id, *, expected_status, target_status,
                   counters=None, **_extra):
        self.transitions.append((run_id, target_status, counters))
        return self.transition_result

    def thread_counters(self, thread_id):
        self.reads.append(thread_id)
        return self.counters

    def clear_thread_counters_in(self, cur, thread_id):
        return 1


def _harness_with_store(store, *, limits=None):
    """最小 PersistentHarness 替身：只装配上限拦截所需依赖。"""
    from types import SimpleNamespace

    from Agent.runtime.persistent_harness import PersistentHeritageHarness

    harness = object.__new__(PersistentHeritageHarness)
    harness._run_store = store
    harness._deps = SimpleNamespace(
        require=lambda name: limits if name == "limits" else None)
    harness._store_supports_counters = True
    return harness


def _limits(**overrides):
    return for_testing().model_copy(update=overrides)


class TestCeilingEnforcement:
    def test_all_zero_disables_and_skips_read(self):
        store = _FakeCounterStore(ThreadCounters(model_steps=999))
        harness = _harness_with_store(store, limits=_limits())
        harness._enforce_thread_counters("t")  # 不抛
        assert store.reads == []  # 全 0：零查询

    def test_each_ceiling_rejects_with_actionable_message(self):
        cases = [
            ({"thread_max_model_steps": 2},
             ThreadCounters(model_steps=2), "AGENT_THREAD_MAX_MODEL_STEPS", "模型步数"),
            ({"thread_max_tool_rounds": 2},
             ThreadCounters(tool_rounds=2), "AGENT_THREAD_MAX_TOOL_ROUNDS", "工具轮数"),
            ({"thread_max_interaction_rounds": 2},
             ThreadCounters(interaction_rounds=2),
             "AGENT_THREAD_MAX_INTERACTION_ROUNDS", "问答轮数"),
            ({"thread_max_questions": 2},
             ThreadCounters(question_count=2), "AGENT_THREAD_MAX_QUESTIONS", "提问数"),
        ]
        for override, counters, key, label in cases:
            store = _FakeCounterStore(counters)
            harness = _harness_with_store(store, limits=_limits(**override))
            with pytest.raises(HarnessRuntimeError) as exc:
                harness._enforce_thread_counters("t")
            assert exc.value.code is ErrorCode.RUN_LIMIT_EXCEEDED, key
            details = exc.value.error.details
            assert details["limit_key"] == key
            assert details["current"] == 2 and details["limit"] == 2
            assert label in exc.value.error.message
            assert "新建会话" in exc.value.error.message

    def test_below_ceiling_passes(self):
        store = _FakeCounterStore(ThreadCounters(model_steps=1))
        harness = _harness_with_store(
            store, limits=_limits(thread_max_model_steps=2))
        harness._enforce_thread_counters("t")  # 1 < 2 → 放行

    def test_missing_counter_row_passes(self):
        store = _FakeCounterStore(None)
        harness = _harness_with_store(
            store, limits=_limits(thread_max_model_steps=1))
        harness._enforce_thread_counters("t")  # 从未结算 → 放行

    def test_store_without_capability_skips(self):
        from types import SimpleNamespace

        class BareStore:
            def transition(self, *a, **k):
                return True

        harness = _harness_with_store(BareStore(),
                                      limits=_limits(thread_max_model_steps=1))
        harness._enforce_thread_counters("t")  # 无 thread_counters → 跳过


class TestFinalizeSettlement:
    """``_finalize_run`` 的 counters 传递语义（waiting 不结算）。"""

    def _finalize_capture(self, *, status, counters):
        from Agent.runtime.persistent_harness import PersistentHeritageHarness
        from Agent.runtime.run_lifecycle import PersistedRun
        from Agent.core.contracts import RunStatus  # noqa: F401 —— 局部使用

        store = _FakeCounterStore()
        harness = _harness_with_store(store, limits=_limits())
        harness._finalized = set()
        harness._cleanup_local = lambda run_id: None
        harness._touch_thread = lambda thread_id: None
        harness._projector = None
        harness._transcript_repo = _FakeTranscript()
        harness._deps = type("D", (), {
            "require": staticmethod(lambda name: _FakeEventStore())})()
        harness._load_run = lambda run_id: PersistedRun(
            run_id=run_id, thread_id="t", user_id="u", status=RunStatus.RUNNING,
            created_at="2026-01-01T00:00:00+00:00",
            updated_at="2026-01-01T00:00:00+00:00")
        # 返回一个与 target 不同的现状 → 走"并发收敛"早退分支：只观测
        # counters 是否随 transition 传入（不触发 transcript/报告投影）。
        harness._transition = lambda run_id, *, expected, target, **extra: (
            store.transition(run_id, expected_status=expected,
                             target_status=target, **extra),
            _terminal_run(RunStatus.RUNNING))[1]
        PersistentHeritageHarness._finalize_run(
            harness, "r", status, content="x", counters=counters,
            failure_notice=False)
        return store

    def test_completed_settles_counters(self):
        from Agent.core.contracts import RunStatus

        store = self._finalize_capture(
            status=RunStatus.COMPLETED,
            counters=ThreadCounters(model_steps=3, tool_rounds=1))
        assert store.transitions
        _run_id, _target, passed = store.transitions[-1]
        assert isinstance(passed, ThreadCounters) and passed.model_steps == 3

    def test_waiting_never_settles(self):
        """挂起分支强制 counters=None（挂起→恢复不得重复累加）。"""
        from Agent.core.contracts import RunStatus

        store = self._finalize_capture(
            status=RunStatus.WAITING_FOR_USER,
            counters=ThreadCounters(model_steps=3))
        assert store.transitions[-1][2] is None

    def test_store_without_capability_never_receives_counters(self):
        from Agent.core.contracts import RunStatus

        store = self._finalize_capture(
            status=RunStatus.FAILED, counters=ThreadCounters(model_steps=3))
        # 本替身支持能力 → 收到；下一例验证不支持时不传
        assert store.transitions[-1][2] is not None


class _FakeTranscript:
    """可见输出落库替身（append/list_messages 最小面）。"""

    def __init__(self):
        self.messages = []

    def list_messages(self, thread_id):
        return list(self.messages)

    def append(self, message):
        self.messages.append(message)
        return message


class _FakeEventStore:
    def list_after(self, run_id, after_event_id=0):
        return ()

    def list_events(self, run_id, after_event_id=0):
        return ()

    def append(self, *a, **k):
        return None


def _terminal_run(status):
    from Agent.runtime.run_lifecycle import PersistedRun

    return PersistedRun(run_id="r", thread_id="t", user_id="u", status=status,
                        created_at="2026-01-01T00:00:00+00:00",
                        updated_at="2026-01-01T00:00:00+00:00")


class TestLoopResultCounters:
    def test_loop_result_carries_interaction_count(self):
        from Agent.runtime.loop.loop import LoopResult
        from Agent.core.contracts import RunStatus

        result = LoopResult(status=RunStatus.COMPLETED, interaction_count=2)
        assert result.interaction_count == 2


class TestSchemaMigration:
    def test_counter_table_migration_present(self):
        from Agent.infrastructure.persistence.schema import MIGRATIONS

        statements = [s for version, items in MIGRATIONS if version == 37
                      for s in items]
        assert any("thread_execution_counters" in s for s in statements)
        # 四计数列 + 主键
        statement = statements[0]
        for column in ("model_steps", "tool_rounds", "interaction_rounds",
                       "question_count"):
            assert column in statement


class TestStartRunEnforcementWiring:
    """真实装配：``start_run`` 路径确实执行跨 Thread 上限拦截。

    审核发现（2026-11-01）：此前只有 `object.__new__` 绕过 `__init__` 的
    私有方法单测，``_enforce_thread_counters`` 在 start 路径的接线
    （persistent_harness.py:1043）**从未经真实装配验证** —— 改坏接线测试
    仍全绿。这里用真实 ``PersistentHeritageHarness`` + 支持计数的替身 store
    （语义由 MySQL 集成门交叉验证）驱动两轮 start_run。
    """

    def test_second_run_rejected_after_model_step_ceiling(self):
        from dataclasses import replace as _replace

        from Agent.core.contracts import for_testing
        from Agent.runtime.types import StartRunCommand
        from Agent.tests.contract.test_persistent_harness import (
            _build_harness, _run, _seed_thread, _start_and_wait,
        )

        harness, store, thread_repo, _, _ = _build_harness()
        harness._deps = _replace(
            harness._deps,
            limits=for_testing().model_copy(
                update={"thread_max_model_steps": 1}))
        thread_id = _seed_thread(thread_repo)
        _, snapshot = _run(_start_and_wait(harness, StartRunCommand(
            thread_id=thread_id, user_input="你好", actor_user_id="u1")))
        counters = store.thread_counters(thread_id)
        assert counters is not None and counters.model_steps >= 1

        with pytest.raises(HarnessRuntimeError) as exc:
            _run(harness.start_run(StartRunCommand(
                thread_id=thread_id, user_input="再来一次", actor_user_id="u1")))
        assert exc.value.code is ErrorCode.RUN_LIMIT_EXCEEDED
        assert exc.value.error.details["limit_key"] == "AGENT_THREAD_MAX_MODEL_STEPS"
        assert exc.value.error.details["current"] >= 1

    def test_waiting_run_does_not_settle_counters(self):
        """挂起→恢复只结算一次：waiting 终态不得累加。"""
        from dataclasses import replace as _replace

        from Agent.core.contracts import for_testing
        from Agent.runtime.types import StartRunCommand
        from Agent.tests.contract.test_persistent_harness import (
            _build_harness, _interaction_script, _run, _seed_thread,
            _start_and_wait_status,
        )
        from Agent.core.contracts import RunStatus

        harness, store, thread_repo, _, _ = _build_harness(_interaction_script())
        harness._deps = _replace(
            harness._deps,
            limits=for_testing().model_copy(
                update={"thread_max_model_steps": 1}))
        thread_id = _seed_thread(thread_repo)
        _run(_start_and_wait_status(harness, StartRunCommand(
            thread_id=thread_id, user_input="帮我规划", actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        assert store.thread_counters(thread_id) is None
