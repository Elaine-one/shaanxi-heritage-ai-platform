"""Owner proof of committed report results; synthetic models, real process death."""
import asyncio
import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from Agent.core.contracts import ErrorCode, EventType, HarnessDependencies, RunStatus, for_testing
from Agent.orchestration.report_delivery import ReportDeliveryService
from Agent.orchestration.report_task_policy import ReportTaskPolicy
from Agent.runtime import HarnessRuntimeError, ModelResponse, PersistentHeritageHarness, ToolExecutor
from Agent.runtime.checkpoint_journal import SqliteToolExecutionJournal
from Agent.runtime.context_binding import default_context_assembler, default_transcript_resolver
from Agent.runtime.tool_catalog import StaticToolCatalog
from Agent.tests.integration.test_mysql_report_operations import state as report_state, begin, artifact_count
from Agent.tools.report_preparation import build_report_tool
from conftest import requires_mysql

pytestmark = [pytest.mark.integration, requires_mysql]
NOTES = {"title": "核对已保存报告", "overview": "保留机动时间。"}


@pytest.fixture
def state(report_state):
    try:
        yield report_state
    finally:
        with report_state.persistence.pool.transaction() as cursor:
            cursor.execute("DELETE FROM recovery_checkpoints WHERE thread_id=%s", (report_state.thread_id,))


@pytest.mark.parametrize("case", ["saved", "open", "notes", "legacy", "body", "pointer-changed", "thread", "run", "token", "actor", "cancelled", "run-cancelled"])
def test_saved_proof_needs_exact_scope_expression_body_but_not_current_plan_pointer(state, case):
    operation = begin(state)
    service = ReportDeliveryService(state.persistence)
    args = dict(operation_id=operation["operation_id"], actor=state.actor, thread_id=state.thread_id,
        run_id=state.run_id, execution_token=state.token, notes=NOTES, is_cancelled=lambda: False)
    saved = None if case == "open" else service.prepare(**args)
    before = artifact_count(state)
    if case in {"legacy", "body", "pointer-changed"}:
        with state.persistence.pool.transaction() as cursor:
            if case == "legacy":
                cursor.execute("UPDATE artifacts SET metadata=JSON_REMOVE(metadata,'$.expression_sha256') WHERE artifact_id=%s", (saved["artifact_id"],))
            elif case == "body":
                cursor.execute("UPDATE artifacts SET content='altered synthetic HTML' WHERE artifact_id=%s", (saved["artifact_id"],))
            else:
                cursor.execute("UPDATE plans SET latest_report_id=NULL,working_revision_id=NULL WHERE plan_id=%s", (state.plan.plan_id,))
    if case == "notes":
        args["notes"] = {"title": "different expression"}
    if case in {"thread", "run", "token", "actor"}:
        args[{"thread": "thread_id", "run": "run_id", "token": "execution_token", "actor": "actor"}[case]] = "another"
    if case == "cancelled":
        args["is_cancelled"] = lambda: True
    if case == "run-cancelled":
        assert state.persistence.run_store.transition(state.run_id, expected_status=RunStatus.RUNNING, target_status=RunStatus.CANCELLED)
    if case in {"thread", "run", "token", "actor", "cancelled", "run-cancelled"}:
        with pytest.raises(HarnessRuntimeError):
            service.reconcile_saved(**args)
    else:
        result = service.reconcile_saved(**args)
        if case in {"saved", "pointer-changed"}:
            assert result["artifact_id"] == saved["artifact_id"] and result["assessment"] == saved["assessment"]
        else:
            assert result is None
    assert artifact_count(state) == before


@contextmanager
def committed_worker(state, root, operation_id, *, drop_event):
    (root / "fixture.json").write_text(json.dumps(dict(actor=state.actor, run_id=state.run_id,
        thread_id=state.thread_id, token=state.token, operation_id=operation_id, notes=NOTES,
        drop_saved_event=drop_event), ensure_ascii=False), encoding="utf-8")
    environment = {**os.environ, "AGENT_E2E_DB_ENV_FILE": os.environ["AGENT_DB_ENV_FILE"]}
    with (root / "stdout.log").open("wb") as out, (root / "stderr.log").open("wb") as err:
        process = subprocess.Popen([sys.executable, "-m", "Agent.tests.fixtures.report_commit_worker", "--root", str(root)],
            env=environment, stdout=out, stderr=err, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            deadline = time.monotonic()+30
            while not (root / "committed").exists():
                if process.poll() is not None or time.monotonic() >= deadline:
                    pytest.fail((root / "stderr.log").read_text(encoding="utf-8", errors="replace"))
                time.sleep(.05)
            yield
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=10)


@pytest.mark.slow
@pytest.mark.parametrize("drop_event,wrong_expression", [(False, False), (True, False), (True, True)])
def test_kill_after_commit_before_receipt_then_recover_without_second_publish_or_review(state, tmp_path, drop_event, wrong_expression):
    operation = begin(state)
    with committed_worker(state, tmp_path, operation["operation_id"], drop_event=drop_event):
        assert artifact_count(state) == 1
    service = ReportDeliveryService(state.persistence)
    def forbidden(*args, **kwargs):
        raise AssertionError("Reconciliation may not compose, render or publish again")
    service.compose = service.publish_prepared = service.renderer = forbidden
    service.operations.publish = forbidden
    tool = build_report_tool(lambda: SimpleNamespace(deps=SimpleNamespace(report_service=service)))
    if wrong_expression:
        with state.persistence.pool.transaction() as cursor:
            cursor.execute("UPDATE artifacts SET metadata=JSON_REMOVE(metadata,'$.expression_sha256') WHERE operation_id=%s", (operation["operation_id"],))
    async def scenario():
        calls = []
        class Model:
            async def step(self, request):
                assert request.context_mode != "isolated", "must not repeat review"
                result = request.pending_tool_results[-1]
                assert result.ok and result.reconciled and result.content["saved"]
                calls.append(result.content)
                request.budget.record(dict(phase="reserved", call_id="after-reconciliation", reserved_tokens=30))
                request.budget.record(dict(phase="settled", call_id="after-reconciliation", actual_tokens=7))
                return ModelResponse(content="已核实攻略已经保存。", done=True, token_usage=7)
        p = state.persistence
        journal = SqliteToolExecutionJournal(tmp_path / "execution.db")
        deps = HarnessDependencies(limits=for_testing(), event_store=p.event_store, checkpoint_provider=p.checkpoint_provider,
            tool_catalog=StaticToolCatalog([tool.descriptor]), task_policy=ReportTaskPolicy(service),
            context_assembler=default_context_assembler(transcript_resolver=default_transcript_resolver(
                thread_repo=p.thread_store, transcript_repo=p.transcript_store)))
        value = PersistentHeritageHarness(deps=deps, run_store=p.run_store, thread_repo=p.thread_store,
            transcript_repo=p.transcript_store, recovery_store=p.recovery_store, model=Model(),
            executor=ToolExecutor([tool], default_timeout_seconds=100), checkpoint_db=str(tmp_path / "execution.db"), tool_journal=journal)
        try:
            await value.recover_run(state.run_id, state.actor)
            async with asyncio.timeout(10):
                while True:
                    run = p.run_store.get(state.run_id)
                    if run.is_terminal and run.execution_token is None:
                        break
                    await asyncio.sleep(.02)
            assert run.status is (RunStatus.FAILED if wrong_expression else RunStatus.COMPLETED)
            assert len(calls) == (0 if wrong_expression else 1) and artifact_count(state) == 1
            events = p.event_store.list_events(state.run_id)
            saved = [e for e in events if e.type is EventType.REPORT_SAVED]
            assert len(saved) == (0 if wrong_expression else 1)
            results = [e for e in events if e.type is EventType.TOOL_RESULT]
            if not wrong_expression:
                assert results[-1].payload["reconciled"] is True and results[-1].payload["attempt_count"] == 0
                assert calls[0]["report_version"] == 1
                if drop_event:
                    assert saved[0].payload["reconciled"] is True
            # Inspect the durable graph, whose counters include the original paid review once.
            from Agent.runtime.checkpoint import checkpoint_thread_id
            loop = value._make_loop(run, checkpointer=await value._runtime_checkpointer())
            snapshot = await loop._graph.aget_state({"configurable": {"thread_id": checkpoint_thread_id(state.run_id)}})
            assert snapshot.values["total_tokens"] == (3 if wrong_expression else 23)
            from Agent.tests.evaluation.c71_spend_quota import summarize_receipts
            costs = summarize_receipts((state.run_id, e.payload) for e in events if e.type is EventType.MODEL_USAGE)
            assert costs.confirmed_tokens == (16 if wrong_expression else 23) and costs.unknown_reserved_tokens == 0
            assert service.operations.get(operation["operation_id"], state.actor)["status"] == "saved"
            (tmp_path / "recovery-result.json").write_text(json.dumps(dict(status=run.status.value,
                artifacts=artifact_count(state), next_model_calls=len(calls), report_saved_events=len(saved),
                checkpoint_tokens=snapshot.values["total_tokens"], drop_saved_event=drop_event,
                proof_rejected=wrong_expression), ensure_ascii=False), encoding="utf-8")
        finally:
            await value.aclose()
            await journal.aclose()
    asyncio.run(scenario())
