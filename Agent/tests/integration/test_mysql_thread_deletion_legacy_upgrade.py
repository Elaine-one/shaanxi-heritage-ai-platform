"""D-39 boundary: upgrading a pre-manifest ledger must persist history unknown.

The pre-fix path upgraded ``manifest`` inside ``revoke`` and returned to the
coordinator with a non-NULL manifest. The coordinator's in-memory ``legacy``
flag then became false, so ``unknown_counts`` stayed empty even though a prior
attempt may have deleted durable rows without per-owner receipts.
"""
import asyncio
import json
from uuid import uuid4

import pytest

from Agent.core.contracts import utc_now
from Agent.runtime.thread_deletion import deletion_id
from Agent.tests.integration.test_mysql_report_operations import state  # noqa: F401
from Agent.tests.integration.test_mysql_run_retirement import prepare
from Agent.tests.integration.test_mysql_thread_deletion import (
    _delete, _resume, _spawn, _worker_root)
from Agent.threads import ThreadMetadata
from conftest import requires_mysql

pytestmark = [pytest.mark.integration, requires_mysql]

_OWNER_KEYS = ("archive_entries", "archive_heads", "transcript_messages",
               "summary_rows", "research_rows", "draft_rows",
               "events_deleted", "retirement_rows")


def _insert_legacy_ledger(state, *, attempts, phase="draining", counts="{}",
                          steps="{}", failures="[]", unknown="[]",
                          manifest=None, completed_at=None):
    now = utc_now().isoformat()
    with state.persistence.pool.transaction() as cursor:
        cursor.execute(
            "INSERT INTO thread_deletions (thread_id,deletion_id,user_id,phase,steps,"
            "counts,failures,attempts,manifest,unknown_counts,blocked_reason,"
            "created_at,updated_at,completed_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NULL,%s,%s,%s)",
            (state.thread_id, deletion_id(state.thread_id), state.actor, phase,
             steps, counts, failures, attempts, manifest, unknown, now, now,
             completed_at))


def _unknown_row(state):
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("SELECT unknown_counts,scope_kind FROM thread_deletions "
                       "WHERE thread_id=%s", (state.thread_id,))
        return cursor.fetchone()


def test_legacy_upgrade_with_existing_runs_persists_history_unknown(state, tmp_path):
    asyncio.run(prepare(state, tmp_path))
    _insert_legacy_ledger(state, attempts=1)
    record = state.persistence.thread_deletion_store.revoke(state.thread_id, state.actor)
    assert set(_OWNER_KEYS) <= set(record.unknown_counts)
    assert "run_rows" in record.unknown_counts
    unknown, scope_kind = _unknown_row(state)
    assert set(_OWNER_KEYS) <= set(json.loads(unknown))
    assert scope_kind == "detail"

    again = state.persistence.thread_deletion_store.revoke(state.thread_id, state.actor)
    assert again.unknown_counts == record.unknown_counts
    assert _unknown_row(state)[0] == unknown


def test_legacy_without_prior_attempt_does_not_invent_unknown(state, tmp_path):
    asyncio.run(prepare(state, tmp_path))
    _insert_legacy_ledger(state, attempts=0)
    record = state.persistence.thread_deletion_store.revoke(state.thread_id, state.actor)
    assert record.unknown_counts == ()
    assert json.loads(_unknown_row(state)[0]) == []


def test_existing_unknown_is_preserved_and_never_removed(state, tmp_path):
    asyncio.run(prepare(state, tmp_path))
    _insert_legacy_ledger(state, attempts=1, unknown='["archive_entries"]')
    record = state.persistence.thread_deletion_store.revoke(state.thread_id, state.actor)
    assert set(record.unknown_counts) >= {"archive_entries", "transcript_messages",
                                          "run_rows"}
    assert json.loads(_unknown_row(state)[0]).count("archive_entries") == 1


def test_completed_legacy_ledger_is_not_rewritten(state, tmp_path):
    now = utc_now().isoformat()
    _insert_legacy_ledger(state, attempts=1, phase="completed",
                          counts='{"site_rows":5,"run_rows":1}',
                          completed_at=now)
    path = asyncio.run(prepare(state, tmp_path))
    before = _unknown_row(state)
    result = _delete(state, path)
    assert result.phase == "completed" and result.history_unproven is True
    assert result.unknown_counts == ()
    assert _unknown_row(state) == before


def test_explicit_empty_manifest_is_not_marked_unknown(state, tmp_path):
    asyncio.run(prepare(state, tmp_path))
    _insert_legacy_ledger(state, attempts=1,
                          manifest=json.dumps({"version": 2, "runs": []}))
    record = state.persistence.thread_deletion_store.revoke(state.thread_id, state.actor)
    assert record.manifest is None
    assert record.scope_kind == "detail"
    assert record.unknown_counts == ()


def test_v35_manifest_without_lost_receipts_is_not_downgraded(state, tmp_path):
    asyncio.run(prepare(state, tmp_path))
    _insert_legacy_ledger(
        state, attempts=1,
        manifest=json.dumps({"version": 2, "runs": [state.run_id]}),
        steps=json.dumps({"scope": {"runs": 1}}))
    record = state.persistence.thread_deletion_store.revoke(state.thread_id, state.actor)
    assert record.scope_kind == "detail"
    assert record.unknown_counts == ()


def test_pre_fix_upgrade_crash_without_any_receipt_is_marked_unknown(state, tmp_path):
    """A ledger already rewritten by the pre-fix upgrade, then crashed before
    the coordinator recorded anything: manifest non-NULL, no counts/steps."""
    asyncio.run(prepare(state, tmp_path))
    _insert_legacy_ledger(
        state, attempts=1,
        manifest=json.dumps({"version": 2, "runs": [state.run_id]}))
    record = state.persistence.thread_deletion_store.revoke(state.thread_id, state.actor)
    assert "transcript_messages" in record.unknown_counts
    assert "run_rows" in record.unknown_counts


def test_upgrade_crash_rolls_back_unknown_then_retry_persists(state, tmp_path):
    path = asyncio.run(prepare(state, tmp_path))
    _insert_legacy_ledger(state, attempts=1)
    root, env = _worker_root(state, tmp_path, path)
    worker = _spawn(root, "upgrade-crash", env)
    assert worker.returncode != 0
    unknown, scope_kind = _unknown_row(state)
    assert scope_kind is None and json.loads(unknown) == []
    resumed = _resume(root, env)
    assert resumed["phase"] == "completed"
    ledger = state.persistence.thread_deletion_store.get(state.thread_id)
    assert ledger.scope_kind == "detail"
    assert "transcript_messages" in ledger.unknown_counts
    assert "run_rows" in ledger.unknown_counts


def test_upgrade_commit_then_coordinator_crash_keeps_unknown(state, tmp_path):
    path = asyncio.run(prepare(state, tmp_path))
    _insert_legacy_ledger(state, attempts=1)
    root, env = _worker_root(state, tmp_path, path)
    worker = _spawn(root, "upgrade-committed", env)
    assert worker.returncode != 0
    ledger = state.persistence.thread_deletion_store.get(state.thread_id)
    assert ledger.scope_kind == "detail" and ledger.phase != "completed"
    assert "transcript_messages" in ledger.unknown_counts
    resumed = _resume(root, env)
    assert resumed["phase"] == "completed"
    ledger = state.persistence.thread_deletion_store.get(state.thread_id)
    # T2-9 追加 thread_counter_rows（owner 计数键集合扩展）
    assert ledger.unknown_counts == ("archive_entries", "archive_heads",
                                     "draft_rows", "events_deleted",
                                     "research_rows", "retirement_rows",
                                     "run_rows", "summary_rows",
                                     "thread_counter_rows",
                                     "transcript_messages")


def test_fresh_ledger_explicit_empty_scope_is_not_legacy(state, tmp_path):
    thread_id, actor = str(uuid4()), str(uuid4())
    state.persistence.thread_store.create(ThreadMetadata(
        thread_id=thread_id, user_id=actor))
    try:
        record = state.persistence.thread_deletion_store.revoke(thread_id, actor)
        assert record.manifest is None
        assert record.scope_kind == "detail"
        assert record.unknown_counts == ()
        with state.persistence.pool.transaction() as cursor:
            cursor.execute("SELECT scope_kind,unknown_counts FROM thread_deletions "
                           "WHERE thread_id=%s", (thread_id,))
            scope_kind, unknown = cursor.fetchone()
        assert scope_kind == "detail" and json.loads(unknown) == []
    finally:
        with state.persistence.pool.transaction() as cursor:
            cursor.execute("DELETE FROM thread_deletion_runs WHERE thread_id=%s", (thread_id,))
            cursor.execute("DELETE FROM thread_deletions WHERE thread_id=%s", (thread_id,))
            cursor.execute("DELETE FROM runs WHERE thread_id=%s", (thread_id,))
            cursor.execute("DELETE FROM threads WHERE thread_id=%s", (thread_id,))
