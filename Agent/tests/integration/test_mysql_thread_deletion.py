""" real MySQL + SQLite Thread deletion, live run and crash boundaries."""
import asyncio
import json
import os
import sqlite3
import subprocess
import threading
import sys
import time
from uuid import uuid4

import pytest

from Agent.core.contracts import (EventType, RunStatus, RuntimeEvent, ThreadStatus,
                                  utc_now)
from Agent.infrastructure.persistence.event_store import MySqlRuntimeEventStore
from Agent.runtime.checkpointing.checkpoint import checkpoint_thread_id
from Agent.runtime.checkpointing.checkpoint_journal import SqliteToolExecutionJournal
from Agent.runtime.lifecycle.thread_deletion import ThreadDeletionResult
from Agent.tests.evaluation.c71_spend_quota import summarize_receipts
from Agent.tests.fixtures.completion_recovery_worker import harness as build_harness
from Agent.tests.integration.test_mysql_report_operations import begin, publish, state  # noqa: F401
from Agent.tests.integration.test_mysql_run_retirement import (prepare,
    wait_checkpoint_reopen)
from Agent.threads import MessageRole, ThreadMetadata, TranscriptMessage
from conftest import requires_mysql

pytestmark = [pytest.mark.integration, requires_mysql]


def _delete(state, path, *, deadline=5.0, report_store=None):
    async def scenario():
        journal = SqliteToolExecutionJournal(path)
        value = build_harness(
            state.persistence, checkpoint_db=str(path), tool_journal=journal,
            execution_archive=state.persistence.execution_archive,
            retirement_ledger=state.persistence.retirement_store,
            report_lookup=state.persistence.report_store.list_for_run,
            report_open_lookup=state.persistence.report_store.has_open_for_run,
            summary_store=state.persistence.conversation_summary_store,
            planning_store=state.persistence.planning_store,
            research_store=state.persistence.research_store,
            thread_deletion_store=state.persistence.thread_deletion_store,
            report_store=report_store or state.persistence.report_store,
            thread_deletion_deadline_seconds=deadline)
        try:
            return await value.delete_thread(state.thread_id, state.actor)
        finally:
            await value.aclose()
            await journal.aclose()

    return asyncio.run(scenario())


def _count(state, sql, params=()):
    with state.persistence.pool.transaction() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchone()[0]


def _step(state, thread_id):
    return state.persistence.thread_deletion_store.get(thread_id)


def _spawn(root, mode, env):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with (root / f"out-{mode}.log").open("wb") as out, (root / f"err-{mode}.log").open("wb") as err:
        process = subprocess.Popen(
            [sys.executable, "-m", "Agent.tests.fixtures.thread_deletion_worker",
             "--root", str(root), "--mode", mode],
            env=env, stdout=out, stderr=err, creationflags=flags)
        deadline = time.monotonic() + 25
        marker = "model-started" if mode == "active-run" else "ready"
        while not (root / marker).exists():
            if process.poll() is not None or time.monotonic() > deadline:
                break
            time.sleep(0.05)
        assert (root / marker).exists(), (root / f"err-{mode}.log").read_text(
            encoding="utf-8", errors="replace")
        if mode in {"revoke-only", "site-purge-crash", "complete-crash",
                    "owner-crash", "batch-crash", "upgrade-crash",
                    "upgrade-committed"}:
            process.kill()
            process.wait(timeout=10)
            wait_checkpoint_reopen(root)
    return process


def _resume(root, env):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with (root / "out-resume.log").open("wb") as out, (root / "err-resume.log").open("wb") as err:
        process = subprocess.run(
            [sys.executable, "-m", "Agent.tests.fixtures.thread_deletion_worker",
             "--root", str(root), "--mode", "resume"],
            env=env, stdout=out, stderr=err, creationflags=flags, timeout=60)
    assert process.returncode == 0, (root / "err-resume.log").read_text(
        encoding="utf-8", errors="replace")
    return json.loads((root / "result.json").read_text(encoding="utf-8"))


def _worker_root(state, tmp_path, path, **extra):
    root = tmp_path / "worker"
    root.mkdir(exist_ok=True)
    (root / "fixture.json").write_text(json.dumps({
        "run_id": state.run_id, "thread_id": state.thread_id, "actor": state.actor,
        "token": state.token, "checkpoint_db": str(path), **extra}), encoding="utf-8")
    return root, {**os.environ, "AGENT_E2E_DB_ENV_FILE": os.environ["AGENT_DB_ENV_FILE"]}


def _sqlite_counts(path, thread_id, run_id):
    with sqlite3.connect(str(path)) as conn:
        checkpoints = conn.execute("SELECT COUNT(*) FROM checkpoints WHERE thread_id=?",
                                   (thread_id,)).fetchone()[0]
        writes = conn.execute("SELECT COUNT(*) FROM writes WHERE thread_id=?",
                              (thread_id,)).fetchone()[0]
        tools = conn.execute("SELECT COUNT(*) FROM heritage_tool_receipts WHERE run_id=?",
                             (run_id,)).fetchone()[0]
        stages = conn.execute("SELECT COUNT(*) FROM heritage_stage_receipts WHERE run_id=?",
                              (run_id,)).fetchone()[0]
        markers = conn.execute("SELECT COUNT(*) FROM heritage_retirements WHERE run_id=?",
                               (run_id,)).fetchone()[0]
        purges = conn.execute("SELECT COUNT(*) FROM heritage_thread_purges WHERE run_id=?",
                              (run_id,)).fetchone()[0]
    return checkpoints, writes, tools, stages, markers, purges


def test_delete_completed_thread_cleans_owners_and_retains_outcomes(state, tmp_path):
    operation = publish(state, begin(state))
    path = asyncio.run(prepare(state, tmp_path))
    state.persistence.thread_store.update(_with_title(state))
    state.persistence.research_store.record(
        thread_id=state.thread_id, actor_user_id=state.actor, run_id=state.run_id,
        tool_name="heritage_search", query={"q": "皮影"}, result={"ok": True})
    state.persistence.event_store.append(RuntimeEvent(
        run_id=state.run_id, thread_id=state.thread_id, type=EventType.MODEL_USAGE,
        payload={"phase": "settled", "call_id": "fee-1", "actual_tokens": 7}))
    state.persistence.event_store.append(RuntimeEvent(
        run_id=state.run_id, thread_id=state.thread_id, type=EventType.CONTENT_DELTA,
        payload={"text": "不应保留的对话正文"}))
    other_thread = str(uuid4())
    state.persistence.thread_store.create(ThreadMetadata(
        thread_id=other_thread, user_id=state.actor))
    state.persistence.transcript_store.append(TranscriptMessage(
        message_id=f"msg-{other_thread}-u", thread_id=other_thread, sequence=1,
        role=MessageRole.USER, content="另一个会话"))
    usage_before = summarize_receipts(
        [(event.run_id, event.payload) for event in state.persistence.event_store.list_events(
            state.run_id) if event.type is EventType.MODEL_USAGE])
    from Agent.personalization import UserMemoryFact

    try:
        asyncio.run(state.persistence.user_memory.put_fact(UserMemoryFact(
            fact_id="pace", user_id=state.actor, content="节奏偏好：轻松",
            source_thread_id=state.thread_id, source_interaction_id="ix-1")))
        result = _delete(state, path)
        assert result.steps["memory_facts"] == {"retracted": 1}
        assert _count(state, "SELECT COUNT(*) FROM user_memory_facts WHERE owner_user_id=%s",
                      (state.actor,)) == 0
        assert result.phase == "completed" and result.cleanup_complete is True
        assert result.access_revoked is True

        thread = state.persistence.thread_store.get(state.thread_id)
        assert thread.status is ThreadStatus.DELETED
        assert thread.display_metadata == {} and thread.current_run_summary is None
        assert _step(state, state.thread_id).phase == "completed"
        assert _count(state, "SELECT COUNT(*) FROM runs WHERE thread_id=%s",
                      (state.thread_id,)) == 0
        assert _count(state, "SELECT COUNT(*) FROM transcript_messages WHERE thread_id=%s",
                      (state.thread_id,)) == 0
        assert _count(state, "SELECT COUNT(*) FROM conversation_summaries WHERE thread_id=%s",
                      (state.thread_id,)) == 0
        assert _count(state, "SELECT COUNT(*) FROM thread_research_records WHERE thread_id=%s",
                      (state.thread_id,)) == 0
        assert _count(state, "SELECT COUNT(*) FROM planning_drafts WHERE thread_id=%s",
                      (state.thread_id,)) == 0
        assert _count(state, "SELECT COUNT(*) FROM recovery_checkpoints WHERE thread_id=%s",
                      (state.thread_id,)) == 0
        assert _count(state, "SELECT COUNT(*) FROM execution_archive_heads WHERE thread_id=%s",
                      (state.thread_id,)) == 0
        assert _count(state, "SELECT COUNT(*) FROM execution_archive_entries e JOIN "
                      "execution_archive_heads h ON h.run_id=e.run_id "
                      "WHERE h.thread_id=%s", (state.thread_id,)) == 0
        assert _count(state, "SELECT COUNT(*) FROM run_retirements WHERE thread_id=%s",
                      (state.thread_id,)) == 0

        events = state.persistence.event_store.list_events(state.run_id)
        assert [event.type for event in events] == [EventType.MODEL_USAGE]
        assert "不应保留的对话正文" not in json.dumps([event.payload for event in events],
                                                     ensure_ascii=False)
        usage_after = summarize_receipts(
            [(event.run_id, event.payload) for event in events
             if event.type is EventType.MODEL_USAGE])
        assert usage_after == usage_before and usage_after.confirmed_tokens == 7

        # Reports are retained as user outcomes but no longer discoverable/readable
        # through the deleted Thread.
        with pytest.raises(Exception):
            state.persistence.artifact_store.get_content(
                operation["result_artifact_id"], state.actor)
        with pytest.raises(Exception):
            begin(state, "request-after-delete")
        with state.persistence.pool.transaction() as cursor:
            cursor.execute("SELECT status FROM report_operations WHERE operation_id=%s",
                           (operation["operation_id"],))
            assert cursor.fetchone()[0] == "saved"
            cursor.execute("SELECT metadata FROM artifacts WHERE artifact_id=%s",
                           (operation["result_artifact_id"],))
            metadata = json.loads(cursor.fetchone()[0])
        storage = metadata["body_storage"]
        assert storage["backend"] == "minio"
        assert state.persistence.report_objects.get(storage["key"]) == (
            b"<!doctype html><title>\xe6\x94\xbb\xe7\x95\xa5</title>")
        assert state.persistence.report_store.list_latest_reports(state.actor)[0] == []
        with pytest.raises(Exception):
            state.persistence.report_store.list_report_versions(
                state.plan.plan_id, state.actor)

        target = checkpoint_thread_id(state.run_id)
        assert _sqlite_counts(path, target, state.run_id) == (0, 0, 0, 0, 0, 1)
        other = checkpoint_thread_id("other-run")
        assert _sqlite_counts(path, other, "other-run")[0] > 0
        assert _sqlite_counts(path, other, "other-run")[2] == 1
        assert path.exists()

        assert state.persistence.thread_store.get(other_thread).status is ThreadStatus.ACTIVE
        assert len(state.persistence.transcript_store.list_messages(other_thread)) == 1
    finally:
        asyncio.run(state.persistence.user_memory.retract_thread_facts(state.actor, state.thread_id))
        with state.persistence.pool.transaction() as cursor:
            cursor.execute("DELETE FROM transcript_messages WHERE thread_id=%s", (other_thread,))
            cursor.execute("DELETE FROM thread_deletions WHERE thread_id=%s", (other_thread,))
            cursor.execute("DELETE FROM threads WHERE thread_id=%s", (other_thread,))


def _with_title(state):
    thread = state.persistence.thread_store.get(state.thread_id)
    thread.display_metadata = {"title": "私有标题"}
    thread.current_run_summary = "私有摘要"
    return thread


def test_live_model_step_is_drained_and_cannot_write_back(state, tmp_path):
    path = tmp_path / "execution.db"
    state.persistence.transcript_store.append(TranscriptMessage(
        message_id=f"msg-{state.run_id}-u2", thread_id=state.thread_id, sequence=2,
        role=MessageRole.USER, content="等待删除期间的输入", run_id=state.run_id))
    root, env = _worker_root(state, tmp_path, path, sleep_seconds=1.2)
    worker = _spawn(root, "active-run", env)
    assert (root / "model-started").exists()
    result = _delete(state, path, deadline=8.0)
    worker.wait(timeout=20)
    assert worker.returncode == 0, (root / "err-active-run.log").read_text(
        encoding="utf-8", errors="replace")
    assert result.phase == "completed" and result.cleanup_complete is True
    assert _count(state, "SELECT COUNT(*) FROM runs WHERE thread_id=%s",
                  (state.thread_id,)) == 0
    assert _count(state, "SELECT COUNT(*) FROM transcript_messages WHERE thread_id=%s",
                  (state.thread_id,)) == 0
    assert _count(state, "SELECT COUNT(*) FROM execution_archive_heads WHERE thread_id=%s",
                  (state.thread_id,)) == 0
    late = json.loads((root / "result.json").read_text(encoding="utf-8"))
    assert late["status"] in {"failed", "cancelled"}
    events = state.persistence.event_store.list_events(state.run_id)
    assert all(event.type is EventType.MODEL_USAGE for event in events)
    assert "晚到的模型正文" not in json.dumps([event.payload for event in events],
                                              ensure_ascii=False)
    assert _sqlite_counts(path, checkpoint_thread_id(state.run_id), state.run_id)[:5] == (
        0, 0, 0, 0, 0)


def test_revoke_crash_leaves_access_revoked_then_resume_cleans(state, tmp_path):
    path = asyncio.run(prepare(state, tmp_path))
    root, env = _worker_root(state, tmp_path, path)
    worker = _spawn(root, "revoke-only", env)
    assert worker.returncode != 0
    assert state.persistence.thread_store.get(state.thread_id).status is ThreadStatus.DELETED
    ledger = _step(state, state.thread_id)
    assert ledger.phase == "revoked"
    assert _count(state, "SELECT COUNT(*) FROM transcript_messages WHERE thread_id=%s",
                  (state.thread_id,)) > 0
    assert _count(state, "SELECT COUNT(*) FROM execution_archive_heads WHERE thread_id=%s",
                  (state.thread_id,)) > 0
    resumed = _resume(root, env)
    assert resumed["phase"] == "completed" and resumed["cleanup_complete"] is True
    assert _step(state, state.thread_id).phase == "completed"


def test_site_purge_crash_resumes_without_second_delete(state, tmp_path):
    path = asyncio.run(prepare(state, tmp_path))
    root, env = _worker_root(state, tmp_path, path)
    worker = _spawn(root, "site-purge-crash", env)
    assert worker.returncode != 0
    ledger = _step(state, state.thread_id)
    assert ledger.phase in {"draining", "cleaning"} and ledger.phase != "completed"
    target = checkpoint_thread_id(state.run_id)
    assert _sqlite_counts(path, target, state.run_id)[:5] == (0, 0, 0, 0, 0)
    assert _sqlite_counts(path, target, state.run_id)[5] == 1
    assert _count(state, "SELECT COUNT(*) FROM execution_archive_heads WHERE thread_id=%s",
                  (state.thread_id,)) > 0
    resumed = _resume(root, env)
    assert resumed["phase"] == "completed" and resumed["cleanup_complete"] is True
    assert _step(state, state.thread_id).phase == "completed"
    assert _count(state, "SELECT COUNT(*) FROM execution_archive_heads WHERE thread_id=%s",
                  (state.thread_id,)) == 0


def test_legacy_deleted_thread_without_ledger_is_cleaned_on_delete(state, tmp_path):
    path = asyncio.run(prepare(state, tmp_path))
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("UPDATE threads SET status='deleted',deleted_at=%s WHERE thread_id=%s",
                       (utc_now().isoformat(), state.thread_id))
    assert _step(state, state.thread_id) is None
    result = _delete(state, path)
    assert result.phase == "completed" and result.cleanup_complete is True
    assert _step(state, state.thread_id).phase == "completed"
    assert _count(state, "SELECT COUNT(*) FROM execution_archive_heads WHERE thread_id=%s",
                  (state.thread_id,)) == 0


def test_delete_settles_open_report_operation_and_keeps_the_row(state, tmp_path):
    operation = begin(state)
    path = asyncio.run(prepare(state, tmp_path))
    result = _delete(state, path)
    assert result.phase == "completed" and result.cleanup_complete is True
    assert result.steps["reports"]["settled"] == 1
    assert result.steps["reports"]["open"] == 0
    assert "report_settled" not in result.counts
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("SELECT status,reason_code FROM report_operations WHERE operation_id=%s",
                       (operation["operation_id"],))
        status, reason = cursor.fetchone()
        assert status != "open"
    assert _count(state, "SELECT COUNT(*) FROM report_operations WHERE thread_id=%s",
                  (state.thread_id,)) == 1
    assert _count(state, "SELECT COUNT(*) FROM runs WHERE thread_id=%s",
                  (state.thread_id,)) == 0


class FlakyReportStore:
    def __init__(self, real):
        self.real = real
        self.fail = True

    def settle_thread(self, thread_id):
        if self.fail:
            self.fail = False
            raise RuntimeError("report owner unavailable")
        return self.real.settle_thread(thread_id)

    def retention_counts(self, thread_id):
        return self.real.retention_counts(thread_id)


def test_blocked_report_failure_keeps_runs_and_history_then_retry_completes(state, tmp_path):
    path = asyncio.run(prepare(state, tmp_path))
    reports = FlakyReportStore(state.persistence.report_store)
    first = _delete(state, path, report_store=reports)
    assert first.phase == "blocked" and first.blocked_reason == "owner_cleanup_failed"
    assert first.steps["reports"]["failed"] is True
    assert first.steps["runs"]["skipped_dependency"] is True
    assert _count(state, "SELECT COUNT(*) FROM runs WHERE thread_id=%s",
                  (state.thread_id,)) == 1
    ledger = state.persistence.thread_deletion_store.get(state.thread_id)
    assert ledger.phase == "blocked" and ledger.failures
    assert ledger.failures[-1]["reason"] == "owner_cleanup_failed"
    assert ledger.steps["reports"]["failed"] is True
    assert ledger.attempts >= 1

    second = _delete(state, path, report_store=reports)
    assert second.phase == "completed" and second.cleanup_complete is True
    assert second.steps.get("reports", {}).get("failed") in (None, False)
    assert second.failures and second.failures[-1]["reason"] == "owner_cleanup_failed"
    assert second.attempts >= 2
    assert second.counts["site_rows"] > 0
    assert _count(state, "SELECT COUNT(*) FROM runs WHERE thread_id=%s",
                  (state.thread_id,)) == 0
    ledger = state.persistence.thread_deletion_store.get(state.thread_id)
    assert ledger.phase == "completed" and ledger.failures
    assert ledger.steps.get("reports", {}).get("failed") in (None, False)


class PausedEvents(MySqlRuntimeEventStore):
    def __init__(self, pool):
        super().__init__(pool)
        self.entered = threading.Event()
        self.release = threading.Event()

    def _after_thread_lock(self):
        self.entered.set()
        assert self.release.wait(5)


def test_event_commit_and_revocation_linearize_on_the_thread_row(state):
    events = PausedEvents(state.persistence.pool)
    result = {}

    def writer():
        events.append(RuntimeEvent(
            run_id=state.run_id, thread_id=state.thread_id,
            type=EventType.CONTENT_DELTA, payload={"text": "late"}))

    def deleter():
        result["record"] = state.persistence.thread_deletion_store.revoke(
            state.thread_id, state.actor)

    writer_thread = threading.Thread(target=writer)
    writer_thread.start()
    assert events.entered.wait(2)
    delete_thread = threading.Thread(target=deleter)
    delete_thread.start()
    delete_thread.join(0.3)
    assert delete_thread.is_alive(), "revocation must wait for the event transaction"
    events.release.set()
    writer_thread.join(5)
    delete_thread.join(5)
    assert not writer_thread.is_alive() and not delete_thread.is_alive()
    assert state.persistence.thread_store.get(state.thread_id).status is ThreadStatus.DELETED
    assert any(event.payload.get("text") == "late"
               for event in events.list_events(state.run_id))


def test_event_after_revocation_is_refused(state):
    state.persistence.thread_deletion_store.revoke(state.thread_id, state.actor)
    with pytest.raises(Exception):
        state.persistence.event_store.append(RuntimeEvent(
            run_id=state.run_id, thread_id=state.thread_id,
            type=EventType.CONTENT_DELTA, payload={"text": "late"}))


def test_stale_thread_update_cannot_resurrect_tombstone(state):
    stale = state.persistence.thread_store.get(state.thread_id)
    state.persistence.thread_deletion_store.revoke(state.thread_id, state.actor)
    stale.display_metadata = {"title": "stale"}
    with pytest.raises(Exception):
        state.persistence.thread_store.update(stale)
    row = state.persistence.thread_store.get(state.thread_id)
    assert row.status is ThreadStatus.DELETED
    assert row.display_metadata == {}


def test_deleted_thread_rejects_draft_and_plan_writes(state):
    draft = state.persistence.planning_store.get_by_thread(state.thread_id, state.actor)
    state.persistence.thread_deletion_store.revoke(state.thread_id, state.actor)
    with pytest.raises(Exception):
        state.persistence.planning_store.update(draft, expected_version=draft.version)
    with pytest.raises(Exception):
        state.persistence.plan_store.create_plan(str(uuid4()), state.thread_id, state.actor)
