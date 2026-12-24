""" adversarial closure: retries must re-prove, scope must match, messages must be true."""
import asyncio

import pytest

from Agent.core.contracts import RunStatus
from Agent.core.contracts.execution_archive import ArchivePage, InMemoryExecutionArchive
from Agent.runtime.lifecycle.retirement import (InMemoryRetirementLedger, InMemoryRetirementSite,
                                      RetirementRecord, SiteCounts, SiteMarker,
                                      retirement_error)
from Agent.tests.contract.lifecycle.test_run_retirement import (
    ACTOR, HISTORY, OUTPUT, RUN, THREAD, Rig, make_run, reason)


class SplitHeadArchive:
    """Bodies and head are stored separately, like MySQL (head is not derived)."""

    def __init__(self, inner):
        self.inner = inner
        self.head = inner.page(run_id=RUN, thread_id=THREAD, actor_user_id=ACTOR,
                               start_index=0, limit=1).head
        self.verify_calls = 0

    def sync(self, **kwargs):
        result = self.inner.sync(**kwargs)
        self.head = result
        return result

    def page(self, *, run_id, thread_id, actor_user_id, start_index, limit):
        page = self.inner.page(run_id=run_id, thread_id=thread_id,
                               actor_user_id=actor_user_id,
                               start_index=start_index, limit=limit)
        return ArchivePage(self.head, page.entries)

    def verify(self, *, run_id, thread_id, actor_user_id, expected_prefix=None):
        self.verify_calls += 1
        return self.inner.verify(run_id=run_id, thread_id=thread_id,
                                 actor_user_id=actor_user_id,
                                 expected_prefix=expected_prefix)


class CrashBeforeSite(InMemoryRetirementSite):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.crash = True

    async def retire(self, run_id, checkpoint_thread, **kwargs):
        if self.crash:
            self.crash = False
            raise retirement_error("site_busy")
        return await super().retire(run_id, checkpoint_thread, **kwargs)


class FailCompleteLedger:
    """Delegates to the in-memory ledger but fails the first completion."""

    def __init__(self, inner):
        self.inner = inner
        self.failed = False

    def get(self, run_id):
        return self.inner.get(run_id)

    def begin(self, proof):
        return self.inner.begin(proof)

    def complete(self, **kwargs):
        if not self.failed:
            self.failed = True
            raise retirement_error("retirement_store_failed")
        return self.inner.complete(**kwargs)


def test_present_site_retry_reverifies_the_whole_archive():
    inner = InMemoryExecutionArchive()
    inner.sync(run_id=RUN, thread_id=THREAD, actor_user_id=ACTOR, entries=HISTORY)
    archive = SplitHeadArchive(inner)
    site = CrashBeforeSite({RUN: SiteCounts(3, 1, 2, 1)})
    rig = Rig(archive=archive, site=site)
    with pytest.raises(Exception):
        asyncio.run(rig.retire())
    assert rig.ledger.get(RUN).phase == "retiring"
    inner._rows[RUN][1][1] = '{"kind":"assistant","content":"被篡改"}'
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    assert reason(error) in {"archive_invalid", "archive_truncated"}
    assert archive.verify_calls >= 1
    assert rig.state is not None and rig.site.rows(RUN) is None
    assert rig.ledger.get(RUN).phase == "retiring"


@pytest.mark.parametrize("scope,expected", [
    (None, "scope_missing"),
    (["not", "a", "dict"], "scope_invalid"),
    ({"run_id": RUN, "thread_id": THREAD, "actor_user_id": ACTOR}, "scope_invalid"),
    ({"run_id": RUN, "thread_id": THREAD, "actor_user_id": ACTOR,
      "journal": "memory:test", "extra": "x"}, "scope_invalid"),
    ({"run_id": "other", "thread_id": THREAD, "actor_user_id": ACTOR,
      "journal": "memory:test"}, "scope_mismatch"),
    ({"run_id": RUN, "thread_id": "other", "actor_user_id": ACTOR,
      "journal": "memory:test"}, "scope_mismatch"),
    ({"run_id": RUN, "thread_id": THREAD, "actor_user_id": "other",
      "journal": "memory:test"}, "scope_mismatch"),
    ({"run_id": RUN, "thread_id": THREAD, "actor_user_id": ACTOR,
      "journal": "other:site"}, "scope_mismatch"),
])
def test_new_site_requires_the_authoritative_execution_scope(scope, expected):
    state = {"execution_archive_version": 1, "model_history": HISTORY,
             "content_parts": [OUTPUT], "terminal_payload": {}}
    if scope is not None:
        state["execution_scope"] = scope
    rig = Rig(state=state)
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    assert reason(error) == expected
    assert rig.state is not None and rig.site.rows(RUN) is None
    assert rig.ledger.get(RUN) is None


def test_retry_after_scope_change_is_refused_before_deletion():
    site = CrashBeforeSite({RUN: SiteCounts(3, 1, 2, 1)})
    rig = Rig(site=site)
    with pytest.raises(Exception):
        asyncio.run(rig.retire())
    rig.state = {**rig.state, "execution_scope": {
        **rig.state["execution_scope"], "actor_user_id": "intruder"}}
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    assert reason(error) == "scope_mismatch"
    assert rig.state is not None and rig.site.rows(RUN) is None


def test_ledger_proof_must_match_its_digests_and_derived_id():
    rig = Rig()
    asyncio.run(rig.retire())
    record = rig.ledger.get(RUN)
    tampered = RetirementRecord(**{**record.__dict__, "proof": {
        **record.proof, "output_digest": "0" * 64}})
    rig.ledger._rows[RUN] = tampered
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    assert reason(error) == "ledger_invalid"

    rig = Rig()
    asyncio.run(rig.retire())
    record = rig.ledger.get(RUN)
    rig.ledger._rows[RUN] = RetirementRecord(**{**record.__dict__,
                                                "retirement_id": "f" * 64})
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    assert reason(error) == "ledger_invalid"


def test_retired_repeat_without_a_site_marker_is_not_success():
    rig = Rig()
    asyncio.run(rig.retire())
    rig.site._markers.pop(RUN, None)
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    assert reason(error) == "site_unproven"
    assert error.value.error.details.get("stage") == "deleted"


def test_partial_site_is_refused_instead_of_deleted_again():
    rig = Rig()
    asyncio.run(rig.retire())
    rig.site._counts[RUN] = SiteCounts(1, 0, 0, 0)
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    assert reason(error) in {"partial_site", "retirement_conflict"}
    assert error.value.error.details.get("stage") == "deleted"


def test_precheck_refusal_says_nothing_was_deleted():
    rig = Rig(run=make_run(status=RunStatus.CANCELLED, token="live"))
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    details = error.value.error.details
    assert details["stage"] == "precheck" and "未删除" in error.value.error.message


def test_deleted_site_failure_does_not_claim_zero_deletion_or_success():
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
    details = error.value.error.details
    assert details["stage"] == "deleted"
    assert "未删除" not in error.value.error.message
    assert "成功" not in error.value.error.message


def _retiring_with_deleted_site():
    ledger = FailCompleteLedger(InMemoryRetirementLedger())
    rig = Rig(ledger=ledger)
    with pytest.raises(Exception):
        asyncio.run(rig.retire())
    assert rig.ledger.get(RUN).phase == "retiring"
    assert rig.site.rows(RUN) is not None and rig.state is None
    return rig


def test_post_delete_retry_reverifies_archive_bodies():
    inner = InMemoryExecutionArchive()
    inner.sync(run_id=RUN, thread_id=THREAD, actor_user_id=ACTOR, entries=HISTORY)
    archive = SplitHeadArchive(inner)
    rig = Rig(archive=archive, ledger=FailCompleteLedger(InMemoryRetirementLedger()))
    with pytest.raises(Exception):
        asyncio.run(rig.retire())
    inner._rows[RUN][1][1] = '{"kind":"assistant","content":"被篡改"}'
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    assert reason(error) == "archive_invalid"
    assert error.value.error.details.get("stage") == "deleted"
    assert archive.verify_calls >= 1
    assert rig.ledger.get(RUN).phase == "retiring"


def test_post_delete_retry_reverifies_public_output():
    rig = _retiring_with_deleted_site()
    rig.transcript.clear()
    rig.transcript.add_output("被改写的公开回复")
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    assert reason(error) == "output_mismatch"
    assert error.value.error.details.get("stage") == "deleted"


@pytest.mark.parametrize("field,value,expected", [
    ("checkpoint_thread", "ckpt:other", "marker_invalid"),
    ("site_identity", "other:site", "site_mismatch"),
    ("proof_digest", "f" * 64, "retirement_conflict"),
    ("retirement_id", "f" * 64, "retirement_conflict"),
    ("counts", SiteCounts(9, 9, 9, 9), "marker_invalid"),
])
def test_post_delete_marker_must_be_bound_to_the_intent(field, value, expected):
    rig = _retiring_with_deleted_site()
    marker = rig.site._markers[RUN]
    rig.site._markers[RUN] = SiteMarker(**{**marker.__dict__, field: value})
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    assert reason(error) == expected
    assert error.value.error.details.get("stage") == "deleted"
    assert rig.ledger.get(RUN).phase == "retiring"


def test_consistent_proof_for_another_site_is_refused_before_deletion():
    from Agent.runtime.lifecycle.retirement import binding_payload, canonical, digest
    import hashlib
    site = CrashBeforeSite({RUN: SiteCounts(3, 1, 2, 1)})
    rig = Rig(site=site)
    with pytest.raises(Exception):
        asyncio.run(rig.retire())
    record = rig.ledger.get(RUN)
    proof = {**record.proof, "site_identity": "other:site"}
    proof_digest = digest(proof)
    rig.ledger._rows[RUN] = RetirementRecord(
        run_id=RUN, retirement_id=hashlib.sha256(
            ("retire:" + RUN + ":" + proof_digest).encode()).hexdigest(),
        proof_digest=proof_digest, binding_digest=digest(binding_payload(proof)),
        phase="retiring", proof=proof)
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    assert reason(error) == "proof_stale"
    assert error.value.error.details.get("stage") == "precheck"
    assert rig.state is not None and rig.site.rows(RUN) is None


def test_proof_version_one_is_not_silently_upgraded():
    rig = Rig(site=CrashBeforeSite({RUN: SiteCounts(3, 1, 2, 1)}))
    with pytest.raises(Exception):
        asyncio.run(rig.retire())
    record = rig.ledger.get(RUN)
    rig.ledger._rows[RUN] = RetirementRecord(**{**record.__dict__, "proof": {
        **record.proof, "version": 1}})
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    assert reason(error) == "ledger_invalid"
    assert rig.state is not None and rig.site.rows(RUN) is None


def test_bounded_report_records_cannot_hide_an_open_operation():
    rig = Rig(reports=[{"operation_id": f"op-{i}", "status": "saved",
                        "assessment": "complete"} for i in range(8)])
    rig.report_open = True
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    assert reason(error) == "report_open"
    assert rig.state is not None and rig.site.rows(RUN) is None


def test_refusal_does_not_touch_another_run_in_the_same_site():
    other = "run-2"
    counts = {RUN: SiteCounts(3, 1, 2, 1), other: SiteCounts(5, 2, 4, 2)}
    rig = Rig(site=InMemoryRetirementSite(counts), scope={
        "run_id": "other", "thread_id": THREAD, "actor_user_id": ACTOR,
        "journal": "memory:test"})
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    assert reason(error) == "scope_mismatch"
    state = asyncio.run(rig.site.state(other, "ckpt:" + other))
    assert state.counts == counts[other] and state.marker is None


def test_completion_failure_reports_the_deleted_stage_and_unknown_outcome():
    rig = Rig(ledger=FailCompleteLedger(InMemoryRetirementLedger()))
    with pytest.raises(Exception) as error:
        asyncio.run(rig.retire())
    details = error.value.error.details
    assert details["stage"] == "completing"
    assert "已删除" in error.value.error.message
    assert "未删除" not in error.value.error.message
