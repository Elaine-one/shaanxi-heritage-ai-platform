"""retirement eligibility, proof, retries and isolation."""
import asyncio
import json

import pytest

from Agent.core.contracts import (ErrorCode, EventType, InMemoryRuntimeEventStore,
                                  RunStatus, RuntimeEvent)
from Agent.core.contracts.completion import encode_completion, reconcile_completion
from Agent.runtime.execution.errors import HarnessRuntimeError
from Agent.runtime.execution.events import RuntimeEventProjector
from Agent.core.contracts.execution_archive import InMemoryExecutionArchive
from Agent.runtime.lifecycle.retirement import (InMemoryRetirementLedger, InMemoryRetirementSite,
                                      RunRetirementCoordinator, SiteCounts, SiteMarker,
                                      retirement_error)
from Agent.runtime.execution.run_lifecycle import PersistedRun
from Agent.threads import MessageRole, ThreadMetadata, TranscriptMessage
from Agent.threads.models import ThreadStatus


RUN = "run-1"
THREAD = "thread-1"
ACTOR = "owner-1"
NOW = "2026-10-27T00:00:00+00:00"
HISTORY = [
    {"kind": "assistant", "content": "先查一下", "continuation": {"reasoning_content": "private-thought"}},
    {"kind": "tool_exchange", "content": "", "calls": [], "results": []},
    {"kind": "assistant", "content": "最终回答"},
]
OUTPUT = "最终回答"


class Threads:
    def __init__(self, *, status=ThreadStatus.ACTIVE, user_id=ACTOR):
        self.thread = ThreadMetadata(thread_id=THREAD, user_id=user_id, status=status)

    def get(self, thread_id):
        return self.thread if thread_id == THREAD else None


class Transcript:
    def __init__(self):
        self.messages = []

    def list_messages(self, thread_id):
        return list(self.messages)

    def add_output(self, content=OUTPUT, run_id=RUN):
        self.messages.append(TranscriptMessage(
            message_id=f"msg-{run_id}-a{len(content)}", thread_id=THREAD,
            sequence=len(self.messages) + 1, role=MessageRole.ASSISTANT,
            content=content, run_id=run_id,
            provenance={"kind": "visible_output", "output_end": len(content)}))

    def clear(self):
        self.messages = []


class Runs:
    def __init__(self, run):
        self.run = run

    def get(self, run_id):
        return self.run if run_id == RUN else None


def make_run(*, status=RunStatus.COMPLETED, token=None, completion=True, updated_at=NOW):
    return PersistedRun(
        run_id=RUN, thread_id=THREAD, user_id=ACTOR, status=status,
        created_at=NOW, updated_at=updated_at, execution_token=token,
        completion_event=(encode_completion({"operation_id": "op-1", "business_outcome": "complete",
                                             "assessment": "complete"}) if completion else None))


class Rig:
    def __init__(self, *, run=None, state=None, archive=None, transcript=None,
                 events=None, counts=None, reports=None, ledger=None, site=None,
                 scope=None):
        self.run = run or make_run()
        self.runs = Runs(self.run)
        self.threads = Threads()
        self.transcript = transcript or Transcript()
        if not self.transcript.messages:
            self.transcript.add_output()
        self.events = events or InMemoryRuntimeEventStore()
        self.archive = archive or InMemoryExecutionArchive()
        if not self._archive_has_rows():
            self.archive.sync(run_id=RUN, thread_id=THREAD, actor_user_id=ACTOR, entries=HISTORY)
        self.site = site or InMemoryRetirementSite(
            {RUN: counts or SiteCounts(3, 1, 2, 1)},
            on_delete=lambda run_id: self.delete_state())
        self.namespace = getattr(self.site, "namespace", "memory:test")
        self.scope = scope if scope is not None else {
            "run_id": RUN, "thread_id": THREAD, "actor_user_id": ACTOR,
            "journal": self.namespace}
        self.state = {"execution_archive_version": 1, "model_history": HISTORY,
                      "execution_scope": self.scope,
                      "content_parts": ([OUTPUT] if OUTPUT else []), "terminal_payload": {}} if state is None else state
        self.ledger = ledger or InMemoryRetirementLedger()
        self.reports = reports
        self.report_open = None

    def _archive_has_rows(self):
        try:
            self.archive.page(run_id=RUN, thread_id=THREAD, actor_user_id=ACTOR,
                              start_index=0, limit=1)
            return True
        except Exception:
            return False

    def coordinator(self, *, archive=None, site=None, ledger=None,
                    spill_store=None):
        async def state(thread_id):
            return dict(self.state) if self.state is not None else None

        async def absent(thread_id):
            return self.state is None

        return RunRetirementCoordinator(
            run_store=self.runs, thread_repo=self.threads,
            transcript_repo=self.transcript, event_store=self.events,
            archive=archive or self.archive, site=site or self.site,
            ledger=ledger or self.ledger, checkpoint_state=state,
            checkpoint_absent=absent,
            report_lookup=(lambda run_id, actor: self.reports),
            report_open_lookup=((lambda run_id, actor: self.report_open)
                                if self.report_open is not None else None),
            spill_store=spill_store)

    async def retire(self, **kwargs):
        return await self.coordinator(**kwargs).retire(run_id=RUN, actor_user_id=ACTOR)

    def delete_state(self):
        self.state = None


def reason(error):
    return error.value.error.details["reason"]


def test_completed_run_retires_only_site_and_keeps_other_owners():
    rig = Rig()
    before = rig.archive.page(run_id=RUN, thread_id=THREAD, actor_user_id=ACTOR,
                              start_index=0, limit=10)
    result = asyncio.run(rig.retire())
    assert result.counts == SiteCounts(3, 1, 2, 1)
    assert rig.state is None
    assert rig.site.rows(RUN) is not None and rig.ledger.get(RUN).phase == "retired"
    assert rig.archive.page(run_id=RUN, thread_id=THREAD, actor_user_id=ACTOR,
                            start_index=0, limit=10) == before
    assert rig.transcript.messages and "private-thought" not in json.dumps(result.__dict__, default=str)


def test_second_retire_is_idempotent_with_same_identifier():
    rig = Rig()
    first = asyncio.run(rig.retire())
    second = asyncio.run(rig.retire())
    assert second.retirement_id == first.retirement_id
    assert second.already_retired is True
    assert second.counts == first.counts


@pytest.mark.parametrize("status,extra,expected", [
    (RunStatus.RUNNING, {}, "not_terminal"),
    (RunStatus.WAITING_FOR_USER, {}, "not_terminal"),
    (RunStatus.CANCELLED, {"token": "live"}, "lease_active"),
])
def test_non_terminal_or_leased_run_is_refused(status, extra, expected):
    rig = Rig(run=make_run(status=status, completion=False, **extra))
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    assert reason(error) == expected
    assert rig.state is not None and rig.site.rows(RUN) is None


def test_terminal_run_with_stale_pending_interaction_is_refused():
    from datetime import datetime, timezone
    from Agent.runtime.execution.types import InteractionRequest
    interaction = InteractionRequest(interaction_id="i-1", run_id=RUN, thread_id=THREAD,
                                     type="confirm", prompt="确认？",
                                     created_at=datetime.now(timezone.utc))
    rig = Rig(run=PersistedRun(**{**make_run().__dict__, "interaction": interaction}))
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    assert reason(error) == "pending_interaction"
    assert rig.state is not None and rig.site.rows(RUN) is None


def test_missing_site_or_legacy_marker_is_refused():
    rig = Rig()
    rig.delete_state()
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    assert reason(error) == "site_missing"
    legacy = Rig(state={"model_history": HISTORY, "content_parts": [OUTPUT]})
    with pytest.raises(Exception) as error:
        asyncio.run(legacy.retire())
    assert reason(error) == "archive_legacy"
    assert legacy.state is not None


def test_archive_missing_and_body_corruption_are_refused():
    rig = Rig()
    empty = InMemoryExecutionArchive()
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire(archive=empty))
    assert reason(error) == "archive_missing"

    rig = Rig()
    rig.archive._rows[RUN][1][1] = json.dumps({"kind": "assistant", "content": "被篡改"})
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    assert reason(error) in {"archive_invalid", "archive_truncated"}

    rig = Rig()
    rig.archive._rows[RUN][1].pop()
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    assert reason(error) == "archive_truncated"


def test_unknown_receipts_are_never_deleted():
    stage = Rig(counts=SiteCounts(3, 1, 0, 1, stage_unknown=1))
    with pytest.raises(Exception) as error:
        asyncio.run(stage.retire())
    assert reason(error) == "stage_outcome_unknown" and stage.site.rows(RUN) is None
    tool = Rig(counts=SiteCounts(3, 1, 1, 1, tool_unknown=1))
    with pytest.raises(Exception) as error:
        asyncio.run(tool.retire())
    assert reason(error) == "tool_outcome_unknown" and tool.site.rows(RUN) is None


def test_public_output_must_be_persisted_and_equal():
    missing = Rig()
    missing.transcript.clear()
    with pytest.raises(Exception) as error:
        asyncio.run(missing.retire())
    assert reason(error) == "output_not_persisted"

    mismatch = Rig()
    mismatch.transcript.clear()
    mismatch.transcript.add_output("不同正文")
    with pytest.raises(Exception) as error:
        asyncio.run(mismatch.retire())
    assert reason(error) == "output_mismatch"


def test_completion_receipt_rules_and_done_repairability():
    missing = Rig(run=make_run(completion=False))
    with pytest.raises(Exception) as error:
        asyncio.run(missing.retire())
    assert reason(error) == "completion_proof_missing"

    corrupt = Rig(run=make_run())
    corrupt.run = corrupt.runs.run = PersistedRun(
        **{**corrupt.run.__dict__, "completion_event": '{"version":3,"payload":{}}'})
    with pytest.raises(Exception) as error:
        asyncio.run(corrupt.retire())
    assert reason(error) == "completion_receipt_invalid"

    mismatch = Rig()
    mismatch.events.append(RuntimeEvent(run_id=RUN, thread_id=THREAD, type=EventType.DONE,
                                        payload={"operation_id": "other"}))
    with pytest.raises(Exception) as error:
        asyncio.run(mismatch.retire())
    assert reason(error) == "completion_mismatch"

    pending = Rig()
    asyncio.run(pending.retire())
    assert not [event for event in pending.events.list_events(RUN) if event.type is EventType.DONE]
    reconcile_completion(RuntimeEventProjector(pending.events), pending.run)
    assert len([event for event in pending.events.list_events(RUN) if event.type is EventType.DONE]) == 1


def test_failed_run_needs_no_completion_but_cannot_carry_one():
    failed = Rig(run=make_run(status=RunStatus.FAILED, completion=False))
    assert asyncio.run(failed.retire()).counts.checkpoints == 3
    inconsistent = Rig(run=make_run(status=RunStatus.FAILED, completion=True))
    with pytest.raises(Exception) as error:
        asyncio.run(inconsistent.retire())
    assert reason(error) == "completion_mismatch"


def test_report_must_be_settled_but_incomplete_business_may_retire():
    open_report = Rig(reports={"operation_id": "op", "status": "open"})
    with pytest.raises(Exception) as error:
        asyncio.run(open_report.retire())
    assert reason(error) == "report_open"
    settled = Rig(reports={"operation_id": "op", "status": "failed", "assessment": None})
    result = asyncio.run(settled.retire())
    proof = settled.ledger.get(RUN).proof
    assert result.counts.checkpoints == 3
    assert proof["report_operations"] == [{"operation_id": "op", "status": "failed", "assessment": None}]


def test_any_open_report_operation_blocks_even_if_a_newer_one_is_saved():
    rig = Rig(reports=[{"operation_id": "old", "status": "open"},
                       {"operation_id": "new", "status": "saved", "assessment": "complete"}])
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    assert reason(error) == "report_open"
    settled = Rig(reports=[{"operation_id": "old", "status": "superseded"},
                           {"operation_id": "new", "status": "saved", "assessment": "partial"}])
    asyncio.run(settled.retire())
    assert [row["status"] for row in settled.ledger.get(RUN).proof["report_operations"]] == [
        "superseded", "saved"]


def test_wrong_actor_or_deleted_thread_is_forbidden_without_deletion():
    rig = Rig()
    with pytest.raises(Exception) as error:
        asyncio.run(rig.coordinator().retire(run_id=RUN, actor_user_id="other"))
    assert error.value.error.code is ErrorCode.THREAD_FORBIDDEN
    assert rig.site.rows(RUN) is None

    rig = Rig()
    rig.threads.thread = ThreadMetadata(thread_id=THREAD, user_id=ACTOR, status=ThreadStatus.DELETED)
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    assert error.value.error.code is ErrorCode.THREAD_NOT_FOUND
    assert rig.site.rows(RUN) is None


def test_site_lease_blocks_concurrent_retirement():
    rig = Rig()

    async def scenario():
        async with rig.site.guard(RUN):
            with pytest.raises(Exception) as error:
                await rig.retire()
        assert reason(error) == "site_busy"
        return await rig.retire()

    assert asyncio.run(scenario()).counts.checkpoints == 3


def test_two_concurrent_cleaners_converge_without_double_deletion():
    rig = Rig()

    async def scenario():
        return await asyncio.gather(rig.retire(), rig.retire(), return_exceptions=True)

    results = asyncio.run(scenario())
    successes = [value for value in results if not isinstance(value, Exception)]
    busy = [value for value in results if isinstance(value, Exception)]
    assert successes and all(isinstance(value, type(successes[0])) for value in successes)
    if busy:
        assert reason(busy[0]) == "site_busy"
    assert rig.ledger.get(RUN).phase == "retired"
    assert rig.site.rows(RUN) is not None
    assert asyncio.run(rig.retire()).already_retired is True


def test_stale_proof_on_resume_is_refused():
    rig = Rig()
    asyncio.run(rig.retire())
    rig.run = rig.runs.run = PersistedRun(**{**rig.run.__dict__,
                                             "updated_at": "2026-10-27T01:00:00+00:00"})
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    assert reason(error) == "proof_stale"


def test_crash_before_site_deletion_resumes_after_begin():
    rig = Rig()
    calls = []

    class FlakySite(InMemoryRetirementSite):
        async def retire(self, run_id, checkpoint_thread, **kwargs):
            calls.append(kwargs["retirement_id"])
            if len(calls) == 1:
                raise retirement_error("site_busy")
            return await super().retire(run_id, checkpoint_thread, **kwargs)

    rig.site = FlakySite({RUN: SiteCounts(3, 1, 2, 1)},
                         on_delete=lambda run_id: rig.delete_state())
    with pytest.raises(Exception):
        asyncio.run(rig.retire())
    assert rig.ledger.get(RUN).phase == "retiring"
    result = asyncio.run(rig.retire())
    assert result.counts == SiteCounts(3, 1, 2, 1)
    assert rig.ledger.get(RUN).phase == "retired"


def test_crash_after_site_deletion_resumes_ledger_completion():
    rig = Rig()
    original = rig.ledger.complete
    state = {"failed": False}

    def flaky(**kwargs):
        if not state["failed"]:
            state["failed"] = True
            raise retirement_error("retirement_store_failed")
        return original(**kwargs)

    rig.ledger.complete = flaky
    with pytest.raises(Exception):
        asyncio.run(rig.retire())
    assert rig.ledger.get(RUN).phase == "retiring" and rig.site.rows(RUN) is not None
    result = asyncio.run(rig.retire())
    assert result.counts == SiteCounts(3, 1, 2, 1)
    assert rig.ledger.get(RUN).phase == "retired"


def test_site_underreporting_is_not_recorded_as_success():
    rig = Rig()

    class LyingSite(InMemoryRetirementSite):
        async def retire(self, run_id, checkpoint_thread, **kwargs):
            marker = await super().retire(run_id, checkpoint_thread, **kwargs)
            return SiteMarker(marker.retirement_id, marker.proof_digest,
                              marker.checkpoint_thread, marker.site_identity,
                              SiteCounts())

    rig.site = LyingSite({RUN: SiteCounts(3, 1, 2, 1)},
                         on_delete=lambda run_id: rig.delete_state())
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    assert reason(error) == "marker_invalid"
    assert error.value.error.details.get("stage") == "deleted"
    assert rig.ledger.get(RUN).phase == "retiring"
    assert rig.ledger.get(RUN).counts is None


def test_other_runs_in_the_same_site_are_untouched():
    rig = Rig()
    other = "run-2"
    rig.archive.sync(run_id=other, thread_id=THREAD, actor_user_id=ACTOR, entries=HISTORY)
    counts = {RUN: SiteCounts(3, 1, 2, 1), other: SiteCounts(5, 2, 4, 2)}
    rig.site = InMemoryRetirementSite(
        counts, on_delete=lambda run_id: rig.delete_state())

    async def scenario():
        await rig.retire()
        return await rig.site.inspect(other, "ckpt:" + other)

    assert asyncio.run(scenario()) == counts[other]
    rig.archive.page(run_id=other, thread_id=THREAD, actor_user_id=ACTOR, start_index=0, limit=1)


def test_proof_contains_no_body_or_private_continuation():
    rig = Rig()
    asyncio.run(rig.retire())
    proof = rig.ledger.get(RUN).proof
    text = json.dumps(proof, ensure_ascii=False)
    assert "最终回答" not in text and "private-thought" not in text
    assert proof["archive_entries"] == len(HISTORY)
    assert proof["output_present"] is True


class SpillRun:
    """落盘外置 owner 替身（delete_run 幂等 / 可注入失败）。"""

    def __init__(self, error=None):
        self.error = error
        self.deleted = []

    def delete_run(self, thread_id, run_id):
        if self.error is not None:
            raise self.error
        self.deleted.append((thread_id, run_id))
        return {"deleted": True, "files": 1}


def test_retirement_deletes_run_spill_prefix_before_completion():
    spill = SpillRun()
    rig = Rig()
    result = asyncio.run(rig.coordinator(spill_store=spill)
                         .retire(run_id=RUN, actor_user_id=ACTOR))
    assert result.counts == SiteCounts(3, 1, 2, 1)
    assert spill.deleted == [(THREAD, RUN)]
    assert rig.ledger.get(RUN).phase == "retired"


def test_retirement_spill_failure_blocks_completion_and_retries_clean():
    spill = SpillRun(error=OSError("disk"))
    rig = Rig()
    coordinator = rig.coordinator(spill_store=spill)
    try:
        asyncio.run(coordinator.retire(run_id=RUN, actor_user_id=ACTOR))
        raise AssertionError("首次退休应因 spill 清理失败被阻塞")
    except HarnessRuntimeError as error:
        assert error.error.details["reason"] == "spill_cleanup_failed"
    assert rig.ledger.get(RUN).phase != "retired"
    # 幂等重试：目录清理恢复后按标记路径完成，不再重删站点。
    spill.error = None
    result = asyncio.run(rig.coordinator(spill_store=spill)
                         .retire(run_id=RUN, actor_user_id=ACTOR))
    assert result.counts == SiteCounts(3, 1, 2, 1)
    assert rig.ledger.get(RUN).phase == "retired"
