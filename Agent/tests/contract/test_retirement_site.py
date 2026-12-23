"""the real SQLite execution site deletes one Run's rows atomically."""
import asyncio

import aiosqlite
import pytest
from langgraph.graph import END, StateGraph
from typing import TypedDict

from Agent.runtime.checkpointing.checkpoint import checkpoint_thread_id, open_sqlite_checkpointer
from Agent.runtime.checkpointing.checkpoint_journal import (SqliteToolExecutionJournal,
                                               checkpoint_site_matches)
from Agent.runtime.checkpointing.stage_journal import pack_output


class State(TypedDict):
    value: int


def _graph(checkpointer):
    builder = StateGraph(State)
    builder.add_node("one", lambda state: {"value": state.get("value", 0) + 1})
    builder.set_entry_point("one")
    builder.add_conditional_edges("one", lambda state: END)
    return builder.compile(checkpointer=checkpointer)


async def _write_checkpoint(saver, run_id):
    await _graph(saver).ainvoke({"value": 0}, {
        "configurable": {"thread_id": checkpoint_thread_id(run_id)}})


async def _row_counts(path, thread_id, run_id):
    async with aiosqlite.connect(str(path)) as conn:
        async with conn.execute("SELECT COUNT(*) FROM checkpoints WHERE thread_id=?", (thread_id,)) as cur:
            checkpoints = (await cur.fetchone())[0]
        async with conn.execute("SELECT COUNT(*) FROM writes WHERE thread_id=?", (thread_id,)) as cur:
            writes = (await cur.fetchone())[0]
        async with conn.execute("SELECT COUNT(*) FROM heritage_tool_receipts WHERE run_id=?", (run_id,)) as cur:
            tools = (await cur.fetchone())[0]
        async with conn.execute("SELECT COUNT(*) FROM heritage_stage_receipts WHERE run_id=?", (run_id,)) as cur:
            stages = (await cur.fetchone())[0]
    return checkpoints, writes, tools, stages


def _run(tmp_path, body):
    async def scenario():
        return await body(tmp_path)

    return asyncio.run(scenario())


def test_site_deletes_only_the_target_run_and_records_counts(tmp_path):
    async def body(tmp_path):
        path = tmp_path / "site.db"
        saver = await open_sqlite_checkpointer(str(path))
        journal = SqliteToolExecutionJournal(path)
        try:
            await _write_checkpoint(saver, "run-a")
            await _write_checkpoint(saver, "run-b")
            await journal.begin(("run-a", 0, "call-1"), fingerprint="f", attempt_id="a",
                                recovery_safe=False)
            await journal.finish(("run-a", 0, "call-1"), fingerprint="f", attempt_id="a",
                                 outcome={"auxiliary_tokens": 0, "auxiliary_steps": 0})
            await journal.stage_receipts.begin(("run-a", "model_step", 0),
                                              fingerprint="s", attempt_id="a")
            await journal.stage_receipts.finish(("run-a", "model_step", 0), fingerprint="s",
                                               attempt_id="a", output=pack_output({}, {}))
            others = await _row_counts(path, checkpoint_thread_id("run-b"), "run-b")
            assert others[0] > 0 and others[1] > 0 and others[2:] == (0, 0)
            async with journal.execution_guard("run-a") as site:
                counts = await journal.inspect_site("run-a", checkpoint_thread_id("run-a"))
                assert counts.checkpoints > 0 and counts.tool_receipts == 1
                assert counts.stage_receipts == 1 and counts.stage_unknown == 0
                retired = await journal.retire_site(
                    "run-a", checkpoint_thread_id("run-a"), retirement_id="r1",
                    proof_digest="d1")
                assert retired.counts == counts
                assert retired.checkpoint_thread == checkpoint_thread_id("run-a")
                assert retired.site_identity == journal.namespace
                assert await saver.aget_tuple(
                    {"configurable": {"thread_id": checkpoint_thread_id("run-a")}}) is None
                state = await journal.site_state(
                    "run-a", checkpoint_thread_id("run-a"))
                assert not state.present and state.marker == retired
                for retirement_id, proof_digest in (("r1", "d1"), ("r2", "d2")):
                    with pytest.raises(Exception) as error:
                        await journal.retire_site(
                            "run-a", checkpoint_thread_id("run-a"),
                            retirement_id=retirement_id, proof_digest=proof_digest)
                    assert (error.value.error.details or {})["reason"] == "retirement_conflict"
            assert await _row_counts(path, checkpoint_thread_id("run-a"), "run-a") == (0, 0, 0, 0)
            others = await _row_counts(path, checkpoint_thread_id("run-b"), "run-b")
            assert others[0] > 0 and others[1] > 0 and others[2:] == (0, 0)
            assert path.exists()
            assert await saver.aget_tuple(
                {"configurable": {"thread_id": checkpoint_thread_id("run-b")}}) is not None
        finally:
            await journal.aclose()
            await saver.conn.close()

    _run(tmp_path, body)


def test_graph_saver_and_receipt_site_must_share_the_same_file(tmp_path):
    async def body(tmp_path):
        left = await open_sqlite_checkpointer(str(tmp_path / "left.db"))
        right = await open_sqlite_checkpointer(str(tmp_path / "right.db"))
        try:
            assert await checkpoint_site_matches(left, tmp_path / "left.db")
            assert not await checkpoint_site_matches(left, tmp_path / "right.db")
            assert not await checkpoint_site_matches(right, tmp_path / "left.db")
            from langgraph.checkpoint.memory import InMemorySaver
            assert not await checkpoint_site_matches(InMemorySaver(), tmp_path / "left.db")
        finally:
            await left.conn.close()
            await right.conn.close()

    _run(tmp_path, body)


def test_site_requires_the_held_lease_and_refuses_unknown_receipts(tmp_path):
    async def body(tmp_path):
        path = tmp_path / "site.db"
        saver = await open_sqlite_checkpointer(str(path))
        journal = SqliteToolExecutionJournal(path)
        try:
            await _write_checkpoint(saver, "run-a")
            await journal.stage_receipts.begin(("run-a", "model_step", 0),
                                              fingerprint="s", attempt_id="a")
            with pytest.raises(Exception) as error:
                await journal.retire_site("run-a", checkpoint_thread_id("run-a"),
                                          retirement_id="r1", proof_digest="d1")
            assert (error.value.error.details or {})["reason"] == "execution_site_closed"
            async with journal.execution_guard("run-a"):
                counts = await journal.inspect_site("run-a", checkpoint_thread_id("run-a"))
                assert counts.stage_unknown == 1
                with pytest.raises(Exception) as error:
                    await journal.retire_site("run-a", checkpoint_thread_id("run-a"),
                                              retirement_id="r1", proof_digest="d1")
                assert (error.value.error.details or {})["reason"] == "stage_outcome_unknown"
            after = await _row_counts(path, checkpoint_thread_id("run-a"), "run-a")
            assert after[0] > 0 and after[2] == 0 and after[3] == 1
        finally:
            await journal.aclose()
            await saver.conn.close()

    _run(tmp_path, body)
