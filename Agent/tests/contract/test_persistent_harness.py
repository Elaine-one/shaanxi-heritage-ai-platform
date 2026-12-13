# -*- coding: utf-8 -*-
"""PersistentHeritageHarness 契约测试（B07-C2 持久化接线）。

用进程内 FakeRunLifecycleStore（语义镜像 MySqlRunStore：乐观并发转换、
``create_if_thread_free`` 原子守卫、孤儿终态策略、按 Thread 定向删除）+
InMemory repository + fake model/tool 驱动真实 Harness 路径，固化：

- Run 创建/状态推进/取消/失败/完成的合法与非法转换（§5 状态机经持久化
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

from Agent.runtime.run_lifecycle import ThreadCounters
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
    StartGenerationCommand,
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

from _runtime_fakes import FakeModel, GatedModel, catalog_for_executor, make_tool, tool_call

_TERMINAL = {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED}
_TERMINAL_VALUES = frozenset(s.value for s in _TERMINAL)
_UNSET = object()


class FakeRunLifecycleStore:
    """进程内 RunLifecycleStore 替身（镜像 MySqlRunStore 关键语义，
    含执行租约：守卫谓词、持有者 CAS 释放、resume 原子准入、孤儿回收）。"""

    def __init__(self) -> None:
        self._runs: dict[str, PersistedRun] = {}
        # T2-9：镜像 MySqlRunStore 的线程计数（transition 同事务累加）。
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

    def latest_generation_by_thread(self, thread_id: str) -> PersistedRun | None:
        with self._lock:
            candidates = [r for r in self._runs.values()
                          if r.thread_id == thread_id
                          and r.run_kind == "generation"]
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
    model=None, generation_runner=None, checkpointer=None, checkpoint_db=None,
    knowledge_retrieval=None, research_store=None,
    planning_store=None, plan_repo=None, limits=None, tool_catalog=None,
    tools=(), planning_gap_provider=None, planning_claim_snapshot_provider=None,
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
        generation_runner=generation_runner,
        checkpointer=checkpointer,
        checkpoint_db=checkpoint_db,
        research_store=research_store,
        planning_store=planning_store,
        planning_gap_provider=planning_gap_provider,
        planning_claim_snapshot_provider=planning_claim_snapshot_provider,
        plan_repo=plan_repo,
    )
    return harness, store, thread_repo, transcript_repo, recovery_store


class SharedComponents:
    """共享全部持久化 owner 的进程内组件（镜像生产组合根：两个 Harness
    实例指向同一组 store，各持有各自 model/executor 与进程内 task）。

    B07-C23：执行现场（LangGraph checkpoint）也是跨实例共享的 durable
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


async def _wait_generation_converged(harness, store, run_id, timeout=3.0):
    """等待生成 Run 的执行 task 完全收敛（finalize 弹出 task 且执行
    task 的 finally 已释放租约），供终态后的行内断言（不与清理竞态）。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        task = harness._tasks.get(run_id)
        row = store.get(run_id)
        if task is None and row is not None and row.execution_token is None:
            return row
        if loop.time() > deadline:
            raise AssertionError(
                f"生成 Run 执行 task 未在 {timeout}s 内收敛")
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
    """B07-C3.1：Run 活动（新 Run/用户消息/状态推进）内部接线 touch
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

    def test_batch_answer_message_ids_fit_column(self):
        """批量卡的 question_id 由模型自报、长度不可控：答案行 ``message_id``
        必须定长 ≤ 64（VARCHAR(64)）。

        真机 2026-10-31：``msg-{36 位 run_id}-r-{8}-{question_id}`` 拼上
        ``departure_from_city`` 等 19 字符题 id → MySQL 1406，resume 端点
        直接 500（批量卡第一次真正可用的当天暴露）。题 id 只留在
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
        """B07-C22 二期 transcript 双落：挂起时问句落 assistant、resume 时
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


    def test_expired_interaction_is_rejected_as_gone(self):
        """§6：interaction 携带 expiry policy；到期即 INTERACTION_EXPIRED（410）。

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
        """未来到期时间不得误伤：边界只挡真正到期的交互。"""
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
    CAS 释放租约）后才放行——B03 guard 语义在"Run 行落 terminal"之后由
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


class _FakeGenerationRunner:
    """生成 runner 替身（镜像 TravelGenerationRunner 协议面）。"""

    def __init__(self, *, outcome="ok", gate=None):
        self.outcome = outcome
        self.gate = gate  # 可选 asyncio.Event：runner 在检查点等待
        self.calls: list[dict] = []
        self.emit_log: list[tuple] = []
        self.cancelled_seen = False

    async def __call__(self, *, run_id, thread_id, actor_user_id, emit,
                       is_cancelled, expected_entry_status=None):
        self.calls.append({
            "run_id": run_id, "thread_id": thread_id,
            "actor_user_id": actor_user_id,
            "expected_entry_status": expected_entry_status,
        })
        emit("开始生成候选行程", {"draft_id": "d1"})
        self.emit_log.append(("开始生成候选行程", {"draft_id": "d1"}))
        if self.gate is not None:
            await self.gate.wait()
        if self.outcome == "cancel":
            # runner 在取消检查点主动协作取消（如外部 cancel_run 已置位）
            raise asyncio.CancelledError()
        if is_cancelled():
            self.cancelled_seen = True
            raise asyncio.CancelledError()
        if self.outcome == "fail":
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="草稿未就绪")
        return "候选行程已生成"


class TestPersistentHarnessGeneration:
    """旅行候选生成 Run（B07-C11-E）：复用 canonical Run 生命周期。"""

    def test_generation_runner_missing_fails_closed(self):
        harness, _, trepo, _, _ = _build_harness()
        tid = _seed_thread(trepo)

        async def _drive():
            return await harness.start_generation_run(StartGenerationCommand(
                thread_id=tid, actor_user_id="u1"))

        with pytest.raises(HarnessRuntimeError) as excinfo:
            _run(_drive())
        assert excinfo.value.code is ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE
        assert excinfo.value.error.message == "候选行程生成能力未装配"

    def test_generation_run_completes_with_run_kind_and_summary(self):
        runner = _FakeGenerationRunner()
        harness, store, trepo, transcript, _ = _build_harness(
            generation_runner=runner)
        tid = _seed_thread(trepo)

        async def _drive():
            handle = await harness.start_generation_run(
                StartGenerationCommand(thread_id=tid, actor_user_id="u1",
                                       expected_entry_status="ready"))
            assert handle.status is RunStatus.RUNNING
            snapshot = await _wait_terminal(harness, handle.run_id)
            await _wait_generation_converged(harness, store, handle.run_id)
            events = await harness.stream_run(handle.run_id)
            return snapshot, events

        snapshot, events = _run(_drive())
        assert snapshot.status is RunStatus.COMPLETED
        row = store.get(snapshot.run_id)
        assert row.run_kind == "generation"  # v7 run_kind 标记
        assert row.execution_token is None  # 收敛后租约释放
        # runner 收到的上下文（含 B07-C13 入口快照透传）与 harness 事件投影
        assert runner.calls == [{
            "run_id": snapshot.run_id, "thread_id": tid,
            "actor_user_id": "u1", "expected_entry_status": "ready",
        }]
        # 不追加 user 消息；COMPLETED 摘要写入 assistant 审计记录
        messages = transcript.list_messages(tid)
        assert [m.role.value for m in messages] == ["assistant"]
        assert messages[0].content == "候选行程已生成"
        assert messages[0].run_id == snapshot.run_id
        # 进度事件以 PROGRESS 词表投影（payload 为 allow-list 摘要）
        progress = [e for e in events if e.type is EventType.PROGRESS]
        assert progress and progress[0].payload["message"] == "开始生成候选行程"

    def test_generation_run_honors_thread_guard(self):
        runner = _FakeGenerationRunner()
        harness, store, trepo, _, _ = _build_harness(generation_runner=runner)
        tid = _seed_thread(trepo)
        now = utc_now().isoformat()
        store.create(PersistedRun(
            run_id="occupying-r", thread_id=tid, user_id="u1",
            status=RunStatus.RUNNING, created_at=now, updated_at=now))

        async def _drive():
            return await harness.start_generation_run(StartGenerationCommand(
                thread_id=tid, actor_user_id="u1"))

        with pytest.raises(HarnessRuntimeError) as excinfo:
            _run(_drive())
        assert excinfo.value.code is ErrorCode.THREAD_BUSY
        assert (excinfo.value.error.details or {}).get(
            "active_run_id") == "occupying-r"
        assert runner.calls == []  # 生成未执行

    def test_generation_run_runner_error_fails_run(self):
        runner = _FakeGenerationRunner(outcome="fail")
        harness, store, trepo, transcript, _ = _build_harness(
            generation_runner=runner)
        tid = _seed_thread(trepo)

        async def _drive():
            handle = await harness.start_generation_run(
                StartGenerationCommand(thread_id=tid, actor_user_id="u1"))
            snapshot = await _wait_terminal(harness, handle.run_id)
            await _wait_generation_converged(harness, store, handle.run_id)
            return snapshot

        snapshot = _run(_drive())
        assert snapshot.status is RunStatus.FAILED
        row = store.get(snapshot.run_id)
        assert row.error_code == ErrorCode.VALIDATION_ERROR.value
        assert row.error_message == "草稿未就绪"  # 固定文案透传（不泄内部正文）
        # 失败 Run 不写 assistant 成功摘要
        assert transcript.list_messages(tid) == []

    def test_generation_run_cancelled_at_checkpoint(self):
        runner = _FakeGenerationRunner(outcome="cancel")
        harness, store, trepo, _, _ = _build_harness(generation_runner=runner)
        tid = _seed_thread(trepo)

        async def _drive():
            handle = await harness.start_generation_run(
                StartGenerationCommand(thread_id=tid, actor_user_id="u1"))
            snapshot = await _wait_terminal(harness, handle.run_id)
            await _wait_generation_converged(harness, store, handle.run_id)
            return snapshot

        snapshot = _run(_drive())
        assert snapshot.status is RunStatus.CANCELLED
        row = store.get(snapshot.run_id)
        assert row.error_code == ErrorCode.RUN_CANCELLED.value
        assert row.execution_token is None

    def test_generation_run_cooperative_cancel_via_cancel_run(self):
        """cancel_run 取消活动生成 task：runner 检查点感知 → CANCELLED。"""
        gate = asyncio.Event()
        runner = _FakeGenerationRunner(gate=gate)
        harness, store, trepo, _, _ = _build_harness(generation_runner=runner)
        tid = _seed_thread(trepo)

        async def _drive():
            handle = await harness.start_generation_run(
                StartGenerationCommand(thread_id=tid, actor_user_id="u1"))
            await asyncio.sleep(0.05)  # runner 已在 gate 前进入
            # cancel_run 对本进程活动 task 会 await 收敛，须并发发起：
            # 置位取消标志后由 gate 放行 runner 到达检查点
            cancel_task = asyncio.create_task(
                harness.cancel_run(handle.run_id, "u1"))
            gate.set()  # 放行 runner 使其到达取消检查点
            await cancel_task
            await _wait_generation_converged(harness, store, handle.run_id)
            return await _wait_terminal(harness, handle.run_id)

        snapshot = _run(_drive())
        assert snapshot.status is RunStatus.CANCELLED
        assert runner.cancelled_seen
        assert store.get(snapshot.run_id).execution_token is None

    def test_generation_run_creation_window_cancel_releases_lease(self):
        """创建窗口内并发取消：不启动执行循环、显式释放租约。"""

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
                            self._runs[run_id] = replace(
                                run, status=RunStatus.CANCELLED,
                                updated_at=utc_now().isoformat())
                    return False
                return super().transition(
                    run_id, expected_status=expected_status,
                    target_status=target_status, **kwargs)

        runner = _FakeGenerationRunner()
        store = _CancelInWindowStore()
        harness, store2, trepo, _, _ = _build_harness(
            store=store, generation_runner=runner)
        tid = _seed_thread(trepo)
        handle = _run(harness.start_generation_run(StartGenerationCommand(
            thread_id=tid, actor_user_id="u1")))
        assert handle.status is RunStatus.CANCELLED
        row = store.get(handle.run_id)
        assert row.run_kind == "generation"
        assert row.execution_token is None
        assert runner.calls == []  # 未启动执行循环


class TestRunTerminationEventProjections:
    """终止帧事件投影（B07-C16 D-2/D-3：所有终态路径都有事件驱动终止帧）。

    现状缺口（本批修复）：生成 Run 完成/失败/取消与 parked Run 取消此前
    只落 Run 状态、不投影任何事件——SSE 流在轮询观察到 terminal 后静默
    关闭，前端收不到 done/error 帧。
    """

    def test_generation_completion_projects_done_event(self):
        runner = _FakeGenerationRunner()
        harness, store, trepo, _, _ = _build_harness(
            generation_runner=runner)
        tid = _seed_thread(trepo)

        async def _drive():
            handle = await harness.start_generation_run(
                StartGenerationCommand(thread_id=tid, actor_user_id="u1"))
            await _wait_terminal(harness, handle.run_id)
            await _wait_generation_converged(harness, store, handle.run_id)
            return await harness.stream_run(handle.run_id)

        events = _run(_drive())
        assert events, "生成 Run 完成必须投影终止帧"
        assert events[-1].type is EventType.DONE

    def test_generation_failure_projects_error_event(self):
        runner = _FakeGenerationRunner(outcome="fail")
        harness, store, trepo, _, _ = _build_harness(
            generation_runner=runner)
        tid = _seed_thread(trepo)

        async def _drive():
            handle = await harness.start_generation_run(
                StartGenerationCommand(thread_id=tid, actor_user_id="u1"))
            await _wait_terminal(harness, handle.run_id)
            await _wait_generation_converged(harness, store, handle.run_id)
            return await harness.stream_run(handle.run_id)

        events = _run(_drive())
        assert events, "生成 Run 失败必须投影终止帧"
        assert events[-1].type is EventType.ERROR
        assert events[-1].payload["code"] == ErrorCode.VALIDATION_ERROR.value

    def test_generation_cancel_projects_run_cancelled_event(self):
        runner = _FakeGenerationRunner(outcome="cancel")
        harness, store, trepo, _, _ = _build_harness(
            generation_runner=runner)
        tid = _seed_thread(trepo)

        async def _drive():
            handle = await harness.start_generation_run(
                StartGenerationCommand(thread_id=tid, actor_user_id="u1"))
            await _wait_terminal(harness, handle.run_id)
            await _wait_generation_converged(harness, store, handle.run_id)
            return await harness.stream_run(handle.run_id)

        events = _run(_drive())
        assert events, "生成 Run 取消必须投影终止帧"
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
    """按 Thread 发现进行中 Run（B07-C16 D-3 刷新恢复基础）。"""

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

    def test_prefers_generation_run_for_recovery(self):
        """生成 Run 是刷新恢复的主要对象：活动生成 Run 可被发现。"""
        runner = _FakeGenerationRunner(gate=asyncio.Event())
        harness, store, trepo, _, _ = _build_harness(
            generation_runner=runner)
        tid = _seed_thread(trepo)

        async def _flow():
            handle = await harness.start_generation_run(
                StartGenerationCommand(thread_id=tid, actor_user_id="u1"))
            found = await harness.find_active_run(tid)
            runner.gate.set()
            await _wait_terminal(harness, handle.run_id)
            return handle, found

        handle, found = _run(_flow())
        assert found is not None
        assert found.run_id == handle.run_id
        assert found.run_kind == "generation"
        _run(_wait_generation_converged(harness, store, handle.run_id))


class TestPersistentHeritageHarnessShutdown:
    def test_owned_sqlite_checkpoint_closes_and_preserves_checkpoint(self, tmp_path):
        from Agent.runtime.checkpoint import open_sqlite_checkpointer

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
    """P-G（B07-D22 呈现批次）：循环启动前失败同样投影 error 终止帧。

    此前该阶段（组装/检索/工具解析）失败零帧，SSE 消费者只能永远
    "正在回复…"（真机 P-A 的呈现层缺陷）。修复后 error 帧先于 settle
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
        assert error_frames, "组装阶段失败必须投影 error 终止帧（P-G）"
        assert error_frames[0].payload["code"] == "KNOWLEDGE_DEGRADED"


class TestPreLoopActivationFailureFrame:
    """报告任务激活失败（如需求已更新）也必须投影 error 终止帧。

    真机 2026-11-01：需求改动后点「生成攻略」，报告 owner 以
    PLANNING_DRAFT_CONFLICT 拒绝；该失败发生在 loop 启动前，此前零事件，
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
        assert frames, "激活失败必须投影 error 终止帧（前端据此释放 running）"
        assert frames[0].payload["reason"] == "pre_loop_failure"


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
    """E3：规划侧 digest 曾因读 deps.research_store（不存在）恒为 None。"""
    harness, *_ = _build_harness(research_store=SimpleNamespace())
    assert harness._research_digest_provider is not None


def test_ask_resume_tool_surface_through_harness():
    """Ask 恢复入口的实际工具面（真机 2026-11-07 复核）。

    经 Harness 挂起→恢复现场，捕获恢复后模型请求的真实 allowed_tools：
    - 普通规划 Ask 回答：报告工具被移除，规划/编辑能力保留；
    - 报告任务 Ask 回答（TaskContract 存在）：报告工具保留（任务面不被剥离）。
    不直接调用过滤辅助函数。
    """
    from Agent.core.contracts import ToolDescriptor
    from Agent.runtime.task_policy import TaskContract

    def _descriptor(name):
        return ToolDescriptor(name=name, description=f"{name} tool",
                              input_schema={"type": "object", "properties": {}},
                              timeout_seconds=30)

    catalog = StaticToolCatalog([
        _descriptor("ask_user"), _descriptor("edit_working_draft"),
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
    assert "begin_report_task" not in resumed_tools
    assert "save_travel_report" not in resumed_tools
    for needed in ("ask_user", "edit_working_draft", "update_draft",
                   "read_working_draft"):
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


def test_tool_surface_narrows_report_tools_without_intent():
    """无报告意图的 Run 不下发报告工具；报告意图/报告任务照常（真机 2026-11-07）。

    报告工具的执行门控本来就要求报告卡或显式生成请求——不可调用的工具
    每步白占 schema（wire 口径 1,816 tokens）。收窄后工具可见性与可调用性
    同源；不新增工具发现步骤。
    """
    harness, _store, _thread_repo, _transcript, _recovery = _build_harness()
    tools = ("ask_user", "edit_working_draft", "begin_report_task",
             "save_travel_report", "update_draft")

    # 普通规划/知识请求：两个报告工具被移除，其余保留
    narrowed = harness._narrow_tool_surface(
        tools, user_input="帮我安排两天行程", execution_context={},
        run_id="r1", thread_id="t1", actor_user_id="u1")
    assert narrowed == ("ask_user", "edit_working_draft", "update_draft")

    # 显式生成请求：完整保留
    explicit = harness._narrow_tool_surface(
        tools, user_input="帮我生成攻略", execution_context={},
        run_id="r1", thread_id="t1", actor_user_id="u1")
    assert explicit == tools

    # 报告卡动作：完整保留
    action = harness._narrow_tool_surface(
        tools, user_input="继续", execution_context={"report_action": {"x": 1}},
        run_id="r1", thread_id="t1", actor_user_id="u1")
    assert action == tools

    # 报告任务进行中（TaskContract 存在）：完整保留——恢复/继续轮不能被剥离
    class _Policy:
        def current(self, **kwargs):
            return SimpleNamespace()
    object.__setattr__(harness._deps, "task_policy", _Policy())
    in_task = harness._narrow_tool_surface(
        tools, user_input="继续", execution_context={},
        run_id="r1", thread_id="t1", actor_user_id="u1")
    assert in_task == tools

    # 无收窄面（None=不限）时保持 None
    assert harness._narrow_tool_surface(
        None, user_input="继续", execution_context={},
        run_id="r1", thread_id="t1", actor_user_id="u1") is None


def _unused_placeholder():  # pragma: no cover
    pass


def test_planning_in_progress_requires_explicit_continue_request():
    """预算档位请求边界：从 Harness 入口 + 受控模型捕获实际预算（真机 2026-11-07）。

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


@pytest.mark.parametrize("repair", [False, True])
def test_arrange_trip_uses_planning_budget_and_checks_saved_days(repair):
    from Agent.bootstrap.composition import _planning_gap_provider
    from Agent.domain.itinerary.working_plan import working_snapshot
    from Agent.domain.plan_artifacts.plan import InMemoryPlanRepository
    from Agent.domain.planning_draft.planning import PlanningRequirements
    from Agent.runtime.completion import decode_completion
    from Agent.tools.working_draft import build_edit_working_draft_tool

    requests = []
    requirements = (PlanningRequirements().with_update("travel_days", 7, "user_input")
                    .with_update("departure_location", "兴平", "user_input"))
    draft = SimpleNamespace(draft_id="d1", version=1, requirements=requirements,
                            manual_preferences=(), favorite_preferences=())
    planning = SimpleNamespace(get_by_thread=lambda thread, owner: draft)
    plans = InMemoryPlanRepository(requirements_reader=planning.get_by_thread)

    def validate_ids(*, thread_id, actor_user_id, record_ids):
        assert thread_id == tid and actor_user_id == "u1" and not record_ids

    composition = SimpleNamespace(persistence=SimpleNamespace(
        plan_store=plans, planning_store=planning,
        research_store=SimpleNamespace(validate_ids=validate_ids)))
    edit = build_edit_working_draft_tool(lambda: composition)
    limits = for_testing().model_copy(update={"planning_token_budget": 819200})

    class TripModel(FakeModel):
        async def step(self, request):
            requests.append(request)
            if len(requests) == 2:
                result = next(entry for entry in request.model_history if entry["kind"] == "tool_exchange")["results"][0]
                assert result["ok"], result.get("error_message")
            if repair and len(requests) == 3:
                _, _, revision, _ = working_snapshot(planning, plans, request.thread_id, "u1")
                return ModelResponse(tool_calls=[tool_call(
                    "fill-days", "edit_working_draft", operation="replace_days", expected_draft_version=1,
                    expected_revision_id=revision.revision_id,
                    days=[{"day_index": day, "items": [
                        {"kind": "rest" if day in (3, 4) else "poi", "title": (
                            "留在当地休息，自由活动" if day in (3, 4) else "当地走访")}
                    ]} for day in range(1, 7)])], token_usage=4)
            return await super().step(request)

    model = TripModel([
        ModelResponse(tool_calls=[tool_call(
            "save-return", "edit_working_draft", operation="replace_days", expected_draft_version=1,
            days=[{"day_index": 7, "items": [{"kind": "transport", "title": "返程",
                "origin": {"place_id": "西安", "name": "西安"},
                "destination": {"place_id": "兴平", "name": "兴平"}, "mode": "driving"}]}])], token_usage=4),
        ModelResponse(content="七天都安排好了。", done=True, token_usage=4),
        ModelResponse(content="已保存行程，第 3–4 天留作休息。" if repair else "可以直接出发了。",
                      done=True, token_usage=4, streamed=True),
        *[ModelResponse(content="这轮结束。", done=True, token_usage=4) for _ in range(5)],
    ])
    harness, store, thread_repo, transcript, recovery = _build_harness(
        model=model, planning_store=planning, plan_repo=plans, limits=limits,
        tools=(edit,), planning_gap_provider=_planning_gap_provider(planning, plans))
    tid = _seed_thread(thread_repo, user_id="u1")
    draft.thread_id = tid

    async def send(text):
        handle, snapshot = await _start_and_wait(harness, StartRunCommand(
            thread_id=tid, user_input=text, actor_user_id="u1"))
        assert snapshot.status is RunStatus.COMPLETED
        return handle, await _wait_generation_converged(harness, store, handle.run_id)

    async def scenario():
        try:
            handle, row = await send("先排出来吧")
            outcome = "complete" if repair else "incomplete"
            expected_completion = {"business_outcome": outcome}
            if not repair:
                expected_completion["resume_kind"] = "planning_continue"
            assert decode_completion(row.completion_event) == expected_completion
            assert requests[0].budget.remaining_tokens == 819200
            assert len(requests) == (4 if repair else 3)
            assert "第 1–6 天还没有排好" in str(requests[2].model_history)
            assert recovery.load(tid).run_coordination["planning_incomplete"] is not repair
            body = "".join(m.content or "" for m in transcript.list_messages(tid) if m.run_id == handle.run_id)
            events = harness._deps.event_store.list_events(handle.run_id)
            visible = "".join(e.payload["text"] for e in events if e.type is EventType.CONTENT_DELTA)
            assert "七天都安排好了" not in body and "七天都安排好了" not in visible
            _, _, _, itinerary = working_snapshot(planning, plans, tid, "u1")
            if repair:
                assert [day.day_index for day in itinerary.days] == list(range(1, 8))
                assert all(day.items[0].kind == "rest" and day.items[0].start_time is None
                           for day in itinerary.days[2:4])
                assert "第 3–4 天留作休息" in body and "第 3–4 天留作休息" in visible
            else:
                assert [day.day_index for day in itinerary.days] == [7]
                # 模型原话保留、缺口紧随其后追加（业务态仍 incomplete）：
                # 用户能同时看到模型结论与系统更正，而不是只剩缺口句。
                assert "第 1–6 天还没有排好" in body and "可以直接出发了" in visible
                assert visible.index("可以直接出发了") < visible.index("第 1–6 天还没有排好")
                # 恢复契约落入协调状态：「继续」按契约走规划段（上方断言已验证）
                assert recovery.load(tid).run_coordination.get("resume_kind") == "planning_continue"
                next_request = len(requests)
                await send("继续")
                assert requests[next_request].budget.remaining_tokens == 819200
                next_request = len(requests)
                await send("帮我安排最后一天的行程")
                assert requests[next_request].budget.remaining_tokens == 128000
                next_request = len(requests)
                await send("皮影戏的影偶一般用什么材料制作？")
                assert requests[next_request].budget.remaining_tokens == 128000
                next_request = len(requests)
                await send("继续")
                assert requests[next_request].budget.remaining_tokens == 128000
        finally:
            await harness.aclose()

    _run(scenario())


def test_research_digest_provider_absent_without_store():
    harness, *_ = _build_harness()
    assert harness._research_digest_provider is None


def test_research_digest_formats_route_queries_as_readable_terms():
    """dict 查询按工具语义抽端点，不再 JSON dump 碎片（真机 2026-11-07）。

    恢复 Run 重查同批路线的直接原因之一：digest 把
    ``{"origin": "太平国家森林公园", "destination": ...}`` 整体 dump 截
    60 字符，模型看到的是 JSON 碎片，识别不出"太平→西安已查过"。
    """
    from Agent.runtime.research_digest import build_research_digest

    class _Store:
        def list_for_thread(self, **kwargs):
            return [
                {"source": "lookup_travel_route",
                 "query": {"origin": "太平国家森林公园", "destination": "西安市",
                           "transport_mode": "self_driving"}},
                {"source": "lookup_travel_location",
                 "query": {"place": "太平国家森林公园"}},
                {"source": "query_heritage", "query": "华阴老腔"},
            ]

    text = build_research_digest(_Store(), "t-1", "u1")
    assert text is not None
    assert "太平国家森林公园→西安市" in text
    assert "太平国家森林公园（lookup_travel_location）" in text
    assert "华阴老腔" in text
    # JSON 碎片形态不再出现（origin/destination 键名泄漏）
    assert '{"origin"' not in text
    assert '"transport_mode"' not in text


def test_claim_protocol_injects_owner_snapshot_before_writing():
    """真实 Harness 路径：首个模型步前读取 owner 基线，终答按本 Run 回执裁决。"""
    from Agent.runtime.model import TurnClaim

    calls, flags = [], []
    current = {"snapshot": {"revision_id": "rev-1", "requirements_version": 1,
                            "payload_digest": "digest-1", "gap": None}}

    def provider(thread_id, actor_user_id):
        assert actor_user_id == "u1"
        calls.append(dict(current["snapshot"]))
        return dict(current["snapshot"])

    async def edit(**_kwargs):
        current["snapshot"] = {"revision_id": "rev-2", "requirements_version": 1,
                               "payload_digest": "digest-2", "gap": None}
        return {"working_revision_id": "rev-2", "requirements_version": 1,
                "change_summary": {}}

    async def read(**_kwargs):
        return {"working_revision_id": "rev-1", "requirements_version": 1}

    model = FakeModel([
        ModelResponse(tool_calls=[tool_call("save", "edit_working_draft")],
                      token_usage=1),
        ModelResponse(content="第二天已调整好。", done=True,
                      turn_claim=TurnClaim("changed", revision_id="rev-2"),
                      token_usage=1),
    ], on_step=lambda request: flags.append(request.turn_claim_enabled))
    harness, _store, thread_repo, _transcript, _recovery = _build_harness(
        model=model,
        tools=(make_tool("read_working_draft", read),
               make_tool("edit_working_draft", edit)),
        planning_claim_snapshot_provider=provider,
    )
    tid = _seed_thread(thread_repo)

    async def scenario():
        handle, snapshot = await _start_and_wait(harness, StartRunCommand(
            thread_id=tid, user_input="帮我改第二天的行程", actor_user_id="u1"))
        try:
            assert snapshot.status is RunStatus.COMPLETED
            events = harness._deps.event_store.list_events(handle.run_id)
            return "".join(event.payload.get("text", "") for event in events
                           if event.type is EventType.CONTENT_DELTA)
        finally:
            await harness.aclose()

    visible = _run(scenario())
    # 基线在首个模型步之前读取；终答裁决再读一次当前权威版本。
    assert calls[0]["revision_id"] == "rev-1"
    assert calls[-1]["revision_id"] == "rev-2"
    assert len(calls) == 2
    assert flags == [True, True]
    assert "第二天已调整好" in visible
    assert "没有成功保存" not in visible


def test_claim_snapshot_failure_is_not_legacy_success_path():
    """已装配 provider 但读取失败：不能静默回退旧成功路径。"""
    flags = []

    def provider(thread_id, actor_user_id):
        raise RuntimeError("owner store unavailable")

    async def read(**_kwargs):
        return {"working_revision_id": "rev-1", "requirements_version": 1}

    async def edit(**_kwargs):
        return {"working_revision_id": "rev-2", "requirements_version": 1}

    model = FakeModel([
        ModelResponse(content="已经保存好了。", done=True, token_usage=1),
    ], on_step=lambda request: flags.append(request.turn_claim_enabled))
    harness, _store, thread_repo, _transcript, _recovery = _build_harness(
        model=model,
        tools=(make_tool("read_working_draft", read),
               make_tool("edit_working_draft", edit)),
        planning_claim_snapshot_provider=provider,
    )
    tid = _seed_thread(thread_repo)

    async def scenario():
        handle, snapshot = await _start_and_wait(harness, StartRunCommand(
            thread_id=tid, user_input="帮我改第二天的行程", actor_user_id="u1"))
        try:
            assert snapshot.status is RunStatus.COMPLETED
            events = harness._deps.event_store.list_events(handle.run_id)
            return "".join(event.payload.get("text", "") for event in events
                           if event.type is EventType.CONTENT_DELTA)
        finally:
            await harness.aclose()

    visible = _run(scenario())
    assert flags == [True]
    assert "无法读取行程的权威状态" in visible
    # 权威状态不可读只否定保存结论；模型的可读终答仍应投影给用户。
    assert "已经保存好了" in visible
    assert "没有成功保存的行程修改" in visible


def test_claim_protocol_stays_off_without_planning_tools():
    """知识面没有规划工具：provider 可选，但不进入声明协议（保持原行为）。"""
    calls, flags = [], []

    def provider(thread_id, actor_user_id):
        calls.append((thread_id, actor_user_id))
        return {"revision_id": "rev-1", "requirements_version": 1,
                "payload_digest": "digest-1", "gap": None}

    model = FakeModel([
        ModelResponse(content="影偶多用牛皮制作。", done=True, token_usage=1),
    ], on_step=lambda request: flags.append(request.turn_claim_enabled))
    harness, _store, thread_repo, _transcript, _recovery = _build_harness(
        model=model, planning_claim_snapshot_provider=provider)
    tid = _seed_thread(thread_repo)

    async def scenario():
        handle, snapshot = await _start_and_wait(harness, StartRunCommand(
            thread_id=tid, user_input="皮影的影偶一般用什么材料制作？",
            actor_user_id="u1"))
        try:
            assert snapshot.status is RunStatus.COMPLETED
            events = harness._deps.event_store.list_events(handle.run_id)
            return "".join(event.payload.get("text", "") for event in events
                           if event.type is EventType.CONTENT_DELTA)
        finally:
            await harness.aclose()

    visible = _run(scenario())
    assert calls == []
    assert flags == [False]
    assert "影偶多用牛皮制作" in visible
    assert "没有成功保存的行程修改" not in visible


def test_claim_seed_skips_report_actions_and_active_tasks():
    """报告动作/活动任务不进入普通对话的终答声明协议。"""
    calls = []

    def provider(thread_id, actor_user_id):
        calls.append((thread_id, actor_user_id))
        return {"revision_id": "rev-1", "requirements_version": 1,
                "payload_digest": "digest-1", "gap": None}

    class ActiveTaskPolicy:
        def current(self, **_kwargs):
            return object()

    async def read(**_kwargs):
        return {"working_revision_id": "rev-1", "requirements_version": 1}

    async def edit(**_kwargs):
        return {"working_revision_id": "rev-2", "requirements_version": 1}

    harness, *_ = _build_harness(
        tools=(make_tool("read_working_draft", read),
               make_tool("edit_working_draft", edit)),
        planning_claim_snapshot_provider=provider,
        task_policy=ActiveTaskPolicy(),
    )
    run = SimpleNamespace(run_id="r1", thread_id="t1", user_id="u1")
    names = ("read_working_draft", "edit_working_draft")
    assert harness._planning_claim_seed(
        run, {"report_action": {"operation_id": "op-1"}}, names) == (None, False)
    assert harness._planning_claim_seed(run, {}, names) == (None, False)
    assert calls == []


def test_claim_snapshot_provider_returns_bounded_owner_view():
    from Agent.bootstrap.composition import _planning_claim_snapshot_provider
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
    provider = _planning_claim_snapshot_provider(planning, plans)

    snapshot = provider("t-claim", "u1")
    assert set(snapshot) == {"revision_id", "requirements_version",
                             "payload_digest", "itinerary_state", "gap"}
    assert snapshot["revision_id"] == "rev-7"
    assert snapshot["requirements_version"] == 3
    assert len(snapshot["payload_digest"]) == 64
    # owner 隔离：另一个用户没有草稿 → 不启用协议
    assert provider("t-claim", "u2") is None
    # 只有需求草稿、还没有工作版本：仍是规划上下文，协议应启用。
    plans_empty = SimpleNamespace(
        list_plans_by_thread=lambda thread, actor: [],
        get_revision=lambda revision_id, actor: None)
    draft_only = _planning_claim_snapshot_provider(planning, plans_empty)(
        "t-claim", "u1")
    assert draft_only["revision_id"] is None
    assert draft_only["payload_digest"] is None
    assert draft_only["requirements_version"] == 3
    assert draft_only["gap"]
