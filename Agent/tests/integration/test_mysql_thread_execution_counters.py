# -*- coding: utf-8 -*-
""" 跨 Thread 计数 MySQL 集成（真实事务语义）。

前置门：``AGENT_DB_ENV_FILE`` 指向测试库 env（库名须为
``heritage_agent_v1``）；缺环境变量时整体 skip，默认回归门不依赖 MySQL。

锁定：
1. ``thread_execution_counters`` 建表随迁移生效；
2. ``transition(counters=...)`` 与状态推进**同一事务**（转换失败计数不落）；
3. 累加语义（多次结算叠加）与 ``thread_counters`` 读回一致；
4. ``clear_thread_counters_in`` 在同一事务内删除并返回行数。

安全边界：只用随机前缀的 thread/run 标识，结束定向 DELETE 本测试数据；
绝不 TRUNCATE/DROP/ALTER schema，不触碰业务库。
"""

from __future__ import annotations

import uuid

import pytest

from Agent.core.contracts import RunStatus, new_run_id, new_thread_id
from Agent.infrastructure.persistence import (
    PersistenceComponents,
    build_persistence_components,
    load_persistence_config,
)
from Agent.runtime.execution.run_lifecycle import PersistedRun, ThreadCounters
from Agent.threads.models import ThreadMetadata

pytestmark = [pytest.mark.skipif(
    not __import__("os").environ.get("AGENT_DB_ENV_FILE"),
    reason="需要 AGENT_DB_ENV_FILE 指向测试库 env（opt-in 集成门）")]


@pytest.fixture(scope="module")
def comps() -> PersistenceComponents:
    components = build_persistence_components(load_persistence_config())
    assert components.pool.database == "heritage_agent_v1"
    with components.pool.transaction() as cur:
        cur.execute("SELECT DATABASE()")
        row = cur.fetchone()
        assert row is not None and row[0] == "heritage_agent_v1"
        # 计数表必须随迁移存在
        cur.execute("SHOW TABLES LIKE 'thread_execution_counters'")
        assert cur.fetchone() is not None
    yield components
    components.close()


@pytest.fixture
def thread(comps):
    thread_id = new_thread_id()
    user = f"ituser-{uuid.uuid4().hex[:10]}"
    # 走 owner 仓储（列默认值/状态机由 owner 负责，测试不手写 schema 细节）
    comps.thread_store.create(ThreadMetadata(thread_id=thread_id, user_id=user))
    yield thread_id, user
    with comps.pool.transaction() as cur:
        cur.execute("DELETE FROM thread_execution_counters WHERE thread_id = %s",
                    (thread_id,))
        cur.execute("DELETE FROM runtime_events WHERE thread_id = %s", (thread_id,))
        cur.execute("DELETE FROM recovery_checkpoints WHERE thread_id = %s", (thread_id,))
        cur.execute("DELETE FROM runs WHERE thread_id = %s", (thread_id,))
        cur.execute("DELETE FROM threads WHERE thread_id = %s", (thread_id,))


def _run(thread_id, user, *, status=RunStatus.RUNNING):
    now = "2026-01-01T00:00:00+00:00"
    return PersistedRun(run_id=new_run_id(), thread_id=thread_id, user_id=user,
                        status=status, created_at=now, updated_at=now)


class TestThreadCounterTransactions:
    def test_counters_accumulate_across_runs(self, comps, thread):
        thread_id, user = thread
        store = comps.run_store
        for steps in (3, 2):
            run = _run(thread_id, user)
            store.create(run)
            assert store.transition(
                run.run_id, expected_status=RunStatus.RUNNING,
                target_status=RunStatus.COMPLETED,
                counters=ThreadCounters(model_steps=steps, tool_rounds=1,
                                        interaction_rounds=1, question_count=1))
        counters = store.thread_counters(thread_id)
        assert counters is not None
        assert counters.model_steps == 5  # 3 + 2 累加
        assert counters.tool_rounds == 2
        assert counters.interaction_rounds == 2
        assert counters.question_count == 2

    def test_failed_transition_does_not_settle_counters(self, comps, thread):
        """状态转换失败（预期状态不符）→ 计数不落（同事务）。"""
        thread_id, user = thread
        store = comps.run_store
        run = _run(thread_id, user)
        store.create(run)
        # 预期 COMPLETED 但实际 RUNNING → 转换不生效
        assert store.transition(
            run.run_id, expected_status=RunStatus.COMPLETED,
            target_status=RunStatus.FAILED,
            counters=ThreadCounters(model_steps=9)) is False
        assert store.thread_counters(thread_id) is None  # 无行 = 未结算

    def test_clear_in_transaction_returns_rows(self, comps, thread):
        thread_id, user = thread
        store = comps.run_store
        run = _run(thread_id, user)
        store.create(run)
        store.transition(run.run_id, expected_status=RunStatus.RUNNING,
                         target_status=RunStatus.COMPLETED,
                         counters=ThreadCounters(model_steps=1))
        with comps.pool.transaction() as cur:
            deleted = store.clear_thread_counters_in(cur, thread_id)
        assert deleted == 1
        assert store.thread_counters(thread_id) is None

    def test_unknown_run_counter_settlement_does_not_write(self, comps):
        """Run 行不存在：转换本身不命中（False），计数不落（不静默写空 Thread）。"""
        store = comps.run_store
        assert store.transition(
            "run-does-not-exist", expected_status=RunStatus.RUNNING,
            target_status=RunStatus.COMPLETED,
            counters=ThreadCounters(model_steps=1)) is False
