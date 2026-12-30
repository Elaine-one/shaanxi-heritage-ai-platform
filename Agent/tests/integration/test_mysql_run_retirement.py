"""real MySQL ledger + real SQLite site, including process kills."""
import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import time

import pytest
from langgraph.graph import END, StateGraph
from typing import TypedDict

from Agent.core.contracts import ContextOutput, RunStatus, for_testing
from Agent.runtime import ControlledLoop, ModelResponse, RuntimeEventProjector, ToolExecutor
from Agent.runtime.checkpointing.checkpoint import (checkpoint_thread_id, execution_scope,
                                       open_sqlite_checkpointer)
from Agent.runtime.checkpointing.checkpoint_journal import SqliteToolExecutionJournal
from Agent.core.contracts.completion import encode_completion
from Agent.runtime.models.model import ToolCallRequest
from Agent.tools.execution_history import build_execution_history_reader
from Agent.tests.fixtures.completion_recovery_worker import harness as build_harness
from Agent.tests.integration.test_mysql_report_operations import begin, publish, state  # noqa: F401
from Agent.threads import MessageRole, TranscriptMessage
from conftest import requires_mysql

pytestmark = [pytest.mark.integration, requires_mysql]


class OtherState(TypedDict):
    value: int


async def prepare(state, tmp_path, *, text="合成退休回答"):
    path = tmp_path / "execution.db"
    saver = await open_sqlite_checkpointer(str(path))
    journal = SqliteToolExecutionJournal(path)
    builder = StateGraph(OtherState)
    builder.add_node("one", lambda value: {"value": value.get("value", 0) + 1})
    builder.set_entry_point("one")
    builder.add_conditional_edges("one", lambda value: END)
    await builder.compile(checkpointer=saver).ainvoke(
        {"value": 0}, {"configurable": {"thread_id": checkpoint_thread_id("other-run")}})
    await journal.begin(("other-run", 0, "call"), fingerprint="f", attempt_id="a",
                        recovery_safe=False)
    await journal.finish(("other-run", 0, "call"), fingerprint="f", attempt_id="a",
                         outcome={"auxiliary_tokens": 0, "auxiliary_steps": 0})

    class Model:
        def __init__(self):
            self.calls = 0

        async def step(self, request):
            self.calls += 1
            if self.calls == 1:
                return ModelResponse(content="", tool_calls=[ToolCallRequest(
                    "call-1", "read_execution_history", {"limit": 1})],
                    token_usage=7)
            return ModelResponse(content=text, done=True, token_usage=7,
                                 continuation={"reasoning_content": "fixture-private"})

    try:
        result = await ControlledLoop(
            model=Model(), executor=ToolExecutor([build_execution_history_reader()], 10),
            projector=RuntimeEventProjector(state.persistence.event_store),
            limits=for_testing(), is_cancelled=lambda: False,
            actor_user_id=state.actor, checkpointer=saver, tool_journal=journal,
            execution_context={"_run_execution_token": state.token},
            execution_archive=state.persistence.execution_archive).run(
                run_id=state.run_id, thread_id=state.thread_id, user_input="合成测试",
                context=ContextOutput(thread_id=state.thread_id, sections=[], total_tokens=0))
        assert result.status is RunStatus.COMPLETED
        checkpoint = await saver.aget_tuple(
            {"configurable": {"thread_id": checkpoint_thread_id(state.run_id)}})
        assert checkpoint.checkpoint["channel_values"]["execution_scope"] == execution_scope(
            run_id=state.run_id, thread_id=state.thread_id,
            actor_user_id=state.actor, journal=journal.namespace)
        state.persistence.transcript_store.append(TranscriptMessage(
            message_id=f"msg-{state.run_id}-a{len(text)}", thread_id=state.thread_id,
            sequence=2, role=MessageRole.ASSISTANT, content=text, run_id=state.run_id,
            provenance={"kind": "visible_output", "output_end": len(text)}))
        assert state.persistence.run_store.transition(
            state.run_id, expected_status=RunStatus.RUNNING, target_status=RunStatus.COMPLETED,
            execution_token=state.token, completion_event=encode_completion({}))
        state.persistence.run_store.release_execution_lease(state.run_id, state.token)
    finally:
        await journal.aclose()
        await saver.conn.close()
    return path


def retire(state, path, *, ledger=None, report_lookup=None, report_open_lookup=None):
    async def scenario():
        journal = SqliteToolExecutionJournal(path)
        value = build_harness(
            state.persistence, checkpoint_db=str(path), tool_journal=journal,
            execution_archive=state.persistence.execution_archive,
            retirement_ledger=ledger or state.persistence.retirement_store,
            report_lookup=report_lookup or state.persistence.report_store.list_for_run,
            report_open_lookup=report_open_lookup or state.persistence.report_store.has_open_for_run)
        try:
            return await value.retire_run(state.run_id, state.actor)
        finally:
            await value.aclose()
            await journal.aclose()

    return asyncio.run(scenario())


def sqlite_counts(path, thread_id, run_id):
    with sqlite3.connect(str(path)) as conn:
        checkpoints = conn.execute("SELECT COUNT(*) FROM checkpoints WHERE thread_id=?",
                                   (thread_id,)).fetchone()[0]
        writes = conn.execute("SELECT COUNT(*) FROM writes WHERE thread_id=?",
                              (thread_id,)).fetchone()[0]
        tools = conn.execute("SELECT COUNT(*) FROM heritage_tool_receipts WHERE run_id=?",
                             (run_id,)).fetchone()[0]
        stages = conn.execute("SELECT COUNT(*) FROM heritage_stage_receipts WHERE run_id=?",
                              (run_id,)).fetchone()[0]
    return checkpoints, writes, tools, stages


def test_retirement_keeps_archive_reply_fees_and_report_rows(state, tmp_path):
    operation = publish(state, begin(state))
    path = asyncio.run(prepare(state, tmp_path))
    artifact = state.persistence.artifact_store.get_content(operation["result_artifact_id"], state.actor)
    usage_before = [event.event_id for event in state.persistence.event_store.list_events(state.run_id)
                    if event.type.value == "model_usage"]
    result = retire(state, path)
    assert result.counts.checkpoints > 0 and result.already_retired is False
    assert sqlite_counts(path, checkpoint_thread_id(state.run_id), state.run_id) == (0, 0, 0, 0)
    assert sqlite_counts(path, checkpoint_thread_id("other-run"), "other-run")[0] > 0
    assert sqlite_counts(path, checkpoint_thread_id("other-run"), "other-run")[2] == 1
    assert path.exists()
    assert state.persistence.execution_archive.page(
        run_id=state.run_id, thread_id=state.thread_id, actor_user_id=state.actor,
        start_index=0, limit=10).head.count == 2
    assert state.persistence.artifact_store.get_content(operation["result_artifact_id"], state.actor) == artifact
    assert state.persistence.report_store.get(operation["operation_id"], state.actor)["status"] == "saved"
    assert [event.event_id for event in state.persistence.event_store.list_events(state.run_id)
            if event.type.value == "model_usage"] == usage_before
    record = state.persistence.retirement_store.get(state.run_id)
    assert record.phase == "retired" and record.proof["version"] == 2
    assert record.proof["site_identity"] == SqliteToolExecutionJournal(path).namespace
    assert record.proof["checkpoint_scope_digest"]
    again = retire(state, path)
    assert again.already_retired is True and again.counts == result.counts


def test_open_report_operation_must_be_settled_by_its_owner_first(state, tmp_path):
    begin(state)
    path = asyncio.run(prepare(state, tmp_path))
    with pytest.raises(Exception) as error:
        retire(state, path)
    assert (error.value.error.details or {})["reason"] == "report_open"
    assert sqlite_counts(path, checkpoint_thread_id(state.run_id), state.run_id)[0] > 0
    assert state.persistence.retirement_store.get(state.run_id) is None
    settled = state.persistence.report_store.settle_orphaned()
    assert settled
    result = retire(state, path)
    assert result.counts.checkpoints > 0
    assert sqlite_counts(path, checkpoint_thread_id(state.run_id), state.run_id) == (0, 0, 0, 0)


def wait_checkpoint_reopen(root):
    """Wait for the production checkpointer to reopen a killed worker's site.

    On Windows, the DB file is briefly still held after process termination;
    the production opener already retries WAL setup, so reusing it both
    synchronizes the test and verifies that the real recovery path succeeds.
    """
    fixture = json.loads((root / "fixture.json").read_text(encoding="utf-8"))
    path = fixture.get("checkpoint_db")
    if not path or not os.path.exists(path):
        return

    async def reopen():
        saver = await open_sqlite_checkpointer(path)
        try:
            await saver.aget_tuple(
                {"configurable": {"thread_id": checkpoint_thread_id("reopen-probe")}})
        finally:
            await saver.conn.close()

    asyncio.run(reopen())


def _spawn_worker(root, mode, env):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with (root / f"out-{mode}.log").open("wb") as out, (root / f"err-{mode}.log").open("wb") as err:
        process = subprocess.Popen(
            [sys.executable, "-m", "Agent.tests.fixtures.retirement_worker",
             "--root", str(root), "--mode", mode],
            env=env, stdout=out, stderr=err, creationflags=flags)
        deadline = time.monotonic() + 25
        while not (root / "ready").exists():
            if process.poll() is not None or time.monotonic() > deadline:
                break
            time.sleep(0.05)
        assert (root / "ready").exists(), (root / f"err-{mode}.log").read_text(
            encoding="utf-8", errors="replace")
        process.kill()
        process.wait(timeout=10)
    wait_checkpoint_reopen(root)
    return process


def _resume_worker(root, env):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with (root / "out-resume.log").open("wb") as out, (root / "err-resume.log").open("wb") as err:
        process = subprocess.run(
            [sys.executable, "-m", "Agent.tests.fixtures.retirement_worker",
             "--root", str(root), "--mode", "resume"],
            env=env, stdout=out, stderr=err, creationflags=flags, timeout=60)
    failure = None
    if (root / "failure.json").exists():
        failure = json.loads((root / "failure.json").read_text(encoding="utf-8"))
    result = None
    if (root / "result.json").exists():
        result = json.loads((root / "result.json").read_text(encoding="utf-8"))
    return process.returncode, failure, result


def _worker_root(state, tmp_path, path):
    root = tmp_path / "worker"
    root.mkdir(exist_ok=True)
    (root / "fixture.json").write_text(json.dumps({
        "run_id": state.run_id, "actor": state.actor,
        "thread_id": state.thread_id, "checkpoint_db": str(path)}), encoding="utf-8")
    env = {**os.environ, "AGENT_E2E_DB_ENV_FILE": os.environ["AGENT_DB_ENV_FILE"]}
    return root, env


@pytest.mark.parametrize("mode", ["crash-before-site", "crash-after-site"])
def test_process_kill_then_resume_finishes_exactly_the_site_rows(state, tmp_path, mode):
    path = asyncio.run(prepare(state, tmp_path))
    root, env = _worker_root(state, tmp_path, path)
    process = _spawn_worker(root, mode, env)
    assert process.returncode != 0
    if mode == "crash-before-site":
        assert sqlite_counts(path, checkpoint_thread_id(state.run_id), state.run_id)[0] > 0
        assert state.persistence.retirement_store.get(state.run_id).phase == "retiring"
    else:
        assert sqlite_counts(path, checkpoint_thread_id(state.run_id), state.run_id) == (0, 0, 0, 0)
        assert state.persistence.retirement_store.get(state.run_id).phase == "retiring"
    returncode, failure, result = _resume_worker(root, env)
    assert returncode == 0, (root / "err-resume.log").read_text(
        encoding="utf-8", errors="replace")
    assert failure is None
    assert result["checkpoint_rows"] > 0 and result["already_retired"] is False
    assert sqlite_counts(path, checkpoint_thread_id(state.run_id), state.run_id) == (0, 0, 0, 0)
    assert state.persistence.retirement_store.get(state.run_id).phase == "retired"
    assert state.persistence.execution_archive.page(
        run_id=state.run_id, thread_id=state.thread_id, actor_user_id=state.actor,
        start_index=0, limit=1).head.count == 2


def test_predelete_retry_rejects_corrupted_archive_body(state, tmp_path):
    path = asyncio.run(prepare(state, tmp_path))
    root, env = _worker_root(state, tmp_path, path)
    _spawn_worker(root, "crash-before-site", env)
    assert sqlite_counts(path, checkpoint_thread_id(state.run_id), state.run_id)[0] > 0
    assert state.persistence.retirement_store.get(state.run_id).phase == "retiring"
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("UPDATE execution_archive_entries SET body=%s "
                       "WHERE run_id=%s AND entry_index=0",
                       ('{"kind":"assistant","content":"tampered"}', state.run_id))
    returncode, failure, result = _resume_worker(root, env)
    assert returncode != 0 and result is None
    assert failure["reason"] in {"archive_invalid", "archive_truncated"}
    assert failure["stage"] == "precheck"
    assert sqlite_counts(path, checkpoint_thread_id(state.run_id), state.run_id)[0] > 0
    assert state.persistence.retirement_store.get(state.run_id).phase == "retiring"


def test_predelete_retry_rejects_tampered_ledger_proof(state, tmp_path):
    path = asyncio.run(prepare(state, tmp_path))
    root, env = _worker_root(state, tmp_path, path)
    _spawn_worker(root, "crash-before-site", env)
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("UPDATE run_retirements SET proof=JSON_SET(proof,'$.usage_events',999) "
                       "WHERE run_id=%s", (state.run_id,))
    returncode, failure, result = _resume_worker(root, env)
    assert returncode != 0 and result is None
    assert failure["reason"] == "ledger_invalid"
    assert failure["stage"] == "unknown"
    assert sqlite_counts(path, checkpoint_thread_id(state.run_id), state.run_id)[0] > 0
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("SELECT phase FROM run_retirements WHERE run_id=%s",
                       (state.run_id,))
        assert cursor.fetchone()[0] == "retiring"


def test_postdelete_retry_requires_the_marker(state, tmp_path):
    path = asyncio.run(prepare(state, tmp_path))
    root, env = _worker_root(state, tmp_path, path)
    _spawn_worker(root, "crash-after-site", env)
    with sqlite3.connect(str(path)) as conn:
        conn.execute("DELETE FROM heritage_retirements WHERE run_id=?", (state.run_id,))
        conn.commit()
    returncode, failure, result = _resume_worker(root, env)
    assert returncode != 0 and result is None
    assert failure["reason"] == "site_unproven"
    assert failure["stage"] == "deleted"
    assert state.persistence.retirement_store.get(state.run_id).phase == "retiring"


def test_postdelete_retry_rejects_tampered_marker_counts(state, tmp_path):
    path = asyncio.run(prepare(state, tmp_path))
    root, env = _worker_root(state, tmp_path, path)
    _spawn_worker(root, "crash-after-site", env)
    with sqlite3.connect(str(path)) as conn:
        conn.execute("UPDATE heritage_retirements SET checkpoint_rows=0 WHERE run_id=?",
                     (state.run_id,))
        conn.commit()
    returncode, failure, result = _resume_worker(root, env)
    assert returncode != 0 and result is None
    assert failure["reason"] == "marker_invalid"
    assert failure["stage"] == "deleted"
    assert state.persistence.retirement_store.get(state.run_id).phase == "retiring"


def test_open_report_outside_the_bounded_window_blocks_retirement(state, tmp_path):
    operations = [begin(state, f"request-{index}") for index in range(9)]
    # 快速创建时可能共用时间戳。按列表的第二排序键挑选窗口外的操作。
    oldest = min(operations, key=lambda row: (row["created_at"], row["operation_id"]))["operation_id"]
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("UPDATE report_operations SET status='failed' "
                       "WHERE run_id=%s AND operation_id<>%s",
                       (state.run_id, oldest))
    path = asyncio.run(prepare(state, tmp_path))
    listed = state.persistence.report_store.list_for_run(state.run_id, state.actor)
    assert len(listed) == 8 and oldest not in [row["operation_id"] for row in listed]
    assert state.persistence.report_store.has_open_for_run(state.run_id, state.actor)
    with pytest.raises(Exception) as error:
        retire(state, path)
    assert (error.value.error.details or {})["reason"] == "report_open"
    assert sqlite_counts(path, checkpoint_thread_id(state.run_id), state.run_id)[0] > 0
    assert state.persistence.retirement_store.get(state.run_id) is None
    settled = state.persistence.report_store.settle_orphaned()
    assert oldest in settled
    result = retire(state, path)
    assert result.counts.checkpoints > 0
    assert sqlite_counts(path, checkpoint_thread_id(state.run_id), state.run_id) == (0, 0, 0, 0)
