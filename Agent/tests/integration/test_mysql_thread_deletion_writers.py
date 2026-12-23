"""report/plan/artifact writes vs Thread revocation, both orders.

Order A: a write that already holds the Thread shared lock commits before the
exclusive revoke (revoke waits). Order B: revocation committed first, so every
later write is refused at the owning store and no version/open operation is
created after deletion.
"""
import asyncio
import threading
from uuid import uuid4

import pytest

from Agent.core.contracts import ErrorCode, RevisionStatus, RunStatus, ThreadStatus, utc_now
from Agent.domain.plan_artifacts.plan import PlanRevision
from Agent.infrastructure.persistence.report_store import MySqlReportStore
from Agent.runtime import HarnessRuntimeError
from Agent.tests.integration.test_mysql_report_operations import (  # noqa: F401
    begin, publish, state)
from Agent.tests.integration.test_mysql_run_retirement import prepare
from Agent.tests.integration.test_mysql_thread_deletion import _delete, _count
from conftest import requires_mysql

pytestmark = [pytest.mark.integration, requires_mysql]


class PausedPublish(MySqlReportStore):
    """Pause after the Thread shared lock, before Run/Plan/Draft locks."""

    def __init__(self, pool, *, objects):
        super().__init__(pool, objects=objects)
        self.entered = threading.Event()
        self.release = threading.Event()

    def _after_thread_lock(self):
        self.entered.set()
        assert self.release.wait(5)


class CachedGet(MySqlReportStore):
    """Pass the entry check before revocation; the write fence must still hold."""

    def __init__(self, pool, *, objects):
        super().__init__(pool, objects=objects)
        self.cached = None

    def get(self, operation_id, actor):
        if self.cached is None:
            self.cached = super().get(operation_id, actor)
        return self.cached


def _artifact_rows(state, operation_id):
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("SELECT COUNT(*) FROM artifacts WHERE operation_id=%s",
                       (operation_id,))
        return int(cursor.fetchone()[0])


def _operation_status(state, operation_id):
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("SELECT status FROM report_operations WHERE operation_id=%s",
                       (operation_id,))
        return cursor.fetchone()[0]


def test_publish_commits_before_a_concurrent_revoke(state):
    operation = begin(state)
    paused = PausedPublish(state.persistence.pool,
                           objects=state.persistence.report_objects)
    outcome = {}

    def writer():
        try:
            outcome["record"] = publish(state, operation, store=paused)
        except Exception as error:  # pragma: no cover - asserted below
            outcome["error"] = error

    def deleter():
        state.persistence.thread_deletion_store.revoke(state.thread_id, state.actor)
        outcome["revoked"] = True

    writer_thread = threading.Thread(target=writer)
    writer_thread.start()
    assert paused.entered.wait(5)
    delete_thread = threading.Thread(target=deleter)
    delete_thread.start()
    delete_thread.join(0.3)
    assert delete_thread.is_alive(), "revoke must wait for the publish transaction"
    paused.release.set()
    writer_thread.join(10)
    delete_thread.join(10)
    assert not writer_thread.is_alive() and not delete_thread.is_alive()
    assert "error" not in outcome and outcome["record"]["status"] == "saved"
    assert outcome.get("revoked") is True
    assert state.persistence.thread_store.get(state.thread_id).status is ThreadStatus.DELETED
    assert _artifact_rows(state, operation["operation_id"]) == 1
    assert _operation_status(state, operation["operation_id"]) == "saved"


def test_publish_started_after_revoke_is_refused_without_a_version(state):
    operation = begin(state)
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("SELECT latest_report_id FROM plans WHERE plan_id=%s",
                       (state.plan.plan_id,))
        before = cursor.fetchone()[0]
    state.persistence.thread_deletion_store.revoke(state.thread_id, state.actor)
    with pytest.raises(HarnessRuntimeError) as error:
        publish(state, operation)
    assert error.value.error.code is ErrorCode.THREAD_FORBIDDEN
    assert _artifact_rows(state, operation["operation_id"]) == 0
    assert _operation_status(state, operation["operation_id"]) == "open"
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("SELECT latest_report_id FROM plans WHERE plan_id=%s",
                       (state.plan.plan_id,))
        assert cursor.fetchone()[0] == before


def test_owner_write_fence_rejects_a_publish_that_passed_the_entry_check(state):
    operation = begin(state)
    cached = CachedGet(state.persistence.pool,
                       objects=state.persistence.report_objects)
    assert cached.get(operation["operation_id"], state.actor)["status"] == "open"
    state.persistence.thread_deletion_store.revoke(state.thread_id, state.actor)
    with pytest.raises(HarnessRuntimeError) as error:
        publish(state, operation, store=cached)
    assert error.value.error.code is ErrorCode.THREAD_FORBIDDEN
    assert _artifact_rows(state, operation["operation_id"]) == 0
    assert cached.get(operation["operation_id"], state.actor)["status"] == "open"


def test_lost_response_retry_publish_is_idempotent(state):
    operation = begin(state)
    first = publish(state, operation)
    second = publish(state, operation)
    assert second["status"] == "saved"
    assert second["result_artifact_id"] == first["result_artifact_id"]
    assert _artifact_rows(state, operation["operation_id"]) == 1


def test_cancel_racing_a_paused_publish_never_leaves_a_half_version(state):
    operation = begin(state)
    paused = PausedPublish(state.persistence.pool,
                           objects=state.persistence.report_objects)
    outcome = {}

    def writer():
        try:
            outcome["record"] = publish(state, operation, store=paused)
        except Exception as error:
            outcome["error"] = error

    writer_thread = threading.Thread(target=writer)
    writer_thread.start()
    assert paused.entered.wait(5)
    assert state.persistence.run_store.transition(
        state.run_id, expected_status=RunStatus.RUNNING,
        target_status=RunStatus.CANCELLED,
        error_code=ErrorCode.RUN_CANCELLED.value, error_message="取消")
    paused.release.set()
    writer_thread.join(10)
    assert not writer_thread.is_alive()
    assert "error" in outcome
    assert _artifact_rows(state, operation["operation_id"]) == 0
    assert _operation_status(state, operation["operation_id"]) == "open"


def test_saved_result_survives_cancellation_and_replays_idempotently(state):
    operation = begin(state)
    published = publish(state, operation)
    assert state.persistence.run_store.transition(
        state.run_id, expected_status=RunStatus.RUNNING,
        target_status=RunStatus.CANCELLED,
        error_code=ErrorCode.RUN_CANCELLED.value, error_message="取消")
    again = publish(state, operation)
    assert again["status"] == "saved"
    assert again["result_artifact_id"] == published["result_artifact_id"]
    assert _artifact_rows(state, operation["operation_id"]) == 1


def test_two_concurrent_publishes_create_one_version(state):
    operation = begin(state)
    paused = PausedPublish(state.persistence.pool,
                           objects=state.persistence.report_objects)
    outcome = {}

    def paused_writer():
        outcome["first"] = publish(state, operation, store=paused)

    def normal_writer():
        outcome["second"] = publish(state, operation)

    first_thread = threading.Thread(target=paused_writer)
    first_thread.start()
    assert paused.entered.wait(5)
    second_thread = threading.Thread(target=normal_writer)
    second_thread.start()
    second_thread.join(10)
    assert not second_thread.is_alive()
    paused.release.set()
    first_thread.join(10)
    assert not first_thread.is_alive()
    assert outcome["first"]["status"] == "saved"
    assert outcome["second"]["status"] == "saved"
    assert outcome["first"]["result_artifact_id"] == outcome["second"]["result_artifact_id"]
    assert _artifact_rows(state, operation["operation_id"]) == 1


def test_revocation_fences_draft_plan_and_artifact_writes(state):
    draft = state.persistence.planning_store.get_by_thread(state.thread_id, state.actor)
    revision = PlanRevision(
        revision_id=str(uuid4()), plan_id=state.plan.plan_id,
        thread_id=state.thread_id, status=RevisionStatus.WORKING,
        payload=state.revision.payload, created_by_user_id=state.actor,
        based_on_revision_id=state.revision.revision_id,
        created_at=utc_now().isoformat())
    state.persistence.thread_deletion_store.revoke(state.thread_id, state.actor)
    with pytest.raises(HarnessRuntimeError) as draft_error:
        state.persistence.planning_store.update(draft, expected_version=draft.version)
    assert draft_error.value.error.code is ErrorCode.THREAD_FORBIDDEN
    with pytest.raises(HarnessRuntimeError) as revision_error:
        state.persistence.plan_store.append_working_revision(
            revision, state.actor, expected_revision_id=state.revision.revision_id,
            expected_requirements_version=1)
    assert revision_error.value.error.code is ErrorCode.THREAD_FORBIDDEN
    with pytest.raises(HarnessRuntimeError) as artifact_error:
        state.persistence.artifact_store.request(state.revision, "html", state.actor)
    assert artifact_error.value.error.code is ErrorCode.THREAD_FORBIDDEN


def test_deleted_thread_never_reopens_open_operations_or_versions(state, tmp_path):
    operation = begin(state)
    published = publish(state, operation)
    path = asyncio.run(prepare(state, tmp_path))
    result = _delete(state, path)
    assert result.phase == "completed"
    assert _count(state, "SELECT COUNT(*) FROM report_operations WHERE thread_id=%s "
                  "AND status='open'", (state.thread_id,)) == 0
    assert _operation_status(state, operation["operation_id"]) == "saved"
    with pytest.raises(HarnessRuntimeError):
        begin(state, "after-delete")
    assert _count(state, "SELECT COUNT(*) FROM planning_drafts WHERE thread_id=%s",
                  (state.thread_id,)) == 0
    assert _artifact_rows(state, operation["operation_id"]) == 1
    with pytest.raises(HarnessRuntimeError):
        state.persistence.artifact_store.get_content(
            published["result_artifact_id"], state.actor)
    assert _artifact_rows(state, operation["operation_id"]) == 1
