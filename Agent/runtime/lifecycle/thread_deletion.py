"""Thread deletion: revoke access first, then drain and clean each owner.

Thread deletion is not Run retirement. Retirement preserves the archive,
transcript, fees, events and reports; deletion removes the thread's private
execution data and conversation. This coordinator therefore uses a separate
ledger and a separate site purge, never ``retire_run``.

Contract summary:

1. the Thread row is marked DELETED (the single access authority) and the
   deletion intent, including the **work manifest** of Run ids, is persisted in
   ``thread_deletions`` before any physical cleanup;
2. nonterminal Runs are cancelled; each Run site is purged only while holding
   the same OS Run lock used by execution/recovery. The SQLite marker written
   in the same transaction as the row deletion is the only site receipt: a
   retry reads it back instead of trusting this process's memory, so a Run row
   that is already gone still yields its deleted rows and unknown counts;
3. MySQL owner deletions and their counts commit in the same transaction
   (``apply``); a crash rolls both back. Final Run-row deletion, the
   ``report_operations`` open gate and the ``completed`` ledger row commit in
   one transaction (``complete``), so "Runs gone but ledger not completed"
   is unreachable;
4. reports are retained (not deleted) but no longer discoverable/readable for
   the deleted Thread, and ``model_usage`` events are retained for fee
   reconciliation;
5. a blocked run or failed owner leaves ``phase=blocked`` with completed steps;
   access is already revoked, and a repeat request resumes from the manifest.

Counts are *proven deleted rows*: each key is written by exactly one atomic
owner transaction or by a single SQLite site marker. ``max`` merging only
prevents a later retry that deletes 0 rows from erasing an earlier receipt.
Facts that cannot be proven (a pre-manifest attempt) go to ``unknown_counts``
and are never reported as zero.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass, field
from typing import Protocol

from Agent.core.contracts import ErrorCode, RunStatus
from Agent.core.contracts.errors import HarnessRuntimeError
from Agent.runtime.checkpointing.checkpoint import checkpoint_thread_id

_LOG = logging.getLogger(__name__)

DELETION_VERSION = 2
DELETION_PHASES = frozenset({"revoked", "draining", "cleaning", "completed", "blocked"})
DELETION_BLOCKED_REASONS = frozenset({
    "execution_still_active", "site_purge_failed", "owner_cleanup_failed",
    "site_mismatch", "run_not_cancelled", "report_open_remaining",
    "scope_unproven", "site_receipt_conflict", "scope_incomplete",
})
_TERMINAL = frozenset({RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED})
_SITE_POLL_SECONDS = 0.05
# The legacy manifest parser's bound. It limits one legacy JSON document; new
# deletion scopes live in ``thread_deletion_runs`` and are paged by
# ``SCOPE_BATCH`` instead of being capped at this number.
_MANIFEST_LIMIT = 512
SCOPE_KIND_DETAIL = "detail"
SCOPE_BATCH = 128
SCOPE_PAGE_LIMIT = 256

# Durable owner count keys whose historical value is unknowable for a ledger
# written before owner deletes and receipts shared one transaction.
_OWNER_COUNT_KEYS = ("archive_entries", "archive_heads", "transcript_messages",
                     "summary_rows", "research_rows", "draft_rows",
                     "events_deleted", "retirement_rows",
                     "thread_counter_rows")


def deletion_id(thread_id):
    return hashlib.sha256(("thread-delete:" + thread_id).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ThreadSitePurge:
    checkpoints: int = 0
    writes: int = 0
    tool_receipts: int = 0
    stage_receipts: int = 0
    retirement_markers: int = 0
    # None means a legacy marker did not persist the count; it is not zero.
    tool_unknown: int | None = 0
    stage_unknown: int | None = 0

    @property
    def rows(self):
        return (self.checkpoints + self.writes + self.tool_receipts
                + self.stage_receipts + self.retirement_markers)

    @property
    def counts_known(self):
        return self.stage_unknown is not None and self.tool_unknown is not None


@dataclass(frozen=True)
class ThreadSiteReceipt:
    """One Run's committed site-purge marker, bound to Thread and deletion."""
    run_id: str
    thread_id: str
    deletion_id: str
    purge: ThreadSitePurge

    def bound_to(self, thread_id, deletion_id):
        return (self.thread_id, self.deletion_id) == (thread_id, deletion_id)


class CompletionBlocked(Exception):
    """The atomic completion postcondition failed; nothing was committed."""

    def __init__(self, reason, *, open_reports=0):
        super().__init__(reason)
        self.reason = reason
        self.open_reports = open_reports


@dataclass(frozen=True)
class ThreadScopeRun:
    """One Run's durable position in a paged deletion scope."""
    run_id: str
    ordinal: int
    state: str
    site_rows: int | None = None
    retirement_markers: int | None = None
    stage_unknown: int | None = None
    tool_unknown: int | None = None
    counts_known: int | None = None


@dataclass(frozen=True)
class ThreadDeletionRecord:
    thread_id: str
    deletion_id: str
    user_id: str
    phase: str
    steps: dict
    counts: dict = field(default_factory=dict)
    failures: list = field(default_factory=list)
    attempts: int = 0
    legacy: bool = False
    manifest: tuple | None = None
    unknown_counts: tuple = ()
    scope_kind: str | None = None
    blocked_reason: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    completed_at: str | None = None


@dataclass(frozen=True)
class ThreadDeletionResult:
    thread_id: str
    deletion_id: str
    phase: str
    steps: dict
    counts: dict = field(default_factory=dict)
    failures: list = field(default_factory=list)
    attempts: int = 0
    legacy: bool = False
    manifest: tuple | None = None
    unknown_counts: tuple = ()
    scope_kind: str | None = None
    # A completed legacy row is returned as-is; its counts are historical,
    # not proof of a complete total, and are never rewritten.
    history_unproven: bool = False
    access_revoked: bool = True
    cleanup_complete: bool = False
    blocked_reason: str | None = None


class ThreadDeletionStore(Protocol):
    def revoke(self, thread_id, actor_user_id): ...
    def get(self, thread_id): ...
    def advance(self, thread_id, *, phase, steps, counts=None, failure=None,
                attempt=False, manifest=None, unknown=None): ...
    def apply(self, thread_id, *, steps, step_name, operation, unknown=()): ...
    def complete(self, thread_id, *, steps, counts=None, unknown=()): ...
    def ensure_scope(self, thread_id, run_ids): ...
    def scope_page(self, thread_id, *, after_ordinal, after_run_id, limit): ...
    def scope_counts(self, thread_id): ...
    def scope_totals(self, thread_id): ...
    def record_scope_page(self, thread_id, entries): ...
    def after_batch(self, thread_id, batch_index, counts): ...


@dataclass
class ThreadDeletionOwners:
    deletion_store: ThreadDeletionStore
    run_store: object
    transcript_repo: object
    summary_store: object
    planning_store: object
    research_store: object
    recovery_store: object
    event_store: object
    archive: object
    retirement_store: object
    report_store: object
    journal: object
    checkpoint_matches: object = None
    # 工具输出落盘外置 owner（目录树整体删除 + 文件计数证明）。
    # 文件系统 owner，不参与 MySQL 事务——与 recovery_store 同型的独立步。
    spill_store: object = None
    # 运行期录制目录 owner（data/runtime/recordings/<thread>/；
    # 冻结 fixture（tests/fixtures/replay）不在此范围，物理分离）。
    recordings_root: object = None
    # 长期记忆 owner（用户偏好事实）：删除 Thread 时按 provenance 回收
    # 指向该 Thread 的事实，异步独立步（见 _retract_memory）。
    user_memory: object = None


def _bounded(value):
    """Only JSON-safe scalar counts/flags may enter the deletion ledger."""
    if isinstance(value, bool) or type(value) is int:
        return value
    if isinstance(value, str):
        return value[:64]
    return 0


def _step(**values):
    return {key: _bounded(value) for key, value in values.items()}


def _archive_step(value):
    return {"entries": int(value.get("entries", 0)),
            "heads": int(value.get("heads", 0))}


def _archive_counts(value):
    entries = int(value.get("entries", 0))
    heads = int(value.get("heads", 0))
    return {"archive_entries": entries, "archive_heads": heads}


def _rows_step(value):
    return {"rows": int(value or 0)}


def _rows_counts(key):
    return lambda value: {key: int(value or 0)}


def _events_step(value):
    return {"deleted": int(value.get("deleted", 0)),
            "usage_retained": int(value.get("usage_retained", 0))}


def _events_counts(value):
    return {"events_deleted": int(value.get("deleted", 0))}


def _site_totals(receipts):
    receipts = list(receipts)
    return (sum(item.purge.rows for item in receipts),
            sum(item.purge.retirement_markers for item in receipts))


def _marker_unknown(receipts):
    return {"site_unknown_receipts"
            for item in receipts if not item.purge.counts_known}


def _delete_tree(root, thread_id) -> dict:
    """按 thread 删除目录树并复核不存在（fail-closed；同 SpillStore 语义）。"""
    import shutil
    from pathlib import Path as _Path

    target = _Path(str(root)) / _safe_segment(str(thread_id))
    if not target.exists():
        return {"deleted": False, "files": 0}
    files = sum(1 for _ in target.rglob("*") if _.is_file())
    shutil.rmtree(target)
    if target.exists():
        raise OSError(f"录制目录删除未完成: {target}")
    return {"deleted": True, "files": files}


def _safe_segment(segment: str) -> str:
    cleaned = "".join(ch for ch in segment if ch.isalnum() or ch in "-_")
    return cleaned or "_"


def _purged_entry(run_id, purge):
    return (run_id, "purged", purge.rows, purge.retirement_markers,
            purge.stage_unknown if purge.counts_known else None,
            purge.tool_unknown if purge.counts_known else None,
            1 if purge.counts_known else 0)


def _unproven_entry(run_id):
    return (run_id, "unproven", None, None, None, None, None)


def _site_counts(totals):
    return {"site_rows": totals["site_rows"],
            "site_retirement_markers": totals["retirement_markers"]}


@dataclass(frozen=True)
class _OwnerOperation:
    name: str
    owner: str
    method: str
    atomic_method: str
    render: object
    counts: object


_OWNER_OPERATIONS = (
    _OwnerOperation("archive", "archive", "purge_thread", "purge_thread_in",
                    _archive_step, _archive_counts),
    _OwnerOperation("transcript", "transcript_repo", "clear_thread",
                    "clear_thread_in", _rows_step, _rows_counts("transcript_messages")),
    _OwnerOperation("summaries", "summary_store", "clear_thread",
                    "clear_thread_in", _rows_step, _rows_counts("summary_rows")),
    _OwnerOperation("research", "research_store", "clear_thread",
                    "clear_thread_in", _rows_step, _rows_counts("research_rows")),
    _OwnerOperation("drafts", "planning_store", "clear_thread",
                    "clear_thread_in", _rows_step, _rows_counts("draft_rows")),
    _OwnerOperation("events", "event_store", "purge_thread", "purge_thread_in",
                    _events_step, _events_counts),
    _OwnerOperation("retirements", "retirement_store", "purge_thread",
                    "purge_thread_in", _rows_step, _rows_counts("retirement_rows")),
    # 跨 Thread 执行计数随 Thread 删除清理（行数与 Thread 一一对应）。
    _OwnerOperation("thread_counters", "run_store", "clear_thread_counters",
                    "clear_thread_counters_in", _rows_step,
                    _rows_counts("thread_counter_rows")),
)


class ThreadDeletionCoordinator:
    def __init__(self, owners: ThreadDeletionOwners, *, deadline_seconds=5.0):
        self._owners = owners
        self._deadline_seconds = deadline_seconds

    async def delete(self, *, thread_id, actor_user_id):
        record = self._owners.deletion_store.revoke(thread_id, actor_user_id)
        if record.phase == "completed":
            return self._result(record)
        if not await self._site_matches():
            steps = {"site": _step(blocked=True, reason="site_mismatch")}
            record = self._advance(thread_id, "blocked", steps, "site_mismatch",
                                   attempt=True)
            return self._result(record)
        if record.scope_kind == SCOPE_KIND_DETAIL:
            return await self._delete_detail(thread_id, record)
        return await self._delete_legacy(thread_id, record)

    async def _delete_legacy(self, thread_id, record):
        """Legacy manifest scope fallback (rows written before per-Run scope)."""
        steps = {}
        try:
            receipts = await self._receipts(thread_id)
        except HarnessRuntimeError:
            steps["site"] = _step(blocked=True, reason="site_purge_failed")
            record = self._advance(thread_id, "blocked", steps,
                                   "site_purge_failed", attempt=True)
            return self._result(record)

        runs = list(self._owners.run_store.list_by_thread(thread_id))
        run_map = {run.run_id: run for run in runs}
        previous_attempts = record.attempts

        # The manifest is the durable work scope. A pre-manifest ledger is
        # reconstructed from the Run rows that still exist plus the site
        # markers that already committed, then upgraded in one transaction.
        legacy = record.manifest is None
        scope = set(record.manifest or ())
        scope |= set(run_map)
        scope |= set(receipts)
        scope = sorted(scope)
        # Persist the union (monotonic in the ledger) so every marker is part
        # of the durable scope, not just of this process's memory.
        if record.manifest is None or set(scope) != set(record.manifest):
            record = self._advance(thread_id, record.phase, steps,
                                   manifest=tuple(scope))
            steps = dict(record.steps)
        scope = tuple(record.manifest or ())

        unproven = sorted(set(scope) - set(receipts) - set(run_map))
        steps["scope"] = _step(runs=len(scope), legacy=legacy,
                               recovered=len([item for item in scope if item in receipts]))
        if unproven:
            # Keep every receipt already proven; the missing Run is not zero.
            known = _site_totals(receipts.values())
            steps["site"] = _step(runs=len(receipts), rows=known[0],
                                  retirement_markers=known[1],
                                  blocked=True, reason="scope_unproven",
                                  unproven=len(unproven))
            record = self._advance(
                thread_id, "blocked", steps, "scope_unproven", attempt=True,
                counts={"site_rows": known[0],
                        "site_retirement_markers": known[1]},
                unknown=tuple(sorted(_marker_unknown(receipts.values()))))
            return self._result(record)

        for run in runs:
            if run.status not in _TERMINAL:
                try:
                    self._owners.run_store.transition(
                        run.run_id, expected_status=run.status,
                        target_status=RunStatus.CANCELLED,
                        error_code=ErrorCode.RUN_CANCELLED.value,
                        error_message="会话已删除")
                except HarnessRuntimeError as exc:
                    _LOG.warning("会话删除取消 Run 失败: thread=%s run=%s err=%s",
                                 thread_id, run.run_id, type(exc).__name__)
        record = self._advance(thread_id, "draining", steps, attempt=True)
        steps = dict(record.steps)

        deadline = asyncio.get_running_loop().time() + self._deadline_seconds
        proven = []
        recovered_runs = 0
        purged_runs = 0
        blocked = []
        for run_id in scope:
            receipt = receipts.get(run_id)
            if receipt is not None:
                if not receipt.bound_to(thread_id, record.deletion_id):
                    steps["site"] = _step(blocked=True, reason="site_receipt_conflict")
                    record = self._advance(thread_id, "blocked", steps,
                                           "site_receipt_conflict", attempt=True)
                    return self._result(record)
                proven.append(receipt)
                recovered_runs += 1
                continue
            run = run_map.get(run_id)
            if run is None:
                blocked.append(run_id)
                continue
            try:
                purge = await self._purge_site(run, thread_id, deadline,
                                               record.deletion_id)
                if purge is None:
                    blocked.append(run_id)
                    continue
                # The marker is the receipt: read it back and bind it instead
                # of trusting this process's in-memory counts.
                receipt = await self._receipt(run_id)
            except HarnessRuntimeError:
                blocked.append(run_id)
                continue
            if receipt is None or not receipt.bound_to(thread_id, record.deletion_id):
                steps["site"] = _step(blocked=True, reason="site_receipt_conflict")
                record = self._advance(thread_id, "blocked", steps,
                                       "site_receipt_conflict", attempt=True)
                return self._result(record)
            proven.append(receipt)
            purged_runs += 1

        site_rows = sum(item.purge.rows for item in proven)
        retirement_markers = sum(item.purge.retirement_markers for item in proven)
        unknown_stage = 0
        unknown_tool = 0
        legacy_marker = False
        for item in proven:
            if item.purge.counts_known:
                unknown_stage += item.purge.stage_unknown
                unknown_tool += item.purge.tool_unknown
            else:
                legacy_marker = True
        site_step = dict(runs=len(proven), rows=site_rows,
                         retirement_markers=retirement_markers,
                         recovered_runs=recovered_runs, purged_runs=purged_runs,
                         blocked_runs=len(blocked))
        site_step["unknown_stage"] = ("legacy_unavailable"
                                      if legacy_marker else unknown_stage)
        site_step["unknown_tool"] = ("legacy_unavailable"
                                     if legacy_marker else unknown_tool)
        steps["site"] = _step(**site_step)
        counts = {"site_rows": site_rows,
                  "site_retirement_markers": retirement_markers}
        unknown = set()
        if legacy_marker:
            unknown.add("site_unknown_receipts")
        if legacy and previous_attempts > 0:
            unknown.update(_OWNER_COUNT_KEYS)
            unknown.add("run_rows")
        if blocked:
            steps["runs"] = _step(rows=0, retained_for_active=len(blocked))
            record = self._advance(thread_id, "blocked", steps,
                                   "execution_still_active", counts=counts,
                                   unknown=tuple(sorted(unknown)))
            return self._result(record)

        steps, failed = self._clean_owners(thread_id, steps, unknown)
        if not failed:
            failed = await self._retract_memory(thread_id, steps)
        if failed:
            steps["runs"] = _step(rows=0, skipped_dependency=True)
            record = self._advance(thread_id, "blocked", steps,
                                   "owner_cleanup_failed", counts=counts,
                                   unknown=tuple(sorted(unknown)))
            return self._result(record)
        if steps["reports"].get("open"):
            steps["runs"] = _step(rows=0, skipped_open_reports=steps["reports"]["open"])
            record = self._advance(thread_id, "blocked", steps,
                                   "report_open_remaining", counts=counts,
                                   unknown=tuple(sorted(unknown)))
            return self._result(record)

        # Run rows and the completed receipt commit together; an open report
        # operation or a lost Thread tombstone aborts before any deletion.
        try:
            record = self._owners.deletion_store.complete(
                thread_id, steps=steps, counts=counts,
                unknown=tuple(sorted(unknown)))
        except CompletionBlocked as error:
            run_step = {"rows": 0, "blocked": True, "reason": error.reason}
            if error.reason == "report_open_remaining":
                run_step["skipped_open_reports"] = error.open_reports
            steps["runs"] = _step(**run_step)
            record = self._advance(thread_id, "blocked", steps, error.reason,
                                   counts=counts, unknown=tuple(sorted(unknown)))
            return self._result(record)
        except HarnessRuntimeError:
            steps["runs"] = _step(rows=0, failed=True, reason="owner_cleanup_failed")
            record = self._advance(thread_id, "blocked", steps,
                                   "owner_cleanup_failed", counts=counts,
                                   unknown=tuple(sorted(unknown)))
            return self._result(record)
        return self._result(record)

    async def _delete_detail(self, thread_id, record):
        """Paged deletion over the durable per-Run scope.

        One page bounds the site work, the MySQL progress transaction and the
        in-memory rows. The page state is a projection; the SQLite marker is
        still the proof and is re-verified before completion.
        """
        steps = {}
        unknown = set(record.unknown_counts or ())
        deadline = asyncio.get_running_loop().time() + self._deadline_seconds
        try:
            await self._scan_marker_scope(thread_id)
        except HarnessRuntimeError:
            steps["site"] = _step(blocked=True, reason="site_purge_failed")
            record = self._advance(thread_id, "blocked", steps,
                                   "site_purge_failed", attempt=True,
                                   unknown=tuple(sorted(unknown)))
            return self._result(record)
        self._cancel_runs(thread_id)
        record = self._advance(thread_id, "draining", steps, attempt=True,
                               unknown=tuple(sorted(unknown)))
        steps = dict(record.steps)

        after_ordinal, after_run_id = -1, ""
        batch_index = 0
        recovered = 0
        purged_now = 0
        blocked_reason = None
        while True:
            page = self._scope_page(thread_id, after_ordinal, after_run_id)
            if not page:
                break
            entries = []
            page_recovered = 0
            page_purged = 0
            for scope in page:
                if scope.state == "purged":
                    page_recovered += 1
                    continue
                receipt = await self._receipt(scope.run_id)
                if receipt is not None:
                    if not receipt.bound_to(thread_id, record.deletion_id):
                        blocked_reason = "site_receipt_conflict"
                        break
                    entries.append(_purged_entry(scope.run_id, receipt.purge))
                    page_recovered += 1
                    continue
                run = self._owners.run_store.get(scope.run_id)
                if run is None:
                    entries.append(_unproven_entry(scope.run_id))
                    continue
                try:
                    purge = await self._purge_site(run, thread_id, deadline,
                                                   record.deletion_id)
                    if purge is None:
                        continue
                    receipt = await self._receipt(scope.run_id)
                except HarnessRuntimeError as error:
                    reason = (error.error.details or {}).get("reason")
                    if reason == "site_receipt_conflict":
                        blocked_reason = "site_receipt_conflict"
                        break
                    continue
                if receipt is None or not receipt.bound_to(thread_id,
                                                           record.deletion_id):
                    blocked_reason = "site_receipt_conflict"
                    break
                entries.append(_purged_entry(scope.run_id, receipt.purge))
                page_purged += 1
            if entries:
                self._owners.deletion_store.record_scope_page(thread_id, entries)
            recovered += page_recovered
            purged_now += page_purged
            totals, scope_counts = self._detail_counts(thread_id)
            if totals["legacy_markers"]:
                unknown.add("site_unknown_receipts")
            steps = self._detail_steps(steps, totals, scope_counts, recovered,
                                       purged_now, batch_index + 1)
            record = self._advance(
                thread_id, "cleaning", steps,
                counts={"site_rows": totals["site_rows"],
                        "site_retirement_markers": totals["retirement_markers"]},
                unknown=tuple(sorted(unknown)))
            steps = dict(record.steps)
            self._owners.deletion_store.after_batch(
                thread_id, batch_index,
                {"site_rows": totals["site_rows"],
                 "purged": scope_counts["purged"],
                 "pending": scope_counts["pending"]})
            batch_index += 1
            if blocked_reason is not None:
                break
            after_ordinal, after_run_id = page[-1].ordinal, page[-1].run_id
            if len(page) < SCOPE_BATCH:
                break

        totals, scope_counts = self._detail_counts(thread_id)
        steps = self._detail_steps(steps, totals, scope_counts, recovered,
                                   purged_now, batch_index)
        if blocked_reason == "site_receipt_conflict":
            steps["site"] = {**steps.get("site", {}), "blocked": True,
                             "reason": "site_receipt_conflict"}
            record = self._advance(thread_id, "blocked", steps,
                                   "site_receipt_conflict",
                                   counts=_site_counts(totals),
                                   unknown=tuple(sorted(unknown)))
            return self._result(record)
        if scope_counts["unproven"] or scope_counts["pending"]:
            reason = ("scope_unproven" if scope_counts["unproven"]
                      else "execution_still_active")
            steps["site"] = {
                **steps.get("site", {}),
                "blocked": True, "reason": reason,
                "blocked_runs": scope_counts["unproven"] + scope_counts["pending"]}
            steps["runs"] = _step(rows=0,
                                  retained_for_active=scope_counts["pending"])
            record = self._advance(thread_id, "blocked", steps, reason,
                                   counts=_site_counts(totals),
                                   unknown=tuple(sorted(unknown)))
            return self._result(record)

        # The child rows are progress; a purged row without a matching marker
        # would be a store-level inconsistency. Re-verify the whole scope in
        # bounded pages before touching the Run rows.
        try:
            verified = await self._verify_scope_markers(thread_id,
                                                        record.deletion_id)
        except HarnessRuntimeError:
            verified = False
        if not verified:
            steps["site"] = {**steps.get("site", {}), "blocked": True,
                             "reason": "site_receipt_conflict"}
            record = self._advance(thread_id, "blocked", steps,
                                   "site_receipt_conflict",
                                   counts=_site_counts(totals),
                                   unknown=tuple(sorted(unknown)))
            return self._result(record)

        steps, failed = self._clean_owners(thread_id, steps, unknown)
        if not failed:
            failed = await self._retract_memory(thread_id, steps)
        if failed:
            steps["runs"] = _step(rows=0, skipped_dependency=True)
            record = self._advance(thread_id, "blocked", steps,
                                   "owner_cleanup_failed",
                                   counts=_site_counts(totals),
                                   unknown=tuple(sorted(unknown)))
            return self._result(record)
        if steps["reports"].get("open"):
            steps["runs"] = _step(rows=0,
                                  skipped_open_reports=steps["reports"]["open"])
            record = self._advance(thread_id, "blocked", steps,
                                   "report_open_remaining",
                                   counts=_site_counts(totals),
                                   unknown=tuple(sorted(unknown)))
            return self._result(record)
        try:
            record = self._owners.deletion_store.complete(
                thread_id, steps=steps, counts=_site_counts(totals),
                unknown=tuple(sorted(unknown)))
        except CompletionBlocked as error:
            run_step = {"rows": 0, "blocked": True, "reason": error.reason}
            if error.reason == "report_open_remaining":
                run_step["skipped_open_reports"] = error.open_reports
            steps["runs"] = _step(**run_step)
            record = self._advance(thread_id, "blocked", steps, error.reason,
                                   counts=_site_counts(totals),
                                   unknown=tuple(sorted(unknown)))
            return self._result(record)
        except HarnessRuntimeError:
            steps["runs"] = _step(rows=0, failed=True,
                                  reason="owner_cleanup_failed")
            record = self._advance(thread_id, "blocked", steps,
                                   "owner_cleanup_failed",
                                   counts=_site_counts(totals),
                                   unknown=tuple(sorted(unknown)))
            return self._result(record)
        return self._result(record)

    async def _scan_marker_scope(self, thread_id):
        reader = getattr(self._owners.journal, "thread_purge_receipt_page", None)
        if not callable(reader):
            return
        after = ""
        while True:
            page = await reader(thread_id, after_run_id=after, limit=SCOPE_BATCH)
            if not page:
                return
            self._owners.deletion_store.ensure_scope(
                thread_id, [item.run_id for item in page])
            after = page[-1].run_id
            if len(page) < SCOPE_BATCH:
                return

    def _cancel_runs(self, thread_id):
        cancel = getattr(self._owners.run_store, "cancel_thread_nonterminal", None)
        if callable(cancel):
            try:
                cancel(thread_id)
                return
            except Exception as exc:  # noqa: BLE001 — 回退逐条取消，但须留痕
                _LOG.warning("会话删除批量取消失败,回退逐条: thread=%s err=%s",
                             thread_id, type(exc).__name__)
        for run in self._owners.run_store.list_by_thread(thread_id):
            if run.status not in _TERMINAL:
                try:
                    self._owners.run_store.transition(
                        run.run_id, expected_status=run.status,
                        target_status=RunStatus.CANCELLED,
                        error_code=ErrorCode.RUN_CANCELLED.value,
                        error_message="会话已删除")
                except HarnessRuntimeError as exc:
                    _LOG.warning("会话删除取消 Run 失败: thread=%s run=%s err=%s",
                                 thread_id, run.run_id, type(exc).__name__)

    def _scope_page(self, thread_id, after_ordinal, after_run_id):
        page = self._owners.deletion_store.scope_page(
            thread_id, after_ordinal=after_ordinal,
            after_run_id=after_run_id, limit=SCOPE_BATCH)
        if not isinstance(page, (list, tuple)) or len(page) > SCOPE_BATCH:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.CHECKPOINT_FAILURE,
                message="删除范围分页不可用，访问已撤销",
                details={"reason": "scope_incomplete"})
        return list(page)

    def _detail_counts(self, thread_id):
        totals = self._owners.deletion_store.scope_totals(thread_id)
        scope_counts = self._owners.deletion_store.scope_counts(thread_id)
        return totals, scope_counts

    @staticmethod
    def _detail_steps(steps, totals, scope_counts, recovered, purged_now,
                      batches):
        unknown_stage = totals["stage_unknown"]
        unknown_tool = totals["tool_unknown"]
        if totals["legacy_markers"]:
            unknown_stage = "legacy_unavailable"
            unknown_tool = "legacy_unavailable"
        return {
            **steps,
            "scope": _step(kind=SCOPE_KIND_DETAIL, runs=scope_counts["runs"],
                           purged=scope_counts["purged"],
                           pending=scope_counts["pending"],
                           unproven=scope_counts["unproven"],
                           batches=batches),
            "site": _step(runs=scope_counts["purged"],
                          rows=totals["site_rows"],
                          retirement_markers=totals["retirement_markers"],
                          recovered_runs=recovered, purged_runs=purged_now,
                          blocked_runs=(scope_counts["pending"]
                                        + scope_counts["unproven"]),
                          unknown_stage=unknown_stage,
                          unknown_tool=unknown_tool),
        }

    async def _verify_scope_markers(self, thread_id, deletion_id_value):
        after_ordinal, after_run_id = -1, ""
        while True:
            page = self._scope_page(thread_id, after_ordinal, after_run_id)
            if not page:
                return True
            for scope in page:
                receipt = await self._receipt(scope.run_id)
                if (scope.state != "purged" or receipt is None
                        or not receipt.bound_to(thread_id, deletion_id_value)):
                    return False
                purge = receipt.purge
                if (scope.site_rows != purge.rows
                        or scope.retirement_markers != purge.retirement_markers
                        or scope.counts_known != (1 if purge.counts_known else 0)
                        or (purge.counts_known
                            and (scope.stage_unknown != purge.stage_unknown
                                 or scope.tool_unknown != purge.tool_unknown))):
                    return False
            after_ordinal, after_run_id = page[-1].ordinal, page[-1].run_id
            if len(page) < SCOPE_BATCH:
                return True

    # ── stages ──────────────────────────────────────────────────────────
    async def _site_matches(self):
        journal = self._owners.journal
        if (not callable(getattr(journal, "execution_guard", None))
                or not callable(getattr(journal, "purge_thread_run", None))):
            return False
        if self._owners.checkpoint_matches is None:
            return True
        try:
            return bool(await self._owners.checkpoint_matches())
        except Exception:
            return False

    async def _receipts(self, thread_id):
        reader = getattr(self._owners.journal, "thread_purge_receipts", None)
        if not callable(reader):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.CHECKPOINT_FAILURE,
                message="站点凭据不可读，会话访问已撤销",
                details={"reason": "site_purge_failed"})
        value = await reader(thread_id)
        if not isinstance(value, dict):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.CHECKPOINT_FAILURE,
                message="站点凭据格式不可用，会话访问已撤销",
                details={"reason": "site_purge_failed"})
        return value

    async def _receipt(self, run_id):
        reader = getattr(self._owners.journal, "thread_purge_receipt", None)
        if not callable(reader):
            return None
        return await reader(run_id)

    async def _purge_site(self, run, thread_id, deadline, deletion_id_value):
        loop = asyncio.get_running_loop()
        while True:
            context = self._owners.journal.execution_guard(run.run_id)
            try:
                await context.__aenter__()
                break
            except HarnessRuntimeError as error:
                reason = (error.error.details or {}).get("reason")
                if reason != "execution_site_busy" or loop.time() >= deadline:
                    if reason == "execution_site_busy":
                        raise HarnessRuntimeError.from_error(
                            code=ErrorCode.RUN_CANCELLED,
                            message="执行仍在退出，会话访问已撤销",
                            details={"reason": "execution_still_active"}) from None
                    raise
                await asyncio.sleep(_SITE_POLL_SECONDS)
        try:
            current = self._owners.run_store.get(run.run_id)
            if current is not None and current.status not in _TERMINAL:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.RUN_CANCELLED,
                    message="执行仍在退出，会话访问已撤销",
                    details={"reason": "execution_still_active"})
            return await self._owners.journal.purge_thread_run(
                run.run_id, checkpoint_thread_id(run.run_id),
                thread_id=thread_id, deletion_id=deletion_id_value)
        finally:
            await context.__aexit__(None, None, None)

    def _clean_owners(self, thread_id, steps, unknown):
        """Run-row deletion belongs to ``complete``; here every other owner."""
        failed = False
        apply = getattr(self._owners.deletion_store, "apply", None)
        for spec in _OWNER_OPERATIONS:
            owner = getattr(self._owners, spec.owner, None)
            if owner is None:
                # owner 未装配（如内存替身/旧装配无该 owner）＝该 owner 不
                # 持有数据，不是失败；生产装配经 ThreadDeletionOwners 显式
                # 注入，缺注入在装配期即暴露。
                continue
            atomic = getattr(owner, spec.atomic_method, None)
            if not callable(atomic) and not callable(
                    getattr(owner, spec.method, None)):
                # owner 在场但未实现该方法（内存替身/旧实现）：该 owner 不
                # 持有本类数据——记 skipped 而非 failed（生产 owner 均实现，
                # 缺方法在集成装配即暴露）。
                steps[spec.name] = _step(skipped=True,
                                         reason="owner_method_absent")
                continue
            try:
                if callable(apply) and callable(atomic):
                    def operation(cursor, atomic=atomic, spec=spec):
                        value = atomic(cursor, thread_id)
                        return spec.render(value), spec.counts(value)
                    record = apply(
                        thread_id, steps=steps, step_name=spec.name,
                        operation=operation,
                        unknown=tuple(sorted(unknown)))
                    steps = dict(record.steps)
                else:
                    # In-memory/test owner without a cursor seam: the delete
                    # and its receipt are two steps, so counts are best-effort.
                    value = getattr(owner, spec.method)(thread_id)
                    steps[spec.name] = _step(**spec.render(value))
                    record = self._advance(thread_id, "cleaning", steps,
                                           counts=spec.counts(value),
                                           unknown=tuple(sorted(unknown)))
                    steps = dict(record.steps)
            except Exception:
                failed = True
                steps[spec.name] = _step(failed=True, reason="owner_cleanup_failed")
        try:
            steps["recovery"] = _step(cleared=True)
            self._owners.recovery_store.clear(thread_id)
        except Exception:
            failed = True
            steps["recovery"] = _step(failed=True, reason="owner_cleanup_failed")
        recordings_root = getattr(self._owners, "recordings_root", None)
        if recordings_root is not None:
            # 按 thread 目录整体删除 + 文件计数证明（同 spill 模式）。
            try:
                proof = _delete_tree(recordings_root, thread_id)
                steps["recordings"] = _step(deleted=bool(proof.get("deleted")),
                                            files=proof["files"])
            except Exception:
                failed = True
                steps["recordings"] = _step(failed=True,
                                            reason="owner_cleanup_failed")
        spill_store = getattr(self._owners, "spill_store", None)
        if spill_store is not None:
            # 落盘目录按 thread 整体删除 + 文件计数证明（删除前后一致沿
            # 既有 owner 证明模式）；失败按 fail-closed 阻塞完成，重试幂等
            # （目录已删 → deleted=False, files=0）。
            try:
                proof = spill_store.delete_thread(thread_id)
                if not isinstance(proof, dict) or type(proof.get("files")) is not int:
                    raise TypeError("spill owner must return a proof mapping")
                steps["spill"] = _step(deleted=bool(proof.get("deleted")),
                                       files=proof["files"])
            except Exception:
                failed = True
                steps["spill"] = _step(failed=True, reason="owner_cleanup_failed")
        try:
            steps["reports"] = self._reports(thread_id)
        except Exception:
            failed = True
            steps["reports"] = _step(failed=True, reason="owner_cleanup_failed")
        return steps, failed

    async def _retract_memory(self, thread_id, steps) -> bool:
        """按 provenance 回收指向本 Thread 的长期记忆事实。

        owner 未装配/未实现回收方法时与 spill/recordings 同语义跳过；
        回收按 Thread 归属用户定点进行（不遍历其他用户），归属无法从
        任一 Run 解析但 Thread 确有 Run 时失败关闭（不可安全回收）；
        无 Run 的 Thread 不可能产生偏好事实，回收数自然为 0。
        返回 True 表示失败。
        """
        owner = getattr(self._owners, "user_memory", None)
        if owner is None:
            return False
        retract = getattr(owner, "retract_thread_facts", None)
        if not callable(retract):
            steps["memory_facts"] = _step(skipped=True,
                                          reason="owner_method_absent")
            return False
        try:
            runs = self._owners.run_store.list_by_thread(thread_id) or []
            # 按 Run 去重收集归属用户:正常数据同一 Thread 单用户;异常数据
            # 多用户时逐用户回收,不漏删也不越界删。
            user_ids: list[str] = []
            for run in runs:
                uid = (getattr(run, "user_id", None)
                       or getattr(run, "actor_user_id", None))
                if uid and str(uid) not in user_ids:
                    user_ids.append(str(uid))
            if not user_ids:
                if runs:
                    _LOG.warning("长期记忆回收失败: thread=%s 无法解析归属用户",
                                 thread_id)
                    steps["memory_facts"] = _step(
                        failed=True, reason="owner_cleanup_failed")
                    return True
                steps["memory_facts"] = _step(retracted=0)
                return False
            retracted = 0
            for uid in user_ids:
                value = await retract(uid, thread_id)
                if isinstance(value, bool) or not isinstance(value, int):
                    raise TypeError("memory owner must return an int retract count")
                retracted += value
        except Exception as exc:  # noqa: BLE001 — 与其他 owner 同语义：失败阻塞
            _LOG.warning("长期记忆回收失败: thread=%s err=%s",
                         thread_id, type(exc).__name__)
            steps["memory_facts"] = _step(failed=True,
                                          reason="owner_cleanup_failed")
            return True
        steps["memory_facts"] = _step(retracted=retracted)
        return False

    def _reports(self, thread_id):
        settled = self._owners.report_store.settle_thread(thread_id)
        if (not isinstance(settled, (list, tuple))
                or any(not isinstance(value, str) for value in settled)):
            raise TypeError("report owner must return a list of operation ids")
        counts = self._owners.report_store.retention_counts(thread_id)
        if not isinstance(counts, dict):
            raise TypeError("report retention counts must be a mapping")
        for key_name in ("plans", "revisions", "artifacts", "operations", "open"):
            if type(counts.get(key_name)) is not int or counts[key_name] < 0:
                raise TypeError("report retention counts must be non-negative ints")
        return _step(settled=len(settled),
                     **{key_name: counts[key_name] for key_name in (
                         "plans", "revisions", "artifacts", "operations", "open")})

    # ── ledger ──────────────────────────────────────────────────────────
    def _advance(self, thread_id, phase, steps, failure=None, counts=None,
                 attempt=False, manifest=None, unknown=None):
        return self._owners.deletion_store.advance(
            thread_id, phase=phase, steps=steps, counts=counts,
            failure=failure, attempt=attempt, manifest=manifest, unknown=unknown)

    def _result(self, record):
        return ThreadDeletionResult(
            thread_id=record.thread_id, deletion_id=record.deletion_id,
            phase=record.phase, steps=dict(record.steps),
            counts=dict(record.counts), failures=list(record.failures),
            attempts=record.attempts, legacy=record.legacy,
            manifest=record.manifest, unknown_counts=tuple(record.unknown_counts),
            scope_kind=record.scope_kind,
            history_unproven=(record.phase == "completed"
                              and record.scope_kind != SCOPE_KIND_DETAIL),
            access_revoked=True,
            cleanup_complete=record.phase == "completed",
            blocked_reason=record.blocked_reason)
