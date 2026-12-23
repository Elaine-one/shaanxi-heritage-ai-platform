"""Thread deletion coordinator: revoke first, drain, per-owner cleanup, phases.

 additions: the work manifest survives Run-row deletion, site counts come
from committed markers, owner deletes share the receipt transaction, and the
final Run deletion commits together with ``completed``.
"""
import asyncio
from dataclasses import replace

import pytest

from Agent.core.contracts import ErrorCode, RunStatus
from Agent.core.contracts.errors import HarnessRuntimeError
from Agent.runtime.execution.run_lifecycle import PersistedRun
from Agent.runtime.lifecycle.thread_deletion import (CompletionBlocked, ThreadDeletionCoordinator,
                                           ThreadDeletionOwners, ThreadDeletionRecord,
                                           ThreadSitePurge, ThreadSiteReceipt,
                                           deletion_id)

_SNAPSHOT = object()


def _receipt(run_id="run-1", *, thread="t-1", deletion=None,
             purge=None):
    return ThreadSiteReceipt(
        run_id=run_id, thread_id=thread,
        deletion_id=deletion or deletion_id(thread),
        purge=purge or ThreadSitePurge(checkpoints=2, writes=1, tool_receipts=1,
                                       stage_receipts=1))


class DeletionStore:
    def __init__(self):
        self.rows = {}
        self.revocations = 0
        self.run_store = None
        self.manifest = _SNAPSHOT
        self.initial_attempts = 0
        self.initial_legacy = False
        self.initial_counts = {}
        self.initial_unknown = ()
        self.open_reports = 0
        self.completions = 0
        self.complete_error = None

    def _snapshot(self, thread_id):
        if self.manifest is _SNAPSHOT:
            return tuple(sorted(run.run_id for run in self.run_store.list_by_thread(thread_id)))
        return self.manifest

    def revoke(self, thread_id, actor_user_id):
        self.revocations += 1
        current = self.rows.get(thread_id)
        if current is not None:
            return current
        record = ThreadDeletionRecord(
            thread_id=thread_id, deletion_id=deletion_id(thread_id),
            user_id=actor_user_id, phase="revoked", steps={},
            counts=dict(self.initial_counts), attempts=self.initial_attempts,
            legacy=self.initial_legacy, manifest=self._snapshot(thread_id),
            unknown_counts=tuple(self.initial_unknown))
        self.rows[thread_id] = record
        return record

    def get(self, thread_id):
        return self.rows.get(thread_id)

    @staticmethod
    def _merge(current, incoming):
        merged = dict(current)
        for key, value in (incoming or {}).items():
            merged[key] = max(merged.get(key, 0), int(value))
        return merged

    def advance(self, thread_id, *, phase, steps, counts=None, failure=None,
                attempt=False, manifest=None, unknown=None):
        current = self.rows[thread_id]
        if current.phase == "completed":
            return current
        failures = list(current.failures)
        attempts = current.attempts + (1 if attempt else 0)
        if phase == "blocked" and failure is not None:
            failures.append({"attempt": max(attempts, 1), "reason": failure})
        merged_manifest = current.manifest
        if manifest is not None:
            merged_manifest = tuple(sorted(set(current.manifest or ()) | set(manifest)))
        record = replace(
            current, phase=phase, steps=dict(steps),
            counts=self._merge(current.counts, counts),
            failures=failures, attempts=attempts, manifest=merged_manifest,
            unknown_counts=tuple(sorted(set(current.unknown_counts) | set(unknown or ()))),
            blocked_reason=failure if phase == "blocked" else None)
        self.rows[thread_id] = record
        return record

    def apply(self, thread_id, *, steps, step_name, operation, unknown=()):
        current = self.rows[thread_id]
        if current.phase == "completed":
            return current
        step, counts = operation(None)
        record = replace(
            current, phase="cleaning", steps={**steps, step_name: step},
            counts=self._merge(current.counts, counts),
            unknown_counts=tuple(sorted(set(current.unknown_counts) | set(unknown or ()))))
        self.rows[thread_id] = record
        return record

    def complete(self, thread_id, *, steps, counts=None, unknown=()):
        current = self.rows[thread_id]
        if current.phase == "completed":
            return current
        if self.complete_error is not None:
            raise self.complete_error
        if self.open_reports:
            raise CompletionBlocked("report_open_remaining",
                                    open_reports=self.open_reports)
        rows = self.run_store.clear_thread(thread_id)
        self.completions += 1
        record = replace(
            current, phase="completed",
            steps={**steps, "runs": {"rows": rows, "deleted_last": True}},
            counts=self._merge(current.counts, {**(counts or {}), "run_rows": rows}),
            unknown_counts=tuple(sorted(set(current.unknown_counts) | set(unknown or ()))),
            blocked_reason=None)
        self.rows[thread_id] = record
        return record


class RunStore:
    def __init__(self, runs):
        self.runs = {run.run_id: run for run in runs}
        self.transitions = []
        self.deletions = 0

    def list_by_thread(self, thread_id):
        return [run for run in self.runs.values() if run.thread_id == thread_id]

    def get(self, run_id):
        return self.runs.get(run_id)

    def transition(self, run_id, *, expected_status, target_status, **kwargs):
        run = self.runs.get(run_id)
        if run is None or run.status is not expected_status:
            return False
        self.transitions.append((run_id, target_status))
        self.runs[run_id] = replace(run, status=target_status)
        return True

    def clear_thread(self, thread_id):
        ids = [run.run_id for run in self.runs.values() if run.thread_id == thread_id]
        for run_id in ids:
            self.runs.pop(run_id, None)
        self.deletions += 1
        return len(ids)


class Journal:
    def __init__(self, *, busy=0, purge=None, error=None, receipts=None):
        self.busy = busy
        self.purge = purge or ThreadSitePurge(checkpoints=2, writes=1, tool_receipts=1,
                                              stage_receipts=1)
        self.error = error
        self.receipts = dict(receipts or {})
        self.calls = 0

    def execution_guard(self, run_id):
        journal = self

        class Guard:
            async def __aenter__(self):
                if journal.busy > 0:
                    journal.busy -= 1
                    raise HarnessRuntimeError.from_error(
                        code=ErrorCode.CHECKPOINT_FAILURE, message="busy",
                        details={"reason": "execution_site_busy"})
                return self

            async def __aexit__(self, *exc):
                return False

        return Guard()

    async def purge_thread_run(self, run_id, checkpoint_thread, *, thread_id, deletion_id):
        self.calls += 1
        if self.error is not None:
            raise self.error
        receipt = ThreadSiteReceipt(run_id=run_id, thread_id=thread_id,
                                    deletion_id=deletion_id, purge=self.purge)
        self.receipts[run_id] = receipt
        return self.purge

    async def thread_purge_receipt(self, run_id):
        return self.receipts.get(run_id)

    async def thread_purge_receipts(self, thread_id):
        return {run_id: receipt for run_id, receipt in self.receipts.items()
                if receipt.thread_id == thread_id}


class ReportStore:
    def __init__(self, settled=None, counts=None):
        self.settled = settled if settled is not None else []
        self.counts = dict(counts or {"plans": 1, "revisions": 1,
                                      "artifacts": 1, "operations": 1,
                                      "open": 0})
        self.calls = 0

    def settle_thread(self, thread_id):
        self.calls += 1
        return self.settled

    def retention_counts(self, thread_id):
        return dict(self.counts)


class Counters:
    def __init__(self, **values):
        self.values = values
        self.calls = 0

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        def method(*args, **kwargs):
            self.calls += 1
            base = name[:-3] if name.endswith("_in") else name
            value = self.values.get(name, self.values.get(base, 0))
            return value() if callable(value) else value
        return method


def _run(run_id="run-1", *, status=RunStatus.COMPLETED, thread="t-1"):
    return PersistedRun(run_id=run_id, thread_id=thread, user_id="u1",
                        status=status, created_at="2026-10-27T00:00:00+00:00",
                        updated_at="2026-10-27T00:00:00+00:00")


def _owners(*, runs=None, journal=None, reports=None, archive=None,
            checkpoint_matches=None, spill_store=None):
    owners = ThreadDeletionOwners(
        deletion_store=DeletionStore(),
        run_store=RunStore(runs if runs is not None else [_run()]),
        transcript_repo=Counters(clear_thread=3),
        summary_store=Counters(clear_thread=2),
        planning_store=Counters(clear_thread=1),
        research_store=Counters(clear_thread=1),
        recovery_store=Counters(clear=lambda: None),
        event_store=Counters(purge_thread={"deleted": 4, "usage_retained": 2}),
        archive=archive or Counters(purge_thread={"entries": 3, "heads": 1}),
        retirement_store=Counters(purge_thread=1),
        report_store=reports or ReportStore(),
        journal=journal or Journal(),
        checkpoint_matches=checkpoint_matches,
        spill_store=spill_store,
    )
    owners.deletion_store.run_store = owners.run_store
    return owners


def _delete(owners, deadline=0.2):
    return asyncio.run(ThreadDeletionCoordinator(
        owners, deadline_seconds=deadline).delete(thread_id="t-1", actor_user_id="u1"))


def test_completed_thread_revokes_then_cleans_every_owner():
    owners = _owners()
    result = _delete(owners)
    assert owners.deletion_store.revocations == 1
    assert result.access_revoked is True and result.cleanup_complete is True
    assert result.phase == "completed" and result.blocked_reason is None
    assert owners.run_store.get("run-1") is None
    assert owners.run_store.deletions == 1
    assert result.steps["site"]["runs"] == 1 and result.steps["site"]["rows"] == 5
    assert result.steps["events"]["usage_retained"] == 2
    assert result.steps["reports"]["artifacts"] == 1
    assert result.steps["reports"]["settled"] == 0
    assert result.steps["transcript"]["rows"] == 3
    assert result.steps["runs"] == {"rows": 1, "deleted_last": True}
    assert result.manifest == ("run-1",)
    assert result.counts["site_rows"] == 5
    assert result.counts["run_rows"] == 1
    assert "report_settled" not in result.counts


def test_waiting_run_is_cancelled_with_its_site_purged():
    owners = _owners(runs=[_run(status=RunStatus.WAITING_FOR_USER)])
    result = _delete(owners)
    assert result.phase == "completed"
    assert ("run-1", RunStatus.CANCELLED) in owners.run_store.transitions
    assert result.steps["site"]["runs"] == 1


def test_repeat_after_completion_does_not_clean_again():
    owners = _owners()
    _delete(owners)
    calls = owners.journal.calls
    again = _delete(owners)
    assert again.phase == "completed" and again.cleanup_complete is True
    assert owners.journal.calls == calls
    assert owners.run_store.deletions == 1


def test_running_run_is_cancelled_but_a_held_site_blocks_cleanup():
    owners = _owners(runs=[_run(status=RunStatus.RUNNING)], journal=Journal(busy=999))
    result = _delete(owners, deadline=0.05)
    assert result.access_revoked is True and result.cleanup_complete is False
    assert result.phase == "blocked" and result.blocked_reason == "execution_still_active"
    assert owners.run_store.get("run-1").status is RunStatus.CANCELLED
    assert result.steps["site"]["blocked_runs"] == 1
    assert owners.transcript_repo.calls == 0


def test_blocked_retry_completes_once_the_site_is_free():
    owners = _owners(runs=[_run(status=RunStatus.RUNNING)], journal=Journal(busy=1))
    first = _delete(owners, deadline=0)
    assert first.phase == "blocked"
    second = _delete(owners)
    assert second.phase == "completed" and second.cleanup_complete is True
    assert owners.run_store.get("run-1") is None


def test_owner_failure_is_reported_as_blocked_not_success():
    class BrokenArchive(Counters):
        def purge_thread_in(self, cursor, thread_id):
            raise RuntimeError("private storage detail")

    owners = _owners(archive=BrokenArchive())
    result = _delete(owners)
    assert result.phase == "blocked" and result.cleanup_complete is False
    assert result.blocked_reason == "owner_cleanup_failed"
    assert result.steps["archive"]["failed"] is True
    assert "private storage detail" not in str(result.steps)
    assert owners.transcript_repo.calls == 1
    assert owners.run_store.get("run-1") is not None
    assert result.steps["runs"]["skipped_dependency"] is True


def test_site_mismatch_blocks_before_any_purge():
    async def match():
        return False

    owners = _owners(checkpoint_matches=match)
    result = _delete(owners)
    assert result.phase == "blocked" and result.blocked_reason == "site_mismatch"
    assert owners.journal.calls == 0 and owners.transcript_repo.calls == 0


def test_missing_site_capability_still_revokes_access_then_blocks():
    class NoPurge:
        def execution_guard(self, run_id):
            raise AssertionError("must not reach the site")

    owners = _owners(journal=NoPurge())
    result = _delete(owners)
    assert result.access_revoked is True and result.cleanup_complete is False
    assert result.phase == "blocked" and result.blocked_reason == "site_mismatch"


def test_unknown_results_are_counted_as_evidence_not_converted():
    owners = _owners(journal=Journal(purge=ThreadSitePurge(
        checkpoints=1, tool_receipts=1, tool_unknown=1, stage_unknown=2)))
    result = _delete(owners)
    assert result.phase == "completed"
    assert result.steps["site"]["unknown_tool"] == 1
    assert result.steps["site"]["unknown_stage"] == 2


def test_report_settle_returns_a_list_and_counts_settled_operations():
    reports = ReportStore(["op-1"])
    owners = _owners(reports=reports)
    result = _delete(owners)
    assert result.phase == "completed"
    assert result.steps["reports"]["settled"] == 1
    assert owners.run_store.get("run-1") is None


def test_report_settle_multiple_operations_are_counted():
    reports = ReportStore(["op-1", "op-2"])
    owners = _owners(reports=reports)
    result = _delete(owners)
    assert result.steps["reports"]["settled"] == 2


def test_report_settle_invalid_contract_is_not_coerced_to_zero():
    reports = ReportStore(settled=1)
    owners = _owners(reports=reports)
    result = _delete(owners)
    assert result.phase == "blocked"
    assert result.steps["reports"]["failed"] is True
    assert result.steps["runs"]["skipped_dependency"] is True
    assert owners.run_store.get("run-1") is not None


def test_open_report_operation_blocks_completion_and_keeps_runs():
    reports = ReportStore([], {"plans": 1, "revisions": 1, "artifacts": 1,
                               "operations": 1, "open": 1})
    owners = _owners(reports=reports)
    result = _delete(owners)
    assert result.phase == "blocked"
    assert result.blocked_reason == "report_open_remaining"
    assert result.steps["runs"]["skipped_open_reports"] == 1
    assert owners.run_store.get("run-1") is not None


def test_report_failure_then_retry_keeps_the_run_as_retry_basis():
    class FlakyReport(ReportStore):
        fail = True

        def settle_thread(self, thread_id):
            if self.fail:
                self.fail = False
                raise RuntimeError("report owner unavailable")
            return super().settle_thread(thread_id)

    reports = FlakyReport(["op-1"])
    owners = _owners(reports=reports)
    first = _delete(owners)
    assert first.phase == "blocked" and first.blocked_reason == "owner_cleanup_failed"
    assert first.steps["reports"]["failed"] is True
    assert first.steps["runs"]["skipped_dependency"] is True
    assert owners.run_store.get("run-1") is not None
    second = _delete(owners)
    assert second.phase == "completed" and second.cleanup_complete is True
    assert second.failures and second.failures[-1]["reason"] == "owner_cleanup_failed"
    assert second.attempts == 2
    assert owners.run_store.get("run-1") is None


def test_legacy_marker_unknown_counts_are_flagged_not_zero():
    owners = _owners(journal=Journal(purge=ThreadSitePurge(
        checkpoints=1, stage_unknown=None, tool_unknown=None)))
    result = _delete(owners)
    assert result.steps["site"]["unknown_stage"] == "legacy_unavailable"
    assert result.steps["site"]["unknown_tool"] == "legacy_unavailable"
    assert "site_unknown_receipts" in result.unknown_counts


# ── recovery after Run rows are gone ──────────────────────────────

def test_retry_recovers_scope_and_counts_when_run_rows_are_gone():
    journal = Journal(receipts={
        "run-1": _receipt("run-1"),
        "run-2": _receipt("run-2", purge=ThreadSitePurge(
            checkpoints=3, writes=1, stage_unknown=1, tool_unknown=2)),
    })
    owners = _owners(runs=[], journal=journal)
    owners.deletion_store.manifest = ("run-1", "run-2")
    result = _delete(owners)
    assert result.phase == "completed" and result.cleanup_complete is True
    assert journal.calls == 0
    assert result.steps["site"]["runs"] == 2
    assert result.steps["site"]["recovered_runs"] == 2
    assert result.steps["site"]["purged_runs"] == 0
    assert result.steps["site"]["rows"] == 5 + 4
    assert result.steps["site"]["unknown_stage"] == 1
    assert result.steps["site"]["unknown_tool"] == 2
    assert result.counts["site_rows"] == 9
    assert result.steps["runs"]["rows"] == 0


def test_partial_progress_purges_only_the_missing_run():
    journal = Journal(receipts={"run-1": _receipt("run-1")})
    owners = _owners(runs=[_run("run-2")], journal=journal)
    owners.deletion_store.manifest = ("run-1", "run-2")
    result = _delete(owners)
    assert result.phase == "completed"
    assert journal.calls == 1
    assert result.steps["site"]["recovered_runs"] == 1
    assert result.steps["site"]["purged_runs"] == 1
    assert result.counts["site_rows"] == 10


def test_manifest_run_without_receipt_or_row_blocks_as_unproven():
    journal = Journal(receipts={"run-1": _receipt("run-1")})
    owners = _owners(runs=[], journal=journal)
    owners.deletion_store.manifest = ("run-1", "run-2")
    result = _delete(owners)
    assert result.phase == "blocked"
    assert result.blocked_reason == "scope_unproven"
    assert result.steps["site"]["unproven"] == 1
    assert result.counts["site_rows"] == 5
    assert owners.run_store.deletions == 0


def test_receipt_bound_to_another_deletion_blocks_before_cleanup():
    journal = Journal(receipts={
        "run-1": _receipt("run-1", deletion="0" * 64)})
    owners = _owners(runs=[], journal=journal)
    owners.deletion_store.manifest = ("run-1",)
    result = _delete(owners)
    assert result.phase == "blocked"
    assert result.blocked_reason == "site_receipt_conflict"
    assert owners.transcript_repo.calls == 0


def test_pre_manifest_ledger_reconstructs_scope_from_rows_and_markers():
    journal = Journal(receipts={"run-2": _receipt("run-2")})
    owners = _owners(runs=[_run("run-1")], journal=journal)
    owners.deletion_store.manifest = None
    result = _delete(owners)
    assert result.phase == "completed"
    assert result.steps["scope"]["legacy"] is True
    assert result.steps["scope"]["recovered"] == 1
    assert result.steps["site"]["purged_runs"] == 1
    assert result.manifest == ("run-1", "run-2")
    assert result.counts["site_rows"] == 10


def test_pre_manifest_prior_attempt_marks_owner_counts_unknown():
    owners = _owners()
    owners.deletion_store.manifest = None
    owners.deletion_store.initial_attempts = 1
    result = _delete(owners)
    assert result.phase == "completed"
    assert "transcript_messages" in result.unknown_counts
    assert "run_rows" in result.unknown_counts
    # Current deletions are still recorded; unknown is a separate dimension.
    assert result.counts["transcript_messages"] == 3
    assert result.counts["run_rows"] == 1


def test_completion_is_the_only_run_deletion_step():
    owners = _owners()
    result = _delete(owners)
    assert owners.deletion_store.completions == 1
    assert owners.run_store.deletions == 1
    assert result.steps["runs"]["deleted_last"] is True


def test_completion_open_gate_is_checked_atomically():
    owners = _owners()
    owners.deletion_store.open_reports = 1
    result = _delete(owners)
    assert result.phase == "blocked"
    assert result.blocked_reason == "report_open_remaining"
    assert result.steps["runs"]["blocked"] is True
    assert owners.run_store.get("run-1") is not None
    assert owners.deletion_store.completions == 0


def test_completion_error_keeps_run_rows_and_reports_blocked():
    owners = _owners()
    owners.deletion_store.complete_error = HarnessRuntimeError.from_error(
        code=ErrorCode.CHECKPOINT_FAILURE, message="runs_remaining")
    result = _delete(owners)
    assert result.phase == "blocked"
    assert result.blocked_reason == "owner_cleanup_failed"
    assert result.steps["runs"]["failed"] is True
    assert owners.run_store.get("run-1") is not None


class SpillOwner:
    """落盘外置 owner 替身（delete_thread + 计数证明 / 可注入失败）。"""

    def __init__(self, files=2, error=None):
        self.files = files
        self.error = error
        self.threads = []

    def delete_thread(self, thread_id):
        if self.error is not None:
            raise self.error
        self.threads.append(thread_id)
        return {"deleted": True, "files": self.files}


def test_completed_deletion_includes_spill_owner_proof():
    spill = SpillOwner(files=2)
    result = _delete(_owners(spill_store=spill))
    assert result.phase == "completed"
    assert spill.threads == ["t-1"]
    assert result.steps["spill"] == {"deleted": True, "files": 2}


def test_spill_cleanup_failure_blocks_completion_fail_closed():
    spill = SpillOwner(error=OSError("disk"))
    result = _delete(_owners(spill_store=spill))
    assert result.phase == "blocked"
    assert result.blocked_reason == "owner_cleanup_failed"
    assert result.steps["spill"]["failed"] is True
    assert result.steps["spill"]["reason"] == "owner_cleanup_failed"
    assert result.steps["runs"]["rows"] == 0


def test_absent_spill_owner_keeps_legacy_steps_unchanged():
    result = _delete(_owners())
    assert result.phase == "completed"
    assert "spill" not in result.steps
