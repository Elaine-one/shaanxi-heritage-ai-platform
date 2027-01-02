"""real MySQL + SQLite recovery after Run rows are gone.

The defect this file pins: cleanup used to derive its work scope from
``runs.list_by_thread`` and its counts from memory. Once the Run rows were
deleted, a crash before the ``completed`` ledger commit made a retry see
``runs=[]`` and report zero rows. The manifest and the SQLite markers are now
the durable facts; the final Run deletion and the completed receipt share one
transaction.
"""
import asyncio
import json
import sqlite3
import threading
from uuid import uuid4

import pytest

from Agent.core.contracts import RunStatus, utc_now
from Agent.runtime.checkpointing.checkpoint import checkpoint_thread_id
from Agent.runtime.checkpointing.checkpoint_journal import SqliteToolExecutionJournal
from Agent.runtime.execution.run_lifecycle import PersistedRun
from Agent.tests.integration.test_mysql_report_operations import (  # noqa: F401
    begin, publish, state)
from Agent.tests.integration.test_mysql_run_retirement import prepare
from Agent.tests.integration.test_mysql_thread_deletion import (
    _count, _delete, _resume, _spawn, _sqlite_counts, _step, _worker_root)
from conftest import requires_mysql

pytestmark = [pytest.mark.integration, requires_mysql]


def _add_completed_run(state):
    run_id = str(uuid4())
    now = utc_now().isoformat()
    state.persistence.run_store.create(PersistedRun(
        run_id=run_id, thread_id=state.thread_id, user_id=state.actor,
        status=RunStatus.COMPLETED, created_at=now, updated_at=now))
    return run_id


def _tool_receipt(path, run_id, *, finish):
    async def scenario():
        journal = SqliteToolExecutionJournal(path)
        try:
            key = (run_id, 0, "call")
            await journal.begin(key, fingerprint="f-" + run_id,
                                attempt_id="a", recovery_safe=False)
            if finish:
                await journal.finish(key, fingerprint="f-" + run_id, attempt_id="a",
                                     outcome={"auxiliary_tokens": 0,
                                              "auxiliary_steps": 0})
        finally:
            await journal.aclose()

    asyncio.run(scenario())


def _marker(path, run_id):
    with sqlite3.connect(str(path)) as conn:
        row = conn.execute(
            "SELECT checkpoint_rows,write_rows,tool_receipts,stage_receipts,"
            "retirement_markers,stage_unknown,tool_unknown FROM heritage_thread_purges "
            "WHERE run_id=?", (run_id,)).fetchone()
    return row


def _marker_rows(path, run_id):
    row = _marker(path, run_id)
    return 0 if row is None else sum(row[:5])


def _scope_rows(state):
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("SELECT run_id,state FROM thread_deletion_runs "
                       "WHERE thread_id=%s ORDER BY run_id", (state.thread_id,))
        return cursor.fetchall()


def _reset_ledger(state, **columns):
    assignments = ",".join(f"{name}=%s" for name in columns)
    with state.persistence.pool.transaction() as cursor:
        cursor.execute(
            f"UPDATE thread_deletions SET {assignments} WHERE thread_id=%s",
            (*columns.values(), state.thread_id))


def test_completion_crash_rolls_back_run_delete_then_resume(state, tmp_path):
    path = asyncio.run(prepare(state, tmp_path))
    root, env = _worker_root(state, tmp_path, path)
    worker = _spawn(root, "complete-crash", env)
    assert worker.returncode != 0
    # The transaction that deleted the Run row rolled back with the ledger
    # update: the retry basis is still there.
    assert _count(state, "SELECT COUNT(*) FROM runs WHERE thread_id=%s",
                  (state.thread_id,)) == 1
    ledger = _step(state, state.thread_id)
    assert ledger.phase != "completed" and ledger.phase in {"draining", "cleaning"}
    assert ledger.counts.get("run_rows") is None
    assert _count(state, "SELECT COUNT(*) FROM execution_archive_heads WHERE thread_id=%s",
                  (state.thread_id,)) == 0
    assert _marker(path, state.run_id)[0] > 0

    resumed = _resume(root, env)
    assert resumed["phase"] == "completed" and resumed["cleanup_complete"] is True
    assert _count(state, "SELECT COUNT(*) FROM runs WHERE thread_id=%s",
                  (state.thread_id,)) == 0
    ledger = _step(state, state.thread_id)
    assert ledger.phase == "completed"
    assert ledger.counts["run_rows"] == 1
    assert ledger.counts["site_rows"] == _marker_rows(path, state.run_id)
    assert ledger.counts["archive_entries"] > 0


def test_owner_crash_rolls_back_delete_and_receipt_then_retry(state, tmp_path):
    path = asyncio.run(prepare(state, tmp_path))
    root, env = _worker_root(state, tmp_path, path)
    worker = _spawn(root, "owner-crash", env)
    assert worker.returncode != 0
    # The owner delete and its receipt were one transaction: the crash left
    # neither a deleted row nor a recorded count.
    assert _count(state, "SELECT COUNT(*) FROM execution_archive_heads WHERE thread_id=%s",
                  (state.thread_id,)) > 0
    ledger = _step(state, state.thread_id)
    assert ledger.phase != "completed"
    assert "archive_entries" not in ledger.counts
    assert _marker(path, state.run_id)[0] > 0

    resumed = _resume(root, env)
    assert resumed["phase"] == "completed"
    ledger = _step(state, state.thread_id)
    assert ledger.counts["archive_entries"] > 0
    assert ledger.counts["archive_heads"] == 1
    assert _count(state, "SELECT COUNT(*) FROM execution_archive_heads WHERE thread_id=%s",
                  (state.thread_id,)) == 0


def test_new_process_recovers_counts_after_run_rows_are_gone(state, tmp_path):
    path = asyncio.run(prepare(state, tmp_path))
    first = _delete(state, path)
    assert first.phase == "completed"
    marker_rows = _marker_rows(path, state.run_id)
    assert marker_rows > 0 and first.counts["site_rows"] == marker_rows

    # Force the pre-fix crash state: Run rows deleted, markers and manifest
    # committed, completed receipt missing.
    _reset_ledger(state, phase="draining", steps="{}", counts="{}",
                  unknown_counts="[]", completed_at=None, blocked_reason=None)
    assert _count(state, "SELECT COUNT(*) FROM runs WHERE thread_id=%s",
                  (state.thread_id,)) == 0
    root, env = _worker_root(state, tmp_path, path)
    resumed = _resume(root, env)
    assert resumed["phase"] == "completed"
    assert resumed["steps"]["site"]["recovered_runs"] == 1
    assert resumed["steps"]["site"]["purged_runs"] == 0
    ledger = _step(state, state.thread_id)
    assert ledger.scope_kind == "detail" and ledger.manifest is None
    assert [row[0] for row in _scope_rows(state)] == [state.run_id]
    assert all(row[1] == "purged" for row in _scope_rows(state))
    assert ledger.counts["site_rows"] == marker_rows
    assert _marker(path, state.run_id) is not None


def test_partial_multi_run_site_progress_survives_process_death(state, tmp_path):
    path = asyncio.run(prepare(state, tmp_path))
    second_run = _add_completed_run(state)
    _tool_receipt(path, second_run, finish=True)
    root, env = _worker_root(state, tmp_path, path)
    worker = _spawn(root, "site-purge-crash", env)
    assert worker.returncode != 0
    assert _marker(path, state.run_id) is not None
    assert _marker(path, second_run) is None
    ledger = _step(state, state.thread_id)
    assert ledger.scope_kind == "detail" and ledger.manifest is None
    assert {row[0] for row in _scope_rows(state)} == {state.run_id, second_run}
    assert _count(state, "SELECT COUNT(*) FROM runs WHERE thread_id=%s",
                  (state.thread_id,)) == 2

    resumed = _resume(root, env)
    assert resumed["phase"] == "completed"
    assert resumed["steps"]["site"]["recovered_runs"] == 1
    assert resumed["steps"]["site"]["purged_runs"] == 1
    ledger = _step(state, state.thread_id)
    assert ledger.counts["site_rows"] == (_marker_rows(path, state.run_id)
                                          + _marker_rows(path, second_run))
    assert _count(state, "SELECT COUNT(*) FROM runs WHERE thread_id=%s",
                  (state.thread_id,)) == 0


def test_unknown_site_counts_survive_run_row_deletion(state, tmp_path):
    path = asyncio.run(prepare(state, tmp_path))
    second_run = _add_completed_run(state)
    _tool_receipt(path, second_run, finish=False)
    first = _delete(state, path)
    assert first.phase == "completed" and first.steps["site"]["unknown_tool"] == 1
    marker_rows = _marker_rows(path, state.run_id) + _marker_rows(path, second_run)
    _reset_ledger(state, phase="draining", steps="{}", counts="{}",
                  unknown_counts="[]", completed_at=None, blocked_reason=None)
    root, env = _worker_root(state, tmp_path, path)
    resumed = _resume(root, env)
    assert resumed["phase"] == "completed"
    assert resumed["steps"]["site"]["unknown_tool"] == 1
    ledger = _step(state, state.thread_id)
    assert ledger.counts["site_rows"] == marker_rows
    assert "site_unknown_receipts" not in ledger.unknown_counts


def test_manifest_mismatch_blocks_without_zeroing_proven_counts(state, tmp_path):
    path = asyncio.run(prepare(state, tmp_path))
    first = _delete(state, path)
    marker_rows = _marker_rows(path, state.run_id)
    _reset_ledger(state, phase="draining", steps="{}", counts="{}",
                  completed_at=None, blocked_reason=None,
                  manifest=json.dumps({"version": 2,
                                       "runs": [state.run_id, "ghost-run"]}))
    root, env = _worker_root(state, tmp_path, path)
    resumed = _resume(root, env)
    assert resumed["phase"] == "blocked"
    assert resumed["blocked_reason"] == "scope_unproven"
    ledger = _step(state, state.thread_id)
    assert ledger.phase == "blocked"
    assert ledger.counts["site_rows"] == marker_rows
    assert ledger.counts["site_rows"] == first.counts["site_rows"]


def test_pre_manifest_ledger_without_runs_reports_unknown_counts(state, tmp_path):
    path = asyncio.run(prepare(state, tmp_path))
    _delete(state, path)
    _reset_ledger(state, phase="draining", steps="{}", counts="{}",
                  unknown_counts="[]", completed_at=None, blocked_reason=None,
                  manifest=None, attempts=1, scope_kind=None)
    root, env = _worker_root(state, tmp_path, path)
    resumed = _resume(root, env)
    assert resumed["phase"] == "completed"
    assert resumed["steps"]["scope"]["kind"] == "detail"
    ledger = _step(state, state.thread_id)
    assert ledger.scope_kind == "detail" and ledger.manifest is None
    assert [row[0] for row in _scope_rows(state)] == [state.run_id]
    assert "transcript_messages" in ledger.unknown_counts
    assert "run_rows" in ledger.unknown_counts
    assert ledger.counts["site_rows"] == _marker_rows(path, state.run_id)


def test_completed_delete_replays_after_a_lost_response(state, tmp_path):
    path = asyncio.run(prepare(state, tmp_path))
    first = _delete(state, path)
    second = _delete(state, path)
    assert first.phase == "completed" and second.phase == "completed"
    assert second.counts == first.counts
    assert second.steps.get("runs", {}).get("rows") == 1
    assert _count(state, "SELECT COUNT(*) FROM runs WHERE thread_id=%s",
                  (state.thread_id,)) == 0
    assert _marker(path, state.run_id) is not None


def test_lost_thread_tombstone_aborts_completion_and_keeps_runs(state, tmp_path):
    path = asyncio.run(prepare(state, tmp_path))
    retirements = state.persistence.retirement_store
    original = retirements.purge_thread_in

    def reactivating(cursor, thread_id):
        # A parent-object mismatch: the tombstone disappears mid-cleanup.
        value = original(cursor, thread_id)
        with state.persistence.pool.transaction() as other:
            other.execute("UPDATE threads SET status='active' WHERE thread_id=%s",
                          (thread_id,))
        return value

    retirements.purge_thread_in = reactivating
    try:
        result = _delete(state, path)
    finally:
        retirements.purge_thread_in = original
        with state.persistence.pool.transaction() as cursor:
            cursor.execute(
                "UPDATE threads SET status='deleted' WHERE thread_id=%s",
                (state.thread_id,))
    assert result.phase == "blocked"
    assert result.blocked_reason == "owner_cleanup_failed"
    assert result.steps["runs"]["failed"] is True
    assert _count(state, "SELECT COUNT(*) FROM runs WHERE thread_id=%s",
                  (state.thread_id,)) == 1
    assert _step(state, state.thread_id).phase != "completed"


def test_two_cleaners_converge_without_double_counting(state, tmp_path):
    path = asyncio.run(prepare(state, tmp_path))
    results = []
    errors = []

    def cleaner():
        try:
            results.append(_delete(state, path))
        except Exception as error:  # pragma: no cover - surfaced by assert
            errors.append(error)

    threads = [threading.Thread(target=cleaner) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert not errors and all(not thread.is_alive() for thread in threads)
    assert len(results) == 2
    assert all(result.phase == "completed" for result in results)
    ledger = _step(state, state.thread_id)
    assert ledger.counts["site_rows"] == _marker_rows(path, state.run_id)
    assert ledger.counts["run_rows"] == 1
    assert _count(state, "SELECT COUNT(*) FROM runs WHERE thread_id=%s",
                  (state.thread_id,)) == 0
    assert _count(state, "SELECT COUNT(*) FROM execution_archive_heads WHERE thread_id=%s",
                  (state.thread_id,)) == 0
