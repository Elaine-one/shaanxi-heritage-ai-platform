"""MySQL thread-deletion ledger: access revocation and durable cleanup state.

D-39 keeps three different facts apart:

- ``steps`` — the *current* attempt's stage report (replaced each advance);
- ``counts`` — rows **proven deleted** by one atomic owner transaction or one
  SQLite site marker (monotonic, ``max`` merge only protects committed
  receipts from a later zero-row retry);
- ``unknown_counts`` — count keys whose historical value cannot be recovered
  (pre-manifest attempts, or a manifest rewritten by the pre-fix upgrade
  before any receipt was recorded). They are never reported as zero.

Scope authority:

- ``scope_kind='detail'`` (v35) means the durable per-Run scope lives in
  ``thread_deletion_runs`` (v36). Reads/writes are paged by ``SCOPE_BATCH``;
  the number of Runs is not limited by the legacy 512-id manifest parser.
- ``manifest`` remains only for pre-v35 rows; ``revoke`` upgrades them to the
  detail scope and persists their historical-unknown classification in the
  same ledger transaction that flips ``scope_kind``.
- ``complete`` deletes the Run rows and writes ``completed`` in one
  transaction, gated on the Thread tombstone, ``report_operations.open = 0``,
  every scope row being ``purged``, and no Run row outside the scope.
"""
from __future__ import annotations

import json

import pymysql

from Agent.core.contracts import ErrorCode, ThreadStatus, utc_now
from Agent.core.contracts.errors import HarnessRuntimeError

from Agent.runtime.thread_deletion import (DELETION_BLOCKED_REASONS, DELETION_PHASES,
                                           DELETION_VERSION, SCOPE_BATCH,
                                           SCOPE_KIND_DETAIL, SCOPE_PAGE_LIMIT,
                                           CompletionBlocked, ThreadDeletionRecord,
                                           ThreadScopeRun, _OWNER_COUNT_KEYS,
                                           deletion_id)

from .connection import PersistenceConnectionPool

__all__ = ["MySqlThreadDeletionStore"]

_COLUMNS = ("thread_id,deletion_id,user_id,phase,steps,counts,failures,"
            "attempts,manifest,unknown_counts,scope_kind,blocked_reason,"
            "created_at,updated_at,completed_at")
_MANIFEST_LIMIT = 512


def _manifest(value):
    """None means pre-manifest (legacy); an explicit empty list is a fact."""
    if value is None:
        return None
    try:
        payload = json.loads(value) if isinstance(value, str) else value
        runs = payload.get("runs")
        if (not isinstance(payload, dict) or payload.get("version") != DELETION_VERSION
                or not isinstance(runs, list) or len(runs) > _MANIFEST_LIMIT
                or len(set(runs)) != len(runs)
                or any(not isinstance(item, str) or not 1 <= len(item) <= 64
                       for item in runs)):
            raise ValueError()
    except (TypeError, ValueError, AttributeError):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.CHECKPOINT_FAILURE,
            message="会话删除清单不可读，访问已撤销，清理需核对",
            details={"reason": "deletion_ledger_invalid"}) from None
    return tuple(runs)


def _manifest_json(runs):
    return json.dumps({"version": DELETION_VERSION, "runs": list(runs)},
                      ensure_ascii=False, sort_keys=True)


def _unknown(value):
    if value is None:
        return ()
    try:
        items = json.loads(value) if isinstance(value, str) else value
        if (not isinstance(items, list) or len(items) > 32
                or any(not isinstance(item, str) or not 1 <= len(item) <= 64
                       for item in items)
                or len(set(items)) != len(items)):
            raise ValueError()
    except (TypeError, ValueError):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.CHECKPOINT_FAILURE,
            message="会话删除未知计数不可读，访问已撤销，清理需核对",
            details={"reason": "deletion_ledger_invalid"}) from None
    return tuple(items)


def _scope_kind(value):
    if value is None:
        return None
    if value != SCOPE_KIND_DETAIL:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.CHECKPOINT_FAILURE,
            message="会话删除范围类型不可读，访问已撤销，清理需核对",
            details={"reason": "deletion_ledger_invalid"})
    return value


def _record(row):
    if row is None:
        return None
    try:
        steps = json.loads(row[4]) if row[4] else {}
        counts = json.loads(row[5]) if row[5] else {}
        failures = json.loads(row[6]) if row[6] else []
        attempts = int(row[7]) if row[7] is not None else 0
        legacy = row[5] is None or row[6] is None or row[7] is None
        if (not isinstance(steps, dict) or not isinstance(counts, dict)
                or not isinstance(failures, list) or row[3] not in DELETION_PHASES
                or any(not isinstance(item, dict) for item in failures)
                or any(type(value) is not int or value < 0 for value in counts.values())
                or attempts < 0):
            raise ValueError()
        manifest = _manifest(row[8])
        unknown_counts = _unknown(row[9])
        scope_kind = _scope_kind(row[10])
    except (TypeError, ValueError):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.CHECKPOINT_FAILURE,
            message="会话删除台账不可读，访问已撤销，清理需核对",
            details={"reason": "deletion_ledger_invalid"}) from None
    return ThreadDeletionRecord(
        thread_id=row[0], deletion_id=row[1], user_id=row[2], phase=row[3],
        steps=steps, counts=counts, failures=failures, attempts=attempts,
        legacy=legacy, manifest=manifest, unknown_counts=unknown_counts,
        scope_kind=scope_kind, blocked_reason=row[11], created_at=row[12],
        updated_at=row[13], completed_at=row[14])


def _history_unknown(current):
    """Count keys whose historical value the ledger can no longer prove.

    Only pre-v35 rows with a prior attempt are classified. A ledger that was
    already switched to the detail scope carries its classification forward.
    The second condition covers rows rewritten by the pre-fix upgrade path
    (manifest non-NULL, but no steps/counts/failures at all): the coordinator
    exited before any receipt, so no per-owner total was ever recorded.
    """
    if current.scope_kind is not None or current.attempts <= 0:
        return ()
    if current.manifest is None:
        return tuple(_OWNER_COUNT_KEYS) + ("run_rows",)
    if (current.manifest and not current.counts and not current.steps
            and not current.failures):
        return tuple(_OWNER_COUNT_KEYS) + ("run_rows",)
    return ()


def _merge_counts(current, incoming):
    """Cumulative deletion counts never decrease; invalid values are rejected."""
    merged = dict(current)
    for key, value in incoming.items():
        if not isinstance(key, str) or type(value) is not int or value < 0:
            raise ValueError("deletion counts must be non-negative integers")
        merged[key] = max(merged.get(key, 0), value)
    return merged


def _merge_unknown(current, incoming):
    return tuple(sorted(set(current) | set(incoming)))


def _merge_manifest(current, incoming):
    runs = list(current or ())
    seen = set(runs)
    for item in incoming:
        if item not in seen:
            runs.append(item)
            seen.add(item)
    if len(runs) > _MANIFEST_LIMIT:
        raise ValueError("deletion manifest is too large")
    return tuple(sorted(runs))


class MySqlThreadDeletionStore:
    def __init__(self, pool: PersistenceConnectionPool) -> None:
        self._pool = pool

    # ── revocation and scope upgrade ─────────────────────────────────────
    def revoke(self, thread_id, actor_user_id):
        """Revoke access, ensure the durable scope, then upgrade the ledger.

        The Thread tombstone is its own transaction (the access authority must
        not wait behind a ledger row another cleaner holds). Scope rows are
        additive and inserted in bounded chunks; ``scope_kind='detail'`` is
        committed only after every snapshot Run has a scope row, so a crash
        before that commit leaves the ledger on its previous path and the
        retry repeats the idempotent upsert.
        """
        with self._pool.transaction() as cursor:
            cursor.execute(
                "SELECT status,user_id,deleted_at FROM threads WHERE thread_id=%s FOR UPDATE",
                (thread_id,))
            thread = cursor.fetchone()
            if thread is None:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.THREAD_NOT_FOUND, message="Thread 不存在")
            if thread[1] != actor_user_id:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.THREAD_FORBIDDEN, message="无权删除该 Thread")
            now = utc_now().isoformat()
            if thread[0] != ThreadStatus.DELETED.value:
                cursor.execute(
                    "UPDATE threads SET status=%s,deleted_at=%s,display_metadata=%s,"
                    "current_run_summary=NULL,updated_at=%s WHERE thread_id=%s",
                    (ThreadStatus.DELETED.value, now, "{}", now, thread_id))
            else:
                cursor.execute(
                    "UPDATE threads SET display_metadata=%s,current_run_summary=NULL "
                    "WHERE thread_id=%s", ("{}", thread_id))

        current = self.get(thread_id)
        if current is not None and current.phase == "completed":
            return current
        self._ensure_current_run_scope(thread_id)
        if current is not None and current.manifest:
            self.ensure_scope(thread_id, current.manifest)
        return self._upgrade_ledger(thread_id, actor_user_id)

    def _ensure_current_run_scope(self, thread_id):
        after_created, after_run = "", ""
        while True:
            with self._pool.connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute(
                        "SELECT run_id,created_at FROM runs WHERE thread_id=%s "
                        "AND (created_at>%s OR (created_at=%s AND run_id>%s)) "
                        "ORDER BY created_at,run_id LIMIT %s",
                        (thread_id, after_created, after_created, after_run,
                         SCOPE_BATCH))
                    rows = cursor.fetchall()
            if not rows:
                return
            self.ensure_scope(thread_id, [row[0] for row in rows])
            after_created, after_run = rows[-1][1], rows[-1][0]
            if len(rows) < SCOPE_BATCH:
                return

    def _upgrade_ledger(self, thread_id, actor_user_id):
        last_error = None
        for attempt in range(3):
            try:
                return self._upgrade_ledger_once(thread_id, actor_user_id)
            except pymysql.err.OperationalError as error:
                if not error.args or error.args[0] != 1213 or attempt == 2:
                    raise
                last_error = error
        assert last_error is not None
        raise last_error

    def _upgrade_ledger_once(self, thread_id, actor_user_id):
        with self._pool.transaction() as cursor:
            cursor.execute(f"SELECT {_COLUMNS} FROM thread_deletions "
                           "WHERE thread_id=%s FOR UPDATE", (thread_id,))
            row = cursor.fetchone()
            now = utc_now().isoformat()
            if row is None:
                cursor.execute(
                    "INSERT INTO thread_deletions (thread_id,deletion_id,user_id,"
                    "phase,steps,counts,failures,attempts,manifest,unknown_counts,"
                    "scope_kind,created_at,updated_at) "
                    "VALUES (%s,%s,%s,'revoked',%s,%s,%s,0,NULL,%s,'detail',%s,%s)",
                    (thread_id, deletion_id(thread_id), actor_user_id, "{}", "{}",
                     "[]", "[]", now, now))
                cursor.execute(f"SELECT {_COLUMNS} FROM thread_deletions "
                               "WHERE thread_id=%s", (thread_id,))
                record = _record(cursor.fetchone())
                self._after_scope_upgrade()
                return record
            current = _record(row)
            if current.phase == "completed":
                return current
            historical = _history_unknown(current)
            merged_unknown = _merge_unknown(current.unknown_counts, historical)
            if (current.scope_kind != SCOPE_KIND_DETAIL
                    or current.manifest is not None
                    or merged_unknown != current.unknown_counts):
                cursor.execute(
                    "UPDATE thread_deletions SET manifest=NULL,unknown_counts=%s,"
                    "scope_kind='detail',updated_at=%s "
                    "WHERE thread_id=%s AND phase<>'completed'",
                    (json.dumps(list(merged_unknown), ensure_ascii=False),
                     now, thread_id))
                cursor.execute(f"SELECT {_COLUMNS} FROM thread_deletions "
                               "WHERE thread_id=%s", (thread_id,))
                current = _record(cursor.fetchone())
            self._after_scope_upgrade()
            return current

    def _after_scope_upgrade(self):
        """No production effect; upgrade crash-window tests pause here."""

    # ── durable per-Run scope ────────────────────────────────────────────
    def ensure_scope(self, thread_id, run_ids):
        """Idempotently add Run ids to the paged scope (bounded chunks)."""
        ids, seen = [], set()
        for item in run_ids:
            if (isinstance(item, str) and 1 <= len(item) <= 64
                    and item not in seen):
                seen.add(item)
                ids.append(item)
        if not ids:
            return 0
        now = utc_now().isoformat()
        for start in range(0, len(ids), SCOPE_BATCH):
            chunk = ids[start:start + SCOPE_BATCH]
            with self._pool.transaction() as cursor:
                cursor.execute(
                    "SELECT COALESCE(MAX(ordinal),-1)+1 FROM thread_deletion_runs "
                    "WHERE thread_id=%s", (thread_id,))
                base = int(cursor.fetchone()[0])
                cursor.executemany(
                    "INSERT INTO thread_deletion_runs (thread_id,run_id,ordinal,"
                    "state,updated_at) VALUES (%s,%s,%s,'pending',%s) "
                    "ON DUPLICATE KEY UPDATE run_id=VALUES(run_id)",
                    [(thread_id, run_id, base + offset, now)
                     for offset, run_id in enumerate(chunk)])
        return len(ids)

    def scope_page(self, thread_id, *, after_ordinal, after_run_id, limit):
        if (isinstance(limit, bool) or not isinstance(limit, int)
                or not 1 <= limit <= SCOPE_PAGE_LIMIT):
            raise ValueError("scope page limit is out of bounds")
        with self._pool.connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT run_id,ordinal,state,site_rows,retirement_markers,"
                    "stage_unknown,tool_unknown,counts_known "
                    "FROM thread_deletion_runs WHERE thread_id=%s "
                    "AND (ordinal>%s OR (ordinal=%s AND run_id>%s)) "
                    "ORDER BY ordinal,run_id LIMIT %s",
                    (thread_id, after_ordinal, after_ordinal, after_run_id,
                     limit))
                rows = cursor.fetchall()
        return [ThreadScopeRun(run_id=row[0], ordinal=row[1], state=row[2],
                               site_rows=row[3], retirement_markers=row[4],
                               stage_unknown=row[5], tool_unknown=row[6],
                               counts_known=row[7]) for row in rows]

    def scope_counts(self, thread_id):
        with self._pool.connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT COUNT(*),COALESCE(SUM(state='purged'),0),"
                    "COALESCE(SUM(state='pending'),0),"
                    "COALESCE(SUM(state='unproven'),0) "
                    "FROM thread_deletion_runs WHERE thread_id=%s", (thread_id,))
                row = cursor.fetchone()
        return {"runs": int(row[0]), "purged": int(row[1]),
                "pending": int(row[2]), "unproven": int(row[3])}

    def scope_totals(self, thread_id):
        with self._pool.connection() as conn:
            with conn.cursor() as cursor:
                return self._scope_totals(cursor, thread_id)

    @staticmethod
    def _scope_totals(cursor, thread_id):
        cursor.execute(
            "SELECT COALESCE(SUM(site_rows),0),"
            "COALESCE(SUM(retirement_markers),0),"
            "COALESCE(SUM(stage_unknown),0),COALESCE(SUM(tool_unknown),0),"
            "COALESCE(SUM(counts_known=0),0) "
            "FROM thread_deletion_runs WHERE thread_id=%s", (thread_id,))
        row = cursor.fetchone()
        return {"site_rows": int(row[0]), "retirement_markers": int(row[1]),
                "stage_unknown": int(row[2]), "tool_unknown": int(row[3]),
                "legacy_markers": int(row[4])}

    def record_scope_page(self, thread_id, entries):
        entries = list(entries)
        if len(entries) > SCOPE_BATCH:
            raise ValueError("scope page entries exceed the batch bound")
        now = utc_now().isoformat()
        with self._pool.transaction() as cursor:
            for entry in entries:
                (run_id, state, site_rows, retirement_markers, stage_unknown,
                 tool_unknown, counts_known) = entry
                if state not in {"purged", "pending", "unproven"}:
                    raise ValueError("unknown scope state")
                values = (state, site_rows, retirement_markers, stage_unknown,
                          tool_unknown, counts_known, now, thread_id, run_id)
                if state == "purged":
                    cursor.execute(
                        "UPDATE thread_deletion_runs SET state=%s,site_rows=%s,"
                        "retirement_markers=%s,stage_unknown=%s,tool_unknown=%s,"
                        "counts_known=%s,updated_at=%s "
                        "WHERE thread_id=%s AND run_id=%s", values)
                else:
                    cursor.execute(
                        "UPDATE thread_deletion_runs SET state=%s,site_rows=%s,"
                        "retirement_markers=%s,stage_unknown=%s,tool_unknown=%s,"
                        "counts_known=%s,updated_at=%s "
                        "WHERE thread_id=%s AND run_id=%s AND state<>'purged'",
                        values)

    def after_batch(self, thread_id, batch_index, counts):
        """No production effect; batch-boundary tests pause here."""

    def get(self, thread_id):
        with self._pool.connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(f"SELECT {_COLUMNS} FROM thread_deletions WHERE thread_id=%s",
                               (thread_id,))
                return _record(cursor.fetchone())

    def advance(self, thread_id, *, phase, steps, counts=None, failure=None,
                attempt=False, manifest=None, unknown=None):
        """Current steps are replaced; counts, unknown and manifest accumulate."""
        if phase not in DELETION_PHASES:
            raise ValueError("unknown deletion phase")
        if failure is not None and failure not in DELETION_BLOCKED_REASONS:
            raise ValueError("unknown deletion blocked reason")
        if not isinstance(steps, dict):
            raise ValueError("deletion steps must be a mapping")
        with self._pool.transaction() as cursor:
            current = self._lock(cursor, thread_id)
            if current.phase == "completed":
                return current
            now = utc_now().isoformat()
            attempts = current.attempts + (1 if attempt else 0)
            merged_counts = _merge_counts(current.counts, counts or {})
            merged_unknown = _merge_unknown(current.unknown_counts, unknown or ())
            if manifest is not None and current.scope_kind != SCOPE_KIND_DETAIL:
                merged_manifest = _merge_manifest(current.manifest, manifest)
                if merged_manifest != current.manifest:
                    self._write_manifest(cursor, thread_id, merged_manifest)
            failures = list(current.failures)
            if phase == "blocked" and failure is not None:
                failures.append({"attempt": max(attempts, 1), "reason": failure,
                                 "at": now})
                failures = failures[-8:]
            completed_at = now if phase == "completed" else current.completed_at
            # A manifest-only advance keeps the current blocked reason; only a
            # new failure or a non-blocked phase changes it.
            if phase == "blocked":
                reason = failure if failure is not None else current.blocked_reason
            else:
                reason = None
            cursor.execute(
                "UPDATE thread_deletions SET phase=%s,steps=%s,counts=%s,failures=%s,"
                "attempts=%s,unknown_counts=%s,blocked_reason=%s,updated_at=%s,"
                "completed_at=%s WHERE thread_id=%s",
                (phase, json.dumps(steps, ensure_ascii=False, sort_keys=True),
                 json.dumps(merged_counts, ensure_ascii=False, sort_keys=True),
                 json.dumps(failures, ensure_ascii=False), attempts,
                 json.dumps(list(merged_unknown), ensure_ascii=False), reason,
                 now, completed_at, thread_id))
            cursor.execute(f"SELECT {_COLUMNS} FROM thread_deletions WHERE thread_id=%s",
                           (thread_id,))
            return _record(cursor.fetchone())

    def apply(self, thread_id, *, steps, step_name, operation, unknown=()):
        """Run one owner delete and persist its receipt in the same transaction.

        ``operation(cursor)`` must return ``(step_values, counts)``. A crash
        rolls back both the owner rows and the receipt, so a retry either sees
        the committed count or redoes the whole delete — never a half fact.
        """
        if not isinstance(step_name, str) or not step_name:
            raise ValueError("owner step name is required")
        if not callable(operation):
            raise ValueError("owner operation must be callable")
        with self._pool.transaction() as cursor:
            current = self._lock(cursor, thread_id)
            if current.phase == "completed":
                return current
            value = operation(cursor)
            self._after_owner_delete()
            if (not isinstance(value, (tuple, list)) or len(value) != 2
                    or not isinstance(value[0], dict) or not isinstance(value[1], dict)):
                raise TypeError("owner operation must return (step, counts)")
            step_values, incoming = value
            steps = {**(steps or {}), step_name: step_values}
            merged_counts = _merge_counts(current.counts, incoming)
            merged_unknown = _merge_unknown(current.unknown_counts, unknown or ())
            now = utc_now().isoformat()
            cursor.execute(
                "UPDATE thread_deletions SET phase='cleaning',steps=%s,counts=%s,"
                "unknown_counts=%s,updated_at=%s WHERE thread_id=%s AND phase<>'completed'",
                (json.dumps(steps, ensure_ascii=False, sort_keys=True),
                 json.dumps(merged_counts, ensure_ascii=False, sort_keys=True),
                 json.dumps(list(merged_unknown), ensure_ascii=False),
                 now, thread_id))
            cursor.execute(f"SELECT {_COLUMNS} FROM thread_deletions WHERE thread_id=%s",
                           (thread_id,))
            return _record(cursor.fetchone())

    def complete(self, thread_id, *, steps, counts=None, unknown=()):
        """Delete the Run rows and commit ``completed`` atomically.

        Preconditions are checked under the ledger lock: a complete scope (for
        the detail kind, every row purged and every Run row inside the scope),
        the Thread tombstone, and no open report operation. A failure raises
        ``CompletionBlocked`` and commits nothing, so the retry basis survives.
        """
        with self._pool.transaction() as cursor:
            current = self._lock(cursor, thread_id)
            if current.phase == "completed":
                return current
            detail_totals = None
            if current.scope_kind == SCOPE_KIND_DETAIL:
                cursor.execute(
                    "SELECT COUNT(*),COALESCE(SUM(state='purged'),0) "
                    "FROM thread_deletion_runs WHERE thread_id=%s",
                    (thread_id,))
                total, purged = (int(value) for value in cursor.fetchone())
                if total != purged:
                    raise CompletionBlocked("scope_incomplete",
                                            open_reports=total - purged)
                cursor.execute(
                    "SELECT COUNT(*) FROM runs r LEFT JOIN thread_deletion_runs s "
                    "ON s.thread_id=r.thread_id AND s.run_id=r.run_id "
                    "WHERE r.thread_id=%s AND s.run_id IS NULL", (thread_id,))
                if int(cursor.fetchone()[0]):
                    raise CompletionBlocked("scope_incomplete")
                detail_totals = self._scope_totals(cursor, thread_id)
            elif current.manifest is None:
                raise CompletionBlocked("scope_unproven")
            cursor.execute("SELECT status FROM threads WHERE thread_id=%s LOCK IN SHARE MODE",
                           (thread_id,))
            thread = cursor.fetchone()
            if thread is None or thread[0] != ThreadStatus.DELETED.value:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.CHECKPOINT_FAILURE,
                    message="会话墓碑已丢失，完成清理未提交",
                    details={"reason": "thread_not_deleted"})
            cursor.execute(
                "SELECT COUNT(*) FROM report_operations WHERE thread_id=%s AND status='open'",
                (thread_id,))
            open_reports = int(cursor.fetchone()[0])
            if open_reports:
                raise CompletionBlocked("report_open_remaining",
                                        open_reports=open_reports)
            now = utc_now().isoformat()
            cursor.execute("DELETE FROM runs WHERE thread_id=%s", (thread_id,))
            rows = int(cursor.rowcount or 0)
            cursor.execute("SELECT COUNT(*) FROM runs WHERE thread_id=%s", (thread_id,))
            if cursor.fetchone()[0]:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.CHECKPOINT_FAILURE,
                    message="Run 行未被完整删除，完成清理未提交",
                    details={"reason": "runs_remaining"})
            self._after_runs_delete()
            steps = {**(steps or {}),
                     "runs": {"rows": rows, "deleted_last": True}}
            final_counts = {**(counts or {}), "run_rows": rows}
            if detail_totals is not None:
                final_counts["site_rows"] = detail_totals["site_rows"]
                final_counts["site_retirement_markers"] = detail_totals[
                    "retirement_markers"]
            merged_counts = _merge_counts(current.counts, final_counts)
            merged_unknown = _merge_unknown(current.unknown_counts, unknown or ())
            cursor.execute(
                "UPDATE thread_deletions SET phase='completed',steps=%s,counts=%s,"
                "unknown_counts=%s,blocked_reason=NULL,updated_at=%s,completed_at=%s "
                "WHERE thread_id=%s AND phase<>'completed'",
                (json.dumps(steps, ensure_ascii=False, sort_keys=True),
                 json.dumps(merged_counts, ensure_ascii=False, sort_keys=True),
                 json.dumps(list(merged_unknown), ensure_ascii=False), now, now,
                 thread_id))
            cursor.execute(f"SELECT {_COLUMNS} FROM thread_deletions WHERE thread_id=%s",
                           (thread_id,))
            return _record(cursor.fetchone())

    def _after_owner_delete(self):
        """No production effect; crash-window tests pause here."""

    def _after_runs_delete(self):
        """No production effect; crash-window tests pause here."""

    @staticmethod
    def _lock(cursor, thread_id):
        cursor.execute(f"SELECT {_COLUMNS} FROM thread_deletions WHERE thread_id=%s FOR UPDATE",
                       (thread_id,))
        current = _record(cursor.fetchone())
        if current is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.CHECKPOINT_FAILURE,
                message="会话删除台账缺失，访问已撤销，清理需核对",
                details={"reason": "deletion_ledger_missing"})
        return current

    @staticmethod
    def _write_manifest(cursor, thread_id, runs):
        cursor.execute(
            "UPDATE thread_deletions SET manifest=%s "
            "WHERE thread_id=%s AND phase<>'completed' AND scope_kind IS NULL",
            (_manifest_json(runs), thread_id))
