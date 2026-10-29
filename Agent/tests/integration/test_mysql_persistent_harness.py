# -*- coding: utf-8 -*-
"""persistent Harness MySQL 集成测试（B07-C2 持久化接线）。

证明目标（如实边界）：执行一次 Run 后，关闭组件并重新构造组件（新连接池、
新 Harness 实例），能够按正式已定义的语义经**真实 Harness 路径**读取其
Run 状态、Runtime Event、Recovery 与 Transcript；同 Thread 单 nonterminal
Run 守卫与最小 resume 由 MySQL ``runs`` 表承担；跨实例取消后、原执行
task 收敛前的 Thread 执行占用由执行租约（``runs.execution_token``）承担
——B 取消不释放占用、A 收敛后放行、孤儿租约仅经显式
``fail_orphaned_executing_runs`` 回收。

**未实现、本文件不声称**：
- "跨进程继续执行"（执行中 Task 仍是进程内 asyncio Task）；
- 交互挂起现场跨进程 durability（B07-C23 起由 checkpointer 站点承载，
  本文件以共享内存站点代该站点；真实文件后端的跨进程证据见
  ``test_checkpoint_resume.py`` 与 C23 冒烟记录）；
- 重启恢复 = 部署方显式调用 ``fail_orphaned_executing_runs`` 落安全终态
  （queued→cancelled、running→failed，waiting 合法停放不触碰）。

安全边界：连接库精确等于 ``heritage_agent_v1``；随机 user/thread/run 前缀；
结束时定向 DELETE 本测试数据；绝不 TRUNCATE/DROP/ALTER schema；不读写
业务库 heritage_db 的任何对象。
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver

# 复用 contract 层 fake model（仅确定性替身，不连真实模型）。
_CONTRACT_DIR = Path(__file__).resolve().parents[1] / "contract"
if str(_CONTRACT_DIR) not in sys.path:
    sys.path.insert(0, str(_CONTRACT_DIR))

from Agent.core.contracts import (  # noqa: E402
    ErrorCode,
    EventType,
    HarnessDependencies,
    RunStatus,
    for_testing,
    new_run_id,
    new_thread_id,
    utc_now,
)
from Agent.infrastructure.persistence import (  # noqa: E402
    PersistenceComponents,
    SchemaMigrator,
    build_persistence_components,
    load_persistence_config,
)
from Agent.runtime import (  # noqa: E402
    HarnessRuntimeError,
    ModelResponse,
    PersistentHeritageHarness,
    PersistedRun,
    ResumeInteractionCommand,
    StartRunCommand,
    ToolExecutor,
    default_context_assembler,
    default_transcript_resolver,
)
from Agent.runtime.run_lifecycle import RunLifecycleStore  # noqa: E402
from Agent.threads.models import ThreadMetadata  # noqa: E402

from _runtime_fakes import (  # noqa: E402
    FakeModel,
    GatedModel,
    catalog_for_executor,
    make_tool,
    tool_call,
)

_TERMINAL = {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED}


def _db_env_ready() -> tuple[bool, str]:
    required = [
        "AGENT_DB_HOST",
        "AGENT_DB_PORT",
        "AGENT_DB_NAME",
        "AGENT_DB_USER",
        "AGENT_DB_PASSWORD",
        "AGENT_DB_POOL_SIZE",
    ]
    missing = [key for key in required if not os.environ.get(key)]
    if missing:
        return False, "缺少环境变量: " + ", ".join(missing)
    if os.environ["AGENT_DB_NAME"].strip() != "heritage_agent_v1":
        return False, "AGENT_DB_NAME 不是授权库名 heritage_agent_v1"
    return True, "ok"


_GATE = _db_env_ready()
requires_mysql = pytest.mark.skipif(
    not _GATE[0], reason=f"MySQL 集成测试前置不满足: {_GATE[1]}"
)

pytestmark = [requires_mysql]


@pytest.fixture(scope="module")
def comps() -> PersistenceComponents:
    components = build_persistence_components(load_persistence_config())
    assert components.pool.database == "heritage_agent_v1"
    with components.pool.transaction() as cur:
        cur.execute("SELECT DATABASE()")
        row = cur.fetchone()
        assert row is not None and row[0] == "heritage_agent_v1", (
            f"连接数据库 {row[0] if row else None!r} 不是授权库 heritage_agent_v1"
        )
    yield components
    components.close()


@pytest.fixture
def user_id() -> str:
    return f"ituser-{uuid.uuid4().hex[:12]}"


@pytest.fixture
def cleanup(comps, user_id):
    """定向清理：登记本测试创建的 thread/plan/run 标识，结束逐一 DELETE；
    绝不 TRUNCATE/DROP/ALTER schema；未登记对象不触碰。"""
    created: dict[str, list[str]] = {"threads": [], "plans": [], "runs": []}
    yield created
    with comps.pool.transaction() as cur:
        for tid in created["threads"]:
            cur.execute(
                "DELETE FROM transcript_messages WHERE thread_id = %s", (tid,))
            cur.execute(
                "DELETE FROM recovery_checkpoints WHERE thread_id = %s", (tid,))
            cur.execute(
                "DELETE FROM runtime_events WHERE thread_id = %s", (tid,))
            from Agent.tests.fixtures.archive_cleanup import clear_fixture_archives
            clear_fixture_archives(cur, thread_id=tid)
            cur.execute("DELETE FROM runs WHERE thread_id = %s", (tid,))
            cur.execute("DELETE FROM threads WHERE thread_id = %s", (tid,))
        for pid in created["plans"]:
            cur.execute(
                "DELETE FROM artifacts WHERE plan_id = %s", (pid,))
            cur.execute(
                "DELETE FROM plan_revisions WHERE plan_id = %s", (pid,))
            cur.execute("DELETE FROM plans WHERE plan_id = %s", (pid,))
        for run_id in created["runs"]:
            cur.execute(
                "DELETE FROM runtime_events WHERE run_id = %s", (run_id,))
            from Agent.tests.fixtures.archive_cleanup import clear_fixture_archives
            clear_fixture_archives(cur, run_id=run_id)
            cur.execute("DELETE FROM runs WHERE run_id = %s", (run_id,))


def _run(coro):
    return asyncio.run(coro)


async def _wait_terminal(harness, run_id, timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        snapshot = await harness.get_run(run_id)
        if snapshot.status in _TERMINAL:
            return snapshot
        if loop.time() > deadline:
            raise AssertionError(
                f"Run 未在 {timeout}s 内到达终态: {snapshot.status}")
        await asyncio.sleep(0.02)


async def _wait_status(harness, run_id, status, timeout=5.0):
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
        await asyncio.sleep(0.02)


def _persisted(run_id, tid, user, status, **kwargs) -> PersistedRun:
    now = utc_now().isoformat()
    return PersistedRun(
        run_id=run_id, thread_id=tid, user_id=user, status=status,
        created_at=now, updated_at=now, **kwargs,
    )


def _composition_env() -> dict[str, str]:
    """DB 配置取进程环境（conftest 已装载）；AGENT_RUN_* 用显式测试值
    （组合根 fail-closed 读取，无默认值）。"""
    env = dict(os.environ)
    env.update({
        "AGENT_RUN_MAX_MODEL_STEPS": "8",
        "AGENT_RUN_MAX_TOOL_ROUNDS": "8",
        # 该键曾带 default=30（静默回退），已按"所有 limit 必填"移除 →
        # 测试须显式给值，不再依赖隐式默认。
        "AGENT_RUN_MAX_PLANNING_TOOL_ROUNDS": "30",
        "AGENT_RUN_WALL_CLOCK_SECONDS": "300",
        "AGENT_RUN_TOKEN_BUDGET": "128000",
        "AGENT_RUN_TOOL_TIMEOUT_SECONDS": "30",
        "AGENT_RUN_TOOL_RETRY_LIMIT": "2",
        "AGENT_RUN_TOOL_RETRY_BACKOFF_SECONDS": "1",
        "AGENT_RUN_EVENT_RETENTION_SECONDS": "3600",
    })
    return env


class _StubIdentity:
    """组合根构造验证替身（本文件不发起 HTTP 调用，身份不被行使）。"""


class TestMySqlRunStore:
    """MySqlRunStore 语义（真实 MySQL；乐观并发/守卫/孤儿策略）。"""

    def test_create_get_roundtrip_with_interaction(
        self, comps, user_id, cleanup,
    ):
        tid, rid = new_thread_id(), new_run_id()
        cleanup["threads"].append(tid)
        cleanup["runs"].append(rid)
        interaction = _interaction(rid, tid)
        comps.run_store.create(_persisted(
            rid, tid, user_id, RunStatus.WAITING_FOR_USER,
            interaction=interaction,
        ))
        loaded = comps.run_store.get(rid)
        assert loaded is not None
        assert loaded.run_id == rid
        assert loaded.thread_id == tid
        assert loaded.user_id == user_id
        assert loaded.status is RunStatus.WAITING_FOR_USER
        assert loaded.interaction is not None
        assert loaded.interaction.interaction_id == interaction.interaction_id
        assert loaded.interaction.prompt == interaction.prompt
        assert loaded.interaction.options == interaction.options

    def test_duplicate_create_rejected(self, comps, user_id, cleanup):
        tid, rid = new_thread_id(), new_run_id()
        cleanup["threads"].append(tid)
        cleanup["runs"].append(rid)
        comps.run_store.create(_persisted(
            rid, tid, user_id, RunStatus.QUEUED))
        with pytest.raises(ValueError, match="已存在"):
            comps.run_store.create(_persisted(
                rid, tid, user_id, RunStatus.QUEUED))

    def test_create_if_thread_free_guard_and_release(
        self, comps, user_id, cleanup,
    ):
        tid, rid = new_thread_id(), new_run_id()
        cleanup["threads"].append(tid)
        cleanup["runs"].append(rid)
        # 停放一个 waiting Run（nonterminal，占用线程）
        comps.run_store.create(_persisted(
            rid, tid, user_id, RunStatus.WAITING_FOR_USER))
        other = _persisted(new_run_id(), tid, user_id, RunStatus.QUEUED)
        busy = comps.run_store.create_if_thread_free(other)
        assert busy is not None and busy.run_id == rid
        assert comps.run_store.get(other.run_id) is None  # 未创建
        # 占用者落终态后释放
        assert comps.run_store.transition(
            rid, expected_status=RunStatus.WAITING_FOR_USER,
            target_status=RunStatus.CANCELLED,
        ) is True
        free = _persisted(other.run_id, tid, user_id, RunStatus.QUEUED)
        cleanup["runs"].append(free.run_id)
        assert comps.run_store.create_if_thread_free(free) is None

    def test_execution_lease_guard_and_holder_release(
        self, comps, user_id, cleanup,
    ):
        """执行租约（execution_token）独立于业务状态占用线程：terminal
        （如被另一实例取消）后租约仍在 → 守卫不放行；持有者 CAS 释放后
        才放行；非持有者令牌不能释放。"""
        tid, rid = new_thread_id(), new_run_id()
        cleanup["threads"].append(tid)
        cleanup["runs"].append(rid)
        comps.run_store.create(_persisted(
            rid, tid, user_id, RunStatus.RUNNING,
            execution_token="lease-a"))
        # nonterminal + 租约：占用
        busy = comps.run_store.create_if_thread_free(_persisted(
            new_run_id(), tid, user_id, RunStatus.QUEUED))
        assert busy is not None and busy.run_id == rid
        # 非持有者令牌：不释放、无副作用
        assert comps.run_store.release_execution_lease(rid, "not-holder") is False
        assert comps.run_store.get(rid).execution_token == "lease-a"
        # 业务状态落 terminal（如跨实例取消）：租约仍在 → 守卫继续不放行
        assert comps.run_store.transition(
            rid, expected_status=RunStatus.RUNNING,
            target_status=RunStatus.CANCELLED,
        ) is True
        busy2 = comps.run_store.create_if_thread_free(_persisted(
            new_run_id(), tid, user_id, RunStatus.QUEUED))
        assert busy2 is not None and busy2.run_id == rid
        # 持有者 CAS 释放后放行
        assert comps.run_store.release_execution_lease(rid, "lease-a") is True
        assert comps.run_store.get(rid).execution_token is None
        free = _persisted(new_run_id(), tid, user_id, RunStatus.QUEUED)
        cleanup["runs"].append(free.run_id)
        assert comps.run_store.create_if_thread_free(free) is None

    def test_acquire_resume_atomic_writes_lease(self, comps, user_id, cleanup):
        """resume 准入单事务原子：waiting→running + 清 pending interaction
        + 取得新生命周期租约；离开 waiting 后再次准入失败且不改写。"""
        tid, rid = new_thread_id(), new_run_id()
        cleanup["threads"].append(tid)
        cleanup["runs"].append(rid)
        interaction = _interaction(rid, tid)
        comps.run_store.create(_persisted(
            rid, tid, user_id, RunStatus.WAITING_FOR_USER,
            interaction=interaction))
        assert comps.run_store.acquire_resume(
            rid, execution_token="lease-r") is True
        row = comps.run_store.get(rid)
        assert row.status is RunStatus.RUNNING
        assert row.interaction is None
        assert row.execution_token == "lease-r"
        # 已离开 waiting：重复准入失败，租约不被改写
        assert comps.run_store.acquire_resume(
            rid, execution_token="lease-x") is False
        assert comps.run_store.get(rid).execution_token == "lease-r"

    def test_transition_optimistic_and_terminal_guard(
        self, comps, user_id, cleanup,
    ):
        tid, rid = new_thread_id(), new_run_id()
        cleanup["threads"].append(tid)
        cleanup["runs"].append(rid)
        comps.run_store.create(_persisted(rid, tid, user_id, RunStatus.QUEUED))
        # 合法：queued→running
        assert comps.run_store.transition(
            rid, expected_status=RunStatus.QUEUED,
            target_status=RunStatus.RUNNING,
        ) is True
        # 冲突：expected 不匹配 → False
        assert comps.run_store.transition(
            rid, expected_status=RunStatus.QUEUED,
            target_status=RunStatus.RUNNING,
        ) is False
        # 合法：running→completed
        assert comps.run_store.transition(
            rid, expected_status=RunStatus.RUNNING,
            target_status=RunStatus.COMPLETED,
        ) is True
        # terminal 不可改写
        assert comps.run_store.transition(
            rid, expected_status=RunStatus.COMPLETED,
            target_status=RunStatus.RUNNING,
        ) is False
        assert comps.run_store.get(rid).status is RunStatus.COMPLETED

    def test_transition_carries_interaction_atomically(
        self, comps, user_id, cleanup,
    ):
        tid, rid = new_thread_id(), new_run_id()
        cleanup["threads"].append(tid)
        cleanup["runs"].append(rid)
        interaction = _interaction(rid, tid)
        comps.run_store.create(_persisted(
            rid, tid, user_id, RunStatus.RUNNING))
        assert comps.run_store.transition(
            rid, expected_status=RunStatus.RUNNING,
            target_status=RunStatus.WAITING_FOR_USER,
            pending_interaction=interaction,
        ) is True
        loaded = comps.run_store.get(rid)
        assert loaded.status is RunStatus.WAITING_FOR_USER
        assert loaded.interaction.interaction_id == interaction.interaction_id
        # resume 准入：waiting→running + 原子清除 pending interaction
        assert comps.run_store.transition(
            rid, expected_status=RunStatus.WAITING_FOR_USER,
            target_status=RunStatus.RUNNING,
            pending_interaction=None,
        ) is True
        assert comps.run_store.get(rid).interaction is None

    def test_find_nonterminal_and_latest(self, comps, user_id, cleanup):
        tid, rid = new_thread_id(), new_run_id()
        cleanup["threads"].append(tid)
        cleanup["runs"].append(rid)
        assert comps.run_store.find_nonterminal_by_thread(tid) is None
        assert comps.run_store.latest_by_thread(tid) is None
        comps.run_store.create(_persisted(rid, tid, user_id, RunStatus.RUNNING))
        assert comps.run_store.find_nonterminal_by_thread(tid).run_id == rid
        assert comps.run_store.latest_by_thread(tid).run_id == rid
        assert comps.run_store.transition(
            rid, expected_status=RunStatus.RUNNING,
            target_status=RunStatus.FAILED,
            error_code="TOOL_ERROR", error_message="测试失败",
        ) is True
        assert comps.run_store.find_nonterminal_by_thread(tid) is None
        failed = comps.run_store.latest_by_thread(tid)
        assert failed.error_code == "TOOL_ERROR"
        assert failed.error_message == "测试失败"

    def test_find_by_interaction_and_injection_payload(
        self, comps, user_id, cleanup,
    ):
        tid, rid = new_thread_id(), new_run_id()
        cleanup["threads"].append(tid)
        cleanup["runs"].append(rid)
        interaction = _interaction(rid, tid)
        comps.run_store.create(_persisted(
            rid, tid, user_id, RunStatus.WAITING_FOR_USER,
            interaction=interaction,
        ))
        found = comps.run_store.find_by_interaction(
            interaction.interaction_id)
        assert found is not None and found.run_id == rid
        # 注入 payload 按普通字符串参数化处理：不命中、不报错、无副作用
        payload = "' OR '1'='1' --"
        assert comps.run_store.find_by_interaction(payload) is None
        assert comps.run_store.get(rid) is not None  # 行未被触碰

    def test_fail_orphaned_executing_policy(self, comps, user_id, cleanup):
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        rid_q, rid_r = new_run_id(), new_run_id()
        rid_w, rid_c = new_run_id(), new_run_id()
        for rid, status in ((rid_q, RunStatus.QUEUED),
                            (rid_r, RunStatus.RUNNING),
                            (rid_w, RunStatus.WAITING_FOR_USER),
                            (rid_c, RunStatus.COMPLETED)):
            cleanup["runs"].append(rid)
            comps.run_store.create(_persisted(rid, tid, user_id, status))
        affected = comps.run_store.fail_orphaned_executing(
            error_code="TOOL_ERROR",
            error_message="Run 因进程重启中断，已按安全策略落终态",
        )
        assert sorted(affected) == sorted([rid_q, rid_r])
        assert comps.run_store.get(rid_q).status is RunStatus.CANCELLED
        assert comps.run_store.get(rid_r).status is RunStatus.FAILED
        assert comps.run_store.get(rid_r).error_code == "TOOL_ERROR"
        # waiting（合法停放）与 terminal 不触碰
        assert (comps.run_store.get(rid_w).status
                is RunStatus.WAITING_FOR_USER)
        assert (comps.run_store.get(rid_c).status is RunStatus.COMPLETED)
        assert comps.run_store.get(rid_c).error_code is None

    def test_busy_row_selection_deterministic_on_equal_created_at(
        self, comps, user_id, cleanup,
    ):
        """同 Thread 多占用行 created_at 相同（微秒时钟平局，合法持久状态：
        running+租约 与 崩溃于 terminal 转换前的 completed+残留租约 共存）
        时的选择语义：**nonterminal 行优先**（真正阻塞 Thread 的 Run，即使
        其 run_id 字典序更大）；同类平局按 ``created_at, run_id`` 确定性取
        最前，不随存储返回顺序漂移。"""
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        same_ts = "2026-01-02T03:04:05.678900+00:00"
        rid_a, rid_b = new_run_id(), new_run_id()
        cleanup["runs"].extend([rid_a, rid_b])
        # 字典序方向固定为不利方向：completed+残留租约行拿更小的 run_id，
        # 任何"无优先级、仅按 run_id 确定性"的回退实现都会选中它。
        rid_run, rid_done = (
            (rid_a, rid_b) if rid_a > rid_b else (rid_b, rid_a))
        for rid, status, token in (
            (rid_run, RunStatus.RUNNING, "tie-running-token"),
            (rid_done, RunStatus.COMPLETED, "tie-terminal-token"),
        ):
            comps.run_store.create(PersistedRun(
                run_id=rid, thread_id=tid, user_id=user_id, status=status,
                created_at=same_ts, updated_at=same_ts,
                execution_token=token,
            ))
        # 多次守卫查询：busy 行一致且为 nonterminal 优先选择
        for _ in range(2):
            busy = comps.run_store.create_if_thread_free(_persisted(
                new_run_id(), tid, user_id, RunStatus.QUEUED))
            assert busy is not None
            assert busy.run_id == rid_run
        # busy 时拟建 Run 不落库（守卫拦截在 INSERT 之前）
        probe = new_run_id()
        busy = comps.run_store.create_if_thread_free(
            _persisted(probe, tid, user_id, RunStatus.QUEUED))
        assert busy.run_id == rid_run
        assert comps.run_store.get(probe) is None
        # 只剩 terminal+残留租约时仍报告该行（优先因子不掩盖占用事实）
        tid3 = new_thread_id()
        cleanup["threads"].append(tid3)
        rid_only = new_run_id()
        cleanup["runs"].append(rid_only)
        comps.run_store.create(PersistedRun(
            run_id=rid_only, thread_id=tid3, user_id=user_id,
            status=RunStatus.COMPLETED, created_at=same_ts,
            updated_at=same_ts, execution_token="only-terminal-token",
        ))
        busy = comps.run_store.create_if_thread_free(_persisted(
            new_run_id(), tid3, user_id, RunStatus.QUEUED))
        assert busy is not None
        assert busy.run_id == rid_only
        # 同类（双 nonterminal）平局：run_id 确定性 tiebreaker
        tid2 = new_thread_id()
        cleanup["threads"].append(tid2)
        rid_c, rid_d = new_run_id(), new_run_id()
        cleanup["runs"].extend([rid_c, rid_d])
        for rid in (rid_c, rid_d):
            comps.run_store.create(PersistedRun(
                run_id=rid, thread_id=tid2, user_id=user_id,
                status=RunStatus.RUNNING, created_at=same_ts,
                updated_at=same_ts, execution_token="tie-pair-token",
            ))
        expected = min(rid_c, rid_d)
        busy = comps.run_store.create_if_thread_free(_persisted(
            new_run_id(), tid2, user_id, RunStatus.QUEUED))
        assert busy is not None
        assert busy.run_id == expected

    def test_clear_thread_targeted(self, comps, user_id, cleanup):
        tid, other_tid = new_thread_id(), new_thread_id()
        cleanup["threads"].extend([tid, other_tid])
        rid_a, rid_b = new_run_id(), new_run_id()
        cleanup["runs"].extend([rid_a, rid_b])
        comps.run_store.create(_persisted(rid_a, tid, user_id,
                                          RunStatus.COMPLETED))
        comps.run_store.create(_persisted(rid_b, other_tid, user_id,
                                          RunStatus.COMPLETED))
        comps.run_store.clear_thread(tid)
        assert comps.run_store.get(rid_a) is None
        assert comps.run_store.get(rid_b) is not None


def _interaction(run_id, tid, prompt="请确认行程", options=("确认", "取消")):
    from Agent.runtime import InteractionRequest
    return InteractionRequest.create(
        run_id=run_id, thread_id=tid, type="clarification",
        prompt=prompt, options=list(options),
    )


class TestMySqlPersistentHarnessRebuild:
    """执行一次 Run → 关闭组件 → 重建组件 → 经真实 Harness 路径读回。"""

    def test_run_lifecycle_rebuild_readback(self, user_id, cleanup):
        from Agent.bootstrap.composition import build_canonical_persistent_composition

        env = _composition_env()

        # ── 进程 A：组合根装配（fail-closed）→ 执行 Run 至完成 ──
        comp_a = build_canonical_persistent_composition(
            env,
            model=FakeModel([
                ModelResponse(content="重建前的回答", done=True, token_usage=5),
            ]),
            executor=ToolExecutor([], default_timeout_seconds=10),
            identity_provider=_StubIdentity(),
        )
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        try:
            comp_a.deps.thread_repo.create(
                ThreadMetadata(thread_id=tid, user_id=user_id))
            harness_a = comp_a.deps.harness

            async def drive():
                handle = await harness_a.start_run(StartRunCommand(
                    thread_id=tid, user_input="你好", actor_user_id=user_id))
                return handle, await _wait_terminal(harness_a, handle.run_id)

            handle, snapshot = _run(drive())
            cleanup["runs"].append(handle.run_id)
            assert snapshot.status is RunStatus.COMPLETED
        finally:
            _run(comp_a.aclose())

        # ── 进程 B：全新组合（新连接池、新 Harness 实例）→ 经 Harness 读回 ──
        comp_b = build_canonical_persistent_composition(
            env,
            model=FakeModel([ModelResponse(content="好的。", done=True)]),  # 重建路径不消费脚本
            executor=ToolExecutor([], default_timeout_seconds=10),
            identity_provider=_StubIdentity(),
        )
        try:
            harness_b = comp_b.deps.harness
            rebuilt = _run(harness_b.get_run(handle.run_id))
            assert rebuilt.status is RunStatus.COMPLETED
            assert rebuilt.thread_id == tid
            # Runtime Event replay（Run 内单调 event_id，游标续传）
            events = _run(harness_b.stream_run(handle.run_id))
            assert [e.event_id for e in events] == list(
                range(1, len(events) + 1))
            assert events[-1].type is EventType.DONE
            # Recovery 经 Harness 路径读回
            recovered = _run(harness_b.recover_thread(tid, user_id))
            assert recovered.latest_run_id == handle.run_id
            assert recovered.recovery_state is not None
            assert recovered.recovery_state.run_coordination["run_id"] == (
                handle.run_id)
            # Full Transcript 无损（user + assistant）
            messages = comp_b.deps.transcript_repo.list_messages(tid)
            assert [m.role.value for m in messages] == ["user", "assistant"]
            assert messages[0].content == "你好"
            assert messages[-1].content == "重建前的回答"
        finally:
            _run(comp_b.aclose())


def _shared_harness(
    comps, script=None, *, model=None, executor=None, checkpointer=None,
) -> PersistentHeritageHarness:
    """两个 Harness 实例共享同一组持久化 owner 的装配（镜像生产组合根）。

    ``checkpointer``（B07-C23）：执行现场站点同属跨实例共享的持久化面，
    跨实例 resume 必须注入同一实例；不给时退化为实例级内存现场。
    """
    exec_final = executor or ToolExecutor([], default_timeout_seconds=10)
    deps = HarnessDependencies(
        limits=for_testing(),
        event_store=comps.event_store,
        tool_catalog=catalog_for_executor(exec_final),
        context_assembler=default_context_assembler(
            transcript_resolver=default_transcript_resolver(
                thread_repo=comps.thread_store,
                transcript_repo=comps.transcript_store,
            )
        ),
        checkpoint_provider=comps.checkpoint_provider,
    )
    return PersistentHeritageHarness(
        deps=deps,
        run_store=comps.run_store,
        thread_repo=comps.thread_store,
        transcript_repo=comps.transcript_store,
        recovery_store=comps.recovery_store,
        model=model or FakeModel(script or [ModelResponse(content="好的。", done=True)]),
        executor=exec_final,
        checkpointer=checkpointer,
    )


class TestMySqlCrossInstance:
    """两个 Harness 实例共享同一组持久化 owner（无共享内存锁）。"""

    def test_thread_busy_and_cross_instance_resume(
        self, comps, user_id, cleanup,
    ):
        """同 Thread 单 Run 守卫跨实例 + 最小 resume 跨实例执行。

        执行现场（checkpoint 站点）与持久化 owner 同属跨实例共享面：
        两个实例注入同一 checkpointer，resume 才具备执行现场；各自持有
        独立现场时按 fail-closed 落 ``CHECKPOINT_FAILURE``。

        驱动边界（B07-C23）：整段场景必须在同一事件循环内——执行 task 与
        创建它的 loop 同寿命，分步 ``asyncio.run`` 会让 resume 的后台执行
        随旧 loop 关闭被取消。
        """
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        comps.thread_store.create(
            ThreadMetadata(thread_id=tid, user_id=user_id))
        from Agent.core.contracts import ErrorCode
        checkpointer = InMemorySaver()
        h1 = _shared_harness(comps, [
            ModelResponse(request_interaction=True,
                          interaction_prompt="请确认",
                          interaction_options=["确认"], token_usage=3),
        ], checkpointer=checkpointer)
        h2 = _shared_harness(comps, [
            ModelResponse(content="跨实例已确认", done=True, token_usage=2),
        ], checkpointer=checkpointer)

        async def scenario():
            handle = await h1.start_run(StartRunCommand(
                thread_id=tid, user_input="帮我规划", actor_user_id=user_id))
            snapshot = await _wait_status(
                h1, handle.run_id, RunStatus.WAITING_FOR_USER)
            assert snapshot.interaction is not None
            # h2 启动同 Thread 新 Run → THREAD_BUSY（守卫在 runs 表，非内存）
            with pytest.raises(Exception) as exc:  # noqa: PT011 — 精确断言在下方
                await h2.start_run(StartRunCommand(
                    thread_id=tid, user_input="再来一次", actor_user_id=user_id))
            assert exc.value.error.code is ErrorCode.THREAD_BUSY
            # h2 跨实例 resume 同一 interaction（只依赖持久化 Run 行 + 共享现场）
            await h2.resume_interaction(ResumeInteractionCommand(
                interaction_id=snapshot.interaction.interaction_id,
                answer="确认", actor_user_id=user_id,
                run_id=handle.run_id))
            return handle, snapshot, await _wait_terminal(h2, handle.run_id)

        handle, snapshot, final = _run(scenario())
        cleanup["runs"].append(handle.run_id)
        assert final.status is RunStatus.COMPLETED
        row = comps.run_store.get(handle.run_id)
        assert row.status is RunStatus.COMPLETED
        assert row.interaction is None

    def test_fail_orphaned_via_harness_path(self, comps, user_id, cleanup):
        """重启恢复策略经 Harness 公开方法：queued/running 落安全终态。"""
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        comps.thread_store.create(
            ThreadMetadata(thread_id=tid, user_id=user_id))
        rid_q, rid_r = new_run_id(), new_run_id()
        rid_w = new_run_id()
        for rid, status in ((rid_q, RunStatus.QUEUED),
                            (rid_r, RunStatus.RUNNING),
                            (rid_w, RunStatus.WAITING_FOR_USER)):
            cleanup["runs"].append(rid)
            comps.run_store.create(_persisted(rid, tid, user_id, status))
        harness = _shared_harness(comps, [ModelResponse(content="好的。", done=True)])
        affected = harness.fail_orphaned_executing_runs()
        assert sorted(affected) == sorted([rid_q, rid_r])
        assert comps.run_store.get(rid_q).status is RunStatus.CANCELLED
        assert comps.run_store.get(rid_r).status is RunStatus.FAILED
        assert "未静默" in comps.run_store.get(rid_r).error_message
        # waiting 停放不触碰
        assert (comps.run_store.get(rid_w).status
                is RunStatus.WAITING_FOR_USER)


class TestMySqlMigrationChain:
    """v3 ``runs`` 表 + v4 ``execution_token`` 列在真实授权库上的 schema 与
    幂等（只读 information_schema；迁移经组合根/SchemaMigrator 显式应用）。"""

    def test_runs_table_columns_present(self, comps):
        with comps.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() "
                    "AND TABLE_NAME = 'runs' ORDER BY COLUMN_NAME"
                )
                columns = {row[0] for row in cur.fetchall()}
        assert {"run_id", "thread_id", "user_id", "status", "created_at",
                "updated_at", "pending_interaction", "error_code",
                "error_message", "execution_token"} <= columns

    def test_apply_pending_idempotent_covers_full_chain(self, comps):
        from Agent.infrastructure.persistence.schema import MIGRATIONS

        assert SchemaMigrator(comps.pool).apply_pending() == []
        # 授权库迁移账目精确核验：与代码迁移全集一致，无伪造、无缺漏
        applied = SchemaMigrator(comps.pool).applied_versions()
        assert applied == [v for v, _ in MIGRATIONS]


class TestMySqlReadinessProbeIntegration:
    """MySqlReadinessProbe 真实授权库语义（B07-C3）：persistent 组合根注入、
    健康态如实反映迁移账本、连接池关闭后自兜底降级 not_ready。"""

    def test_probe_healthy_on_authorized_database(self, comps):
        from Agent.infrastructure.persistence import MySqlReadinessProbe
        from Agent.infrastructure.persistence.schema import MIGRATIONS

        outcome = MySqlReadinessProbe(comps.pool).check()
        assert outcome.name == "mysql_persistence"
        assert outcome.healthy is True
        # 授权库迁移账本完整：detail 如实反映账本规模（条数）
        assert str(len(MIGRATIONS)) in outcome.detail

    def test_persistent_composition_injects_probe(self):
        from Agent.bootstrap.composition import build_canonical_persistent_composition
        from Agent.infrastructure.persistence import MySqlReadinessProbe

        comp = build_canonical_persistent_composition(
            _composition_env(),
            model=FakeModel([ModelResponse(content="好的。", done=True)]),
            executor=ToolExecutor([], default_timeout_seconds=10),
            identity_provider=_StubIdentity(),
        )
        try:
            probes = comp.deps.readiness_probes
            assert isinstance(probes, tuple) and len(probes) == 1
            assert isinstance(probes[0], MySqlReadinessProbe)
            assert probes[0].name == "mysql_persistence"
            assert probes[0].check().healthy is True
        finally:
            _run(comp.aclose())

    def test_probe_not_ready_after_pool_close(self):
        from Agent.infrastructure.persistence import (  # noqa: E402
            MySqlReadinessProbe,
        )

        components = build_persistence_components(load_persistence_config())
        try:
            assert MySqlReadinessProbe(
                components.pool).check().healthy is True
        finally:
            components.close()
        # 连接池关闭后：探针必须如实 not_ready（自兜底，不向调用方抛异常）
        outcome = MySqlReadinessProbe(components.pool).check()
        assert outcome.healthy is False
        assert outcome.detail == "mysql: 连接或查询失败"


class TestMySqlCrossInstanceExecutingCancel:
    """跨实例执行中取消（真实 MySQL owner）：B 取消 → A 的执行循环必须
    在取消检查点从持久化 owner 感知并停止，不得继续投影成功语义。

    如实边界：真实长模型/工具调用无法被强制中断，只能在既有 await 检查点
    后停止；已执行工作的 TOOL_CALL/TOOL_RESULT 为事实审计，保留。"""

    def test_cancel_while_model_executing(self, comps, user_id, cleanup):
        """模型返回窗口：B 取消后 A 不消费成功响应、不投影 DONE、不写
        assistant Transcript、Run 两端都只能读到 CANCELLED。"""
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        comps.thread_store.create(
            ThreadMetadata(thread_id=tid, user_id=user_id))
        gate_model = GatedModel(ModelResponse(
            content="迟到的成功回答", done=True, token_usage=1))
        h_a = _shared_harness(comps, model=gate_model)
        h_b = _shared_harness(comps)

        async def drive():
            handle = await h_a.start_run(StartRunCommand(
                thread_id=tid, user_input="开始", actor_user_id=user_id))
            await gate_model.entered.wait()  # A 的循环已阻塞在 model.step
            # 执行中守卫：另一实例启动同 Thread 新 Run → THREAD_BUSY
            with pytest.raises(Exception) as exc:  # noqa: PT011
                await h_b.start_run(StartRunCommand(
                    thread_id=tid, user_input="并发", actor_user_id=user_id))
            assert exc.value.error.code is ErrorCode.THREAD_BUSY
            # B 跨实例取消（非本地分支：直接持久化推进 current→CANCELLED）
            snapshot = await h_b.cancel_run(handle.run_id, user_id)
            assert snapshot.status is RunStatus.CANCELLED
            assert comps.run_store.get(
                handle.run_id).status is RunStatus.CANCELLED
            # 放行模型正常返回 done=True：A 必须在检查点感知取消
            gate_model.gate.set()
            task = h_a._tasks[handle.run_id]
            await asyncio.wait_for(task, 5)
            return handle

        handle = _run(drive())
        cleanup["runs"].append(handle.run_id)
        assert gate_model.consumed is True  # 响应已返回但成功语义被拦截
        assert h_a._tasks.get(handle.run_id) is None  # 本地句柄已清理
        # A 最终也只能读取到 CANCELLED
        assert _run(h_a.get_run(handle.run_id)).status is RunStatus.CANCELLED
        # 不写 assistant 成功 Transcript（只有启动时的 user 消息）
        messages = comps.transcript_store.list_messages(tid)
        assert [m.role.value for m in messages] == ["user"]
        # 事件：无 DONE/成功完成语义；ERROR(run_cancelled) 为取消确认审计
        events = _run(h_b.stream_run(handle.run_id))
        types = [e.type for e in events]
        assert EventType.DONE not in types
        assert EventType.CONTENT_DELTA not in types
        assert types[-1] is EventType.ERROR
        assert events[-1].payload["code"] == ErrorCode.RUN_CANCELLED.value

    def test_cancel_while_tool_executing(self, comps, user_id, cleanup):
        """工具 await 返回窗口：B 取消后 A 在工具返回检查点感知——后续
        model 步骤不再执行，成功语义不投影。"""
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        comps.thread_store.create(
            ThreadMetadata(thread_id=tid, user_id=user_id))
        tool_gate = asyncio.Event()
        tool_entered = asyncio.Event()

        async def gated_tool(**kwargs):
            tool_entered.set()
            await tool_gate.wait()
            return "工具结果"

        model_a = FakeModel([
            ModelResponse(tool_calls=[tool_call("c1", "slow_tool")],
                          token_usage=1),
            ModelResponse(content="迟到的成功回答", done=True, token_usage=1),
        ])
        h_a = _shared_harness(
            comps, model=model_a,
            executor=ToolExecutor(
                [make_tool("slow_tool", gated_tool, timeout_seconds=10)],
                default_timeout_seconds=10,
            ),
        )
        h_b = _shared_harness(comps)

        async def drive():
            handle = await h_a.start_run(StartRunCommand(
                thread_id=tid, user_input="开始", actor_user_id=user_id))
            await tool_entered.wait()  # 工具已在 await 边界挂起
            snapshot = await h_b.cancel_run(handle.run_id, user_id)
            assert snapshot.status is RunStatus.CANCELLED
            tool_gate.set()  # 放行工具返回：A 必须在工具返回后感知取消
            task = h_a._tasks[handle.run_id]
            await asyncio.wait_for(task, 5)
            return handle

        handle = _run(drive())
        cleanup["runs"].append(handle.run_id)
        # 后续 model 步骤未执行（成功响应未被消费）
        assert model_a.steps_taken == 1
        assert _run(h_a.get_run(handle.run_id)).status is RunStatus.CANCELLED
        assert [m.role.value for m in
                comps.transcript_store.list_messages(tid)] == ["user"]
        # 已执行工作的事实审计保留（TOOL_CALL/TOOL_RESULT），但无成功语义；
        # 事件序列在此窗口精确为：调用 → 结果 → 取消审计。
        events = _run(h_b.stream_run(handle.run_id))
        assert [e.type for e in events] == [
            EventType.TOOL_CALL, EventType.TOOL_RESULT, EventType.ERROR]
        assert events[-1].payload["code"] == ErrorCode.RUN_CANCELLED.value


class TestMySqlExecutionLeaseGuard:
    """跨实例取消后的守卫保持（真实 MySQL 执行租约）：B 取消只落业务状态
    CANCELLED，**不释放执行占用**——A 的执行 task 收敛（持有者 CAS 释放
    租约）前，同 Thread 新 ``start_run`` 稳定 ``THREAD_BUSY``；A 在既有取消
    检查点停止、task 真正结束并完成本地清理后，Thread 才放行新 Run。

    分别覆盖模型返回窗口与工具 await 返回窗口。"""

    def test_cancel_keeps_lease_until_task_converges_model_window(
        self, comps, user_id, cleanup,
    ):
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        comps.thread_store.create(
            ThreadMetadata(thread_id=tid, user_id=user_id))
        gate_model = GatedModel(ModelResponse(
            content="迟到的成功回答", done=True, token_usage=1))
        h_a = _shared_harness(comps, model=gate_model)
        h_b = _shared_harness(comps)

        async def drive():
            handle = await h_a.start_run(StartRunCommand(
                thread_id=tid, user_input="开始", actor_user_id=user_id))
            await gate_model.entered.wait()  # A 已阻塞在 model.step
            # B 取消：Run 行落 CANCELLED，执行租约必须仍在（A 未收敛）
            snapshot = await h_b.cancel_run(handle.run_id, user_id)
            assert snapshot.status is RunStatus.CANCELLED
            cancelled_row = comps.run_store.get(handle.run_id)
            assert cancelled_row.status is RunStatus.CANCELLED
            assert cancelled_row.execution_token is not None
            # 守卫保持：B 立即启动同 Thread 新 Run → THREAD_BUSY（指向 A）
            with pytest.raises(Exception) as exc:  # noqa: PT011
                await h_b.start_run(StartRunCommand(
                    thread_id=tid, user_input="并发", actor_user_id=user_id))
            assert exc.value.error.code is ErrorCode.THREAD_BUSY
            assert (exc.value.error.details or {}).get(
                "active_run_id") == handle.run_id
            # 放行 A：在取消检查点收敛并经持有者 CAS 释放租约
            gate_model.gate.set()
            task = h_a._tasks[handle.run_id]
            await asyncio.wait_for(task, 5)
            converged = comps.run_store.get(handle.run_id)
            assert converged.status is RunStatus.CANCELLED
            assert converged.execution_token is None
            return handle

        handle = _run(drive())
        cleanup["runs"].append(handle.run_id)
        # 取消语义不回归：无成功 Transcript、无 DONE、ERROR(run_cancelled) 尾
        assert [m.role.value for m in
                comps.transcript_store.list_messages(tid)] == ["user"]
        events = _run(h_b.stream_run(handle.run_id))
        types = [e.type for e in events]
        assert EventType.DONE not in types
        assert types[-1] is EventType.ERROR
        assert events[-1].payload["code"] == ErrorCode.RUN_CANCELLED.value

        # A 收敛放行：同 Thread 新 Run 启动并完成；旧 A 收尾不影响新 Run
        h_c = _shared_harness(comps, [
            ModelResponse(content="新回答", done=True, token_usage=1)])

        async def drive_next():
            handle2 = await h_c.start_run(StartRunCommand(
                thread_id=tid, user_input="再来一次", actor_user_id=user_id))
            return handle2, await _wait_terminal(h_c, handle2.run_id)

        handle2, final = _run(drive_next())
        cleanup["runs"].append(handle2.run_id)
        assert final.status is RunStatus.COMPLETED
        messages = comps.transcript_store.list_messages(tid)
        assert [m.role.value for m in messages] == ["user", "user", "assistant"]
        assert messages[-1].run_id == handle2.run_id
        # 新 Run 终态且 task 收敛后租约释放；旧 Run 行保持 CANCELLED 不改写
        assert comps.run_store.get(handle2.run_id).execution_token is None
        assert comps.run_store.get(handle.run_id).status is RunStatus.CANCELLED

    def test_cancel_keeps_lease_until_task_converges_tool_window(
        self, comps, user_id, cleanup,
    ):
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        comps.thread_store.create(
            ThreadMetadata(thread_id=tid, user_id=user_id))
        tool_gate = asyncio.Event()
        tool_entered = asyncio.Event()

        async def gated_tool(**kwargs):
            tool_entered.set()
            await tool_gate.wait()
            return "工具结果"

        model_a = FakeModel([
            ModelResponse(tool_calls=[tool_call("c1", "slow_tool")],
                          token_usage=1),
            ModelResponse(content="迟到的成功回答", done=True, token_usage=1),
        ])
        h_a = _shared_harness(
            comps, model=model_a,
            executor=ToolExecutor(
                [make_tool("slow_tool", gated_tool, timeout_seconds=10)],
                default_timeout_seconds=10,
            ),
        )
        h_b = _shared_harness(comps)

        async def drive():
            handle = await h_a.start_run(StartRunCommand(
                thread_id=tid, user_input="开始", actor_user_id=user_id))
            await tool_entered.wait()  # 工具已在 await 边界挂起
            snapshot = await h_b.cancel_run(handle.run_id, user_id)
            assert snapshot.status is RunStatus.CANCELLED
            assert comps.run_store.get(
                handle.run_id).execution_token is not None
            with pytest.raises(Exception) as exc:  # noqa: PT011
                await h_b.start_run(StartRunCommand(
                    thread_id=tid, user_input="并发", actor_user_id=user_id))
            assert exc.value.error.code is ErrorCode.THREAD_BUSY
            assert (exc.value.error.details or {}).get(
                "active_run_id") == handle.run_id
            tool_gate.set()  # 放行工具返回：A 在工具返回检查点感知取消
            task = h_a._tasks[handle.run_id]
            await asyncio.wait_for(task, 5)
            converged = comps.run_store.get(handle.run_id)
            assert converged.status is RunStatus.CANCELLED
            assert converged.execution_token is None
            return handle

        handle = _run(drive())
        cleanup["runs"].append(handle.run_id)
        assert model_a.steps_taken == 1  # 后续 model 步骤未执行
        assert [m.role.value for m in
                comps.transcript_store.list_messages(tid)] == ["user"]
        events = _run(h_b.stream_run(handle.run_id))
        assert [e.type for e in events] == [
            EventType.TOOL_CALL, EventType.TOOL_RESULT, EventType.ERROR]
        assert events[-1].payload["code"] == ErrorCode.RUN_CANCELLED.value

        # 放行新 Run
        h_c = _shared_harness(comps, [
            ModelResponse(content="工具窗口后的新回答", done=True,
                          token_usage=1)])

        async def drive_next():
            handle2 = await h_c.start_run(StartRunCommand(
                thread_id=tid, user_input="再来一次", actor_user_id=user_id))
            return handle2, await _wait_terminal(h_c, handle2.run_id)

        handle2, final = _run(drive_next())
        cleanup["runs"].append(handle2.run_id)
        assert final.status is RunStatus.COMPLETED
        assert comps.run_store.get(handle2.run_id).execution_token is None


class TestMySqlOrphanLeaseRecovery:
    """孤儿执行租约回收（真实 MySQL）：进程崩溃后残留租约不自动消失——
    不显式回收时同 Thread 新 Run 稳定 ``THREAD_BUSY``；显式
    ``fail_orphaned_executing_runs`` 在启动/恢复窗口由部署方调用后：
    queued/running 落安全终态并清租约（不静默标完成、不自动续跑），
    terminal 残留租约清扫（状态不改写），waiting 合法停放不误伤。"""

    def test_orphan_lease_recovery_explicit_only(self, comps, user_id,
                                                 cleanup):
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        comps.thread_store.create(
            ThreadMetadata(thread_id=tid, user_id=user_id))
        # 模拟进程崩溃：running + 租约（原执行者已消失、无活动 task）
        rid_run = new_run_id()
        cleanup["runs"].append(rid_run)
        comps.run_store.create(_persisted(
            rid_run, tid, user_id, RunStatus.RUNNING,
            execution_token="orphan-executing-lease"))
        # 模拟崩溃于 terminal 转换与租约释放之间：completed + 残留租约
        rid_done = new_run_id()
        cleanup["runs"].append(rid_done)
        comps.run_store.create(_persisted(
            rid_done, tid, user_id, RunStatus.COMPLETED,
            execution_token="orphan-terminal-lease"))

        harness = _shared_harness(comps, [ModelResponse(content="好的。", done=True)])
        # 非显式回收：守卫由租约保持，新 Run 稳定 THREAD_BUSY 且行不变
        with pytest.raises(Exception) as exc:  # noqa: PT011
            _run(harness.start_run(StartRunCommand(
                thread_id=tid, user_input="过早", actor_user_id=user_id)))
        assert exc.value.error.code is ErrorCode.THREAD_BUSY
        assert (exc.value.error.details or {}).get("active_run_id") == rid_run
        assert comps.run_store.get(
            rid_run).execution_token == "orphan-executing-lease"
        assert comps.run_store.get(
            rid_done).execution_token == "orphan-terminal-lease"

        # 显式回收：running 落安全终态 FAILED 并清租约；terminal 只清租约
        affected = harness.fail_orphaned_executing_runs()
        assert rid_run in affected
        assert rid_done not in affected
        failed_row = comps.run_store.get(rid_run)
        assert failed_row.status is RunStatus.FAILED
        assert failed_row.execution_token is None
        assert "未静默" in failed_row.error_message
        done_row = comps.run_store.get(rid_done)
        assert done_row.status is RunStatus.COMPLETED  # 不自动改写状态
        assert done_row.execution_token is None

        # 回收后同 Thread 可启动新 Run（不再被孤儿租约占用）
        async def drive_next():
            handle = await harness.start_run(StartRunCommand(
                thread_id=tid, user_input="恢复后", actor_user_id=user_id))
            return handle, await _wait_terminal(harness, handle.run_id)

        handle, final = _run(drive_next())
        cleanup["runs"].append(handle.run_id)
        assert final.status is RunStatus.COMPLETED
        assert comps.run_store.get(handle.run_id).execution_token is None

    def test_orphan_recovery_leaves_waiting_parked(self, comps, user_id,
                                                   cleanup):
        """waiting（合法停放，可经 resume 恢复）不被回收误伤，且仍以
        nonterminal 状态占用线程。"""
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        comps.thread_store.create(
            ThreadMetadata(thread_id=tid, user_id=user_id))
        rid_wait = new_run_id()
        cleanup["runs"].append(rid_wait)
        interaction = _interaction(rid_wait, tid)
        comps.run_store.create(_persisted(
            rid_wait, tid, user_id, RunStatus.WAITING_FOR_USER,
            interaction=interaction))
        harness = _shared_harness(comps, [ModelResponse(content="好的。", done=True)])
        harness.fail_orphaned_executing_runs()
        row = comps.run_store.get(rid_wait)
        assert row.status is RunStatus.WAITING_FOR_USER
        assert row.interaction is not None
        # waiting 停放仍占用线程（THREAD_BUSY 指向 waiting 行）
        with pytest.raises(Exception) as exc:  # noqa: PT011
            _run(harness.start_run(StartRunCommand(
                thread_id=tid, user_input="占用中", actor_user_id=user_id)))
        assert exc.value.error.code is ErrorCode.THREAD_BUSY
        assert (exc.value.error.details or {}).get("active_run_id") == rid_wait


class _ThreadGateModel:
    """跨线程可控模型：step 自旋等待 threading.Event 放行（并发竞争测试
    用：胜者创建 Run 后在 model.step 内持行，直到主线程放行）。"""

    def __init__(self, release: threading.Event) -> None:
        self._release = release

    async def step(self, request) -> ModelResponse:
        while not self._release.is_set():
            await asyncio.sleep(0.01)
        return ModelResponse(content="好的。", done=True, token_usage=1)


class TestMySqlConcurrentStartRunGuard:
    """双连接池/组合根并发竞争同一 Thread 的 start_run（真实 MySQL 守卫）：

    - barrier 保证两个 start_run 真正重叠进入竞争窗口（不依赖 sleep 排
      序；主线程的有界轮询只用于等待败者报告，不参与竞争排序）；
    - 只能成功创建一个 nonterminal Run，败者稳定得到 THREAD_BUSY（不泄漏
      1213 死锁异常）；竞争窗口内同 Thread 恰一行持有执行租约；
    - 并发双 INSERT 触发 InnoDB 死锁检测（1213）时由 store 有界重试收敛，
      败者同样得到 THREAD_BUSY（不把死锁异常泄漏给调用方）；
    - 胜者到达终态且执行 task 收敛后租约全部释放，同 Thread 立即启动
      下一 Run 成功。
    """

    def test_concurrent_start_run_single_winner(self, comps, user_id,
                                                cleanup):
        from Agent.bootstrap.composition import build_canonical_persistent_composition

        env = _composition_env()
        rounds = 3
        for round_no in range(rounds):
            tid = new_thread_id()
            cleanup["threads"].append(tid)
            comps.thread_store.create(
                ThreadMetadata(thread_id=tid, user_id=user_id))
            release = threading.Event()
            shared_model = _ThreadGateModel(release)
            comp_a = build_canonical_persistent_composition(
                env, model=shared_model,
                executor=ToolExecutor([], default_timeout_seconds=10),
                identity_provider=_StubIdentity(),
            )
            comp_b = build_canonical_persistent_composition(
                env, model=shared_model,
                executor=ToolExecutor([], default_timeout_seconds=10),
                identity_provider=_StubIdentity(),
            )
            barrier = threading.Barrier(2)
            results: dict[str, dict] = {}

            def worker(key: str, harness: PersistentHeritageHarness):
                try:
                    barrier.wait(10)  # 两实例同时进入竞争窗口
                except threading.BrokenBarrierError:
                    results[key] = {"outcome": "error",
                                    "error": "barrier broken"}
                    return

                async def scenario():
                    handle = await harness.start_run(StartRunCommand(
                        thread_id=tid, user_input=f"r{round_no}-{key}",
                        actor_user_id=user_id))
                    # 只有创建成功的实例走到这里：在本事件循环内等终态
                    final = await _wait_terminal(
                        harness, handle.run_id, timeout=10)
                    return {"outcome": "ok", "run_id": handle.run_id,
                            "status": final.status}

                try:
                    results[key] = asyncio.run(scenario())
                except HarnessRuntimeError as exc:
                    results[key] = {
                        "outcome": "busy",
                        "code": exc.error.code,
                        "active_run_id": (exc.error.details or {}).get(
                            "active_run_id"),
                    }
                except Exception as exc:  # noqa: BLE001 — 显式报告不吞错
                    results[key] = {"outcome": "error", "error": repr(exc)}

            t_a = threading.Thread(target=worker,
                                   args=("a", comp_a.deps.harness))
            t_b = threading.Thread(target=worker,
                                   args=("b", comp_b.deps.harness))
            try:
                t_a.start()
                t_b.start()
                # 胜者阻塞在 model.step 等 release，先报告的一定是败者
                deadline = time.monotonic() + 10
                while len(results) < 1 and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert len(results) == 1, f"竞争窗口先行结果异常: {results}"
                loser = next(iter(results.values()))
                assert loser["outcome"] == "busy", f"败者结果异常: {loser}"
                assert loser["code"] is ErrorCode.THREAD_BUSY
                # 竞争窗口内：同 Thread 恰好一个 nonterminal Run（胜者行）
                busy_row = comps.run_store.find_nonterminal_by_thread(tid)
                assert busy_row is not None
                assert busy_row.run_id == loser["active_run_id"]
                # 执行租约竞争窗口：同 Thread 恰一行持有租约（并发创建只
                # 可能有一行胜出，租约随 create_if_thread_free 同事务只
                # 写入一次）
                with comps.pool.connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT COUNT(*) FROM runs "
                            "WHERE thread_id = %s "
                            "AND execution_token IS NOT NULL", (tid,))
                        assert cur.fetchone()[0] == 1
                release.set()  # 放行胜者模型正常完成
                t_a.join(15)
                t_b.join(15)
                assert len(results) == 2, f"竞争结果缺失: {results}"
                winner = (results["a"] if results["a"]["outcome"] == "ok"
                          else results["b"])
                assert results["a"]["outcome"] != results["b"]["outcome"]
                assert winner["status"] is RunStatus.COMPLETED
                cleanup["runs"].append(winner["run_id"])
                # 终态且执行 task 收敛后：同 Thread 租约全部释放
                with comps.pool.connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT COUNT(*) FROM runs "
                            "WHERE thread_id = %s "
                            "AND execution_token IS NOT NULL", (tid,))
                        assert cur.fetchone()[0] == 0
                # 守卫与租约双双放行：同 Thread 立即启动下一 Run 成功
                followup = _shared_harness(comps)

                async def drive_followup():
                    fh = await followup.start_run(StartRunCommand(
                        thread_id=tid, user_input=f"r{round_no}-followup",
                        actor_user_id=user_id))
                    return fh, await _wait_terminal(
                        followup, fh.run_id, timeout=10)

                followup_handle, followup_final = _run(drive_followup())
                assert followup_final.status is RunStatus.COMPLETED
                cleanup["runs"].append(followup_handle.run_id)
            finally:
                release.set()
                t_a.join(5)
                t_b.join(5)
                _run(comp_a.aclose())
                _run(comp_b.aclose())
            # 本轮终态后同 Thread 无 nonterminal Run 残留
            assert comps.run_store.find_nonterminal_by_thread(tid) is None


class TestMySqlHarnessTouch:
    """B07-C3.1：Run 活动经真实 MySQL 接线 touch threads.updated_at
    （历史列表"最近活动"排序的数据基础）。"""

    def test_completed_run_touches_thread_updated_at(
        self, comps, user_id, cleanup,
    ):
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        comps.thread_store.create(
            ThreadMetadata(thread_id=tid, user_id=user_id))
        # seed 后回拨固定过去值：严格递增断言不依赖时钟分辨率竞态
        comps.thread_store.update(
            comps.thread_store.get(tid).model_copy(update={
                "updated_at": utc_now() - timedelta(seconds=1),
            }),
        )
        before = comps.thread_store.get(tid).updated_at
        harness = _shared_harness(comps, [
            ModelResponse(content="回答", done=True, token_usage=2),
        ])

        async def drive():
            handle = await harness.start_run(StartRunCommand(
                thread_id=tid, user_input="你好", actor_user_id=user_id))
            return handle, await _wait_terminal(harness, handle.run_id)

        handle, snapshot = _run(drive())
        assert snapshot.status is RunStatus.COMPLETED
        cleanup["runs"].append(handle.run_id)
        after = comps.thread_store.get(tid).updated_at
        assert after > before
        # 排序生效：该 Thread 出现在 owner 历史列表首页
        page, next_cursor = comps.thread_store.list_page(user_id, limit=10)
        assert [m.thread_id for m in page][0] == tid
        assert next_cursor is None
