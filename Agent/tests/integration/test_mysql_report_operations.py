""" atomicity/idempotency/lease counterexamples against an isolated real MySQL."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import threading
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest

from Agent.core.contracts import ErrorCode, RevisionStatus, RunStatus
from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.plan_artifacts.plan import PlanRevision
from Agent.domain.plan_artifacts.report_operation import ReportGoal
from Agent.domain.planning_draft.planning import PlanningDraft, PlanningDraftStatus, PlanningRequirements
from Agent.infrastructure.persistence import build_persistence_components, load_persistence_config
from Agent.infrastructure.persistence.report_store import MySqlReportStore
from Agent.runtime import HarnessRuntimeError
from Agent.runtime.run_lifecycle import PersistedRun
from Agent.threads.models import MessageRole, ThreadMetadata, TranscriptMessage
from conftest import requires_mysql

pytestmark = [pytest.mark.integration, requires_mysql]


@pytest.fixture
def state():
    persistence = build_persistence_components(load_persistence_config())
    actor, thread_id, run_id, token = (str(uuid4()) for _ in range(4))
    now = datetime.now(timezone.utc).isoformat()
    persistence.thread_store.create(ThreadMetadata(thread_id=thread_id, user_id=actor))
    persistence.planning_store.create_or_get(PlanningDraft(draft_id=str(uuid4()), thread_id=thread_id,
        actor_user_id=actor, status=PlanningDraftStatus.COLLECTING, requirements=PlanningRequirements(),
        manual_preferences=(), favorite_preferences=(), version=1, created_at=now, updated_at=now), actor)
    plan = persistence.plan_store.create_plan(str(uuid4()), thread_id, actor)
    payload = ActivityPlan.from_payload(dict(schema_version=10, requirements_version=1, requested_days=1,
        days=[dict(day_index=1, items=[dict(activity_id=str(uuid4()), kind="rest", title="机动休息", provenance={"source": "model"})])])).to_payload()
    revision = PlanRevision(revision_id=str(uuid4()), plan_id=plan.plan_id, thread_id=thread_id,
        status=RevisionStatus.WORKING, payload=payload, created_by_user_id=actor)
    persistence.plan_store.append_working_revision(revision, actor, expected_revision_id=None, expected_requirements_version=1)
    persistence.run_store.create(PersistedRun(run_id=run_id, thread_id=thread_id, user_id=actor,
        status=RunStatus.RUNNING, execution_token=token, created_at=now, updated_at=now))
    message_id = f"msg-{run_id}-u"
    persistence.transcript_store.append(TranscriptMessage(message_id=message_id, thread_id=thread_id,
        sequence=1, role=MessageRole.USER, content="生成并保存意向攻略", run_id=run_id))
    base = dict(actor=actor, thread_id=thread_id, plan_id=plan.plan_id, source_revision_id=revision.revision_id,
                requirements_version=1, expected_latest_report_id=None,
                goal=ReportGoal(purpose="draft", source_message_id=message_id), run_id=run_id, execution_token=token)
    result = SimpleNamespace(persistence=persistence, actor=actor, thread_id=thread_id, run_id=run_id,
                             token=token, revision=revision, plan=plan, base=base, store=persistence.report_store)
    try:
        yield result
    finally:
        with persistence.pool.transaction() as cursor:
            from Agent.tests.fixtures.archive_cleanup import clear_fixture_archives
            clear_fixture_archives(cursor, thread_id=thread_id)
            for table in ("conversation_summary_heads", "conversation_summaries", "report_operations", "artifacts", "plan_revisions", "plans", "planning_drafts",
                          "thread_research_records", "runtime_events", "transcript_messages",
                          "thread_deletion_runs", "thread_deletions", "run_retirements",
                          "runs", "threads"):
                cursor.execute(f"DELETE FROM {table} WHERE thread_id=%s", (thread_id,))
            for table in ("report_operations", "artifacts", "plan_revisions", "plans", "planning_drafts", "threads"):
                cursor.execute(f"SELECT COUNT(*) FROM {table} WHERE thread_id=%s", (thread_id,))
                assert cursor.fetchone()[0] == 0
        persistence.close()


def begin(state, key="request-1", **changes):
    return state.store.begin(request_key=key, **{**state.base, **changes})


def publish(state, operation, *, content="<!doctype html><title>攻略</title>", store=None, token=None):
    return (store or state.store).publish(operation_id=operation["operation_id"], actor=state.actor,
        run_id=state.run_id, execution_token=token or state.token, content=content,
        metadata={"template_version": "test-1"}, assessment="complete")


def artifact_count(state):
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("SELECT COUNT(*) FROM artifacts WHERE plan_id=%s", (state.plan.plan_id,))
        return cursor.fetchone()[0]


def test_run_scoped_cancel_settlement_requires_terminal_run_without_lease(state):
    operation = begin(state)
    assert state.store.settle_orphaned(run_id=state.run_id) == []
    state.persistence.run_store.transition(state.run_id,
        expected_status=RunStatus.RUNNING, target_status=RunStatus.CANCELLED)
    assert state.store.settle_orphaned(run_id=state.run_id) == []
    state.persistence.run_store.release_execution_lease(state.run_id, state.token)
    assert state.store.settle_orphaned(run_id="another-run") == []
    assert state.store.settle_orphaned(run_id=state.run_id) == [operation["operation_id"]]
    assert state.store.get(operation["operation_id"], state.actor)["status"] == "cancelled"
    assert state.store.settle_orphaned(run_id=state.run_id) == []


def test_same_source_can_have_two_report_versions_without_modifying_working_revision(state):
    first = publish(state, begin(state), content="<!doctype html><p>第一版</p>")
    second = publish(state, begin(state, "request-2", expected_latest_report_id=first["result_artifact_id"]), content="<!doctype html><p>第二版</p>")
    assert first["result_artifact_id"] != second["result_artifact_id"]
    assert state.persistence.artifact_store.get_content(first["result_artifact_id"], state.actor)[1] == "<!doctype html><p>第一版</p>"
    assert state.persistence.artifact_store.get(second["result_artifact_id"], state.actor).metadata["report_version"] == 2
    plan = state.persistence.plan_store.get_plan(state.plan.plan_id, state.actor)
    assert plan.latest_report_id == second["result_artifact_id"]
    assert plan.working_revision_id == state.revision.revision_id
    assert plan.committed_revision_id is plan.candidate_revision_id is None
    assert state.persistence.plan_store.get_revision(state.revision.revision_id, state.actor) == state.revision
    assert state.persistence.planning_store.get_by_thread(state.thread_id, state.actor).version == 1
    assert len(state.persistence.plan_store.list_revisions(state.plan.plan_id, state.actor)) == 1


def test_response_lost_after_commit_replay_returns_saved_even_after_run_has_ended(state):
    operation = begin(state)
    original = publish(state, operation)
    state.persistence.run_store.transition(state.run_id, expected_status=RunStatus.RUNNING, target_status=RunStatus.COMPLETED)
    replay = begin(state)
    again = publish(state, operation, content="<!doctype html><p>不能覆盖原正文</p>")
    assert replay["result_artifact_id"] == again["result_artifact_id"] == original["result_artifact_id"]
    assert artifact_count(state) == 1
    assert "不能覆盖" not in state.persistence.artifact_store.get_content(original["result_artifact_id"], state.actor)[1]


def test_same_key_with_changed_input_conflicts_and_foreign_owner_cannot_read(state):
    operation = begin(state)
    with pytest.raises(HarnessRuntimeError) as error:
        begin(state, expected_latest_report_id=str(uuid4()))
    assert error.value.code is ErrorCode.PLAN_REVISION_CONFLICT
    with pytest.raises(HarnessRuntimeError) as error:
        state.store.get(operation["operation_id"], "other-owner")
    assert error.value.code is ErrorCode.PLAN_REVISION_NOT_FOUND
    assert artifact_count(state) == 0


def test_concurrent_distinct_updates_have_one_winner_and_durable_superseded_loser(state):
    operations = [begin(state, "request-a"), begin(state, "request-b")]
    barrier = threading.Barrier(2)
    def worker(operation):
        barrier.wait(timeout=5)
        return publish(state, operation)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(worker, operations))
    assert sorted(row["status"] for row in results) == ["saved", "superseded"]
    assert artifact_count(state) == 1
    loser = next(row for row in results if row["status"] == "superseded")
    assert state.store.get(loser["operation_id"], state.actor)["reason_code"] == "source_changed"


def test_same_operation_parallel_publish_is_idempotent(state):
    operation, barrier = begin(state), threading.Barrier(2)
    def worker(_):
        barrier.wait(timeout=5)
        return publish(state, operation)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(worker, range(2)))
    assert len({row["result_artifact_id"] for row in results}) == 1
    assert artifact_count(state) == 1


@pytest.mark.parametrize("change", ["working", "requirements"])
def test_stale_source_is_never_promoted_and_superseded_state_commits(state, change):
    operation = begin(state)
    if change == "working":
        revision = state.revision.model_copy(update={"revision_id": str(uuid4()), "based_on_revision_id": state.revision.revision_id})
        state.persistence.plan_store.append_working_revision(revision, state.actor,
            expected_revision_id=state.revision.revision_id, expected_requirements_version=1)
    else:
        with state.persistence.pool.transaction() as cursor:
            cursor.execute("UPDATE planning_drafts SET version=2 WHERE thread_id=%s", (state.thread_id,))
    result = publish(state, operation)
    assert result["status"] == "superseded"
    assert state.store.get(operation["operation_id"], state.actor)["status"] == "superseded"
    assert state.persistence.plan_store.get_plan(state.plan.plan_id, state.actor).latest_report_id is None
    assert artifact_count(state) == 0


def test_cancellation_before_publish_blocks_and_after_commit_cannot_unsave(state):
    operation = begin(state)
    state.persistence.run_store.transition(state.run_id, expected_status=RunStatus.RUNNING, target_status=RunStatus.CANCELLED)
    with pytest.raises(HarnessRuntimeError) as error:
        publish(state, operation)
    assert error.value.code is ErrorCode.RUN_CANCELLED
    stopped = state.store.finish(operation["operation_id"], actor=state.actor, run_id=state.run_id,
        execution_token=state.token, status="cancelled", reason_code="cancelled")
    assert stopped["status"] == "cancelled" and artifact_count(state) == 0


def test_late_cancellation_keeps_saved_fact_and_body(state):
    operation = begin(state)
    saved = publish(state, operation)
    state.persistence.run_store.transition(state.run_id, expected_status=RunStatus.RUNNING, target_status=RunStatus.CANCELLED)
    late = state.store.finish(operation["operation_id"], actor=state.actor, run_id=state.run_id,
        execution_token=state.token, status="cancelled", reason_code="cancelled")
    assert late["status"] == "saved" and late["result_artifact_id"] == saved["result_artifact_id"]
    assert state.persistence.artifact_store.get_content(saved["result_artifact_id"], state.actor)[1]


def test_new_execution_lease_fences_old_worker(state):
    operation, new_token = begin(state), str(uuid4())
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("UPDATE runs SET execution_token=%s WHERE run_id=%s", (new_token, state.run_id))
    state.store.bind_attempt(operation["operation_id"], actor=state.actor, run_id=state.run_id, execution_token=new_token)
    with pytest.raises(HarnessRuntimeError) as error:
        publish(state, operation)
    assert error.value.code is ErrorCode.PLAN_REVISION_CONFLICT
    assert artifact_count(state) == 0
    assert publish(state, operation, token=new_token)["status"] == "saved"


def test_database_failure_after_artifact_insert_rolls_back_body_operation_and_pointer(state):
    original = publish(state, begin(state))
    operation = begin(state, "update-fails", expected_latest_report_id=original["result_artifact_id"])
    class FaultPool:
        @contextmanager
        def transaction(self):
            with state.persistence.pool.transaction() as cursor:
                class Cursor:
                    def execute(self, sql, params=None):
                        if sql.startswith("UPDATE plans SET latest_report_id"):
                            raise RuntimeError("injected publish commit failure")
                        return cursor.execute(sql, params)
                    def fetchone(self):
                        return cursor.fetchone()
                yield Cursor()
    with pytest.raises(RuntimeError, match="injected"):
        publish(state, operation, store=MySqlReportStore(FaultPool()))
    assert artifact_count(state) == 1
    assert state.store.get(operation["operation_id"], state.actor)["status"] == "open"
    assert state.persistence.plan_store.get_plan(state.plan.plan_id, state.actor).latest_report_id == original["result_artifact_id"]


def test_report_schema_replaced_only_the_old_uniqueness_constraint(state):
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("SELECT INDEX_NAME FROM information_schema.STATISTICS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='artifacts'")
        names = {row[0] for row in cursor.fetchall()}
    assert "uq_artifact_revision_format" not in names
    assert {"PRIMARY", "uq_artifact_operation_format", "uq_artifact_plan_report_version"} <= names


@pytest.mark.parametrize("phase", ["inside_transaction", "after_commit"])
def test_actual_worker_process_exit_has_atomic_commit_boundary(state, phase):
    operation = begin(state)
    source = r'''
import json, os, sys
from contextlib import contextmanager
from Agent.infrastructure.persistence import load_persistence_config
from Agent.infrastructure.persistence.connection import PersistenceConnectionPool
from Agent.infrastructure.persistence.report_store import MySqlReportStore
from Agent.tests.integration.mysql_safety import verify_isolated_mysql
data = json.load(sys.stdin)
pool = PersistenceConnectionPool(load_persistence_config())
with pool.transaction() as cur:
    verify_isolated_mysql(cur, expected_uuid=os.environ['AGENT_TEST_MYSQL_UUID'], expected_marker=os.environ['AGENT_TEST_MYSQL_MARKER'])
class CrashPool:
    @contextmanager
    def transaction(self):
        with pool.transaction() as cur:
            class Cursor:
                def execute(self, sql, params=None):
                    result = cur.execute(sql, params)
                    if data['phase'] == 'inside_transaction' and sql.startswith('UPDATE plans SET latest_report_id'):
                        os._exit(71)
                    return result
                def fetchone(self): return cur.fetchone()
            yield Cursor()
MySqlReportStore(CrashPool()).publish(operation_id=data['operation_id'], actor=data['actor'], run_id=data['run_id'], execution_token=data['token'], content='<!doctype html><p>crash boundary</p>', metadata={}, assessment='complete')
os._exit(71)
'''
    payload = dict(operation_id=operation["operation_id"], actor=state.actor, run_id=state.run_id, token=state.token, phase=phase)
    process = subprocess.run([sys.executable, "-c", source], input=json.dumps(payload),
                             text=True, capture_output=True, timeout=15,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert process.returncode == 71, process.stderr
    actual = state.store.get(operation["operation_id"], state.actor)
    plan = state.persistence.plan_store.get_plan(state.plan.plan_id, state.actor)
    if phase == "inside_transaction":
        assert actual["status"] == "open" and plan.latest_report_id is None
        assert artifact_count(state) == 0
    else:
        assert actual["status"] == "saved" and plan.latest_report_id == actual["result_artifact_id"]
        assert artifact_count(state) == 1
        assert state.persistence.artifact_store.get_content(actual["result_artifact_id"], state.actor)[1]


def test_legacy_body_and_metadata_are_unchanged_by_explicit_pointer_backfill(state):
    legacy_revision, legacy_artifact = str(uuid4()), str(uuid4())
    body = "<!doctype html><p>旧报告正文，不能重新渲染</p>"
    metadata = {"template_version": "legacy-template"}
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("INSERT INTO plan_revisions (revision_id,plan_id,thread_id,based_on_revision_id,payload,status,created_by_user_id,created_at,committed_at) "
                       "VALUES (%s,%s,%s,NULL,'{}','committed',%s,'2026-01-01','2026-01-01')",
                       (legacy_revision, state.plan.plan_id, state.thread_id, state.actor))
        cursor.execute("INSERT INTO artifacts (artifact_id,revision_id,plan_id,thread_id,owner_user_id,format,status,request_parameters,metadata,created_at,updated_at,content) "
                       "VALUES (%s,%s,%s,%s,%s,'html','ready','{}',%s,'2026-01-01','2026-01-01',%s)",
                       (legacy_artifact, legacy_revision, state.plan.plan_id, state.thread_id, state.actor, json.dumps(metadata), body))
        cursor.execute("UPDATE plans SET committed_revision_id=%s WHERE plan_id=%s", (legacy_revision, state.plan.plan_id))
    with pytest.raises(HarnessRuntimeError) as error:
        state.store.backfill_legacy_latest(state.plan.plan_id, state.actor, apply=True)
    assert error.value.code is ErrorCode.THREAD_BUSY
    state.persistence.run_store.transition(state.run_id, expected_status=RunStatus.RUNNING, target_status=RunStatus.COMPLETED)
    state.persistence.run_store.release_execution_lease(state.run_id, state.token)
    dry = state.store.backfill_legacy_latest(state.plan.plan_id, state.actor)
    assert dry["changed"] is False and dry["artifact_id"] == legacy_artifact
    assert state.persistence.plan_store.get_plan(state.plan.plan_id, state.actor).latest_report_id is None
    applied = state.store.backfill_legacy_latest(state.plan.plan_id, state.actor, apply=True)
    assert applied["changed"] is True
    assert state.store.backfill_legacy_latest(state.plan.plan_id, state.actor, apply=True)["changed"] is False
    assert state.persistence.artifact_store.get_content(legacy_artifact, state.actor)[1] == body
    assert dict(state.persistence.artifact_store.get(legacy_artifact, state.actor).metadata) == metadata
    plan = state.persistence.plan_store.get_plan(state.plan.plan_id, state.actor)
    assert plan.working_revision_id == state.revision.revision_id and plan.committed_revision_id == legacy_revision
