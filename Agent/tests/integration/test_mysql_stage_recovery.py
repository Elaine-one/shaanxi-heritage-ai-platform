"""Production takeover of completed or unknown model/context phases after process death."""
import asyncio
import json
import os
import subprocess
import sys
import time
import sqlite3

import pytest
from Agent.core.contracts import EventType, HarnessDependencies, RunStatus, for_testing
from Agent.runtime import ControlledLoop, ModelResponse, PersistentHeritageHarness, ToolExecutor
from Agent.runtime.checkpointing.checkpoint_journal import SqliteToolExecutionJournal
from Agent.runtime.session.context_binding import default_context_assembler, default_transcript_resolver
from Agent.runtime.tooling.tool_catalog import StaticToolCatalog
from Agent.tests.evaluation.c71_spend_quota import summarize_receipts
from Agent.tests.integration.test_mysql_report_operations import state as report_state
from conftest import requires_mysql

pytestmark = [pytest.mark.integration, requires_mysql]


@pytest.fixture
def state(report_state):
    try:
        yield report_state
    finally:
        with report_state.persistence.pool.transaction() as cursor:
            cursor.execute("DELETE FROM recovery_checkpoints WHERE thread_id=%s", (report_state.thread_id,))


def killed_stage(state, root, mode, *, archive=False):
    (root / "fixture.json").write_text(json.dumps(dict(mode=mode, actor=state.actor, run_id=state.run_id,
        thread_id=state.thread_id, token=state.token, archive=archive)), encoding="utf-8")
    with (root / "stdout.log").open("wb") as out, (root / "stderr.log").open("wb") as err:
        process = subprocess.Popen([sys.executable, "-m", "Agent.tests.fixtures.stage_recovery_worker", "--root", str(root)],
            env={**os.environ, "AGENT_E2E_DB_ENV_FILE": os.environ["AGENT_DB_ENV_FILE"]}, stdout=out, stderr=err,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            deadline = time.monotonic()+30
            while not (root / "ready").exists():
                if process.poll() is not None or time.monotonic() >= deadline:
                    pytest.fail((root / "stderr.log").read_text(encoding="utf-8", errors="replace"))
                time.sleep(.05)
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=10)


@pytest.mark.parametrize("mode,tokens,main_calls,corrupt", [("model-complete", 11, 0, False), ("context-complete", 20, 1, False),
    ("model-pending", 11, 0, False), ("model-unknown", 100, 0, False), ("context-pending", 13, 0, False),
    pytest.param("model-complete", 11, 0, True, id="corrupt-negative-cost")])
def test_owner_takeover_preserves_phase_costs_and_never_repeats_unknown_calls(state, tmp_path, monkeypatch, mode, tokens, main_calls, corrupt):
    killed_stage(state, tmp_path, mode)
    if corrupt:
        from Agent.runtime.checkpointing.stage_journal import seal, unseal
        with sqlite3.connect(tmp_path / "execution.db") as connection:
            text = connection.execute("SELECT output FROM heritage_stage_receipts WHERE node='model_step'").fetchone()[0]
            packed = unseal(text)
            packed["changes"]["total_tokens"] = {"value": -1}
            connection.execute("UPDATE heritage_stage_receipts SET output=? WHERE node='model_step'", (seal(packed),))
    async def scenario():
        called, outcomes = [], []
        class Model:
            async def prepare_context(self, request):
                pytest.fail("Completed/unknown context phase must not be invoked again")
            async def step(self, request):
                assert mode == "context-complete"
                assert request.context_checkpoint["fixture_summary"]["value"] == "已提交摘要"
                assert request.initial_user_input == "原阶段请求"
                called.append(True)
                request.budget.record(dict(phase="reserved", call_id="new-main", reserved_tokens=100))
                request.budget.record(dict(phase="settled", call_id="new-main", actual_tokens=7))
                return ModelResponse(content="摘要恢复后继续回答", done=True, token_usage=7)
        original = ControlledLoop.run
        async def capture(self, *args, **kwargs):
            outcome = await original(self, *args, **kwargs)
            outcomes.append(outcome)
            return outcome
        monkeypatch.setattr(ControlledLoop, "run", capture)
        p = state.persistence
        journal = SqliteToolExecutionJournal(tmp_path / "execution.db")
        deps = HarnessDependencies(limits=for_testing(), event_store=p.event_store, checkpoint_provider=p.checkpoint_provider,
            tool_catalog=StaticToolCatalog([]), context_assembler=default_context_assembler(
                transcript_resolver=default_transcript_resolver(thread_repo=p.thread_store, transcript_repo=p.transcript_store)))
        value = PersistentHeritageHarness(deps=deps, run_store=p.run_store, thread_repo=p.thread_store,
            transcript_repo=p.transcript_store, recovery_store=p.recovery_store, model=Model(),
            executor=ToolExecutor([], 10), checkpoint_db=str(tmp_path / "execution.db"), tool_journal=journal)
        try:
            await value.recover_run(state.run_id, state.actor)
            async with asyncio.timeout(10):
                while True:
                    run = p.run_store.get(state.run_id)
                    if run.is_terminal and run.execution_token is None:
                        break
                    await asyncio.sleep(.02)
            complete = mode.endswith("complete") and not corrupt
            assert run.status is (RunStatus.COMPLETED if complete else RunStatus.FAILED)
            assert len(called) == main_calls and len(outcomes) == 1
            outcome = outcomes[0]
            assert outcome.total_tokens == tokens
            assert outcome.model_steps == (2 if mode == "context-complete" else 1)
            events = p.event_store.list_events(state.run_id)
            assert sum(e.type is EventType.DONE for e in events) == int(complete)
            costs = summarize_receipts((state.run_id, e.payload) for e in events if e.type is EventType.MODEL_USAGE)
            assert costs.conservative_total == tokens
            assert costs.unknown_reserved_tokens == (100 if mode == "model-unknown" else 0)
            assert "fixture-private-state" not in json.dumps([e.payload for e in events])
            visible = "".join(e.payload["text"] for e in events if e.type is EventType.CONTENT_DELTA)
            assert visible.count("阶段公开回复") == (0 if mode.startswith("context") else 1)
            transcript = p.transcript_store.list_messages(state.thread_id)
            assert len([m for m in transcript if m.role.value == "user"]) == 1
            if visible:
                public = [m for m in transcript
                          if (m.provenance or {}).get("kind") == "visible_output"]
                assert public and public[-1].content == visible
            if not complete:
                # 失败终态在正文之后追加一条 system 失败通知，刷新可见。
                assert transcript[-1].role.value == "system"
                assert (transcript[-1].provenance or {}).get("kind") == "run_failure"
                assert outcome.error.error.details["reason"] == ("stage_receipt_invalid" if corrupt else "stage_outcome_unknown")
            usage = [e for e in events if e.type is EventType.MODEL_USAGE]
            assert all(e.payload.get("execution_stage_id") and e.payload.get("logical_call_id") for e in usage)
            (tmp_path / "result.json").write_text(json.dumps(dict(mode=mode, status=run.status.value,
                tokens=outcome.total_tokens, model_steps=outcome.model_steps, new_main_calls=len(called),
                confirmed_tokens=costs.confirmed_tokens, unknown_reserved_tokens=costs.unknown_reserved_tokens,
                public_text=visible, lease_released=run.execution_token is None, corrupted_receipt=corrupt), ensure_ascii=False), encoding="utf-8")
        finally:
            await value.aclose()
            await journal.aclose()
    asyncio.run(scenario())
