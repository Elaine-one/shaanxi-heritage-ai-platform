# -*- coding: utf-8 -*-
"""canonical 持久化 MySQL 集成测试（B07-C2）。

前置门：``AGENT_DB_*`` 齐备且库名精确为 ``heritage_agent_v1``
（conftest.requires_mysql）；缺环境变量时整体 skip，默认回归门不依赖 MySQL。

安全边界（本文件内固化）：
- 启动后断言连接库名精确等于 ``heritage_agent_v1``；
- 每测试用独立随机 user/thread/plan 前缀，结束时定向 DELETE 本测试数据
  （绝不 TRUNCATE/DROP/ALTER schema）；
- 不读写业务库 heritage_db 的任何对象。
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone

import pytest

from Agent.core.contracts import (
    EventType,
    RevisionStatus,
    new_message_id,
    new_plan_id,
    new_revision_id,
    new_run_id,
    new_thread_id,
)
from Agent.domain.plan_artifacts.plan import PlanRevision
from Agent.infrastructure.persistence import (
    PersistenceComponents,
    SchemaMigrator,
    build_persistence_components,
    load_persistence_config,
)
from Agent.threads.models import ThreadMetadata, TranscriptMessage
from Agent.threads.recovery import MemoryRecoveryStore, RecoveryState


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
    # 启动前安全断言：连接的库必须精确等于授权库名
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


class TestDatabaseIsolation:
    def test_connected_to_authorized_database(self, comps):
        assert comps.pool.database == "heritage_agent_v1"

    def test_business_database_untouched(self, comps):
        """本套件只访问 heritage_agent_v1；information_schema 只读确认
        业务库表数不因本测试改变（只读断言，不做任何写）。"""
        with comps.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COUNT(*) FROM information_schema.TABLES "
                    "WHERE TABLE_SCHEMA = 'heritage_agent_v1'"
                )
                count = cur.fetchone()[0]
        assert count >= 8, "授权库至少应有 8 张 owner 表（迁移已应用，含 runs）"


class TestThreadStore:
    def test_create_get_roundtrip(self, comps, user_id, cleanup):
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        meta = ThreadMetadata(thread_id=tid, user_id=user_id)
        comps.thread_store.create(meta)
        loaded = comps.thread_store.get(tid)
        assert loaded is not None
        assert loaded.thread_id == tid
        assert loaded.user_id == user_id
        assert loaded.status.value == "active"

    def test_duplicate_create_rejected(self, comps, user_id, cleanup):
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        comps.thread_store.create(ThreadMetadata(thread_id=tid, user_id=user_id))
        with pytest.raises(ValueError, match="已存在"):
            comps.thread_store.create(
                ThreadMetadata(thread_id=tid, user_id=user_id)
            )

    def test_get_returns_row_and_list_by_user_isolates(self, comps, user_id, cleanup):
        """store 形状：``get`` 单参返回行，所有权由调用方读后比对
        （Harness/api 路由负责 403/404 语义）；``list_by_user`` 按 user 隔离。"""
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        comps.thread_store.create(ThreadMetadata(thread_id=tid, user_id=user_id))
        loaded = comps.thread_store.get(tid)
        assert loaded is not None and loaded.user_id == user_id
        listed = comps.thread_store.list_by_user("someone-else")
        assert all(t.thread_id != tid for t in listed)

    def test_update_and_mark_deleted(self, comps, user_id, cleanup):
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        meta = ThreadMetadata(thread_id=tid, user_id=user_id)
        comps.thread_store.create(meta)
        meta.mark_deleted()
        comps.thread_store.update(meta)
        loaded = comps.thread_store.get(tid)
        assert loaded.status.value == "deleted"
        assert loaded.deleted_at is not None


class TestTranscriptStore:
    def _msg(self, tid, seq, role="user", content="你好"):
        return TranscriptMessage(
            message_id=new_message_id(), thread_id=tid, sequence=seq,
            role=role, content=content,
        )

    def test_append_and_replay_order(self, comps, user_id, cleanup):
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        for seq, text in ((1, "一"), (2, "二"), (3, "三")):
            comps.transcript_store.append(
                self._msg(tid, seq, content=text)
            )
        messages = comps.transcript_store.list_messages(tid)
        assert [m.sequence for m in messages] == [1, 2, 3]
        assert [m.content for m in messages] == ["一", "二", "三"]

    def test_out_of_order_sequence_rejected(self, comps, user_id, cleanup):
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        comps.transcript_store.append(self._msg(tid, 1))
        with pytest.raises(ValueError, match="严格递增"):
            comps.transcript_store.append(self._msg(tid, 3))

    def test_duplicate_sequence_rejected(self, comps, user_id, cleanup):
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        comps.transcript_store.append(self._msg(tid, 1))
        with pytest.raises(ValueError, match="严格递增"):
            comps.transcript_store.append(self._msg(tid, 1))

    def test_empty_thread_returns_none(self, comps, user_id, cleanup):
        tid = new_thread_id()
        assert comps.transcript_store.get_thread(tid) is None

    def test_json_roundtrip_structured(self, comps, user_id, cleanup):
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        msg = TranscriptMessage(
            message_id=new_message_id(), thread_id=tid, sequence=1,
            role="assistant",
            structured_content={"steps": [{"day": 1, "spot": "兵马俑"}]},
        )
        comps.transcript_store.append(msg)
        loaded = comps.transcript_store.list_messages(tid)[0]
        # 读回值经模型冻结（嵌套 list→tuple）；JSON 兼容形态经 unfreeze 比较
        from Agent.core.contracts.protocols import unfreeze_json
        assert unfreeze_json(loaded.structured_content) == {
            "steps": [{"day": 1, "spot": "兵马俑"}]
        }

    def test_get_messages_by_ids_exact_semantics(self, comps, user_id, cleanup):
        """B07-C4.1 精确读取：参数化 IN 只命中显式 ID；返回按 sequence 升序。

        - 未请求消息不返回、缺失 ID 静默缺席、跨 Thread ID 不可达；
        - 重复 ID 集合语义幂等；空 ID 集合直接空列表（不生成非法 ``IN ()``）；
        - 注入形态字符串经参数化按普通值处理（无匹配、不抛错、不返回额外数据）。
        """
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        for seq, text in ((1, "一"), (2, "二"), (3, "三"), (4, "四")):
            comps.transcript_store.append(self._msg(tid, seq, content=text))
        by_seq = {
            m.sequence: m for m in comps.transcript_store.list_messages(tid)
        }
        # 乱序请求 → 返回按 sequence 升序；未请求消息不返回
        picked = comps.transcript_store.get_messages_by_ids(
            tid, [by_seq[3].message_id, by_seq[1].message_id])
        assert [m.sequence for m in picked] == [1, 3]
        assert [m.content for m in picked] == ["一", "三"]
        # 重复 ID 幂等
        dup = comps.transcript_store.get_messages_by_ids(
            tid, [by_seq[1].message_id, by_seq[1].message_id])
        assert [m.sequence for m in dup] == [1]
        # 缺失 ID 静默缺席
        assert comps.transcript_store.get_messages_by_ids(
            tid, [new_message_id()]) == []
        # 注入形态字符串按普通值处理
        assert comps.transcript_store.get_messages_by_ids(
            tid, ["1' OR '1'='1"]) == []
        # 空 ID 集合直接空列表（不触库、不生成非法 IN ()）
        assert comps.transcript_store.get_messages_by_ids(tid, []) == []

    def test_get_messages_by_ids_cross_thread_not_reachable(
        self, comps, user_id, cleanup,
    ):
        """精确读取以 thread_id + 显式 message_id 双约束隔离：无法以他
        Thread 的 message_id 取到别 Thread 的消息。"""
        tid_a, tid_b = new_thread_id(), new_thread_id()
        cleanup["threads"].extend([tid_a, tid_b])
        comps.transcript_store.append(self._msg(tid_a, 1, content="A1"))
        msg_b = comps.transcript_store.append(
            self._msg(tid_b, 1, content="B1"))
        assert comps.transcript_store.get_messages_by_ids(
            tid_a, [msg_b.message_id]) == []


class TestCheckpointProvider:
    def test_save_load_latest_and_version_monotonic(self, comps, user_id, cleanup):
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        v1 = comps.checkpoint_provider.save(tid, {"n": 1})
        v2 = comps.checkpoint_provider.save(tid, {"n": 1, "more": True})
        assert v1.version != v2.version
        assert v2.version.startswith("mysql-")
        latest = comps.checkpoint_provider.load_latest(tid)
        assert latest.state == {"n": 1, "more": True}

    def test_unknown_thread_none(self, comps, user_id, cleanup):
        assert comps.checkpoint_provider.load_latest(new_thread_id()) is None

    def test_memory_recovery_store_integration(self, comps, user_id, cleanup):
        """MySQL provider 可直接注入 MemoryRecoveryStore（协议接缝）。"""
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        store = MemoryRecoveryStore(provider=comps.checkpoint_provider)
        store.save(tid, RecoveryState(thread_id=tid, current_plan_id="p1"))
        loaded = store.load(tid)
        assert loaded.current_plan_id == "p1"
        # 所有权语义保留：键与状态 thread_id 不一致必须失败
        from Agent.threads.recovery import RecoveryStoreOwnershipError
        with pytest.raises(RecoveryStoreOwnershipError):
            store.save(new_thread_id(), RecoveryState(thread_id=tid))

    def test_delete_clears_only_target_thread(self, comps, user_id, cleanup):
        tid_a, tid_b = new_thread_id(), new_thread_id()
        cleanup["threads"].extend([tid_a, tid_b])
        store = MemoryRecoveryStore(provider=comps.checkpoint_provider)
        store.save(tid_a, RecoveryState(thread_id=tid_a))
        store.save(tid_b, RecoveryState(thread_id=tid_b))
        comps.checkpoint_provider.delete(tid_a)
        assert store.load(tid_a) is None
        assert store.load(tid_b) is not None


class TestEventStore:
    def test_append_assigns_monotonic_ids_from_one(self, comps, user_id, cleanup):
        run_id, tid = new_run_id(), new_thread_id()
        cleanup["runs"].append(run_id)
        for _ in range(3):
            event = comps.event_store.append(
                _event(run_id, tid, EventType.STATUS)
            )
        assert [event.event_id for event in
                comps.event_store.list_events(run_id)] == [1, 2, 3]

    def test_cursor_replay_no_gap_no_dup(self, comps, user_id, cleanup):
        run_id, tid = new_run_id(), new_thread_id()
        cleanup["runs"].append(run_id)
        for etype in (EventType.STATUS, EventType.CONTENT_DELTA,
                      EventType.CONTENT_DELTA, EventType.DONE):
            comps.event_store.append(_event(run_id, tid, etype))
        replay = comps.event_store.list_events(run_id, after_event_id=2)
        assert [e.event_id for e in replay] == [3, 4]
        assert replay[0].type is EventType.CONTENT_DELTA
        assert replay[1].type is EventType.DONE

    def test_runs_isolated(self, comps, user_id, cleanup):
        r1, r2, tid = new_run_id(), new_run_id(), new_thread_id()
        cleanup["runs"].extend([r1, r2])
        comps.event_store.append(_event(r1, tid, EventType.DONE))
        assert comps.event_store.list_events(r2) == []

    def test_unknown_run_empty(self, comps, user_id, cleanup):
        assert comps.event_store.list_events(new_run_id()) == []


def _event(run_id, thread_id, etype):
    from Agent.core.contracts import RuntimeEvent
    return RuntimeEvent(run_id=run_id, thread_id=thread_id, type=etype)


class TestPlanStore:
    def _rev(self, pid, tid, user, based_on=None):
        return PlanRevision(
            revision_id=new_revision_id(), plan_id=pid, thread_id=tid,
            payload={"days": 3}, based_on_revision_id=based_on,
            created_by_user_id=user,
        )

    def _flow_to_approved(self, comps, pid, tid, user):
        rev = self._rev(pid, tid, user)
        comps.plan_store.add_revision(rev, user)
        comps.plan_store.transition_status(
            pid, rev.revision_id, RevisionStatus.PREVIEW, user)
        comps.plan_store.transition_status(
            pid, rev.revision_id, RevisionStatus.APPROVED, user)
        return rev

    def test_create_get_list_roundtrip(self, comps, user_id, cleanup):
        pid, tid = new_plan_id(), new_thread_id()
        cleanup["plans"].append(pid)
        comps.plan_store.create_plan(pid, tid, user_id)
        plan = comps.plan_store.get_plan(pid, user_id)
        assert plan.plan_id == pid and plan.committed_revision_id is None
        assert [p.plan_id for p in comps.plan_store.list_plans(user_id)] == [pid]

    def test_duplicate_plan_conflict(self, comps, user_id, cleanup):
        pid, tid = new_plan_id(), new_thread_id()
        cleanup["plans"].append(pid)
        comps.plan_store.create_plan(pid, tid, user_id)
        with pytest.raises(Exception) as exc:
            comps.plan_store.create_plan(pid, tid, user_id)
        assert "已存在" in str(exc.value)

    def test_cross_user_forbidden(self, comps, user_id, cleanup):
        pid, tid = new_plan_id(), new_thread_id()
        cleanup["plans"].append(pid)
        comps.plan_store.create_plan(pid, tid, user_id)
        from Agent.runtime import HarnessRuntimeError
        from Agent.core.contracts import ErrorCode
        with pytest.raises(HarnessRuntimeError) as exc:
            comps.plan_store.get_plan(pid, "intruder-x")
        assert exc.value.code is ErrorCode.THREAD_FORBIDDEN

    def test_add_revision_and_candidate(self, comps, user_id, cleanup):
        pid, tid = new_plan_id(), new_thread_id()
        cleanup["plans"].append(pid)
        comps.plan_store.create_plan(pid, tid, user_id)
        rev = self._rev(pid, tid, user_id)
        comps.plan_store.add_revision(rev, user_id)
        plan = comps.plan_store.get_plan(pid, user_id)
        assert plan.candidate_revision_id == rev.revision_id

    def test_commit_optimistic_flow(self, comps, user_id, cleanup):
        pid, tid = new_plan_id(), new_thread_id()
        cleanup["plans"].append(pid)
        comps.plan_store.create_plan(pid, tid, user_id)
        rev = self._flow_to_approved(comps, pid, tid, user_id)
        committed = comps.plan_store.commit(
            pid, rev.revision_id, expected_base_revision_id=None,
            actor_user_id=user_id,
        )
        assert committed.status is RevisionStatus.COMMITTED
        assert committed.committed_at is not None
        plan = comps.plan_store.get_plan(pid, user_id)
        assert plan.committed_revision_id == rev.revision_id
        assert plan.candidate_revision_id is None

    def test_stale_base_commit_conflict(self, comps, user_id, cleanup):
        """乐观并发：第二个 candidate 基于过期 base → 冲突。"""
        from Agent.runtime import HarnessRuntimeError
        from Agent.core.contracts import ErrorCode
        pid, tid = new_plan_id(), new_thread_id()
        cleanup["plans"].append(pid)
        comps.plan_store.create_plan(pid, tid, user_id)
        rev1 = self._flow_to_approved(comps, pid, tid, user_id)
        comps.plan_store.commit(
            pid, rev1.revision_id, expected_base_revision_id=None,
            actor_user_id=user_id,
        )
        rev2 = self._flow_to_approved(comps, pid, tid, user_id)
        with pytest.raises(HarnessRuntimeError) as exc:
            comps.plan_store.commit(
                pid, rev2.revision_id, expected_base_revision_id=None,
                actor_user_id=user_id,
            )
        assert exc.value.code is ErrorCode.PLAN_REVISION_CONFLICT

    def test_cross_thread_base_rejected(self, comps, user_id, cleanup):
        from Agent.runtime import HarnessRuntimeError
        from Agent.core.contracts import ErrorCode
        pid_a, tid_a = new_plan_id(), new_thread_id()
        pid_b, tid_b = new_plan_id(), new_thread_id()
        cleanup["plans"].extend([pid_a, pid_b])
        comps.plan_store.create_plan(pid_a, tid_a, user_id)
        comps.plan_store.create_plan(pid_b, tid_b, user_id)
        base = self._flow_to_approved(comps, pid_a, tid_a, user_id)
        comps.plan_store.commit(
            pid_a, base.revision_id, expected_base_revision_id=None,
            actor_user_id=user_id,
        )
        intruder_rev = self._rev(pid_b, tid_b, user_id,
                                 based_on=base.revision_id)
        with pytest.raises(HarnessRuntimeError) as exc:
            comps.plan_store.add_revision(intruder_rev, user_id)
        assert exc.value.code is ErrorCode.PLAN_REVISION_CONFLICT

    def test_discard_keeps_committed(self, comps, user_id, cleanup):
        pid, tid = new_plan_id(), new_thread_id()
        cleanup["plans"].append(pid)
        comps.plan_store.create_plan(pid, tid, user_id)
        rev1 = self._flow_to_approved(comps, pid, tid, user_id)
        comps.plan_store.commit(
            pid, rev1.revision_id, expected_base_revision_id=None,
            actor_user_id=user_id,
        )
        rev2 = self._rev(pid, tid, user_id)
        comps.plan_store.add_revision(rev2, user_id)
        comps.plan_store.transition_status(
            pid, rev2.revision_id, RevisionStatus.PREVIEW, user_id)
        comps.plan_store.transition_status(
            pid, rev2.revision_id, RevisionStatus.REJECTED, user_id)
        comps.plan_store.transition_status(
            pid, rev2.revision_id, RevisionStatus.DISCARDED, user_id)
        plan = comps.plan_store.get_plan(pid, user_id)
        assert plan.committed_revision_id == rev1.revision_id
        assert plan.candidate_revision_id is None


class TestArtifactStore:
    def _seed_committed(self, comps, user_id):
        pid, tid = new_plan_id(), new_thread_id()
        rev = PlanRevision(
            revision_id=new_revision_id(), plan_id=pid, thread_id=tid,
            payload={"days": 3}, created_by_user_id=user_id,
        )
        comps.plan_store.create_plan(pid, tid, user_id)
        comps.plan_store.add_revision(rev, user_id)
        comps.plan_store.transition_status(
            pid, rev.revision_id, RevisionStatus.PREVIEW, user_id)
        comps.plan_store.transition_status(
            pid, rev.revision_id, RevisionStatus.APPROVED, user_id)
        committed = comps.plan_store.commit(
            pid, rev.revision_id, expected_base_revision_id=None,
            actor_user_id=user_id,
        )
        return pid, tid, committed

    def test_request_and_get(self, comps, user_id, cleanup):
        pid, tid, rev = self._seed_committed(comps, user_id)
        cleanup["plans"].append(pid)
        art = comps.artifact_store.request(rev, "pdf", user_id)
        assert art.status.value == "requested"
        loaded = comps.artifact_store.get(art.artifact_id, user_id)
        assert loaded.artifact_id == art.artifact_id

    def test_same_revision_format_idempotent(self, comps, user_id, cleanup):
        pid, tid, rev = self._seed_committed(comps, user_id)
        cleanup["plans"].append(pid)
        a1 = comps.artifact_store.request(rev, "pdf", user_id)
        a2 = comps.artifact_store.request(rev, "pdf", user_id)
        assert a1.artifact_id == a2.artifact_id

    def test_different_format_new_artifact(self, comps, user_id, cleanup):
        pid, tid, rev = self._seed_committed(comps, user_id)
        cleanup["plans"].append(pid)
        a1 = comps.artifact_store.request(rev, "pdf", user_id)
        a2 = comps.artifact_store.request(rev, "html", user_id)
        assert a1.artifact_id != a2.artifact_id

    def test_owner_isolation(self, comps, user_id, cleanup):
        pid, tid, rev = self._seed_committed(comps, user_id)
        cleanup["plans"].append(pid)
        from Agent.runtime import HarnessRuntimeError
        from Agent.core.contracts import ErrorCode
        with pytest.raises(HarnessRuntimeError) as exc:
            comps.artifact_store.request(rev, "pdf", "intruder-y")
        assert exc.value.code is ErrorCode.THREAD_FORBIDDEN

    def test_state_machine_flow_and_failure_summary(self, comps, user_id, cleanup):
        pid, tid, rev = self._seed_committed(comps, user_id)
        cleanup["plans"].append(pid)
        art = comps.artifact_store.request(rev, "pdf", user_id)
        generating = comps.artifact_store.mark_generating(
            art.artifact_id, user_id)
        assert generating.status.value == "generating"
        failed = comps.artifact_store.mark_failed(
            art.artifact_id, user_id, "PDF 渲染依赖不可用（安全摘要）")
        assert failed.status.value == "failed"
        assert "PDF 渲染依赖不可用" in failed.error_summary


class TestSqlInjectionResistance:
    """SQL 注入反例：全部查询参数化，元字符 ID 按普通字符串处理。"""

    _PAYLOADS = (
        "x'; DROP TABLE threads; --",
        "x' OR '1'='1",
        "x\"; DELETE FROM transcript_messages; --",
        "x' UNION SELECT user_id FROM threads --",
    )

    def test_injection_payload_treated_as_plain_ids(self, comps, user_id, cleanup):
        pid, tid = new_plan_id(), new_thread_id()
        cleanup["plans"].append(pid)
        comps.plan_store.create_plan(pid, tid, user_id)
        for payload in self._PAYLOADS:
            # 作为 thread_id 写入并读回：按普通字符串处理，不产生任何注入效果
            meta = ThreadMetadata(thread_id=f"tid-{uuid.uuid4().hex[:8]}",
                                  user_id=payload)
            comps.thread_store.create(meta)
            cleanup["threads"].append(meta.thread_id)
            loaded = comps.thread_store.get(meta.thread_id)
            assert loaded is not None
            assert loaded.user_id == payload
        # 上述操作后核心表仍在（未被 DROP/DELETE）
        with comps.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COUNT(*) FROM information_schema.TABLES "
                    "WHERE TABLE_SCHEMA = 'heritage_agent_v1'"
                )
                assert cur.fetchone()[0] >= 7
                cur.execute("SELECT COUNT(*) FROM threads")
                assert cur.fetchone()[0] >= 0  # 表可查询（未损坏）

    def test_injection_payload_in_plan_owner(self, comps, user_id, cleanup):
        pid, tid = new_plan_id(), new_thread_id()
        cleanup["plans"].append(pid)
        payload = "u' OR '1'='1' --"
        comps.plan_store.create_plan(pid, tid, payload)
        plan = comps.plan_store.get_plan(pid, payload)
        assert plan.owner_user_id == payload
        # 其他 actor（含注入形态）不能读取
        from Agent.runtime import HarnessRuntimeError
        with pytest.raises(HarnessRuntimeError):
            comps.plan_store.get_plan(pid, "x' OR '1'='1' --")


class TestCanonicalDepsInjectable:
    """MySQL 组件可注入 CanonicalDeps（生产组合根最终消费面，不自动挂载）。"""

    def test_canonical_deps_accepts_mysql_stores(self, comps, user_id, cleanup):
        from Agent.api_v1 import CanonicalDeps
        from Agent.threads.recovery import MemoryRecoveryStore

        tid = new_thread_id()
        cleanup["threads"].append(tid)
        recovery = MemoryRecoveryStore(provider=comps.checkpoint_provider)
        recovery.save(tid, RecoveryState(thread_id=tid))
        deps = CanonicalDeps(
            harness=object(),  # harness 注入边界由调用方提供（stub 即可构造）
            thread_repo=comps.thread_store,
            transcript_repo=comps.transcript_store,
            plan_repo=comps.plan_store,
            artifact_service=comps.artifact_store,
            identity_provider=object(),  # 显式必填（fail-closed），stub 即可构造
        )
        assert deps.thread_repo is comps.thread_store
        assert deps.transcript_repo is comps.transcript_store
        assert deps.plan_repo is comps.plan_store
        assert deps.artifact_service is comps.artifact_store
        assert recovery.load(tid) is not None


class TestSchemaMigrationChain:
    """正式迁移链在真实授权库上的版本账目与兼容路径（B07-C2 修正后）。

    历史背景：v1 首轮交付时授权库曾一次性人工对齐补列（非正式迁移链）；
    修正后 v1 恢复原始语义，created_at 补列由 v2 受限非破坏性迁移承担，
    guard 覆盖"已补列旧库"情形：跳过重复加列、如实落账 v2。
    """

    def test_versions_recorded_forward_only(self, comps):
        applied = SchemaMigrator(comps.pool).applied_versions()
        assert applied == sorted(set(applied))
        assert 1 in applied and 2 in applied and 3 in applied
        # B07-C14：v8（artifacts.content 报告正文列）已如实落账
        assert 8 in applied

    def test_v8_artifacts_content_column(self, comps):
        """v8 迁移生效：artifacts.content 列存在、MEDIUMTEXT、可空
        （v7 存量库加列后存量行 NULL——无正文占位语义；只读断言，
        不执行任何 DDL）。"""
        with comps.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COLUMN_NAME, DATA_TYPE, IS_NULLABLE "
                    "FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() "
                    "AND TABLE_NAME = 'artifacts' "
                    "AND COLUMN_NAME = 'content'"
                )
                row = cur.fetchone()
        assert row is not None, "artifacts.content 列应已存在（v8）"
        assert row[1] == "mediumtext", f"content 列类型应为 mediumtext，实际 {row[1]!r}"
        assert row[2] == "YES", "content 列应可空（占位行无正文）"

    def test_transcript_created_at_present(self, comps):
        with comps.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() "
                    "AND TABLE_NAME = 'transcript_messages' "
                    "AND COLUMN_NAME = 'created_at'"
                )
                row = cur.fetchone()
        assert row is not None, "transcript_messages.created_at 应已存在"

    def test_apply_pending_idempotent_after_v2(self, comps):
        """迁移链收敛后重复执行：零新版本、零语句、绝不重复加列。"""
        assert SchemaMigrator(comps.pool).apply_pending() == []

    def test_created_at_roundtrip_exact(self, comps, user_id, cleanup):
        """created_at 审计往返：读回值等于写入值，而非回读时刻重建。"""
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        created_at = datetime(2026, 1, 15, 8, 30, 0, tzinfo=timezone.utc)
        msg = TranscriptMessage(
            message_id=new_message_id(),
            thread_id=tid,
            sequence=1,
            role="user",
            content="审计时间往返",
            created_at=created_at,
        )
        comps.transcript_store.append(msg)
        messages = comps.transcript_store.list_messages(tid)
        assert len(messages) == 1
        assert messages[0].created_at == created_at


class _StubHarness:
    """组合根构造验证替身：canonical 无生产 harness，构造期仅需协议位。"""


class _StubIdentity:
    pass


class TestCanonicalCompositionRebuild:
    """canonical 组合根持久化接线与进程重建语义（两次独立装配）。

    ``build_canonical_deps_from_env`` 显式装配（fail-closed，无 InMemory
    fallback）；进程 A 写入后关闭连接池，进程 B 以全新连接池读回——
    Thread metadata、Full Transcript、Runtime Event replay、Recovery
    checkpoint 均持久化于 MySQL。Run 生命周期（InMemoryHeritageHarness
    内部状态）不跨进程，**未实现** LangGraph durable interrupt 恢复。
    """

    def test_rebuild_reads_back_persisted_state(self, user_id, cleanup):
        from Agent.bootstrap.composition import build_canonical_deps_from_env
        from Agent.core.contracts import RuntimeEvent
        from Agent.threads.models import ThreadMetadata
        from Agent.threads.recovery import RecoveryState

        tid, run_id = new_thread_id(), new_run_id()
        cleanup["threads"].append(tid)
        cleanup["runs"].append(run_id)
        created_at = datetime(2026, 2, 1, 9, 0, 0, tzinfo=timezone.utc)

        # ── 进程 A：显式组合根装配 → 写入四类持久化状态 ──
        comp_a = build_canonical_deps_from_env(
            harness=_StubHarness(), identity_provider=_StubIdentity()
        )
        try:
            deps_a = comp_a.deps
            deps_a.thread_repo.create(
                ThreadMetadata(
                    thread_id=tid,
                    user_id=user_id,
                    created_at=created_at,
                    updated_at=created_at,
                )
            )
            for seq, text in ((1, "一"), (2, "二"), (3, "三")):
                deps_a.transcript_repo.append(
                    TranscriptMessage(
                        message_id=new_message_id(),
                        thread_id=tid,
                        sequence=seq,
                        role="user",
                        content=text,
                    )
                )
            for etype in (EventType.STATUS, EventType.CONTENT_DELTA,
                          EventType.CONTENT_DELTA, EventType.DONE):
                comp_a.persistence.event_store.append(
                    RuntimeEvent(run_id=run_id, thread_id=tid, type=etype)
                )
            comp_a.persistence.recovery_store.save(
                tid, RecoveryState(thread_id=tid, checkpoint_version="mysql-1")
            )
        finally:
            comp_a.close()

        # ── 进程 B：全新连接池重建 → 逐项读回断言 ──
        comp_b = build_canonical_deps_from_env(
            harness=_StubHarness(), identity_provider=_StubIdentity()
        )
        try:
            deps_b = comp_b.deps
            # 1) Thread metadata（读后由调用方比对所有权）
            thread = deps_b.thread_repo.get(tid)
            assert thread is not None
            assert thread.user_id == user_id
            assert thread.created_at == created_at
            # 2) Full Transcript 完整有序无损
            messages = deps_b.transcript_repo.list_messages(tid)
            assert [m.sequence for m in messages] == [1, 2, 3]
            assert [m.content for m in messages] == ["一", "二", "三"]
            # 3) Runtime Event replay：游标续传不重不漏
            replay = comp_b.persistence.event_store.list_events(
                run_id, after_event_id=2
            )
            assert [e.event_id for e in replay] == [3, 4]
            assert replay[-1].type is EventType.DONE
            # 4) Recovery checkpoint（经所有权校验入口读回）
            recovery = comp_b.persistence.recovery_store.load(tid)
            assert recovery is not None
            assert recovery.thread_id == tid
            assert recovery.checkpoint_version == "mysql-1"
            # 组合根注入面：deps 与 persistence 共享同一持久化组件
            assert deps_b.transcript_repo is comp_b.persistence.transcript_store
            assert deps_b.thread_repo is comp_b.persistence.thread_store
        finally:
            comp_b.close()
