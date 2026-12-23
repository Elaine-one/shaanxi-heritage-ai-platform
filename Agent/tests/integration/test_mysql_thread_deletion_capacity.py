""" boundary: long sessions beyond the legacy 512-id manifest.

The legacy manifest parser rejects more than 512 ids. That limit must bound a
single page/transaction, not decide whether a legal Thread can be deleted.
These tests use real MySQL runs, a real SQLite site and independent processes.
"""
import asyncio
import sqlite3
import threading
from types import SimpleNamespace
from uuid import uuid4

import pytest

from Agent.core.contracts import utc_now
from Agent.runtime.checkpointing.checkpoint_journal import SqliteToolExecutionJournal
from Agent.tests.fixtures.archive_cleanup import clear_fixture_archives
from Agent.tests.integration.test_mysql_report_operations import state  # noqa: F401
from Agent.tests.integration.test_mysql_thread_deletion import (
    _delete, _resume, _spawn, _worker_root)
from Agent.threads import ThreadMetadata
from conftest import requires_mysql

pytestmark = [pytest.mark.integration, requires_mysql]

_CLEANUP_TABLES = (
    "thread_deletion_runs", "thread_deletions", "runtime_events",
    "transcript_messages", "conversation_summary_heads", "conversation_summaries",
    "thread_research_records", "planning_drafts", "plan_revisions", "plans",
    "artifacts", "report_operations", "run_retirements", "runs", "threads")


def _new_thread(persistence):
    thread_id, actor = str(uuid4()), str(uuid4())
    persistence.thread_store.create(ThreadMetadata(thread_id=thread_id, user_id=actor))
    return SimpleNamespace(persistence=persistence, thread_id=thread_id, actor=actor,
                           run_id="unused", token="unused")


def _bulk_runs(persistence, thread_id, actor, count):
    now = utc_now().isoformat()
    rows = [(f"{uuid4().hex}", thread_id, actor, "completed", now, now)
            for _ in range(count)]
    with persistence.pool.transaction() as cursor:
        for start in range(0, len(rows), 128):
            cursor.executemany(
                "INSERT INTO runs (run_id,thread_id,user_id,status,created_at,updated_at) "
                "VALUES (%s,%s,%s,%s,%s,%s)", rows[start:start + 128])
    return [row[0] for row in rows]


def _table_exists(persistence, name):
    with persistence.pool.transaction() as cursor:
        cursor.execute("SELECT COUNT(*) FROM information_schema.TABLES "
                       "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (name,))
        return cursor.fetchone()[0] > 0


def _cleanup(persistence, thread_id):
    with persistence.pool.transaction() as cursor:
        clear_fixture_archives(cursor, thread_id=thread_id)
        for table in _CLEANUP_TABLES:
            if table == "thread_deletion_runs" and not _table_exists(persistence, table):
                continue
            cursor.execute(f"DELETE FROM {table} WHERE thread_id=%s", (thread_id,))


def _count(persistence, sql, params=()):
    with persistence.pool.transaction() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchone()[0]


def _scope_stats(persistence, thread_id):
    with persistence.pool.transaction() as cursor:
        cursor.execute(
            "SELECT COUNT(*),COALESCE(SUM(state='purged'),0),"
            "COALESCE(SUM(state='pending'),0),COALESCE(SUM(state='unproven'),0),"
            "COALESCE(SUM(site_rows),0) "
            "FROM thread_deletion_runs WHERE thread_id=%s", (thread_id,))
        return cursor.fetchone()


def _sqlite_markers(path, thread_id):
    if not path.exists():
        return 0, 0
    try:
        with sqlite3.connect(str(path)) as conn:
            row = conn.execute(
                "SELECT COUNT(*),COALESCE(SUM(checkpoint_rows+write_rows+tool_receipts"
                "+stage_receipts+retirement_markers),0) FROM heritage_thread_purges "
                "WHERE thread_id=?", (thread_id,)).fetchone()
        return int(row[0]), int(row[1])
    except sqlite3.OperationalError:
        return 0, 0


def _tool_receipt(path, run_id):
    async def scenario():
        journal = SqliteToolExecutionJournal(path)
        try:
            key = (run_id, 0, "call")
            await journal.begin(key, fingerprint="f-" + run_id,
                                attempt_id="a", recovery_safe=False)
            await journal.finish(key, fingerprint="f-" + run_id, attempt_id="a",
                                 outcome={"auxiliary_tokens": 0,
                                          "auxiliary_steps": 0})
        finally:
            await journal.aclose()

    asyncio.run(scenario())


def test_delete_thread_with_513_runs_completes(state, tmp_path):
    target = _new_thread(state.persistence)
    runs = _bulk_runs(state.persistence, target.thread_id, target.actor, 513)
    path = tmp_path / "execution.db"
    _tool_receipt(path, runs[0])
    try:
        result = _delete(target, path)
        assert result.phase == "completed" and result.cleanup_complete is True
        assert result.history_unproven is False and result.scope_kind == "detail"
        assert _count(state.persistence, "SELECT COUNT(*) FROM runs WHERE thread_id=%s",
                      (target.thread_id,)) == 0
        stats = _scope_stats(state.persistence, target.thread_id)
        assert stats[0] == 513 and stats[1] == 513 and stats[2] == 0
        assert stats[4] == 1
        markers, marker_rows = _sqlite_markers(path, target.thread_id)
        assert markers == 513 and marker_rows == 1
        assert result.steps["scope"]["runs"] == 513
        assert result.steps["scope"]["batches"] >= 5
        ledger = state.persistence.thread_deletion_store.get(target.thread_id)
        assert ledger.counts["run_rows"] == 513
        assert ledger.counts["site_rows"] == 1
        assert ledger.unknown_counts == ()
        assert ledger.scope_kind == "detail"
    finally:
        _cleanup(state.persistence, target.thread_id)


@pytest.mark.parametrize("run_count", [0, 1, 511, 512, 513])
def test_scope_boundaries_delete_completely(state, tmp_path, run_count):
    target = _new_thread(state.persistence)
    _bulk_runs(state.persistence, target.thread_id, target.actor, run_count)
    path = tmp_path / "execution.db"
    try:
        result = _delete(target, path)
        assert result.phase == "completed"
        assert _count(state.persistence, "SELECT COUNT(*) FROM runs WHERE thread_id=%s",
                      (target.thread_id,)) == 0
        stats = _scope_stats(state.persistence, target.thread_id)
        assert stats[0] == run_count and stats[1] == run_count
        ledger = state.persistence.thread_deletion_store.get(target.thread_id)
        assert ledger.counts["run_rows"] == run_count
    finally:
        _cleanup(state.persistence, target.thread_id)


def test_batch_crash_leaves_partial_progress_then_resume(state, tmp_path):
    target = _new_thread(state.persistence)
    _bulk_runs(state.persistence, target.thread_id, target.actor, 513)
    path = tmp_path / "execution.db"
    try:
        root, env = _worker_root(target, tmp_path, path)
        worker = _spawn(root, "batch-crash", env)
        assert worker.returncode != 0
        ledger = state.persistence.thread_deletion_store.get(target.thread_id)
        assert ledger.phase != "completed"
        stats = _scope_stats(state.persistence, target.thread_id)
        assert stats[0] == 513 and stats[1] > 0 and stats[2] > 0
        assert _count(state.persistence, "SELECT COUNT(*) FROM runs WHERE thread_id=%s",
                      (target.thread_id,)) == 513
        markers, _ = _sqlite_markers(path, target.thread_id)
        assert markers == stats[1]

        resumed = _resume(root, env)
        assert resumed["phase"] == "completed"
        assert _count(state.persistence, "SELECT COUNT(*) FROM runs WHERE thread_id=%s",
                      (target.thread_id,)) == 0
        stats = _scope_stats(state.persistence, target.thread_id)
        assert stats[1] == 513 and stats[2] == 0
    finally:
        _cleanup(state.persistence, target.thread_id)


def test_deleted_run_rows_with_committed_markers_are_recovered(state, tmp_path):
    target = _new_thread(state.persistence)
    runs = _bulk_runs(state.persistence, target.thread_id, target.actor, 130)
    path = tmp_path / "execution.db"
    try:
        root, env = _worker_root(target, tmp_path, path)
        worker = _spawn(root, "batch-crash", env)
        assert worker.returncode != 0
        purged = _scope_stats(state.persistence, target.thread_id)[1]
        assert purged > 0
        # Simulate Run rows disappearing after their own site markers
        # committed. Pick rows the scope already reports as purged; insertion
        # order is not the scope's ordinal order.
        with state.persistence.pool.transaction() as cursor:
            cursor.execute(
                "SELECT run_id FROM thread_deletion_runs WHERE thread_id=%s "
                "AND state='purged' ORDER BY ordinal LIMIT 10", (target.thread_id,))
            removed = [row[0] for row in cursor.fetchall()]
            assert removed
            for run_id in removed:
                cursor.execute("DELETE FROM runs WHERE run_id=%s", (run_id,))
        resumed = _resume(root, env)
        assert resumed["phase"] == "completed"
        assert _scope_stats(state.persistence, target.thread_id)[1] == 130
        assert _count(state.persistence, "SELECT COUNT(*) FROM runs WHERE thread_id=%s",
                      (target.thread_id,)) == 0
    finally:
        _cleanup(state.persistence, target.thread_id)


def test_two_cleaners_advance_a_multi_batch_scope_once(state, tmp_path):
    target = _new_thread(state.persistence)
    _bulk_runs(state.persistence, target.thread_id, target.actor, 130)
    path = tmp_path / "execution.db"
    results, errors = [], []

    def cleaner():
        try:
            results.append(_delete(target, path))
        except Exception as error:  # surfaced by the assertion below
            errors.append(error)

    try:
        threads = [threading.Thread(target=cleaner) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        assert not errors and all(not thread.is_alive() for thread in threads)
        assert len(results) == 2 and all(item.phase == "completed" for item in results)
        stats = _scope_stats(state.persistence, target.thread_id)
        assert stats[0] == 130 and stats[1] == 130
        ledger = state.persistence.thread_deletion_store.get(target.thread_id)
        assert ledger.counts["run_rows"] == 130
        assert ledger.counts["site_rows"] == stats[4]
    finally:
        _cleanup(state.persistence, target.thread_id)


def _reset_ledger_draining(persistence, thread_id):
    with persistence.pool.transaction() as cursor:
        cursor.execute(
            "UPDATE thread_deletions SET phase='draining',steps='{}',counts='{}',"
            "unknown_counts='[]',completed_at=NULL,blocked_reason=NULL "
            "WHERE thread_id=%s", (thread_id,))


def test_purged_scope_row_without_marker_blocks_completion(state, tmp_path):
    target = _new_thread(state.persistence)
    runs = _bulk_runs(state.persistence, target.thread_id, target.actor, 3)
    path = tmp_path / "execution.db"
    try:
        first = _delete(target, path)
        assert first.phase == "completed"
        with sqlite3.connect(str(path)) as conn:
            conn.execute("DELETE FROM heritage_thread_purges WHERE run_id=?", (runs[0],))
            conn.commit()
        _reset_ledger_draining(state.persistence, target.thread_id)
        root, env = _worker_root(target, tmp_path, path)
        resumed = _resume(root, env)
        assert resumed["phase"] == "blocked"
        assert resumed["blocked_reason"] == "site_receipt_conflict"
    finally:
        _cleanup(state.persistence, target.thread_id)


def test_completion_refuses_a_run_outside_the_purged_scope(state):
    from Agent.runtime.lifecycle.thread_deletion import CompletionBlocked

    target = _new_thread(state.persistence)
    runs = _bulk_runs(state.persistence, target.thread_id, target.actor, 1)
    store = state.persistence.thread_deletion_store
    try:
        store.revoke(target.thread_id, target.actor)
        now = utc_now().isoformat()
        with state.persistence.pool.transaction() as cursor:
            cursor.execute(
                "INSERT INTO runs (run_id,thread_id,user_id,status,created_at,updated_at) "
                "VALUES (%s,%s,%s,'completed',%s,%s)",
                (str(uuid4()), target.thread_id, target.actor, now, now))
            cursor.execute(
                "UPDATE thread_deletion_runs SET state='purged',site_rows=0,"
                "retirement_markers=0,stage_unknown=0,tool_unknown=0,counts_known=1 "
                "WHERE thread_id=%s AND run_id=%s", (target.thread_id, runs[0]))
        with pytest.raises(CompletionBlocked) as error:
            store.complete(target.thread_id, steps={}, counts={})
        assert error.value.reason == "scope_incomplete"
        assert _count(state.persistence,
                      "SELECT COUNT(*) FROM runs WHERE thread_id=%s",
                      (target.thread_id,)) == 2
    finally:
        _cleanup(state.persistence, target.thread_id)


def test_scope_and_marker_reads_are_paged(state, tmp_path):
    target = _new_thread(state.persistence)
    _bulk_runs(state.persistence, target.thread_id, target.actor, 130)
    path = tmp_path / "execution.db"
    store = state.persistence.thread_deletion_store
    original_page = store.scope_page
    original_record = store.record_scope_page
    pages, records = [], []
    forbidden = []

    def page(*args, **kwargs):
        pages.append(kwargs.get("limit", 128))
        return original_page(*args, **kwargs)

    def record(thread_id, entries):
        records.append(len(entries))
        return original_record(thread_id, entries)

    def list_by_thread(*args, **kwargs):
        forbidden.append(True)
        raise AssertionError("detail scope must not load all Runs into memory")

    store.scope_page = page
    store.record_scope_page = record
    state.persistence.run_store.list_by_thread = list_by_thread
    try:
        result = _delete(target, path)
        assert result.phase == "completed"
        assert pages and max(pages) <= 128
        assert records and max(records) <= 128
        assert forbidden == []
    finally:
        del store.scope_page
        del store.record_scope_page
        del state.persistence.run_store.list_by_thread
        _cleanup(state.persistence, target.thread_id)
