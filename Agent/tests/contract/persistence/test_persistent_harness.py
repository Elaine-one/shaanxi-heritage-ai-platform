# -*- coding: utf-8 -*-
"""PersistentHeritageHarness 契约测试（持久化接线）。

用进程内 FakeRunLifecycleStore（语义镜像 MySqlRunStore：乐观并发转换、
``create_if_thread_free`` 原子守卫、孤儿终态策略、按 Thread 定向删除）+
InMemory repository + fake model/tool 驱动真实 Harness 路径，固化：

- Run 创建/状态推进/取消/失败/完成的合法与非法转换（Run 状态机经持久化
  owner 执行，terminal 不可改写）；
- Thread owner 隔离与 Run-Thread/User 关联不可伪造（user_id 来自认证
  actor 与 thread 校验，不接受外部传入）；
- 同 Thread 单 nonterminal Run 守卫跨 Harness 实例生效（持久化 owner，
  不依赖单进程内存锁）；
- pending interaction 持久化（run 行内）与授权 resume 顺序（先 owner 后
  状态，乐观并发 gate）；最小 resume 跨实例可执行（不依赖原进程内状态）；
- 重建语义：新 Harness 实例经真实 Harness 路径（get_run/stream_run/
  recover_thread）读回 Run 状态、事件与 Recovery；
- 孤儿终态策略：queued/running 显式落安全终态并清执行租约，terminal
  残留租约清扫，不静默完成；waiting_for_user（合法停放）不触碰；
- 执行租约（Thread 执行占用，与 Run 业务状态不同维度）：跨实例取消只落
  业务状态，原执行 task 收敛（持有者 CAS 释放租约）前同 Thread 不放行
  新 Run；waiting 停放释放租约、resume 原子重新取得；创建窗口并发取消
  显式释放；释放为持有者 CAS（防误释放/ABA）。

不连 MySQL；MySQL 集成路径见
``tests/integration/test_mysql_persistent_harness.py``。
测试驱动注意：后台执行 task 与 ``start_run`` 必须在同一 asyncio.run 的
事件循环内等待，否则 task 随旧 loop 关闭被取消（body 不执行）。
"""

import asyncio
import threading
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.base import empty_checkpoint

from Agent.runtime.execution.run_lifecycle import ThreadCounters
from Agent.core.contracts import (
    ErrorCode,
    EventType,
    HarnessDependencies,
    InMemoryRuntimeEventStore,
    RunStatus,
    for_testing,
    new_run_id,
    new_thread_id,
    utc_now,
)
from Agent.runtime import (
    HarnessRuntimeError,
    InteractionRequest,
    ModelResponse,
    PersistentHeritageHarness,
    PersistedRun,
    ResumeInteractionCommand,
    StartRunCommand,
    StaticToolCatalog,
    ToolExecutor,
    default_context_assembler,
    default_transcript_resolver,
)
from Agent.threads import (
    InMemoryThreadRepository,
    InMemoryTranscriptRepository,
    MemoryRecoveryStore,
    ThreadMetadata,
)

from Agent.tests.contract._runtime_fakes import FakeModel, GatedModel, catalog_for_executor, make_tool, tool_call

_TERMINAL = {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED}
_TERMINAL_VALUES = frozenset(s.value for s in _TERMINAL)
_UNSET = object()


class FakeRunLifecycleStore:
    """进程内 RunLifecycleStore 替身（镜像 MySqlRunStore 关键语义，
    含执行租约：守卫谓词、持有者 CAS 释放、resume 原子准入、孤儿回收）。"""

    def __init__(self) -> None:
        self._runs: dict[str, PersistedRun] = {}
        # 镜像 MySqlRunStore 的线程计数（transition 同事务累加）。
        self._counters: dict[str, ThreadCounters] = {}
        self._lock = threading.Lock()

    # -- 写入 ------------------------------------------------------------

    def create(self, run: PersistedRun) -> None:
        with self._lock:
            if run.run_id in self._runs:
                raise ValueError(f"Run 已存在: {run.run_id}")
            self._runs[run.run_id] = run

    def create_if_thread_free(self, run: PersistedRun) -> PersistedRun | None:
        with self._lock:
            occupants = [
                existing for existing in self._runs.values()
                if (
                    existing.thread_id == run.thread_id
                    and (
                        existing.status in
                        {RunStatus.QUEUED, RunStatus.RUNNING,
                         RunStatus.WAITING_FOR_USER}
                        # 执行租约维度：terminal 但原执行 task 未收敛
                        # （租约仍在）的 Run 同样占用线程
                        or existing.execution_token is not None
                    )
                )
            ]
            if occupants:
                # 与协议/持久化实现同一选择语义：多占用行并存时优先
                # nonterminal 行（真正阻塞者），平局按 (created_at,
                # run_id) 确定性取最前
                occupants.sort(key=lambda r: (
                    0 if r.status in {RunStatus.QUEUED, RunStatus.RUNNING,
                                      RunStatus.WAITING_FOR_USER} else 1,
                    r.created_at, r.run_id))
                return occupants[0]
            if run.run_id in self._runs:
                raise ValueError(f"Run 已存在: {run.run_id}")
            self._runs[run.run_id] = run
            return None

    def acquire_resume(
        self, run_id: str, *, execution_token: str
    ) -> bool:
        with self._lock:
            run = self._runs.get(run_id)
            if run is None or run.status is not RunStatus.WAITING_FOR_USER or run.execution_token is not None:
                return False
            self._runs[run_id] = replace(
                run, status=RunStatus.RUNNING, interaction=None,
                execution_token=execution_token,
                updated_at=utc_now().isoformat(),
            )
            return True

    def release_execution_lease(
        self, run_id: str, execution_token: str
    ) -> bool:
        with self._lock:
            run = self._runs.get(run_id)
            if run is None or run.execution_token != execution_token:
                return False  # 非持有者/已释放：CAS 不匹配
            self._runs[run_id] = replace(
                run, execution_token=None,
                updated_at=utc_now().isoformat(),
            )
            return True

    def transition(
        self,
        run_id: str,
        *,
        expected_status: RunStatus,
        target_status: RunStatus,
        pending_interaction=_UNSET,
        error_code=_UNSET,
        error_message=_UNSET,
        execution_token=None,
        completion_event=_UNSET,
        counters=None,
    ) -> bool:
        with self._lock:
            if expected_status.value in _TERMINAL_VALUES:
                return False  # terminal 不可改写（镜像 MySqlRunStore 守卫）
            run = self._runs.get(run_id)
            if (run is None or run.status is not expected_status
                    or execution_token is not None and run.execution_token != execution_token):
                return False
            kwargs: dict = {
                "status": target_status,
                "updated_at": utc_now().isoformat(),
            }
            if pending_interaction is not _UNSET:
                kwargs["interaction"] = pending_interaction
            if error_code is not _UNSET:
                kwargs["error_code"] = error_code
            if error_message is not _UNSET:
                kwargs["error_message"] = error_message
            if completion_event is not _UNSET:
                kwargs["completion_event"] = completion_event
            self._runs[run_id] = replace(run, **kwargs)
            if counters is not None:
                current = self._counters.get(run.thread_id)
                base = current or ThreadCounters()
                self._counters[run.thread_id] = ThreadCounters(
                    model_steps=base.model_steps + int(counters.model_steps),
                    tool_rounds=base.tool_rounds + int(counters.tool_rounds),
                    interaction_rounds=base.interaction_rounds + int(counters.interaction_rounds),
                    question_count=base.question_count + int(counters.question_count),
                )
            return True

    def thread_counters(self, thread_id: str):
        with self._lock:
            return self._counters.get(thread_id)

    def clear_thread_counters(self, thread_id: str) -> int:
        with self._lock:
            return 1 if self._counters.pop(thread_id, None) is not None else 0

    def clear_thread_counters_in(self, cur, thread_id: str) -> int:
        return self.clear_thread_counters(thread_id)

    def acquire_recovery(self, run_id, *, actor_user_id, expected_token, execution_token):
        with self._lock:
            run = self._runs.get(run_id)
            if (run is None or run.status is not RunStatus.RUNNING or run.user_id != actor_user_id
                    or run.execution_token != expected_token or run.run_kind is not None):
                return False
            self._runs[run_id] = replace(run, execution_token=execution_token, updated_at=utc_now().isoformat())
            return True

    def fail_orphaned_executing(
        self, *, error_code: str, error_message: str
    ) -> list[str]:
        with self._lock:
            affected: list[str] = []
            for run in list(self._runs.values()):
                if run.status is RunStatus.QUEUED:
                    target = RunStatus.CANCELLED
                elif run.status is RunStatus.RUNNING:
                    target = RunStatus.FAILED
                elif (run.status in _TERMINAL
                      and run.execution_token is not None):
                    # terminal 残留租约清扫：不改变状态、不计入 affected
                    self._runs[run.run_id] = replace(
                        run, execution_token=None,
                        updated_at=utc_now().isoformat(),
                    )
                    continue
                else:
                    continue
                self._runs[run.run_id] = replace(
                    run, status=target, error_code=error_code,
                    error_message=error_message, execution_token=None,
                    updated_at=utc_now().isoformat(),
                )
                affected.append(run.run_id)
            return affected

    # -- 读取 ------------------------------------------------------------

    def get(self, run_id: str) -> PersistedRun | None:
        with self._lock:
            return self._runs.get(run_id)

    def find_nonterminal_by_thread(
        self, thread_id: str
    ) -> PersistedRun | None:
        with self._lock:
            for run in self._runs.values():
                if (run.thread_id == thread_id
                        and run.status not in _TERMINAL):
                    return run
            return None

    def find_by_interaction(self, interaction_id: str) -> PersistedRun | None:
        with self._lock:
            for run in self._runs.values():
                if (run.interaction is not None
                        and run.interaction.interaction_id
                        == interaction_id):
                    return run
            return None

    def latest_by_thread(self, thread_id: str) -> PersistedRun | None:
        with self._lock:
            candidates = [r for r in self._runs.values()
                          if r.thread_id == thread_id]
            if not candidates:
                return None
            return max(candidates, key=lambda r: (r.created_at, r.run_id))

    def latest_active_by_thread(self, thread_id: str) -> PersistedRun | None:
        with self._lock:
            candidates = [r for r in self._runs.values()
                          if r.thread_id == thread_id
                          and r.status in {RunStatus.QUEUED, RunStatus.RUNNING,
                                           RunStatus.WAITING_FOR_USER}]
            if not candidates:
                return None
            return max(candidates, key=lambda r: (r.created_at, r.run_id))

    def clear_thread(self, thread_id: str) -> None:
        with self._lock:
            for run_id in [r.run_id for r in self._runs.values()
                           if r.thread_id == thread_id]:
                self._runs.pop(run_id, None)


def _interaction(run_id, thread_id, prompt="请确认", options=("是", "否")):
    return InteractionRequest.create(
        run_id=run_id, thread_id=thread_id, type="clarification",
        prompt=prompt, options=list(options),
    )


_DEFAULT_SCRIPT = [
    ModelResponse(content="回答", token_usage=5),
    ModelResponse(done=True, token_usage=5),
]


class SlowFakeModel(FakeModel):
    """每步前等待一小段时间的 FakeModel（供 cooperative cancel 竞争窗口）。"""

    async def step(self, request):
        await asyncio.sleep(0.05)
        return await super().step(request)


def _build_harness(
    model_script=None, *, store: FakeRunLifecycleStore | None = None,
    model=None, checkpointer=None, checkpoint_db=None,
    knowledge_retrieval=None, research_store=None,
    planning_store=None, plan_repo=None, limits=None, tool_catalog=None,
    tools=(), planning_snapshot_provider=None,
    task_policy=None,
):
    store = store if store is not None else FakeRunLifecycleStore()
    thread_repo = InMemoryThreadRepository()
    transcript_repo = InMemoryTranscriptRepository()
    recovery_store = MemoryRecoveryStore()
    executor = ToolExecutor(tools, default_timeout_seconds=10)
    deps = HarnessDependencies(
        limits=limits if limits is not None else for_testing(),
        event_store=InMemoryRuntimeEventStore(),
        tool_catalog=tool_catalog if tool_catalog is not None else catalog_for_executor(executor),
        context_assembler=default_context_assembler(
            transcript_resolver=default_transcript_resolver(
                thread_repo=thread_repo, transcript_repo=transcript_repo,
            )
        ),
        checkpoint_provider=recovery_store._provider,
        knowledge_retrieval=knowledge_retrieval,
        task_policy=task_policy,
    )
    model = model or FakeModel(model_script or list(_DEFAULT_SCRIPT))
    harness = PersistentHeritageHarness(
        deps=deps,
        run_store=store,
        thread_repo=thread_repo,
        transcript_repo=transcript_repo,
        recovery_store=recovery_store,
        model=model,
        executor=executor,
        checkpointer=checkpointer,
        checkpoint_db=checkpoint_db,
        research_store=research_store,
        planning_store=planning_store,
        planning_snapshot_provider=planning_snapshot_provider,
        plan_repo=plan_repo,
    )
    return harness, store, thread_repo, transcript_repo, recovery_store


class SharedComponents:
    """共享全部持久化 owner 的进程内组件（镜像生产组合根：两个 Harness
    实例指向同一组 store，各持有各自 model/executor 与进程内 task）。

    执行现场（LangGraph checkpoint）也是跨实例共享的 durable
    站点——生产为 ``AGENT_CHECKPOINT_DB`` 指向的 SQLite 文件，
    测试以同一 ``InMemorySaver`` 实例模拟"同一站点被两个实例访问"。
    """

    def __init__(self) -> None:
        self.store = FakeRunLifecycleStore()
        self.thread_repo = InMemoryThreadRepository()
        self.transcript = InMemoryTranscriptRepository()
        self.recovery = MemoryRecoveryStore()
        self.event_store = InMemoryRuntimeEventStore()
        self.checkpointer = InMemorySaver()

    def harness(self, model_script=None, *, model=None, checkpoint_db=None):
        deps = HarnessDependencies(
            limits=for_testing(),
            event_store=self.event_store,
            tool_catalog=StaticToolCatalog(),
            context_assembler=default_context_assembler(
                transcript_resolver=default_transcript_resolver(
                    thread_repo=self.thread_repo, transcript_repo=self.transcript,
                )
            ),
            checkpoint_provider=self.recovery._provider,
        )
        return PersistentHeritageHarness(
            deps=deps,
            run_store=self.store,
            thread_repo=self.thread_repo,
            transcript_repo=self.transcript,
            recovery_store=self.recovery,
            model=model or FakeModel(model_script or list(_DEFAULT_SCRIPT)),
            executor=ToolExecutor([], default_timeout_seconds=10),
            # checkpoint_db（SQLite 文件）优先：用于 durable 现场用例；
            # 否则共享进程内 saver（同进程跨实例语义）。
            checkpointer=None if checkpoint_db else self.checkpointer,
            checkpoint_db=checkpoint_db,
        )


def _seed_thread(thread_repo, *, user_id="u1"):
    tid = new_thread_id()
    thread_repo.create(ThreadMetadata(thread_id=tid, user_id=user_id))
    return tid


def _run(coro):
    return asyncio.run(coro)


async def _wait_terminal(harness, run_id, timeout=3.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        snapshot = await harness.get_run(run_id)
        if snapshot.status in _TERMINAL:
            return snapshot
        if loop.time() > deadline:
            raise AssertionError(
                f"Run 未在 {timeout}s 内到达终态: {snapshot.status}")
        await asyncio.sleep(0.01)


async def _wait_status(harness, run_id, status, timeout=3.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        snapshot = await harness.get_run(run_id)
        if snapshot.status is status:
            return snapshot
        if snapshot.status in _TERMINAL:
            raise AssertionError(f"Run 提前终态: {snapshot.status}")
        if loop.time() > deadline:
            raise AssertionError(f"Run 未在 {timeout}s 内到达 {status}")
        await asyncio.sleep(0.01)


async def _wait_run_converged(harness, store, run_id, timeout=3.0):
    """等待执行 task 完全收敛（finalize 弹出 task 且租约释放）。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        task = harness._tasks.get(run_id)
        row = store.get(run_id)
        if task is None and row is not None and row.execution_token is None:
            return row
        if loop.time() > deadline:
            raise AssertionError(f"Run 执行 task 未在 {timeout}s 内收敛")
        await asyncio.sleep(0.01)


async def _start_and_wait(harness, command, *, timeout=3.0):
    """同一事件循环内启动并等待终态（后台 task 才能真正执行）。"""
    handle = await harness.start_run(command)
    return handle, await _wait_terminal(harness, handle.run_id, timeout)


async def _start_and_wait_status(harness, command, status, *, timeout=3.0):
    handle = await harness.start_run(command)
    return handle, await _wait_status(harness, handle.run_id, status, timeout)


async def _resume_and_wait(harness, command, *, timeout=3.0):
    """同一事件循环内 resume 并等待终态（resume task 才能真正执行）。"""
    handle = await harness.resume_interaction(command)
    return handle, await _wait_terminal(harness, handle.run_id, timeout)


def _interaction_script(prompt="请确认行程", options=("确认", "取消")):
    return [
        ModelResponse(request_interaction=True,
                      interaction_prompt=prompt,
                      interaction_options=list(options),
                      token_usage=3),
        ModelResponse(content="已确认", done=True, token_usage=3),
    ]


# ── RunLifecycleStore 语义（实现方必须满足） ─────────────────────────────


class TestRunLifecycleStoreSemantics:
    def test_create_duplicate_rejected(self):
        store = FakeRunLifecycleStore()
        now = utc_now().isoformat()
        run = PersistedRun(
            run_id="r1", thread_id="t1", user_id="u1",
            status=RunStatus.QUEUED, created_at=now, updated_at=now,
        )
        store.create(run)
        with pytest.raises(ValueError, match="已存在"):
            store.create(run)

    def test_create_if_thread_free_returns_occupant(self):
        store = FakeRunLifecycleStore()
        now = utc_now().isoformat()
        store.create(PersistedRun(
            run_id="r1", thread_id="t1", user_id="u1",
            status=RunStatus.WAITING_FOR_USER, created_at=now, updated_at=now,
        ))
        busy = store.create_if_thread_free(PersistedRun(
            run_id="r2", thread_id="t1", user_id="u1",
            status=RunStatus.QUEUED, created_at=now, updated_at=now,
        ))
        assert busy is not None and busy.run_id == "r1"
        assert store.get("r2") is None  # 未创建

    def test_create_if_thread_free_guard_includes_execution_lease(self):
        """守卫谓词含执行租约：terminal 但仍持有租约的 Run 同样占用线程
        （原执行 task 未收敛不放行）；持有者 CAS 释放后放行。"""
        store = FakeRunLifecycleStore()
        now = utc_now().isoformat()
        store.create(PersistedRun(
            run_id="r1", thread_id="t1", user_id="u1",
            status=RunStatus.CANCELLED, created_at=now, updated_at=now,
            execution_token="lease-a"))
        busy = store.create_if_thread_free(PersistedRun(
            run_id="r2", thread_id="t1", user_id="u1",
            status=RunStatus.QUEUED, created_at=now, updated_at=now))
        assert busy is not None and busy.run_id == "r1"
        assert store.get("r2") is None  # 未创建：守卫被租约维度保持
        # 持有者 CAS 释放后放行
        assert store.release_execution_lease("r1", "lease-a") is True
        assert store.create_if_thread_free(PersistedRun(
            run_id="r3", thread_id="t1", user_id="u1",
            status=RunStatus.QUEUED, created_at=now, updated_at=now)) is None

    def test_create_if_thread_free_prefers_nonterminal_occupant(self):
        """多占用行并存时的选择语义与持久化实现一致：优先 nonterminal 行
        （真正阻塞 Thread 的 Run），即使其 run_id 字典序更大；只剩
        terminal+租约时仍报告该行。"""
        store = FakeRunLifecycleStore()
        now = "2026-01-02T03:04:05.678900+00:00"
        # 插入顺序（completed 在前）对抗"按插入顺序返回第一个"的弱实现
        store.create(PersistedRun(
            run_id="r-aaa-done", thread_id="t1", user_id="u1",
            status=RunStatus.COMPLETED, created_at=now, updated_at=now,
            execution_token="lease-done"))
        store.create(PersistedRun(
            run_id="r-zzz-run", thread_id="t1", user_id="u1",
            status=RunStatus.RUNNING, created_at=now, updated_at=now,
            execution_token="lease-run"))
        busy = store.create_if_thread_free(PersistedRun(
            run_id="r-new", thread_id="t1", user_id="u1",
            status=RunStatus.QUEUED, created_at=now, updated_at=now))
        assert busy is not None and busy.run_id == "r-zzz-run"
        assert store.get("r-new") is None

    def test_release_execution_lease_is_holder_cas(self):
        """释放是持有者 CAS：令牌不匹配不释放（防误释放/ABA）；重复释放
        幂等返回 False。"""
        store = FakeRunLifecycleStore()
        now = utc_now().isoformat()
        store.create(PersistedRun(
            run_id="r1", thread_id="t1", user_id="u1",
            status=RunStatus.RUNNING, created_at=now, updated_at=now,
            execution_token="lease-a"))
        # 非持有者令牌：不释放
        assert store.release_execution_lease("r1", "not-holder") is False
        assert store.get("r1").execution_token == "lease-a"
        # 持有者令牌：释放；重复释放幂等
        assert store.release_execution_lease("r1", "lease-a") is True
        assert store.get("r1").execution_token is None
        assert store.release_execution_lease("r1", "lease-a") is False

    def test_acquire_resume_atomic_gate(self):
        """resume 准入单事务原子：waiting→running + 清 interaction +
        取得新生命周期租约；状态已被并发改写即失败。"""
        store = FakeRunLifecycleStore()
        now = utc_now().isoformat()
        interaction = _interaction("r1", "t1")
        store.create(PersistedRun(
            run_id="r1", thread_id="t1", user_id="u1",
            status=RunStatus.WAITING_FOR_USER, created_at=now, updated_at=now,
            interaction=interaction))
        assert store.acquire_resume("r1", execution_token="lease-b") is True
        row = store.get("r1")
        assert row.status is RunStatus.RUNNING
        assert row.interaction is None
        assert row.execution_token == "lease-b"
        # 已离开 waiting：再次准入失败（租约不被改写）
        assert store.acquire_resume("r1", execution_token="lease-c") is False
        assert store.get("r1").execution_token == "lease-b"

    def test_fail_orphaned_clears_execution_leases(self):
        """孤儿回收：queued/running 落终态并清租约；terminal 残留租约
        清扫（不改状态、不计入返回值）；waiting 停放不触碰。"""
        store = FakeRunLifecycleStore()
        now = utc_now().isoformat()
        store.create(PersistedRun(
            run_id="rq", thread_id="t1", user_id="u1",
            status=RunStatus.QUEUED, created_at=now, updated_at=now,
            execution_token="lease-q"))
        store.create(PersistedRun(
            run_id="rr", thread_id="t2", user_id="u1",
            status=RunStatus.RUNNING, created_at=now, updated_at=now,
            execution_token="lease-r"))
        store.create(PersistedRun(
            run_id="rc", thread_id="t3", user_id="u1",
            status=RunStatus.COMPLETED, created_at=now, updated_at=now,
            execution_token="lease-stray"))
        store.create(PersistedRun(
            run_id="rw", thread_id="t4", user_id="u1",
            status=RunStatus.WAITING_FOR_USER, created_at=now,
            updated_at=now))
        affected = store.fail_orphaned_executing(
            error_code="TOOL_ERROR", error_message="orphan")
        assert sorted(affected) == ["rq", "rr"]
        assert store.get("rq").execution_token is None
        assert store.get("rr").execution_token is None
        # terminal 残留租约清扫（状态不变）
        assert store.get("rc").status is RunStatus.COMPLETED
        assert store.get("rc").execution_token is None
        # waiting 停放不触碰
        assert store.get("rw").status is RunStatus.WAITING_FOR_USER

    def test_terminal_cannot_be_rewritten(self):
        """terminal 状态不可被改写：乐观并发冲突返回 False。"""
        store = FakeRunLifecycleStore()
        now = utc_now().isoformat()
        store.create(PersistedRun(
            run_id="r1", thread_id="t1", user_id="u1",
            status=RunStatus.COMPLETED, created_at=now, updated_at=now,
        ))
        assert store.transition(
            "r1", expected_status=RunStatus.COMPLETED,
            target_status=RunStatus.RUNNING,
        ) is False
        assert store.get("r1").status is RunStatus.COMPLETED

    def test_transition_expected_mismatch_returns_false(self):
        store = FakeRunLifecycleStore()
        now = utc_now().isoformat()
        store.create(PersistedRun(
            run_id="r1", thread_id="t1", user_id="u1",
            status=RunStatus.RUNNING, created_at=now, updated_at=now,
        ))
        assert store.transition(
            "r1", expected_status=RunStatus.WAITING_FOR_USER,
            target_status=RunStatus.RUNNING,
        ) is False
        assert store.get("r1").status is RunStatus.RUNNING

    def test_transition_carries_interaction_atomically(self):
        store = FakeRunLifecycleStore()
        now = utc_now().isoformat()
        store.create(PersistedRun(
            run_id="r1", thread_id="t1", user_id="u1",
            status=RunStatus.RUNNING, created_at=now, updated_at=now,
        ))
        interaction = _interaction("r1", "t1")
        assert store.transition(
            "r1", expected_status=RunStatus.RUNNING,
            target_status=RunStatus.WAITING_FOR_USER,
            pending_interaction=interaction,
        ) is True
        loaded = store.get("r1")
        assert loaded.status is RunStatus.WAITING_FOR_USER
        assert loaded.interaction is interaction
        assert loaded.error_code is None
        # 显式 None 清除 interaction
        assert store.transition(
            "r1", expected_status=RunStatus.WAITING_FOR_USER,
            target_status=RunStatus.RUNNING,
            pending_interaction=None,
        ) is True
        assert store.get("r1").interaction is None

    def test_fail_orphaned_policy(self):
        store = FakeRunLifecycleStore()
        now = utc_now().isoformat()
        store.create(PersistedRun(
            run_id="rq", thread_id="t1", user_id="u1",
            status=RunStatus.QUEUED, created_at=now, updated_at=now))
        store.create(PersistedRun(
            run_id="rr", thread_id="t2", user_id="u1",
            status=RunStatus.RUNNING, created_at=now, updated_at=now))
        store.create(PersistedRun(
            run_id="rw", thread_id="t3", user_id="u1",
            status=RunStatus.WAITING_FOR_USER, created_at=now,
            updated_at=now))
        store.create(PersistedRun(
            run_id="rc", thread_id="t4", user_id="u1",
            status=RunStatus.COMPLETED, created_at=now, updated_at=now))
        affected = store.fail_orphaned_executing(
            error_code="TOOL_ERROR", error_message="orphan")
        assert sorted(affected) == ["rq", "rr"]
        assert store.get("rq").status is RunStatus.CANCELLED
        assert store.get("rr").status is RunStatus.FAILED
        assert store.get("rr").error_message == "orphan"
        # waiting_for_user（合法停放）与 terminal 不触碰
        assert store.get("rw").status is RunStatus.WAITING_FOR_USER
        assert store.get("rc").status is RunStatus.COMPLETED
        assert store.get("rc").error_message is None

    def test_clear_thread_is_targeted(self):
        store = FakeRunLifecycleStore()
        now = utc_now().isoformat()
        store.create(PersistedRun(
            run_id="r1", thread_id="t1", user_id="u1",
            status=RunStatus.COMPLETED, created_at=now, updated_at=now))
        store.create(PersistedRun(
            run_id="r2", thread_id="t2", user_id="u1",
            status=RunStatus.COMPLETED, created_at=now, updated_at=now))
        store.clear_thread("t1")
        assert store.get("r1") is None
        assert store.get("r2") is not None


# ── PersistentHeritageHarness 生命周期 ───────────────────────────────────


class TestPersistentHarnessLifecycle:
    def test_submission_replay_uses_durable_owner_and_original_action(self):
        from uuid import uuid4

        async def scenario():
            shared = SharedComponents()
            tid = _seed_thread(shared.thread_repo)
            first, second = shared.harness(), shared.harness()
            request = dict(thread_id=tid, actor_user_id="u1", request_id=str(uuid4()),
                           user_input="继续", metadata={"submission": {"planning_continue": True}})
            try:
                handle, _ = await _start_and_wait(first, StartRunCommand(**request))
                replay = await second.start_run(StartRunCommand(**request))
                assert replay.run_id == handle.run_id and replay.status == RunStatus.COMPLETED
                for override in ({"actor_user_id": "u2"},
                                 {"metadata": {"submission": {"planning_continue": False}}}):
                    with pytest.raises(HarnessRuntimeError):
                        await second.start_run(StartRunCommand(**{**request, **override}))
                assert len(shared.transcript.list_messages(tid)) == 2
            finally:
                await first.aclose()
                await second.aclose()

        _run(scenario())

    def test_submission_identity_survives_terminal_and_allows_new_intent(self):
        from uuid import uuid4

        async def scenario():
            harness, _, threads, transcript, _ = _build_harness([
                ModelResponse(content="完成", done=True), ModelResponse(content="再次完成", done=True)])
            tid = _seed_thread(threads)
            key = str(uuid4())

            def command(request_id, text="再执行一次"):
                return StartRunCommand(thread_id=tid, actor_user_id="u1", user_input=text,
                                       request_id=request_id)

            try:
                first = await harness.start_run(command(key))
                assert (await harness.start_run(command(key))).run_id == first.run_id
                await _wait_terminal(harness, first.run_id)
                assert (await harness.start_run(command(key))).status == RunStatus.COMPLETED
                with pytest.raises(HarnessRuntimeError) as err:
                    await harness.start_run(command(key, "不同的委托"))
                assert err.value.code == ErrorCode.VALIDATION_ERROR
                second, _ = await _start_and_wait(harness, command(str(uuid4())))
                assert second.run_id != first.run_id
                assert (await harness.start_run(command(key))).run_id == first.run_id
                assert len(transcript.list_messages(tid)) == 4
            finally:
                await harness.aclose()

        _run(scenario())

    def test_start_to_completed_via_harness_path(self):
        harness, store, trepo, transcript, recovery = _build_harness()
        tid = _seed_thread(trepo)
        handle, snapshot = _run(_start_and_wait(harness, StartRunCommand(
            thread_id=tid, user_input="你好", actor_user_id="u1")))
        assert handle.status is RunStatus.RUNNING
        assert snapshot.status is RunStatus.COMPLETED
        # 守卫由 Run 行状态推导：terminal 即释放
        assert store.find_nonterminal_by_thread(tid) is None
        # assistant 消息进入 Transcript（无损审计真相）
        messages = transcript.list_messages(tid)
        assert [m.role.value for m in messages] == ["user", "assistant"]
        assert messages[-1].content == "回答"
        assert messages[-1].run_id == handle.run_id
        # terminal 保存 Recovery State（仅 continuation 引用）
        state = recovery.load(tid)
        assert state is not None
        assert state.run_coordination["run_id"] == handle.run_id
        assert state.run_coordination["status"] == "completed"

    def test_start_records_run_owner_with_authenticated_actor(self):
        """Run-Thread/User 关联不可伪造：user_id 来自认证 actor。"""
        harness, store, trepo, _, _ = _build_harness()
        tid = _seed_thread(trepo, user_id="owner")
        handle, _ = _run(_start_and_wait(harness, StartRunCommand(
            thread_id=tid, user_input="x", actor_user_id="owner")))
        row = store.get(handle.run_id)
        assert row.user_id == "owner"
        assert row.thread_id == tid

    def test_run_not_found_and_thread_guards(self):
        harness, _, trepo, _, _ = _build_harness()
        with pytest.raises(HarnessRuntimeError) as exc:
            _run(harness.get_run("no-such-run"))
        assert exc.value.code is ErrorCode.RUN_NOT_FOUND
        with pytest.raises(HarnessRuntimeError) as exc:
            _run(harness.start_run(StartRunCommand(
                thread_id="missing", user_input="x", actor_user_id="u1")))
        assert exc.value.code is ErrorCode.THREAD_NOT_FOUND
        tid = _seed_thread(trepo, user_id="owner")
        with pytest.raises(HarnessRuntimeError) as exc:
            _run(harness.start_run(StartRunCommand(
                thread_id=tid, user_input="x", actor_user_id="intruder")))
        assert exc.value.code is ErrorCode.THREAD_FORBIDDEN

    def test_thread_busy_across_harness_instances(self):
        """同 Thread 单 nonterminal Run 守卫跨实例生效（持久化 owner）。

        h1/h2 共享同一组持久化 owner（Run store/Thread/Transcript/
        Recovery/Event store），无共享内存锁——THREAD_BUSY 必须由持久化
        守卫产生；取消后线程释放，新实例可启动。
        """
        shared = SharedComponents()
        h1 = shared.harness(_interaction_script())
        h2 = shared.harness()
        tid = _seed_thread(shared.thread_repo)
        handle, snapshot = _run(_start_and_wait_status(
            h1, StartRunCommand(thread_id=tid, user_input="需要确认",
                                actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        assert snapshot.status is RunStatus.WAITING_FOR_USER
        with pytest.raises(HarnessRuntimeError) as exc:
            _run(h2.start_run(StartRunCommand(
                thread_id=tid, user_input="再来一次", actor_user_id="u1")))
        assert exc.value.code is ErrorCode.THREAD_BUSY
        # 取消后线程释放，新实例可启动
        _run(h1.cancel_run(handle.run_id, "u1"))
        handle2, final = _run(_start_and_wait(h2, StartRunCommand(
            thread_id=tid, user_input="再来一次", actor_user_id="u1")))
        assert final.status is RunStatus.COMPLETED
        assert handle2.run_id != handle.run_id

    def test_cross_instance_state_rebuild_via_harness_path(self):
        """重建语义：新 Harness 实例经真实 Harness 路径读回状态/事件/Recovery。"""
        shared = SharedComponents()
        h1 = shared.harness()
        tid = _seed_thread(shared.thread_repo)
        handle, _ = _run(_start_and_wait(h1, StartRunCommand(
            thread_id=tid, user_input="你好", actor_user_id="u1")))
        # 进程 B：全新 Harness 实例（共享持久化 owner，无进程内状态）
        h2 = shared.harness()
        snapshot = _run(h2.get_run(handle.run_id))
        assert snapshot.status is RunStatus.COMPLETED
        assert snapshot.thread_id == tid
        # 事件 replay（游标续传）经 h2 路径可读
        events = _run(h2.stream_run(handle.run_id))
        assert [e.event_id for e in events] == sorted(
            e.event_id for e in events)
        assert events[-1].type.value == "done"
        replay = _run(h2.stream_run(
            handle.run_id, after_event_id=events[0].event_id))
        assert replay[0].event_id == events[0].event_id + 1
        # Recovery 经 h2 路径可读
        recovered = _run(h2.recover_thread(tid, "u1"))
        assert recovered.latest_run_id == handle.run_id
        assert recovered.recovery_state is not None
        assert recovered.recovery_state.thread_id == tid

    def test_events_replay_cursor_semantics(self):
        harness, _, trepo, _, _ = _build_harness()
        tid = _seed_thread(trepo)
        handle, _ = _run(_start_and_wait(harness, StartRunCommand(
            thread_id=tid, user_input="你好", actor_user_id="u1")))
        events = _run(harness.stream_run(handle.run_id))
        # Run 内 event_id 严格单调（从 1 连续递增），游标之后不重不漏
        assert [e.event_id for e in events] == list(
            range(1, len(events) + 1))
        mid = events[0].event_id
        tail = _run(harness.stream_run(handle.run_id, after_event_id=mid))
        assert [e.event_id for e in tail] == list(
            range(mid + 1, len(events) + 1))


class _TouchBoomRepo(InMemoryThreadRepository):
    """touch 永远抛异常的坏 repo：验证排序提示失败不破坏 Run 终态。"""

    def touch(self, thread_id):
        raise RuntimeError("touch 失败（注入）")


class TestPersistentHarnessTouch:
    """Run 活动（新 Run/用户消息/状态推进）内部接线 touch
    Thread ``updated_at``（历史列表排序提示）；无公开 API 面。"""

    def test_start_and_finalize_touch_thread_updated_at(self):
        """新 Run（用户消息入 Transcript）与状态推进（终态）都刷新 updated_at。"""
        harness, store, trepo, _, _ = _build_harness()
        tid = _seed_thread(trepo)
        # seed 后回拨固定过去值：严格递增断言不依赖两次 utc_now() 落在
        # 同一时钟分辨率的瞬时竞态
        trepo.update(trepo.get(tid).model_copy(
            update={"updated_at": utc_now() - timedelta(seconds=1)},
        ))
        before = trepo.get(tid).updated_at
        handle, snapshot = _run(_start_and_wait(harness, StartRunCommand(
            thread_id=tid, user_input="你好", actor_user_id="u1")))
        assert snapshot.status is RunStatus.COMPLETED
        assert trepo.get(tid).updated_at > before

    def test_touch_failure_does_not_break_run_terminal(self):
        """touch 是派生排序提示而非真相源：repo.touch 失败不影响 Run 完成。"""
        store = FakeRunLifecycleStore()
        trepo = _TouchBoomRepo()
        transcript_repo = InMemoryTranscriptRepository()
        recovery_store = MemoryRecoveryStore()
        deps = HarnessDependencies(
            limits=for_testing(),
            event_store=InMemoryRuntimeEventStore(),
            tool_catalog=StaticToolCatalog(),
            context_assembler=default_context_assembler(
                transcript_resolver=default_transcript_resolver(
                    thread_repo=trepo, transcript_repo=transcript_repo,
                )
            ),
            checkpoint_provider=recovery_store._provider,
        )
        harness = PersistentHeritageHarness(
            deps=deps, run_store=store, thread_repo=trepo,
            transcript_repo=transcript_repo, recovery_store=recovery_store,
            model=FakeModel(list(_DEFAULT_SCRIPT)),
            executor=ToolExecutor([], default_timeout_seconds=10),
        )
        tid = _seed_thread(trepo)
        handle, snapshot = _run(_start_and_wait(harness, StartRunCommand(
            thread_id=tid, user_input="你好", actor_user_id="u1")))
        assert snapshot.status is RunStatus.COMPLETED
        messages = transcript_repo.list_messages(tid)
        assert [m.role.value for m in messages] == ["user", "assistant"]

    def test_cross_owner_start_does_not_touch_thread(self):
        """越权 start_run 被拒且不 touch（owner 校验先于活动接线）。"""
        harness, store, trepo, _, _ = _build_harness()
        tid = _seed_thread(trepo, user_id="owner")
        before = trepo.get(tid).updated_at
        with pytest.raises(HarnessRuntimeError) as exc:
            _run(harness.start_run(StartRunCommand(
                thread_id=tid, user_input="x", actor_user_id="intruder")))
        assert exc.value.code is ErrorCode.THREAD_FORBIDDEN
        assert trepo.get(tid).updated_at == before


class TestPersistentHarnessInteraction:
    def test_waiting_interaction_persisted_then_resumed(self):
        harness, store, trepo, transcript, _ = _build_harness(
            _interaction_script())
        tid = _seed_thread(trepo)
        handle, snapshot = _run(_start_and_wait_status(
            harness, StartRunCommand(thread_id=tid, user_input="帮我规划",
                                     actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        assert snapshot.interaction is not None
        assert snapshot.interaction.prompt == "请确认行程"
        # pending interaction 持久化在 Run 行内（重建后可读）
        assert store.get(handle.run_id).interaction is not None
        assert store.find_by_interaction(
            snapshot.interaction.interaction_id).run_id == handle.run_id
        # resume 同一 Run（不新建）
        resumed, final = _run(_resume_and_wait(harness,
            ResumeInteractionCommand(
                interaction_id=snapshot.interaction.interaction_id,
                answer="确认", actor_user_id="u1",
                run_id=handle.run_id)))
        assert resumed.run_id == handle.run_id
        assert final.status is RunStatus.COMPLETED
        assert final.interaction is None
        messages = transcript.list_messages(tid)
        assert messages[-1].role.value == "assistant"
        assert messages[-1].content == "已确认"

    def test_legacy_single_answer_keeps_question_prompt_for_model(self):
        seen_inputs = []
        model = FakeModel(
            _interaction_script(prompt="同行几个人？", options=("2", "3")),
            on_step=lambda request: seen_inputs.append(request.user_input),
        )
        harness, store, trepo, transcript, _ = _build_harness(model=model)
        tid = _seed_thread(trepo)
        handle, snapshot = _run(_start_and_wait_status(
            harness, StartRunCommand(thread_id=tid, user_input="帮我规划",
                                     actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        _run(_resume_and_wait(harness, ResumeInteractionCommand(
            interaction_id=snapshot.interaction.interaction_id, answer="3",
            actor_user_id="u1", run_id=handle.run_id)))
        assert seen_inputs[-1] == "同行几个人？\n回答：3"
        # Transcript 落库仍是用户原始答案文本。
        assert "3" in [m.content for m in transcript.list_messages(tid)]

    def test_single_question_structured_evidence_excludes_prompt(self):
        captured = {}

        async def capture(execution_context=None, **kwargs):
            captured.update(execution_context or {})
            return {"ok": True}

        script = [
            ModelResponse(
                request_interaction=True,
                interaction_prompt="几个人出行（例如2人或3人）？",
                interaction_field="companion_count",
                interaction_options=["2", "3"], token_usage=1),
            ModelResponse(tool_calls=[tool_call("cap", "capture")], token_usage=1),
            ModelResponse(content="已记录", done=True, token_usage=1),
        ]
        harness, _, trepo, _, _ = _build_harness(
            script, tools=(make_tool("capture", capture),))
        tid = _seed_thread(trepo)
        handle, snapshot = _run(_start_and_wait_status(
            harness, StartRunCommand(thread_id=tid, user_input="帮我规划",
                                     actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        _run(_resume_and_wait(harness, ResumeInteractionCommand(
            interaction_id=snapshot.interaction.interaction_id, answer="2",
            actor_user_id="u1", run_id=handle.run_id)))
        record = captured["_user_evidence"][-1]
        assert record["kind"] == "ask_answer"
        assert record["field"] == "companion_count"
        assert record["prompt"] == "几个人出行（例如2人或3人）？"
        assert record["answer"] == "2"
        # 命题验证面按用户原话校验：
        # 引用答案原文 → user_input；引用题干（非用户原话）→ quote_not_found。
        from datetime import date

        from Agent.domain.planning_draft.explicit_input import evidence_quote_texts
        from Agent.domain.planning_draft.planning import PlanningRequirements
        from Agent.domain.planning_draft.propositions import validate_field_updates
        texts = evidence_quote_texts(captured["_user_evidence"])
        accepted = validate_field_updates(
            evidence_texts=texts,
            fields={"companion_count": {"value": 2, "quote": "2"}},
            current=PlanningRequirements(), today=date(2026, 12, 19))
        assert [(u["field"], u["source"]) for u in accepted.updates] == [
            ("companion_count", "user_input")]
        prompt_quoted = validate_field_updates(
            evidence_texts=texts,
            fields={"companion_count": {"value": 3, "quote": "3人"}},
            current=PlanningRequirements(), today=date(2026, 12, 19))
        assert prompt_quoted.updates == ()
        assert prompt_quoted.rejected[0]["reason"] == "quote_not_found"

    def test_single_date_question_negative_does_not_become_user_input(self):
        captured = {}

        async def capture(execution_context=None, **kwargs):
            captured.update(execution_context or {})
            return {"ok": True}

        script = [
            ModelResponse(
                request_interaction=True,
                interaction_prompt="要安排2026-12-25出发吗？",
                interaction_options=["要", "不要"], token_usage=1),
            ModelResponse(tool_calls=[tool_call("cap", "capture")], token_usage=1),
            ModelResponse(content="已记录", done=True, token_usage=1),
        ]
        harness, _, trepo, _, _ = _build_harness(
            script, tools=(make_tool("capture", capture),))
        tid = _seed_thread(trepo)
        handle, snapshot = _run(_start_and_wait_status(
            harness, StartRunCommand(thread_id=tid, user_input="帮我规划",
                                     actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        _run(_resume_and_wait(harness, ResumeInteractionCommand(
            interaction_id=snapshot.interaction.interaction_id, answer="不要",
            actor_user_id="u1", run_id=handle.run_id)))
        record = captured["_user_evidence"][-1]
        assert record["answer"] == "不要"
        assert record["prompt"] == "要安排2026-12-25出发吗？"
        # 题干隔离不变：日期只出现在题干（非用户原话），命题引用被拒。
        from datetime import date

        from Agent.domain.planning_draft.explicit_input import evidence_quote_texts
        from Agent.domain.planning_draft.planning import PlanningRequirements
        from Agent.domain.planning_draft.propositions import validate_field_updates
        result = validate_field_updates(
            evidence_texts=evidence_quote_texts(captured["_user_evidence"]),
            fields={"plan_date": {"value": "2026-12-25",
                                  "quote": "2026-12-25", "kind": "iso_date"}},
            current=PlanningRequirements(), today=date(2026, 12, 19))
        assert result.updates == ()
        assert result.rejected[0]["reason"] == "quote_not_found"

    def test_batch_answer_message_ids_fit_column(self):
        """批量卡的 question_id 由模型自报、长度不可控：答案行 ``message_id``
        必须定长 ≤ 64（VARCHAR(64)）。

        真实场景中 ``msg-{36 位 run_id}-r-{8}-{question_id}`` 拼上
        ``departure_from_city`` 等 19 字符题 id 会超 MySQL 列宽（1406），
        resume 端点直接 500。题 id 只留在
        provenance，message_id 用 interaction 短标签 + 题序号。
        """
        long_ids = ("departure_from_city_hub", "travel_days_with_return_leg")
        questions = tuple({"id": question_id, "prompt": f"问题{index}"}
                          for index, question_id in enumerate(long_ids))
        script = [
            ModelResponse(request_interaction=True,
                          interaction_prompt=questions[0]["prompt"],
                          interaction_questions=questions, token_usage=3),
            ModelResponse(content="已记录", done=True, token_usage=3),
        ]
        harness, _, trepo, transcript, _ = _build_harness(script)
        tid = _seed_thread(trepo)
        handle, snapshot = _run(_start_and_wait_status(
            harness, StartRunCommand(thread_id=tid, user_input="帮我规划",
                                     actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        _run(_resume_and_wait(harness, ResumeInteractionCommand(
            interaction_id=snapshot.interaction.interaction_id,
            answers=tuple({"id": question_id, "answer": "答"}
                          for question_id in long_ids),
            actor_user_id="u1", run_id=handle.run_id)))
        answers = [message for message in transcript.list_messages(tid)
                   if (message.provenance or {}).get("kind") == "interaction_answer"]
        assert [message.provenance["question_id"] for message in answers] == list(long_ids)
        for message in answers:
            assert len(message.message_id) <= 64, message.message_id
        # 同批内唯一（短标签 + 题序号）。
        assert len({message.message_id for message in answers}) == len(answers)

    def test_interaction_transcript_double_write(self):
        """transcript 双落：挂起时问句落 assistant、resume 时
        答案落 user——问-答对进对话流（刷新后由 Transcript 承载已答历史），
        模型 resume 后经上下文窗口看到自己问了什么。"""
        harness, _, trepo, transcript, _ = _build_harness(_interaction_script())
        tid = _seed_thread(trepo)
        handle, snapshot = _run(_start_and_wait_status(
            harness, StartRunCommand(thread_id=tid, user_input="帮我规划",
                                     actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        # 挂起即落：user 输入 + assistant 问句（此时答案尚未发生）。
        suspended = transcript.list_messages(tid)
        assert [(m.role.value, m.content) for m in suspended] == [
            ("user", "帮我规划"), ("assistant", "请确认行程"),
        ]
        _run(_resume_and_wait(harness, ResumeInteractionCommand(
            interaction_id=snapshot.interaction.interaction_id,
            answer="确认", actor_user_id="u1", run_id=handle.run_id)))
        # 恢复后答案以 user 身份落库，问-答对保持相邻顺序。
        after = transcript.list_messages(tid)
        assert [(m.role.value, m.content) for m in after] == [
            ("user", "帮我规划"), ("assistant", "请确认行程"),
            ("user", "确认"), ("assistant", "已确认"),
        ]

    def test_interaction_transcript_ids_unique_across_rounds(self):
        """多轮交互反复挂起：每轮问/答的 message_id 唯一（uuid 后缀防撞车）。"""
        script = [
            ModelResponse(request_interaction=True, interaction_prompt="问1",
                          interaction_options=["a"], token_usage=1),
            ModelResponse(request_interaction=True, interaction_prompt="问2",
                          interaction_options=["b"], token_usage=1),
            ModelResponse(content="完成", done=True, token_usage=1),
        ]
        harness, _, trepo, transcript, _ = _build_harness(script)
        tid = _seed_thread(trepo)
        handle, snapshot = _run(_start_and_wait_status(
            harness, StartRunCommand(thread_id=tid, user_input="帮我规划",
                                     actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        async def _resume_to_next_suspend():
            # 首轮 resume 后模型再次请求交互（waiting 非终态）：
            # 等停放而非终态。
            h = await harness.resume_interaction(ResumeInteractionCommand(
                interaction_id=snapshot.interaction.interaction_id,
                answer="答一", actor_user_id="u1", run_id=handle.run_id))
            return h, await _wait_status(
                harness, h.run_id, RunStatus.WAITING_FOR_USER)

        _, second = _run(_resume_to_next_suspend())
        assert second.interaction.prompt == "问2"
        _, final = _run(_resume_and_wait(harness, ResumeInteractionCommand(
            interaction_id=second.interaction.interaction_id,
            answer="答二", actor_user_id="u1", run_id=handle.run_id)))
        assert final.status is RunStatus.COMPLETED
        messages = transcript.list_messages(tid)
        ids = [m.message_id for m in messages]
        assert len(ids) == len(set(ids))
        assert [(m.role.value, m.content) for m in messages] == [
            ("user", "帮我规划"), ("assistant", "问1"),
            ("user", "答一"), ("assistant", "问2"),
            ("user", "答二"), ("assistant", "完成"),
        ]

    def test_interaction_question_provenance_keeps_form_shape(self):
        """刷新后的历史 Ask 要能展开原问题/选项：持久化 provenance 保留
        question payload，不重建提交状态。"""
        questions = (
            {"id": "mountain", "prompt": "想爬哪座山？", "options": ["山 A", "山 B"],
             "multi_select": False, "allow_free_text": True},
            {"id": "day", "prompt": "哪一天？", "options": ["第 4 天"],
             "multi_select": False, "allow_free_text": True},
        )
        script = [ModelResponse(request_interaction=True,
                                interaction_prompt=questions[0]["prompt"],
                                interaction_options=["山 A", "山 B"],
                                interaction_questions=questions, token_usage=1),
                  ModelResponse(content="完成", done=True, token_usage=1)]
        harness, _, trepo, transcript, _ = _build_harness(script)
        tid = _seed_thread(trepo)
        handle, snapshot = _run(_start_and_wait_status(
            harness, StartRunCommand(thread_id=tid, user_input="帮我规划",
                                     actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        _run(_resume_and_wait(harness, ResumeInteractionCommand(
            interaction_id=snapshot.interaction.interaction_id,
            answers=tuple({"id": item["id"], "answer": "答"}
                          for item in questions),
            actor_user_id="u1", run_id=handle.run_id)))
        question = next(message for message in transcript.list_messages(tid)
                        if (message.provenance or {}).get("kind")
                        == "interaction_question")
        provenance = question.provenance
        assert provenance["interaction_id"] == snapshot.interaction.interaction_id
        assert provenance["prompt"] == "想爬哪座山？"
        assert provenance["options"] == ("山 A", "山 B")
        assert [item["id"] for item in provenance["questions"]] == ["mountain", "day"]
        assert provenance["multi_select"] is False
        assert provenance["allow_free_text"] is True

    def test_cross_instance_resume_executes_minimal_resume(self):
        """最小 resume 跨实例：resume 只依赖持久化 Run 行 + 共享执行现场
        （checkpoint 站点），不依赖原实例的进程内 task/pending 状态。"""
        shared = SharedComponents()
        h1 = shared.harness(_interaction_script())
        tid = _seed_thread(shared.thread_repo)
        handle, snapshot = _run(_start_and_wait_status(
            h1, StartRunCommand(thread_id=tid, user_input="帮我规划",
                                actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        # h2：全新实例（无 h1 的进程内状态），完成 resume 执行
        h2 = shared.harness([
            ModelResponse(content="跨实例已确认", done=True, token_usage=2),
        ])
        _, final = _run(_resume_and_wait(h2, ResumeInteractionCommand(
            interaction_id=snapshot.interaction.interaction_id,
            answer="确认", actor_user_id="u1",
            run_id=handle.run_id)))
        assert final.status is RunStatus.COMPLETED
        assert shared.store.get(handle.run_id).status is RunStatus.COMPLETED

    def test_cross_instance_resume_from_durable_checkpoint_file(self, tmp_path):
        """durable 现场：挂起现场落 SQLite 文件；新实例（新连接）从同一文件

        恢复同一轮执行——进程重启后 resume 可用的直接证据。
        """
        shared = SharedComponents()
        db_path = str(tmp_path / "runtime-checkpoint.db")
        h1 = shared.harness(_interaction_script(), checkpoint_db=db_path)
        tid = _seed_thread(shared.thread_repo)
        handle, snapshot = _run(_start_and_wait_status(
            h1, StartRunCommand(thread_id=tid, user_input="帮我规划",
                                actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        h2 = shared.harness(
            [ModelResponse(content="跨实例已确认", done=True, token_usage=2)],
            checkpoint_db=db_path,
        )
        _, final = _run(_resume_and_wait(h2, ResumeInteractionCommand(
            interaction_id=snapshot.interaction.interaction_id,
            answer="确认", actor_user_id="u1",
            run_id=handle.run_id)))
        assert final.status is RunStatus.COMPLETED
        assert shared.store.get(handle.run_id).status is RunStatus.COMPLETED

    def test_resume_requires_matching_run_id(self):
        harness, store, trepo, _, _ = _build_harness(_interaction_script())
        tid = _seed_thread(trepo)
        handle, snapshot = _run(_start_and_wait_status(
            harness, StartRunCommand(thread_id=tid, user_input="x",
                                     actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        with pytest.raises(HarnessRuntimeError) as exc:
            _run(harness.resume_interaction(ResumeInteractionCommand(
                interaction_id=snapshot.interaction.interaction_id,
                answer="确认", actor_user_id="u1",
                run_id=new_run_id())))
        assert exc.value.code is ErrorCode.INVALID_RESUME
        # 状态未被改写
        assert store.get(handle.run_id).status is RunStatus.WAITING_FOR_USER

    def test_resume_ownership_checked_before_state_disclosure(self):
        """跨用户 resume：THREAD_FORBIDDEN 且 details 不携带可枚举资源字段。"""
        harness, store, trepo, _, _ = _build_harness(_interaction_script())
        tid = _seed_thread(trepo)
        handle, snapshot = _run(_start_and_wait_status(
            harness, StartRunCommand(thread_id=tid, user_input="x",
                                     actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        with pytest.raises(HarnessRuntimeError) as exc:
            _run(harness.resume_interaction(ResumeInteractionCommand(
                interaction_id=snapshot.interaction.interaction_id,
                answer="确认", actor_user_id="intruder")))
        assert exc.value.code is ErrorCode.THREAD_FORBIDDEN
        assert exc.value.error.details is None
        assert store.get(handle.run_id).status is RunStatus.WAITING_FOR_USER

    def test_resume_unknown_interaction(self):
        harness, _, trepo, _, _ = _build_harness()
        _seed_thread(trepo)
        with pytest.raises(HarnessRuntimeError) as exc:
            _run(harness.resume_interaction(ResumeInteractionCommand(
                interaction_id="no-such", answer="x", actor_user_id="u1")))
        assert exc.value.code is ErrorCode.INTERACTION_NOT_FOUND

    def test_concurrent_resume_race_rejected_by_optimistic_gate(self):
        """乐观并发 gate：resume 原子准入失败（并发 resume/cancel 先行）
        统一拒绝，状态不被改写、不启动恢复 task。"""

        class FailOnceStore(FakeRunLifecycleStore):
            def __init__(self):
                super().__init__()
                self._failed_once = False

            def acquire_resume(self, run_id, *, execution_token):
                if not self._failed_once:
                    self._failed_once = True
                    return False  # 模拟状态已被并发 resume/cancel 改写
                return super().acquire_resume(
                    run_id, execution_token=execution_token)

        harness, store, trepo, _, _ = _build_harness(
            _interaction_script(), store=FailOnceStore())
        tid = _seed_thread(trepo)
        handle, snapshot = _run(_start_and_wait_status(
            harness, StartRunCommand(thread_id=tid, user_input="x",
                                     actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        with pytest.raises(HarnessRuntimeError) as exc:
            _run(harness.resume_interaction(ResumeInteractionCommand(
                interaction_id=snapshot.interaction.interaction_id,
                answer="确认", actor_user_id="u1")))
        assert exc.value.code is ErrorCode.INVALID_RESUME
        assert store.get(handle.run_id).status is RunStatus.WAITING_FOR_USER

    def test_interaction_event_projected_after_persistence(self):
        """事件顺序契约：interaction_request 在 pending interaction 随
        WAITING 状态转换**持久化成功之后**才投影（持久化 → 事件）。

        内核步骤不再提前发事件（失败时不产生前端等待态）；事件载荷与
        挂起现场一致（多题卡字段齐全），且是挂起时刻的最后一条事件。
        """
        harness, store, trepo, _, _ = _build_harness(_interaction_script())
        tid = _seed_thread(trepo)
        handle, snapshot = _run(_start_and_wait_status(
            harness, StartRunCommand(thread_id=tid, user_input="帮我规划",
                                     actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        events = harness._deps.require("event_store").list_events(handle.run_id)
        interaction_events = [event for event in events
                              if event.type is EventType.INTERACTION_REQUEST]
        assert len(interaction_events) == 1
        payload = interaction_events[0].payload
        assert payload["interaction_id"] == snapshot.interaction.interaction_id
        assert payload["prompt"] == "请确认行程"
        assert list(payload["options"]) == ["确认", "取消"]
        assert payload["questions"] == []
        # 挂起时刻事件即最后一条（先于 resume 阶段的任何事件）
        assert events[-1].type is EventType.INTERACTION_REQUEST
        # 且此刻 pending interaction 已随状态转换持久化（原子提交在前）
        assert store.get(handle.run_id).interaction is not None

    def test_interaction_event_absent_when_persistence_fails(self):
        """持久化失败（WAITING 转换被拒）不得推送 interaction_request：
        前端等待态不早于可恢复的交互现场，Run 安全落 FAILED。"""

        class RejectWaitingStore(FakeRunLifecycleStore):
            def transition(self, run_id, *, expected_status, target_status,
                           **kwargs):
                if target_status is RunStatus.WAITING_FOR_USER:
                    return False  # 模拟持久化 owner 拒绝 WAITING 转换
                return super().transition(
                    run_id, expected_status=expected_status,
                    target_status=target_status, **kwargs)

        harness, store, trepo, _, _ = _build_harness(
            _interaction_script(), store=RejectWaitingStore())
        tid = _seed_thread(trepo)
        # start 与等待必须在同一事件循环（后台 task 随旧 loop 关闭被取消）
        handle, snapshot = _run(_start_and_wait(harness, StartRunCommand(
            thread_id=tid, user_input="帮我规划", actor_user_id="u1")))
        assert snapshot.status is RunStatus.FAILED
        assert snapshot.interaction is None
        assert store.get(handle.run_id).interaction is None
        events = harness._deps.require("event_store").list_events(handle.run_id)
        assert [event for event in events
                if event.type is EventType.INTERACTION_REQUEST] == []

    def test_repeated_resume_same_answers_is_idempotent(self):
        """重复 resume 幂等：pending 已被消费（acquire_resume 原子准入即清）
        后，同一交互的同一批答案（逐题一致、strip 等价、顺序无关）幂等
        返回当前 Run 状态，不重复消费答案、不重复落库。"""
        questions = (
            {"id": "departure", "prompt": "从哪出发？", "options": ["西安", "宝鸡"]},
            {"id": "days", "prompt": "玩几天？"},
        )
        script = [
            ModelResponse(request_interaction=True,
                          interaction_prompt=questions[0]["prompt"],
                          interaction_questions=questions, token_usage=3),
            ModelResponse(content="已记录", done=True, token_usage=3),
        ]
        harness, _, trepo, transcript, _ = _build_harness(script)
        tid = _seed_thread(trepo)
        handle, snapshot = _run(_start_and_wait_status(
            harness, StartRunCommand(thread_id=tid, user_input="帮我规划",
                                     actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        _, final = _run(_resume_and_wait(harness, ResumeInteractionCommand(
            interaction_id=snapshot.interaction.interaction_id,
            answers=({"id": "departure", "answer": "西安"},
                     {"id": "days", "answer": " 4天 "}),
            actor_user_id="u1", run_id=handle.run_id)))
        assert final.status is RunStatus.COMPLETED
        # 乱序 + strip 等价的重复提交：幂等返回当前状态（不抛错）
        replay = _run(harness.resume_interaction(ResumeInteractionCommand(
            interaction_id=snapshot.interaction.interaction_id,
            answers=({"id": "days", "answer": "4天"},
                     {"id": "departure", "answer": "西安"}),
            actor_user_id="u1", run_id=handle.run_id)))
        assert replay.run_id == handle.run_id
        assert replay.status is RunStatus.COMPLETED
        answers = [message for message in transcript.list_messages(tid)
                   if (message.provenance or {}).get("kind")
                   == "interaction_answer"]
        assert len(answers) == 2  # 答案行未重复落库

    def test_repeated_resume_same_single_answer_is_idempotent(self):
        """单题形态重复 resume：同答案幂等返回当前状态。"""
        harness, _, trepo, transcript, _ = _build_harness(_interaction_script())
        tid = _seed_thread(trepo)
        handle, snapshot = _run(_start_and_wait_status(
            harness, StartRunCommand(thread_id=tid, user_input="帮我规划",
                                     actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        _run(_resume_and_wait(harness, ResumeInteractionCommand(
            interaction_id=snapshot.interaction.interaction_id,
            answer="确认", actor_user_id="u1", run_id=handle.run_id)))
        replay = _run(harness.resume_interaction(ResumeInteractionCommand(
            interaction_id=snapshot.interaction.interaction_id,
            answer="确认", actor_user_id="u1", run_id=handle.run_id)))
        assert replay.run_id == handle.run_id
        assert replay.status is RunStatus.COMPLETED
        answers = [message for message in transcript.list_messages(tid)
                   if (message.provenance or {}).get("kind")
                   == "interaction_answer"]
        assert len(answers) == 1  # 答案行未重复落库

    def test_repeated_resume_with_different_answers_rejected(self):
        """不同答案的重复提交不命中幂等：维持 INTERACTION_NOT_FOUND，
        不得覆盖任何（可能已重建的）新现场。"""
        harness, _, trepo, transcript, _ = _build_harness(_interaction_script())
        tid = _seed_thread(trepo)
        handle, snapshot = _run(_start_and_wait_status(
            harness, StartRunCommand(thread_id=tid, user_input="帮我规划",
                                     actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        _run(_resume_and_wait(harness, ResumeInteractionCommand(
            interaction_id=snapshot.interaction.interaction_id,
            answer="确认", actor_user_id="u1", run_id=handle.run_id)))
        with pytest.raises(HarnessRuntimeError) as exc:
            _run(harness.resume_interaction(ResumeInteractionCommand(
                interaction_id=snapshot.interaction.interaction_id,
                answer="取消", actor_user_id="u1", run_id=handle.run_id)))
        assert exc.value.code is ErrorCode.INTERACTION_NOT_FOUND
        answers = [message for message in transcript.list_messages(tid)
                   if (message.provenance or {}).get("kind")
                   == "interaction_answer"]
        assert len(answers) == 1  # 原答案未被改写/重复

    def test_replayed_resume_rejects_cross_owner(self):
        """幂等兜底不放宽授权面：他人重放同答案 → THREAD_FORBIDDEN
        （caller 自报 run_id，越权探测不得借幂等路径读取状态）。"""
        harness, _, trepo, _, _ = _build_harness(_interaction_script())
        tid = _seed_thread(trepo)
        handle, snapshot = _run(_start_and_wait_status(
            harness, StartRunCommand(thread_id=tid, user_input="帮我规划",
                                     actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        _run(_resume_and_wait(harness, ResumeInteractionCommand(
            interaction_id=snapshot.interaction.interaction_id,
            answer="确认", actor_user_id="u1", run_id=handle.run_id)))
        with pytest.raises(HarnessRuntimeError) as exc:
            _run(harness.resume_interaction(ResumeInteractionCommand(
                interaction_id=snapshot.interaction.interaction_id,
                answer="确认", actor_user_id="intruder",
                run_id=handle.run_id)))
        assert exc.value.code is ErrorCode.THREAD_FORBIDDEN

    def test_expired_interaction_is_rejected_as_gone(self):
        """interaction 携带 expiry policy；到期即 INTERACTION_EXPIRED（410）。

        ``expiry_at`` 为空 = 不自动过期（当前装配点均为空），故必须显式把到期
        时间设到过去才能走这条路径——它证明"字段一旦被策略设置就真的生效"，
        而不是登记一个永远不可达的必需错误码。
        """
        harness, store, trepo, _, _ = _build_harness(_interaction_script())
        tid = _seed_thread(trepo)
        handle, snapshot = _run(_start_and_wait_status(
            harness, StartRunCommand(thread_id=tid, user_input="x",
                                     actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        run = store._runs[handle.run_id]
        store._runs[handle.run_id] = replace(
            run, interaction=replace(
                run.interaction, expiry_at=utc_now() - timedelta(seconds=1)))
        with pytest.raises(HarnessRuntimeError) as exc:
            _run(harness.resume_interaction(ResumeInteractionCommand(
                interaction_id=snapshot.interaction.interaction_id,
                answer="确认", actor_user_id="u1")))
        assert exc.value.code is ErrorCode.INTERACTION_EXPIRED
        # 过期拒绝不产生任何状态改写（不推进、不清 pending、不取租约）。
        assert store.get(handle.run_id).status is RunStatus.WAITING_FOR_USER

    def test_not_yet_expired_interaction_still_resumes(self):
        """仅拒绝已过期的交互，允许在到期时间之前作答。"""
        harness, store, trepo, _, _ = _build_harness(_interaction_script())
        tid = _seed_thread(trepo)
        handle, snapshot = _run(_start_and_wait_status(
            harness, StartRunCommand(thread_id=tid, user_input="x",
                                     actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        run = store._runs[handle.run_id]
        store._runs[handle.run_id] = replace(
            run, interaction=replace(
                run.interaction, expiry_at=utc_now() + timedelta(hours=1)))
        _, final = _run(_resume_and_wait(harness, ResumeInteractionCommand(
            interaction_id=snapshot.interaction.interaction_id,
            answer="确认", actor_user_id="u1")))
        assert final.status is RunStatus.COMPLETED


class TestPersistentHarnessCancel:
    def test_cancel_local_cooperative(self):
        """本进程活动 task：cooperative 取消（标志 + 等待自然停止）。"""
        harness, store, trepo, _, _ = _build_harness(model=SlowFakeModel(
            list(_DEFAULT_SCRIPT)))
        tid = _seed_thread(trepo)

        async def _drive():
            handle = await harness.start_run(StartRunCommand(
                thread_id=tid, user_input="你好", actor_user_id="u1"))
            snapshot = await harness.cancel_run(handle.run_id, "u1")
            again = await harness.cancel_run(handle.run_id, "u1")
            return snapshot, again

        snapshot, again = _run(_drive())
        assert snapshot.status is RunStatus.CANCELLED
        assert again.status is RunStatus.CANCELLED  # 幂等：terminal 不重执行
        assert store.find_nonterminal_by_thread(tid) is None

    def test_cancel_non_local_direct_transition(self):
        """非本地执行（跨实例/停放 waiting）：直接持久化推进→CANCELLED。"""
        shared = SharedComponents()
        h1 = shared.harness(_interaction_script())
        tid = _seed_thread(shared.thread_repo)
        handle, _ = _run(_start_and_wait_status(
            h1, StartRunCommand(thread_id=tid, user_input="x",
                                actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        # h2（无本地 task）取消停放中的 waiting Run
        h2 = shared.harness()
        settlements = []
        h2._deps = replace(h2._deps, task_policy=SimpleNamespace(
            settle=lambda **kwargs: settlements.append(kwargs)))
        snapshot = _run(h2.cancel_run(handle.run_id, "u1"))
        assert snapshot.status is RunStatus.CANCELLED
        assert snapshot.error_code is ErrorCode.RUN_CANCELLED
        assert shared.store.find_nonterminal_by_thread(tid) is None
        assert settlements == [{"run_id": handle.run_id, "actor_user_id": "u1",
            "execution_token": None, "status": "cancelled", "error_code": "RUN_CANCELLED"}]

    def test_cancel_ownership(self):
        harness, _, trepo, _, _ = _build_harness()
        tid = _seed_thread(trepo)
        handle, _ = _run(_start_and_wait(harness, StartRunCommand(
            thread_id=tid, user_input="你好", actor_user_id="u1")))
        with pytest.raises(HarnessRuntimeError) as exc:
            _run(harness.cancel_run(handle.run_id, "intruder"))
        assert exc.value.code is ErrorCode.THREAD_FORBIDDEN


class TestPersistentHarnessOrphanPolicy:
    def test_fail_orphaned_executing_runs_explicit(self):
        """重启恢复策略：显式调用落安全终态；waiting 停放不触碰。"""
        harness, store, trepo, _, _ = _build_harness()
        tid = _seed_thread(trepo)
        handle, _ = _run(_start_and_wait(harness, StartRunCommand(
            thread_id=tid, user_input="你好", actor_user_id="u1")))
        # 直接向 store 注入孤儿 Run（模拟进程死亡时滞留状态）
        now = utc_now().isoformat()
        store.create(PersistedRun(
            run_id="orphan-q", thread_id=tid, user_id="u1",
            status=RunStatus.QUEUED, created_at=now, updated_at=now))
        store.create(PersistedRun(
            run_id="orphan-r", thread_id=tid, user_id="u1",
            status=RunStatus.RUNNING, created_at=now, updated_at=now))
        store.create(PersistedRun(
            run_id="parked", thread_id=tid, user_id="u1",
            status=RunStatus.WAITING_FOR_USER, created_at=now,
            updated_at=now))
        affected = harness.fail_orphaned_executing_runs()
        assert sorted(affected) == ["orphan-q", "orphan-r"]
        assert store.get("orphan-q").status is RunStatus.CANCELLED
        assert store.get("orphan-r").status is RunStatus.FAILED
        assert store.get("orphan-r").error_code == "TOOL_ERROR"
        assert "未静默" in store.get("orphan-r").error_message
        # 已完成 Run 与 waiting 停放不触碰
        assert store.get(handle.run_id).status is RunStatus.COMPLETED
        assert store.get("parked").status is RunStatus.WAITING_FOR_USER

    def test_cleared_thread_targeted_only(self):
        harness, store, trepo, _, _ = _build_harness()
        tid = _seed_thread(trepo)
        handle, _ = _run(_start_and_wait(harness, StartRunCommand(
            thread_id=tid, user_input="你好", actor_user_id="u1")))
        other_tid = _seed_thread(trepo)
        store.clear_thread(tid)
        assert store.get(handle.run_id) is None
        assert store.find_nonterminal_by_thread(other_tid) is None


class _DriftOnceStore(FakeRunLifecycleStore):
    """cancel_run 非本地分支的 expected 漂移注入：第一次 transition 时把
    Run 从调用方期望的状态并发改写（模拟原执行实例停放 waiting），并令
    该次转换失配，驱动 cancel_run 重读重试路径。"""

    def __init__(self, drifted_status: RunStatus) -> None:
        super().__init__()
        self._drifted_status = drifted_status
        self._armed = True

    def transition(self, run_id, *, expected_status, target_status, **kwargs):
        if self._armed:
            self._armed = False
            with self._lock:
                run = self._runs.get(run_id)
                if run is not None and run.status is expected_status:
                    self._runs[run_id] = replace(
                        run, status=self._drifted_status,
                        updated_at=utc_now().isoformat(),
                    )
            return False  # 令 expected 转换失配
        return super().transition(
            run_id, expected_status=expected_status,
            target_status=target_status, **kwargs)


class TestPersistentHarnessCrossInstanceCancel:
    """跨实例取消传播：执行实例必须从持久化 owner 感知取消并停止。"""

    def test_cancelled_run_waits_for_lease_then_replays_one_frame_after_model_crash(self, monkeypatch):
        class CrashingModel(GatedModel):
            async def step(self, request):
                await super().step(request)
                raise ValueError("private-model-detail")

        async def scenario():
            shared = SharedComponents()
            tid = _seed_thread(shared.thread_repo)
            model = CrashingModel(ModelResponse(done=True))
            writer, reader = shared.harness(model=model), shared.harness()
            handle = await writer.start_run(StartRunCommand(
                thread_id=tid, user_input="开始", actor_user_id="u1"))
            run_id = handle.run_id
            await asyncio.wait_for(model.entered.wait(), 3)
            await reader.cancel_run(run_id, "u1")
            assert shared.store.get(run_id).execution_token is not None
            polled = asyncio.Event()
            list_after = reader._projector.list_after
            reads = 0

            def observe(*args):
                nonlocal reads
                reads += 1
                if reads >= 2:
                    polled.set()
                return list_after(*args)

            monkeypatch.setattr(reader._projector, "list_after", observe)
            stream = asyncio.create_task(_collect(reader.stream_events(run_id, poll_interval=0.01)))
            await asyncio.wait_for(polled.wait(), 3)
            assert not stream.done()
            assert not [e for e in shared.event_store.list_events(run_id) if e.type is EventType.ERROR]
            model.gate.set()
            await asyncio.wait_for(writer._tasks[run_id], 3)
            events = await asyncio.wait_for(stream, 3)
            assert shared.store.get(run_id).execution_token is None
            terminals = [e for e in events if e.type in {EventType.ERROR, EventType.DONE}]
            assert len(terminals) == 1 and terminals[0].payload["code"] == ErrorCode.RUN_CANCELLED.value
            assert "private-model-detail" not in str(events)
            assert await _collect(reader.stream_events(run_id, terminals[0].event_id)) == []

        _run(scenario())

    def test_cancel_by_other_instance_observed_at_model_checkpoint(self):
        """B 取消执行中的 Run 后，A 的循环在 model 返回检查点感知取消：
        不消费成功响应、不投影 DONE、不写 assistant Transcript。"""
        shared = SharedComponents()
        tid = _seed_thread(shared.thread_repo)
        gate_model = GatedModel(ModelResponse(
            content="迟到的成功回答", done=True, token_usage=1))
        h_a = shared.harness(model=gate_model)
        h_b = shared.harness(model=FakeModel([ModelResponse(done=True)]))

        async def _drive():
            handle = await h_a.start_run(StartRunCommand(
                thread_id=tid, user_input="开始", actor_user_id="u1"))
            await gate_model.entered.wait()  # A 的循环已阻塞在 model.step
            snapshot = await h_b.cancel_run(handle.run_id, "u1")
            assert snapshot.status is RunStatus.CANCELLED
            gate_model.gate.set()  # 放行模型正常返回 done=True
            task = h_a._tasks[handle.run_id]
            await asyncio.wait_for(task, 3)  # A 的 task 必须自然收敛
            return handle

        handle = _run(_drive())
        assert gate_model.consumed is True  # 响应已返回但成功语义被拦截
        assert h_a._tasks.get(handle.run_id) is None  # 本地句柄已清理
        row = shared.store.get(handle.run_id)
        assert row.status is RunStatus.CANCELLED
        # 不写 assistant 成功 Transcript（只有启动时的 user 消息）
        assert [m.role.value for m in shared.transcript.list_messages(tid)] \
            == ["user"]
        # 事件：无 DONE/成功完成语义；ERROR(run_cancelled) 为取消确认审计
        events = _run(h_a.stream_run(handle.run_id))
        types = [e.type for e in events]
        assert EventType.DONE not in types
        assert EventType.CONTENT_DELTA not in types
        assert types[-1] is EventType.ERROR
        assert events[-1].payload["code"] == ErrorCode.RUN_CANCELLED.value

    def test_cancel_owner_poll_failure_fails_run_not_silent(self):
        """取消状态检查失败不得静默当作"未取消"继续执行：Run 归一化
        FAILED 终态并留 ERROR 审计事件（owner 瞬时不可达场景）。"""
        shared = SharedComponents()
        tid = _seed_thread(shared.thread_repo)

        class _FailOnceOnPollStore(FakeRunLifecycleStore):
            """第 2 次 get（即循环内取消检查点的回读）失败一次。"""

            def __init__(self) -> None:
                super().__init__()
                self.get_calls = 0

            def get(self, run_id):
                self.get_calls += 1
                if self.get_calls == 2:
                    raise RuntimeError("owner 不可达（模拟一次）")
                return super().get(run_id)

        store = _FailOnceOnPollStore()
        harness = shared.harness(model=FakeModel(list(_DEFAULT_SCRIPT)))
        harness._run_store = store
        now = utc_now().isoformat()
        store.create(PersistedRun(
            run_id="r-poll-fail", thread_id=tid, user_id="u1",
            status=RunStatus.RUNNING, created_at=now, updated_at=now))

        async def _drive():
            task = asyncio.ensure_future(
                harness._execute_loop(
                    "r-poll-fail", "你好", execution_token=None))
            await asyncio.wait_for(task, 3)
            return await harness.get_run("r-poll-fail")

        snapshot = _run(_drive())
        assert snapshot.status is RunStatus.FAILED
        assert snapshot.error_code is ErrorCode.TOOL_ERROR
        assert "取消状态检查失败" in snapshot.error_message
        events = _run(harness.stream_run("r-poll-fail"))
        assert events[-1].type is EventType.ERROR
        assert "取消状态检查失败" in events[-1].payload["message"]

    def test_persistent_cancelled_poll_failure_normalized(self):
        """owner 读取失败在检查点归一化为显式错误（不静默返回未取消）。"""
        shared = SharedComponents()

        class _FailingGetStore(FakeRunLifecycleStore):
            def get(self, run_id):
                raise RuntimeError("owner 不可达（模拟）")

        harness = shared.harness()
        harness._run_store = _FailingGetStore()
        with pytest.raises(HarnessRuntimeError) as exc:
            harness._persistent_cancelled("r-x")
        assert exc.value.code is ErrorCode.TOOL_ERROR
        assert "取消状态检查失败" in exc.value.error.message

    def test_cancel_expected_drift_retries_with_fresh_read(self):
        """非本地 cancel 的 expected 并发漂移：按现状重读后有界重试，
        最终取消成功（不抛 RUN_ALREADY_FINISHED）。"""
        store = _DriftOnceStore(RunStatus.WAITING_FOR_USER)
        now = utc_now().isoformat()
        store.create(PersistedRun(
            run_id="r-drift", thread_id="t1", user_id="u1",
            status=RunStatus.RUNNING, created_at=now, updated_at=now))
        harness, _, _, _, _ = _build_harness(model=FakeModel([]), store=store)
        snapshot = _run(harness.cancel_run("r-drift", "u1"))
        assert snapshot.status is RunStatus.CANCELLED
        row = store.get("r-drift")
        assert row.status is RunStatus.CANCELLED
        assert row.error_code == ErrorCode.RUN_CANCELLED.value

    def test_cancel_persistent_drift_exhausts_with_explicit_error(self):
        """持续并发推进者使 3 次重读重试全部失配：显式抛错，不静默。"""

        class _AlwaysDriftStore(FakeRunLifecycleStore):
            def transition(self, run_id, *, expected_status,
                           target_status, **kwargs):
                with self._lock:
                    run = self._runs.get(run_id)
                    if (run is not None
                            and run.status is expected_status
                            and target_status is RunStatus.CANCELLED):
                        drifted = (
                            RunStatus.WAITING_FOR_USER
                            if run.status is RunStatus.RUNNING
                            else RunStatus.RUNNING
                        )
                        self._runs[run_id] = replace(
                            run, status=drifted,
                            updated_at=utc_now().isoformat(),
                        )
                        return False
                return super().transition(
                    run_id, expected_status=expected_status,
                    target_status=target_status, **kwargs)

        store = _AlwaysDriftStore()
        now = utc_now().isoformat()
        store.create(PersistedRun(
            run_id="r-drift2", thread_id="t1", user_id="u1",
            status=RunStatus.RUNNING, created_at=now, updated_at=now))
        harness, _, _, _, _ = _build_harness(model=FakeModel([]), store=store)
        with pytest.raises(HarnessRuntimeError) as exc:
            _run(harness.cancel_run("r-drift2", "u1"))
        assert exc.value.code is ErrorCode.RUN_ALREADY_FINISHED
        # 状态被并发推进者改写，但从未静默落 CANCELLED
        assert store.get("r-drift2").status is not RunStatus.CANCELLED


class _InteractThenGateModel(FakeModel):
    """两阶段模型：首步请求 interaction（首个生命周期消费脚本 1 步）；
    后续步（resume 恢复生命周期）先置 ``entered`` 再在 ``gate`` 上等待，
    放行后返回预设成功响应（供观测 resume 租约取得/释放时序）。"""

    def __init__(self, gated_response: ModelResponse) -> None:
        super().__init__([ModelResponse(
            request_interaction=True, interaction_prompt="请确认",
            interaction_options=["确认"], token_usage=2)])
        self.entered = asyncio.Event()
        self.gate = asyncio.Event()
        self._gated_response = gated_response

    async def step(self, request):
        if self._cursor >= 1:  # 恢复生命周期：gate 住以观测租约
            self.entered.set()
            await self.gate.wait()
            return self._gated_response
        return await super().step(request)


class TestPersistentHarnessExecutionLease:
    """执行租约（Thread 执行占用，与 Run 业务状态不同维度）。

    跨实例取消只落业务状态（CANCELLED）；原执行 task 未收敛（租约仍在）
    前同 Thread 新 start_run 稳定 THREAD_BUSY，task 自身收敛（finally 经
    CAS 释放租约）后才放行——运行守卫在"Run 行落 terminal"之后由
    租约维度延续。
    """

    def test_cancel_keeps_lease_until_task_converges(self):
        """B 取消后：业务状态 CANCELLED + 租约仍在 → 新 Run THREAD_BUSY；
        A 收敛释放租约后放行，且旧 A 收尾不影响新 Run。"""
        shared = SharedComponents()
        tid = _seed_thread(shared.thread_repo)
        gate_model = GatedModel(ModelResponse(
            content="迟到的成功回答", done=True, token_usage=1))
        h_a = shared.harness(model=gate_model)
        h_b = shared.harness()

        async def _drive():
            handle = await h_a.start_run(StartRunCommand(
                thread_id=tid, user_input="开始", actor_user_id="u1"))
            await gate_model.entered.wait()  # A 的循环已阻塞在 model.step
            # B 取消：业务状态落 CANCELLED，执行租约必须仍在（不释放他人占用）
            snapshot = await h_b.cancel_run(handle.run_id, "u1")
            assert snapshot.status is RunStatus.CANCELLED
            row = shared.store.get(handle.run_id)
            assert row.status is RunStatus.CANCELLED
            assert row.execution_token is not None
            # 守卫保持：新 Run 稳定 THREAD_BUSY（不因 terminal 提前放行）
            with pytest.raises(HarnessRuntimeError) as exc:
                await h_b.start_run(StartRunCommand(
                    thread_id=tid, user_input="并发", actor_user_id="u1"))
            assert exc.value.code is ErrorCode.THREAD_BUSY
            assert (exc.value.error.details or {}).get(
                "active_run_id") == handle.run_id
            # 放行 A：在取消检查点收敛，收敛时自身释放租约
            gate_model.gate.set()
            await asyncio.wait_for(h_a._tasks[handle.run_id], 3)
            converged = shared.store.get(handle.run_id)
            assert converged.status is RunStatus.CANCELLED
            assert converged.execution_token is None
            return handle

        handle = _run(_drive())
        # 取消语义不回归：不写 assistant 成功 Transcript
        assert [m.role.value
                for m in shared.transcript.list_messages(tid)] == ["user"]

        # 收敛放行：同 Thread 新 Run 可启动并完成
        h_c = shared.harness([
            ModelResponse(content="新回答", done=True, token_usage=1)])
        handle2, final = _run(_start_and_wait(h_c, StartRunCommand(
            thread_id=tid, user_input="再来一次", actor_user_id="u1")))
        assert final.status is RunStatus.COMPLETED
        assert handle2.run_id != handle.run_id
        messages = shared.transcript.list_messages(tid)
        assert [m.role.value for m in messages] == ["user", "user",
                                                    "assistant"]
        assert messages[-1].run_id == handle2.run_id  # 新 Run 独立成功语义

    def test_waiting_parks_release_lease_and_resume_reacquires(self):
        """waiting 停放：无活动 task → 租约释放、占用交给 nonterminal
        状态；resume 单事务取得新生命周期租约（可观测），收敛后释放。"""
        shared = SharedComponents()
        tid = _seed_thread(shared.thread_repo)
        model = _InteractThenGateModel(ModelResponse(
            content="已确认", done=True, token_usage=2))
        harness = shared.harness(model=model)

        async def _drive():
            handle = await harness.start_run(StartRunCommand(
                thread_id=tid, user_input="帮我规划", actor_user_id="u1"))
            snapshot = await _wait_status(
                harness, handle.run_id, RunStatus.WAITING_FOR_USER)
            parked = shared.store.get(handle.run_id)
            assert parked.status is RunStatus.WAITING_FOR_USER
            assert parked.execution_token is None  # 停放：租约已释放
            assert shared.store.find_nonterminal_by_thread(tid) is not None
            # resume（不等终态，先观测恢复生命周期的租约取得）
            await harness.resume_interaction(ResumeInteractionCommand(
                interaction_id=snapshot.interaction.interaction_id,
                answer="确认", actor_user_id="u1",
                run_id=handle.run_id))
            await model.entered.wait()
            running = shared.store.get(handle.run_id)
            assert running.status is RunStatus.RUNNING
            assert running.execution_token is not None  # 新租约已取得
            model.gate.set()
            await asyncio.wait_for(harness._tasks[handle.run_id], 3)
            return handle

        handle = _run(_drive())
        done = shared.store.get(handle.run_id)
        assert done.status is RunStatus.COMPLETED
        assert done.execution_token is None  # 收敛后释放

    def test_start_run_releases_lease_when_cancelled_in_creation_window(self):
        """创建窗口内被并发取消（queued→running 转换失配）：不启动执行
        循环、显式释放租约——Thread 不被无 task 的孤儿租约卡死。"""

        class _CancelInWindowStore(FakeRunLifecycleStore):
            def __init__(self):
                super().__init__()
                self._armed = True

            def transition(self, run_id, *, expected_status,
                           target_status, **kwargs):
                if (self._armed
                        and expected_status is RunStatus.QUEUED
                        and target_status is RunStatus.RUNNING):
                    self._armed = False
                    with self._lock:
                        run = self._runs.get(run_id)
                        if run is not None:
                            # 模拟另一实例在创建窗口内取消该 Run
                            self._runs[run_id] = replace(
                                run, status=RunStatus.CANCELLED,
                                updated_at=utc_now().isoformat())
                    return False
                return super().transition(
                    run_id, expected_status=expected_status,
                    target_status=target_status, **kwargs)

        store = _CancelInWindowStore()
        harness, _, trepo, _, _ = _build_harness(store=store)
        tid = _seed_thread(trepo)
        handle = _run(harness.start_run(StartRunCommand(
            thread_id=tid, user_input="你好", actor_user_id="u1")))
        assert handle.status is RunStatus.CANCELLED
        row = store.get(handle.run_id)
        assert row.status is RunStatus.CANCELLED
        assert row.execution_token is None  # 租约已显式释放
        assert harness._tasks.get(handle.run_id) is None  # 未启动执行循环
        # Thread 未被卡死：新 Run 可立即启动并完成
        _, final = _run(_start_and_wait(harness, StartRunCommand(
            thread_id=tid, user_input="再来一次", actor_user_id="u1")))
        assert final.status is RunStatus.COMPLETED

    def test_orphan_recovery_clears_stray_execution_leases(self):
        """孤儿回收（显式调用）：running 租约随安全终态清除；terminal
        残留租约清扫；waiting 停放不触碰。"""
        harness, store, trepo, _, _ = _build_harness()
        tid = _seed_thread(trepo)
        now = utc_now().isoformat()
        store.create(PersistedRun(
            run_id="orphan-r", thread_id=tid, user_id="u1",
            status=RunStatus.RUNNING, created_at=now, updated_at=now,
            execution_token="orphan-executing-lease"))
        store.create(PersistedRun(
            run_id="stray-done", thread_id=tid, user_id="u1",
            status=RunStatus.COMPLETED, created_at=now, updated_at=now,
            execution_token="orphan-terminal-lease"))
        store.create(PersistedRun(
            run_id="parked", thread_id=tid, user_id="u1",
            status=RunStatus.WAITING_FOR_USER, created_at=now,
            updated_at=now))
        # 回收前守卫保持（持有租约的行占用线程）
        busy = store.create_if_thread_free(PersistedRun(
            run_id="probe", thread_id=tid, user_id="u1",
            status=RunStatus.QUEUED, created_at=now, updated_at=now))
        assert busy is not None and busy.run_id == "orphan-r"
        affected = harness.fail_orphaned_executing_runs()
        assert affected == ["orphan-r"]
        row = store.get("orphan-r")
        assert row.status is RunStatus.FAILED
        assert row.execution_token is None
        # terminal 残留租约清扫（不改变状态、不计入 affected）
        done = store.get("stray-done")
        assert done.status is RunStatus.COMPLETED
        assert done.execution_token is None
        # waiting 停放不触碰
        parked = store.get("parked")
        assert parked.status is RunStatus.WAITING_FOR_USER
        assert parked.execution_token is None


class TestRunTerminationEventProjections:
    """终止帧事件投影（所有终态路径都有事件驱动终止帧）。

    生成 Run 完成/失败/取消与 parked Run 取消不仅落 Run 状态，还必须投影
    终止事件——否则 SSE 流在轮询观察到 terminal 后静默关闭，前端收不到
    done/error 帧。
    """

    def test_completion_projects_done_event(self):
        harness, store, trepo, _, _ = _build_harness()
        tid = _seed_thread(trepo)

        async def _drive():
            handle = await harness.start_run(StartRunCommand(
                thread_id=tid, user_input="你好", actor_user_id="u1"))
            await _wait_terminal(harness, handle.run_id)
            await _wait_run_converged(harness, store, handle.run_id)
            return await harness.stream_run(handle.run_id)

        events = _run(_drive())
        assert events, "Run 完成必须投影终止帧"
        assert events[-1].type is EventType.DONE

    def test_failure_projects_error_event(self):
        class _FailingModel:
            async def step(self, request):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="模型步失败（测试替身）")

        harness, store, trepo, _, _ = _build_harness(model=_FailingModel())
        tid = _seed_thread(trepo)

        async def _drive():
            handle = await harness.start_run(StartRunCommand(
                thread_id=tid, user_input="你好", actor_user_id="u1"))
            await _wait_terminal(harness, handle.run_id)
            await _wait_run_converged(harness, store, handle.run_id)
            return await harness.stream_run(handle.run_id)

        events = _run(_drive())
        assert events, "Run 失败必须投影终止帧"
        assert events[-1].type is EventType.ERROR
        assert events[-1].payload["code"] == ErrorCode.VALIDATION_ERROR.value

    def test_running_cancel_projects_run_cancelled_event(self):
        harness, store, trepo, _, _ = _build_harness(model=SlowFakeModel(
            list(_DEFAULT_SCRIPT)))
        tid = _seed_thread(trepo)

        async def _drive():
            handle = await harness.start_run(StartRunCommand(
                thread_id=tid, user_input="你好", actor_user_id="u1"))
            await harness.cancel_run(handle.run_id, "u1")
            await _wait_terminal(harness, handle.run_id)
            await _wait_run_converged(harness, store, handle.run_id)
            return await harness.stream_run(handle.run_id)

        events = _run(_drive())
        assert events, "运行中取消必须投影终止帧"
        assert events[-1].type is EventType.ERROR
        assert events[-1].payload["code"] == ErrorCode.RUN_CANCELLED.value

    def test_parked_run_cancel_projects_run_cancelled_event(self):
        """停放 waiting Run 被取消：补投影终止帧，不再静默关流。"""
        shared = SharedComponents()
        h1 = shared.harness(_interaction_script())
        tid = _seed_thread(shared.thread_repo)
        handle, _ = _run(_start_and_wait_status(
            h1, StartRunCommand(thread_id=tid, user_input="x",
                                actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        h2 = shared.harness()
        snapshot = _run(h2.cancel_run(handle.run_id, "u1"))
        assert snapshot.status is RunStatus.CANCELLED
        events = _run(h2.stream_run(handle.run_id))
        assert events, "parked Run 取消必须投影终止帧"
        assert events[-1].type is EventType.ERROR
        assert events[-1].payload["code"] == ErrorCode.RUN_CANCELLED.value


class TestFindActiveRun:
    """按 Thread 发现进行中 Run（刷新恢复基础）。"""

    def test_returns_active_run(self):
        harness, store, trepo, _, _ = _build_harness(model=SlowFakeModel(
            list(_DEFAULT_SCRIPT)))
        tid = _seed_thread(trepo)

        async def _flow():
            # start 与 find 必须同一事件循环：start_run 返回后后台执行
            # task 才推进；跨 asyncio.run 会被 loop 关闭取消终态化。
            handle = await harness.start_run(StartRunCommand(
                thread_id=tid, user_input="你好", actor_user_id="u1"))
            return handle, await harness.find_active_run(tid)

        handle, found = _run(_flow())
        assert found is not None
        assert found.run_id == handle.run_id
        assert found.status in (RunStatus.QUEUED, RunStatus.RUNNING)

    def test_returns_none_after_terminal(self):
        harness, _, trepo, _, _ = _build_harness()
        tid = _seed_thread(trepo)
        handle, snapshot = _run(_start_and_wait(harness, StartRunCommand(
            thread_id=tid, user_input="你好", actor_user_id="u1")))
        assert snapshot.status is RunStatus.COMPLETED
        assert _run(harness.find_active_run(tid)) is None

    def test_returns_none_without_runs(self):
        harness, _, trepo, _, _ = _build_harness()
        tid = _seed_thread(trepo)
        assert _run(harness.find_active_run(tid)) is None

class TestPersistentHeritageHarnessShutdown:
    def test_owned_sqlite_checkpoint_closes_and_preserves_checkpoint(self, tmp_path):
        from Agent.runtime.checkpointing.checkpoint import open_sqlite_checkpointer

        db_path = tmp_path / "owned-checkpoint.sqlite"
        harness, _, _, _, _ = _build_harness(checkpoint_db=str(db_path))
        config = {"configurable": {"thread_id": "shutdown-thread", "checkpoint_ns": ""}}

        async def scenario():
            saver = await harness._runtime_checkpointer()
            checkpoint = empty_checkpoint()
            await saver.aput(
                config, checkpoint,
                {"source": "input", "step": 0, "writes": None}, {},
            )
            await harness.aclose()
            with pytest.raises(RuntimeError, match="closing"):
                await harness._runtime_checkpointer()
            restored = await open_sqlite_checkpointer(str(db_path))
            try:
                found = await restored.aget_tuple(config)
                assert found is not None
                assert found.checkpoint["id"] == checkpoint["id"]
            finally:
                await restored.conn.close()

        _run(scenario())
        assert db_path.is_file()

    def test_injected_checkpoint_saver_remains_caller_owned(self):
        class Connection:
            closed = False

            async def close(self):
                self.closed = True

        class Saver:
            def __init__(self):
                self.conn = Connection()

        saver = Saver()
        harness, _, _, _, _ = _build_harness(checkpointer=saver)
        _run(harness.aclose())
        assert saver.conn.closed is False


class TestPreLoopFailureErrorFrame:
    """循环启动前失败同样投影 error 终止帧。

    该阶段（组装/检索/工具解析）失败若无帧，SSE 消费者只能永远
    停在"正在回复…"。error 帧先于 settle
    投影，前端据帧显示固定安全文案并关流。
    """

    def test_pg_pre_loop_failure_projects_error_frame(self):
        class _ExplodingRetrieval:
            async def retrieve(self, request):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message="检索配置坏了（固定安全文案）",
                )

        harness, store, thread_repo, transcript_repo, recovery_store = (
            _build_harness(knowledge_retrieval=_ExplodingRetrieval()))
        tid = _seed_thread(thread_repo)
        handle, snapshot = _run(_start_and_wait(
            harness,
            StartRunCommand(thread_id=tid, user_input="介绍一下皮影戏",
                            actor_user_id="u1"),
        ))
        assert snapshot.status is RunStatus.FAILED
        # 检索依赖故障在组装期归一为 KNOWLEDGE_DEGRADED（固定文案）——
        # 断言的本意是"error 帧到达"，不是特定错误码。
        assert snapshot.error_code is ErrorCode.KNOWLEDGE_DEGRADED
        events = harness._deps.event_store.list_events(handle.run_id)
        error_frames = [e for e in events if e.type is EventType.ERROR]
        assert len(error_frames) == 1, "组装失败只投影一次终止帧"
        assert error_frames[0].payload["code"] == "KNOWLEDGE_DEGRADED"


class TestPreLoopActivationFailureFrame:
    """报告任务激活失败（如需求已更新）也必须投影 error 终止帧。

    需求改动后点「生成攻略」时，报告 owner 以
    PLANNING_DRAFT_CONFLICT 拒绝；该失败发生在 loop 启动前，若无帧则
    前端永远停在 running，连"新建会话"都被挡住。
    """

    def test_activation_failure_projects_error_frame(self):
        class _ConflictPolicy:
            def activate_run(self, **kwargs):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLANNING_DRAFT_CONFLICT,
                    message="工作稿尚未按最新需求重新校验")

        harness, _, thread_repo, _, _ = _build_harness()
        harness._deps = replace(harness._deps, task_policy=_ConflictPolicy())
        tid = _seed_thread(thread_repo)
        handle, snapshot = _run(_start_and_wait(
            harness,
            StartRunCommand(thread_id=tid, user_input="生成攻略", actor_user_id="u1",
                            execution_context={"report_action": {"purpose": "draft"}}),
        ))
        assert snapshot.status is RunStatus.FAILED
        events = harness._deps.event_store.list_events(handle.run_id)
        frames = [e for e in events if e.type is EventType.ERROR]
        assert len(frames) == 1, "激活失败只投影一次终止帧"
        assert frames[0].payload["reason"] == "pre_loop_failure"

    def test_unexpected_activation_error_is_safe_and_replayed_after_projection_outage(self, monkeypatch):
        class _CrashingPolicy:
            def activate_run(self, **kwargs):
                raise ValueError("private-activation-detail")

        shared = SharedComponents()
        harness = shared.harness()
        harness._deps = replace(harness._deps, task_policy=_CrashingPolicy())
        tid = _seed_thread(shared.thread_repo)
        append = shared.event_store.append

        def reject_error(event):
            if event.type is EventType.ERROR:
                raise OSError("temporary outage")
            return append(event)

        monkeypatch.setattr(shared.event_store, "append", reject_error)
        handle, snapshot = _run(_start_and_wait(harness, StartRunCommand(
            thread_id=tid, user_input="生成攻略", actor_user_id="u1",
            execution_context={"report_action": {"purpose": "draft"}})))
        assert snapshot.status is RunStatus.FAILED
        assert not [e for e in shared.event_store.list_events(handle.run_id) if e.type is EventType.ERROR]
        monkeypatch.setattr(shared.event_store, "append", append)
        reader = shared.harness()

        async def replay():
            return [e async for e in reader.stream_events(handle.run_id) if e.type is EventType.ERROR]

        events = _run(replay())
        assert len(events) == 1 and _run(replay()) == events
        assert events[0].payload["code"] == ErrorCode.TOOL_ERROR.value
        for marker in ("private-activation-detail", "ValueError"):
            assert marker not in str((snapshot.error_message, events, shared.transcript.list_messages(tid)))


class _UnreadableAfterParkSaver(InMemorySaver):
    """停放后 checkpoint 读取故障的替身（图 aget_state 底层走 aget_tuple）。"""

    def __init__(self) -> None:
        super().__init__()
        self.fail_reads = False

    async def aget_tuple(self, config):
        if self.fail_reads:
            raise RuntimeError("checkpoint storage unavailable (test stub)")
        return await super().aget_tuple(config)


class TestResumePrecheckProjectsTerminalFrame:
    """resume 预检失败（checkpoint 缺失/不可读）仍须有唯一的 ERROR 终止帧。"""

    def test_resume_with_unreadable_checkpoint_projects_error_frame(self):
        saver = _UnreadableAfterParkSaver()
        harness, store, trepo, _, _ = _build_harness(
            _interaction_script(), checkpointer=saver)
        tid = _seed_thread(trepo)
        handle, parked = _run(_start_and_wait_status(
            harness, StartRunCommand(thread_id=tid, user_input="帮我规划",
                                     actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        # 停放成功后现场不可读：resume 预检必须 fail-closed（既有契约），
        # 且事件流必须带 ERROR 终止帧（本契约）。
        saver.fail_reads = True
        handle, final = _run(_resume_and_wait(harness, ResumeInteractionCommand(
            interaction_id=parked.interaction.interaction_id,
            answer="确认", actor_user_id="u1", run_id=handle.run_id)))
        assert final.status is RunStatus.FAILED
        assert final.error_code is ErrorCode.CHECKPOINT_FAILURE
        events = harness._deps.event_store.list_events(handle.run_id)
        frames = [e for e in events if e.type is EventType.ERROR]
        assert frames, "resume 预检失败必须投影 ERROR 终止帧（SSE 订阅方据此结束等待）"
        assert frames[-1].payload["code"] == ErrorCode.CHECKPOINT_FAILURE.value
        assert len(frames) == 1, "预检失败不得重复发帧"


class TestCrashPathThreadCounters:
    """异常终结路径同样结算 Thread 计数（读不到显式记录，不伪装 0）。

    计数不能只沿「正常返回 LoopResult」路径结算：异常/取消/恢复失败终结
    的 Run 也必须累计，否则反复异常终结可绕过跨 Thread 累计上限。
    """

    def test_raw_crash_after_completed_step_settles_counters(self):
        class _CrashAfterFirstStep:
            def __init__(self):
                self.calls = 0

            async def step(self, request):
                self.calls += 1
                if self.calls == 1:
                    return ModelResponse(content="进行中", token_usage=6)
                raise ValueError("执行崩溃（测试替身）")

        harness, store, trepo, _, _ = _build_harness(model=_CrashAfterFirstStep())
        tid = _seed_thread(trepo)

        async def _drive():
            handle = await harness.start_run(StartRunCommand(
                thread_id=tid, user_input="你好", actor_user_id="u1"))
            await _wait_terminal(harness, handle.run_id)
            await _wait_run_converged(harness, store, handle.run_id)
            return handle

        handle = _run(_drive())
        snapshot = store.get(handle.run_id)
        assert snapshot is not None and snapshot.status is RunStatus.FAILED
        counters = store.thread_counters(tid)
        assert counters is not None, "异常终结的 Run 不得丢失计数结算"
        # 第一步已完成并落 checkpoint：计数从现场读回，而不是伪装 0。
        assert counters.model_steps == 1

        from Agent.api_v1.sse import sse_events

        async def replay(cursor):
            return [f async for f in sse_events(harness, handle.run_id, cursor)]

        errors = [e for e in _run(harness.stream_run(handle.run_id)) if e.type is EventType.ERROR]
        assert len(errors) == 1
        event_id = errors[0].event_id
        frames = _run(replay(event_id - 1))
        assert len(frames) == 1 and frames[0].startswith(f"id: {event_id}\nevent: error\n")
        assert _run(replay(event_id)) == []
        assert _run(replay(event_id - 1)) == frames
        for marker in ("执行崩溃", "ValueError"):
            assert marker not in str((snapshot.error_message, frames))
        assert store.thread_counters(tid) == counters

    def test_pre_loop_failure_does_not_fake_zero_counters(self):
        """执行循环未启动（无现场可读）：显式不结算（None），不伪装 0。"""

        class _ExplodingRetrieval:
            async def retrieve(self, request):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message="检索配置坏了（固定安全文案）")

        harness, store, trepo, _, _ = _build_harness(
            knowledge_retrieval=_ExplodingRetrieval())
        tid = _seed_thread(trepo)
        handle, snapshot = _run(_start_and_wait(harness, StartRunCommand(
            thread_id=tid, user_input="介绍一下皮影戏", actor_user_id="u1")))
        assert snapshot.status is RunStatus.FAILED
        assert store.thread_counters(tid) is None

    def test_parked_cancel_settles_thread_counters_from_checkpoint(self):
        """停放 WAITING 的 Run 被取消：已消耗步数经取消转换结算，不丢失。

        停放按契约不结算（挂起→恢复不得重复累加）；取消是终态、该 Run
        不会再恢复——直接推进终态的取消路径必须从 checkpoint 现场补结算。
        """
        shared = SharedComponents()
        h1 = shared.harness(_interaction_script())
        tid = _seed_thread(shared.thread_repo)
        handle, _ = _run(_start_and_wait_status(
            h1, StartRunCommand(thread_id=tid, user_input="帮我规划",
                                actor_user_id="u1"),
            RunStatus.WAITING_FOR_USER))
        assert shared.store.thread_counters(tid) is None  # 停放不结算（既有契约）
        h2 = shared.harness()  # 无本地 task：走非本地直接转换取消路径
        snapshot = _run(h2.cancel_run(handle.run_id, "u1"))
        assert snapshot.status is RunStatus.CANCELLED
        counters = shared.store.thread_counters(tid)
        assert counters is not None, "停放后取消不得丢失已消耗计数"
        # 提问的模型步已落 checkpoint（model_steps=1）。
        assert counters.model_steps == 1

    def test_corrupted_state_counters_rejected_without_blocking(self, caplog):
        """损坏现场携带负值：显式拒绝结算并留痕（不伪装 0、不抛异常），
        终结路径据此继续 finalize（不阻断）。"""
        import logging

        harness, store, trepo, _, _ = _build_harness()
        tid = _seed_thread(trepo)
        handle, _ = _run(_start_and_wait(harness, StartRunCommand(
            thread_id=tid, user_input="你好", actor_user_id="u1")))
        run = store.get(handle.run_id)

        class _NegativeStateLoop:
            async def crash_counters(self, *, run_id, thread_id):
                return {"model_steps": -3, "tool_rounds": 1,
                        "interaction_count": 0, "question_count": 0}

        with caplog.at_level(logging.WARNING,
                             logger="Agent.runtime.execution.persistent_harness"):
            counters = _run(harness._crash_thread_counters(
                handle.run_id, tid, _NegativeStateLoop()))
        assert counters is None
        assert any("现场计数非法" in record.message for record in caplog.records)


def test_finalization_cleanup_keeps_active_task_owned_until_shutdown_finishes():
    """Business finalization cannot detach the task that still owns execution cleanup."""
    async def scenario():
        harness, _, _, _, _ = _build_harness()
        entered, stopped = asyncio.Event(), []
        async def worker():
            harness._cleanup_local("managed")
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.append(True)
        harness._spawn("managed", worker())
        active = harness._tasks["managed"]
        await entered.wait()
        assert harness._tasks["managed"] is active
        previous = asyncio.create_task(asyncio.sleep(0))
        await previous
        harness._task_done_handler(previous, run_id="managed")
        assert harness._tasks["managed"] is active  # Old completion cannot retire a newer task.
        await harness.aclose()
        assert stopped == [True] and "managed" not in harness._tasks
    _run(scenario())



def test_research_digest_provider_wires_from_constructor_store():
    """规划侧研究 digest 提供方从构造参数注入的研究存储装配，不为 None。"""
    harness, *_ = _build_harness(research_store=SimpleNamespace())
    assert harness._research_digest_provider is not None


@pytest.mark.parametrize("name, field, invalid", [
    ("replace_itinerary_days", "days", 3),
    ("add_activities", "activities", 1),
    ("replace_itinerary_days", "days", []),
])
def test_invalid_edit_arguments_reach_the_next_model_step_without_a_write(name, field, invalid):
    from Agent.tools.working_draft import build_edit_working_draft_tools

    def unexpected_execution():
        pytest.fail("未通过契约预检的编辑不得访问工作稿")

    requests = []
    model = FakeModel([
        ModelResponse(tool_calls=[tool_call("bad", name, **{field: invalid})]),
        ModelResponse(content="未执行修改。", done=True),
    ], on_step=requests.append)
    saver = InMemorySaver()
    harness, store, trepo, _, _ = _build_harness(
        model=model, tools=build_edit_working_draft_tools(unexpected_execution), checkpointer=saver)
    tid = _seed_thread(trepo)
    handle, snapshot = _run(_start_and_wait(harness, StartRunCommand(
        thread_id=tid, user_input="调整行程", actor_user_id="u1")))
    assert snapshot.status is RunStatus.COMPLETED and len(requests) == 2
    result, = requests[1].pending_tool_results
    assert not result.ok and result.attempt_count == 0 and result.tool_call_id == "bad"
    assert result.details["executed"] is False and result.details["next_step"]
    assert result.details["violations"][0]["path"] == [field]
    loop = harness._make_loop(store.get(handle.run_id), checkpointer=saver)
    state = _run(loop._safe_state(loop._config(run_id=handle.run_id, thread_id=tid)))
    assert state["tool_rounds"] == 1
    receipts = state.get("working_receipts") or {}
    assert not receipts.get("edit_attempts") and not receipts.get("unresolved_edit_failures")


def test_ask_resume_tool_surface_through_harness():
    """Ask 恢复入口的实际工具面。

    经 Harness 挂起→恢复现场，捕获恢复后模型请求的真实 allowed_tools：
    普通规划 Ask 回答不再按措辞剥离报告工具（模型自主决定是否使用，工具
    是否可调用由阶段/权限与业务前置条件决定）；报告任务仍按任务白名单收窄。
    """
    from Agent.core.contracts import ToolDescriptor
    from Agent.runtime.execution.task_policy import TaskContract

    def _descriptor(name):
        return ToolDescriptor(name=name, description=f"{name} tool",
                              input_schema={"type": "object", "properties": {}},
                              timeout_seconds=30)

    catalog = StaticToolCatalog([
        _descriptor("ask_user"), _descriptor("replace_itinerary_days"),
        _descriptor("update_draft"), _descriptor("read_working_draft"),
        _descriptor("begin_report_task"), _descriptor("save_travel_report"),
    ])

    def _ask_then_done(captured):
        return FakeModel([
            ModelResponse(content="先确认一下", request_interaction=True,
                          interaction_prompt="从哪出发？",
                          interaction_options=["西安市", "宝鸡市"]),
            ModelResponse(content="已按条件继续", done=True, token_usage=4),
        ], on_step=lambda request: captured.append(
            tuple(request.allowed_tools or ())))

    # 场景 A：普通规划 Ask 恢复（无任务、无报告意图）
    captured = []
    harness, _store, trepo, _transcript, _recovery = _build_harness(
        model=_ask_then_done(captured), tool_catalog=catalog)
    tid = _seed_thread(trepo)
    handle, waiting = _run(_start_and_wait_status(
        harness, StartRunCommand(thread_id=tid, user_input="帮我规划两天行程",
                                 actor_user_id="u1"),
        RunStatus.WAITING_FOR_USER))
    assert waiting.interaction is not None
    _run(_resume_and_wait(harness, ResumeInteractionCommand(
        interaction_id=waiting.interaction.interaction_id,
        answer="西安市", actor_user_id="u1", run_id=handle.run_id)))
    resumed_tools = captured[-1]
    for needed in ("ask_user", "replace_itinerary_days", "update_draft",
                   "read_working_draft", "begin_report_task",
                   "save_travel_report"):
        assert needed in resumed_tools, needed
    _run(harness.aclose())

    # 场景 B：报告任务 Ask 恢复（TaskContract 存在 → 报告工具保留）
    captured = []
    task = TaskContract(
        key="report", token_budget=600_000, model_steps=30, tool_rounds=15,
        wall_seconds=450, reserve_tokens=64_000, reserve_steps=3,
        reserve_seconds=90, output_tokens=8192,
        pending_instruction="报告任务进行中", status="pending",
        allowed_tools=("begin_report_task", "save_travel_report",
                       "read_working_draft"))

    class _TaskPolicy:
        def current(self, **kwargs):
            return task

        def settle(self, **kwargs):
            return None

        def recover(self):
            return []

        def activate_run(self, **kwargs):
            return None

    harness, _store, trepo, _transcript, _recovery = _build_harness(
        model=_ask_then_done(captured), tool_catalog=catalog)
    object.__setattr__(harness._deps, "task_policy", _TaskPolicy())
    tid = _seed_thread(trepo)
    handle, waiting = _run(_start_and_wait_status(
        harness, StartRunCommand(thread_id=tid, user_input="继续写攻略",
                                 actor_user_id="u1"),
        RunStatus.WAITING_FOR_USER))
    assert waiting.interaction is not None
    _run(_resume_and_wait(harness, ResumeInteractionCommand(
        interaction_id=waiting.interaction.interaction_id,
        answer="按当前稿继续", actor_user_id="u1", run_id=handle.run_id)))
    resumed_tools = captured[-1]
    assert "begin_report_task" in resumed_tools
    assert "save_travel_report" in resumed_tools
    _run(harness.aclose())


def test_planning_context_seeded_from_explicit_signals_only():
    """规划预算档只由显式继续/未完成规划恢复预置；用户措辞不参与路由。"""
    harness, *_ = _build_harness()
    run = SimpleNamespace(thread_id="t1", user_id="u1")
    assert harness._planning_context_seeded(run, {}, None) is False
    assert harness._planning_context_seeded(
        run, {"planning_continue": True}, None) is True
    assert harness._planning_context_seeded(
        run, {}, SimpleNamespace(run_coordination={"planning_incomplete": True})) is True
    assert harness._planning_context_seeded(
        run, {}, SimpleNamespace(run_coordination={"resume_kind": "planning_budget"})) is True


def test_planning_in_progress_requires_explicit_continue_request():
    """预算档位请求边界：从 Harness 入口 + 受控模型捕获实际预算。

    三场景都必须经过实际判定链路（RunCreateRequest → execution_context →
    _planning_in_progress → initial state → _segment_budget），不手工指定
    planning_active；仓储与恢复数据保持对应现场——知识问题场景**保持
    预算耗尽现场**，不改成"正常完成"。

    - 预算耗尽现场 + 显式继续 → 规划段（819200）；
    - 同一预算耗尽现场 + 转问知识（无显式继续）→ 普通段（128000）；
    - provider 失败留下未完成规划 + 显式继续 → 规划段（819200）。
    """
    from types import SimpleNamespace

    from Agent.domain.plan_artifacts.plan import InMemoryPlanRepository
    from Agent.runtime import ModelResponse
    from Agent.threads.recovery import RecoveryState

    class _DraftByThread:
        def get_by_thread(self, thread_id, actor_user_id):
            return SimpleNamespace(draft_id="d1", thread_id=thread_id,
                                   actor_user_id=actor_user_id, version=1)

    def _preset_budget(*, budget_exhausted, user_input, planning_continue):
        seen = []
        model = FakeModel(
            [ModelResponse(content="收到", done=True, token_usage=4)],
            on_step=lambda request: seen.append(request.budget.remaining_tokens))
        limits = for_testing().model_copy(update={"planning_token_budget": 819200})
        harness, _store, thread_repo, _transcript, recovery_store = _build_harness(
            model=model, planning_store=_DraftByThread(),
            plan_repo=InMemoryPlanRepository(), limits=limits)
        tid = _seed_thread(thread_repo, user_id="u1")
        recovery_store.save(tid, RecoveryState(
            thread_id=tid,
            run_coordination={
                "run_id": "r0",
                "status": "completed" if budget_exhausted else "failed",
                "budget_exhausted": budget_exhausted,
            }))
        context = {"planning_continue": True} if planning_continue else {}

        async def scenario():
            handle, snapshot = await _start_and_wait(harness, StartRunCommand(
                thread_id=tid, user_input=user_input, actor_user_id="u1",
                execution_context=context))
            await harness.aclose()
            assert snapshot.status is RunStatus.COMPLETED
        _run(scenario())
        return seen

    # 同一预算耗尽现场：显式继续规划 → 规划段
    assert _preset_budget(budget_exhausted=True, user_input="继续",
                          planning_continue=True) == [819200]
    # 同一预算耗尽现场：转问普通知识（无显式继续）→ 普通段
    assert _preset_budget(budget_exhausted=True,
                          user_input="皮影戏的影偶一般用什么材料制作？",
                          planning_continue=False) == [128000]
    # provider 失败留下未完成规划：显式继续 → 规划段
    assert _preset_budget(budget_exhausted=False, user_input="继续",
                          planning_continue=True) == [819200]


def test_planning_tool_switches_budget_and_plain_final_answer_completes():
    """规划预算在模型真正使用规划工具后启用；普通终答不再因缺口判未完成。"""
    from Agent.domain.plan_artifacts.plan import InMemoryPlanRepository
    from Agent.domain.planning_draft.planning import PlanningRequirements

    requests = []
    draft = SimpleNamespace(draft_id="d1", version=1, requirements=PlanningRequirements(),
                            manual_preferences=(), favorite_preferences=())
    planning = SimpleNamespace(get_by_thread=lambda thread, owner: draft)
    plans = InMemoryPlanRepository(requirements_reader=planning.get_by_thread)

    async def edit(**kwargs):
        return {"working_revision_id": "rev-1", "requirements_version": 1,
                "change_summary": {"saved_statement": "已保存更新后的行程。"}}

    limits = for_testing().model_copy(update={"planning_token_budget": 819200})
    model = FakeModel([
        ModelResponse(tool_calls=[tool_call("save", "replace_itinerary_days")]),
        ModelResponse(content="可以按这个框架继续补充细节。", done=True, token_usage=4),
    ], on_step=lambda request: requests.append(request.budget.remaining_tokens))
    harness, _store, thread_repo, transcript, recovery = _build_harness(
        model=model, planning_store=planning, plan_repo=plans, limits=limits,
        tools=(make_tool("replace_itinerary_days", edit),),
        planning_snapshot_provider=lambda tid, uid: {"revision_id": None,
                                                     "requirements_version": 1})
    tid = _seed_thread(thread_repo, user_id="u1")
    draft.thread_id = tid

    async def scenario():
        try:
            handle, snapshot = await _start_and_wait(harness, StartRunCommand(
                thread_id=tid, user_input="先排出来吧", actor_user_id="u1"))
            await _wait_run_converged(harness, _store, handle.run_id)
            assert snapshot.status is RunStatus.COMPLETED
            return handle
        finally:
            await harness.aclose()

    handle = _run(scenario())
    # 首个模型步尚未发生规划工具调用：普通预算；调用编辑工具后进入规划段。
    assert requests[0] == 128000
    assert requests[1] == 819200
    assert recovery.load(tid).run_coordination["planning_incomplete"] is False
    events = harness._deps.event_store.list_events(handle.run_id)
    visible = "".join(e.payload["text"] for e in events
                      if e.type is EventType.CONTENT_DELTA)
    assert "可以按这个框架继续补充细节。" in visible
    assert "还没有排好" not in visible


def test_research_digest_provider_absent_without_store():
    harness, *_ = _build_harness()
    assert harness._research_digest_provider is None


def test_research_digest_formats_route_queries_as_readable_terms():
    """dict 查询按工具语义抽端点，不再 JSON dump 碎片。

    恢复 Run 重查同批路线的直接原因之一：digest 把
    ``{"origin": "太平国家森林公园", "destination": ...}`` 整体 dump 截
    60 字符，模型看到的是 JSON 碎片，识别不出"太平→西安已查过"。
    """
    from Agent.runtime.session.research_digest import build_research_digest

    class _Store:
        def list_for_thread(self, **kwargs):
            return [
                {"source": "lookup_travel_route",
                 "query": {"origin": "太平国家森林公园", "destination": "西安市",
                           "transport_mode": "self_driving"},
                 "result": {"result": {"capability": {"state": "available"},
                                       "duration_minutes": 90}}},
                {"source": "lookup_travel_location",
                 "query": {"place": "太平国家森林公园"}},
                {"source": "query_heritage", "query": "华阴老腔"},
            ]

    text = build_research_digest(_Store(), "t-1", "u1")
    assert text is not None
    assert "太平国家森林公园→西安市" in text
    # 来源用短标签标出记录类型（路线/定位/…），同时压缩字符预算
    assert "[定位] 太平国家森林公园" in text
    assert "[路线] 太平国家森林公园→西安市（自驾）（90min）" in text
    assert "华阴老腔" in text
    # JSON 碎片形态不再出现（origin/destination 键名泄漏）
    assert '{"origin"' not in text
    assert '"transport_mode"' not in text


def test_research_digest_includes_record_ids_and_unusable_marker():
    """摘要带 record_id 与路线可用性标记：模型直接引用/按需回读，不再
    为定位记录反复 read_thread_research，也不把失败查询当可用测量。"""
    from Agent.runtime.session.research_digest import build_research_digest

    class _Store:
        def list_for_thread(self, **kwargs):
            return [
                {"record_id": "aaaaaaaa-1111-2222-3333-444444444444",
                 "tool_name": "lookup_travel_route",
                 "query": {"origin": "西安", "destination": "华阴",
                           "transport_mode": "self_driving"},
                 "result": {"result": {"capability": {"state": "available"},
                                       "duration_minutes": 120}}},
                {"record_id": "bbbbbbbb-1111-2222-3333-444444444444",
                 "tool_name": "lookup_travel_route",
                 "query": {"origin": "西安", "destination": "陇县",
                           "transport_mode": "self_driving"},
                 "result": {"result": {"status": "needs_clarification"}}},
            ]

    text = build_research_digest(_Store(), "t-1", "u1")
    assert text is not None
    assert "西安→华阴" in text
    assert "aaaaaaaa" in text
    assert "〔不可用〕西安→陇县" in text
    assert "bbbbbbbb" in text
    assert "不要凭印象重新查询同一内容" in text


def test_planning_snapshot_provider_returns_bounded_owner_view():
    from Agent.bootstrap.composition import _planning_snapshot_provider
    from Agent.domain.itinerary.activity_plan import ActivityPlan
    from Agent.domain.planning_draft.planning import PlanningRequirements

    payload = ActivityPlan.from_payload({
        "schema_version": 10, "requested_days": 1,
        "departure": {"place_id": "西安市", "name": "西安市"},
        "days": [{"day_index": 1, "items": [{
            "activity_id": "a1", "kind": "rest", "title": "自由休息",
            "provenance": {"source": "model"}}]}],
    }).to_payload()
    revision = SimpleNamespace(revision_id="rev-7", payload=payload)
    draft = SimpleNamespace(version=3, requirements=PlanningRequirements(),
                            manual_preferences=(), favorite_preferences=())
    plan = SimpleNamespace(working_revision_id="rev-7")
    planning = SimpleNamespace(
        get_by_thread=lambda thread, actor: draft if actor == "u1" else None)
    plans = SimpleNamespace(
        list_plans_by_thread=lambda thread, actor: [plan],
        get_revision=lambda revision_id, actor: revision)
    provider = _planning_snapshot_provider(planning, plans)

    snapshot = provider("t-plan", "u1")
    assert snapshot["time_anchor"] == {"version": 3, "plan_date": None, "travel_days": None}
    assert set(snapshot) == {"revision_id", "requirements_version", "time_anchor",
                             "payload_digest", "itinerary_state", "gap"}
    assert snapshot["revision_id"] == "rev-7"
    assert snapshot["requirements_version"] == 3
    assert len(snapshot["payload_digest"]) == 64
    # owner 隔离：另一个用户没有草稿 → 无快照
    assert provider("t-plan", "u2") is None
    # 只有需求草稿、还没有工作版本：快照仍可读，revision_id 为空
    plans_empty = SimpleNamespace(
        list_plans_by_thread=lambda thread, actor: [],
        get_revision=lambda revision_id, actor: None)
    draft_only = _planning_snapshot_provider(planning, plans_empty)("t-plan", "u1")
    assert draft_only["revision_id"] is None
    assert draft_only["payload_digest"] is None
    assert draft_only["requirements_version"] == 3
    assert draft_only["gap"]


def test_planning_snapshot_reads_owner_once_and_handles_failure():
    calls = []

    def provider(thread_id, actor_user_id):
        calls.append((thread_id, actor_user_id))
        return {"revision_id": "rev-1", "requirements_version": 1}

    harness, *_ = _build_harness(planning_snapshot_provider=provider)
    run = SimpleNamespace(thread_id="t1", user_id="u1")
    assert harness._planning_snapshot(run)["revision_id"] == "rev-1"
    assert calls == [("t1", "u1")]

    def broken(thread_id, actor_user_id):
        raise RuntimeError("unavailable")

    bad, *_ = _build_harness(planning_snapshot_provider=broken)
    assert bad._planning_snapshot(run) == {}

async def _collect(aiter):
    return [item async for item in aiter]


class TestStreamEventsActiveCheckBudget:
    """轮询路径的 Thread active 核对不重复查库。"""

    def test_stream_terminal_run_checks_active_once_per_boundary(self):
        """终态 Run 流消费中的线程池查库次数：初始补发入口 1 次 + 每条事件
        1 次 + 终态判定迭代 1 次；迭代内共用同一次线程池下放结果，补发回执
        入口核对不在事件循环上额外查库。"""
        harness, store, trepo, _, _ = _build_harness()
        tid = _seed_thread(trepo)
        handle, _ = _run(_start_and_wait(harness, StartRunCommand(
            thread_id=tid, user_input="你好", actor_user_id="u1")))
        events = _run(harness.stream_run(handle.run_id))
        assert events  # 终态 Run 已有可回放事件

        calls = {"get": 0}
        original = type(trepo).get

        def counting_get(repo_self, thread_id):
            calls["get"] += 1
            return original(repo_self, thread_id)

        type(trepo).get = counting_get
        try:
            frames = _run(_collect(harness.stream_events(handle.run_id)))
        finally:
            type(trepo).get = original
        assert [f.event_id for f in frames] == [e.event_id for e in events]
        assert calls["get"] == len(events) + 2

    def test_repair_reuses_known_active_without_requery(self):
        """``known_active`` 传入即复用：入口核对不再查库；缺省 None 保持
        原行为（自行核对）——非流式调用方语义不变。"""
        harness, store, trepo, _, _ = _build_harness()
        tid = _seed_thread(trepo)
        handle, _ = _run(_start_and_wait(harness, StartRunCommand(
            thread_id=tid, user_input="你好", actor_user_id="u1")))
        run = store.get(handle.run_id)
        calls = {"get": 0}
        original = type(trepo).get

        def counting_get(repo_self, thread_id):
            calls["get"] += 1
            return original(repo_self, thread_id)

        type(trepo).get = counting_get
        try:
            assert harness._repair_completion_if_active(
                run, known_active=True) is True
            assert harness._repair_completion_if_active(
                run, known_active=False) is False
            assert calls["get"] == 0
            assert harness._repair_completion_if_active(run) is True
            assert calls["get"] == 1
        finally:
            type(trepo).get = original
