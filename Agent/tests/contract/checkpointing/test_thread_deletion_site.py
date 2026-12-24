"""Thread site purge markers preserve unknown receipt counts across restarts."""
import asyncio
import sqlite3

import pytest

from Agent.runtime.checkpointing.checkpoint import checkpoint_thread_id
from Agent.runtime.checkpointing.checkpoint_journal import SqliteToolExecutionJournal


def _run(tmp_path, body):
    async def scenario():
        return await body(tmp_path)
    return asyncio.run(scenario())


def test_purge_marker_restores_unknown_counts_after_reopen(tmp_path):
    async def body(tmp_path):
        path = tmp_path / "site.db"
        journal = SqliteToolExecutionJournal(path)
        try:
            await journal.begin(("run", 0, "call"), fingerprint="f", attempt_id="a",
                                recovery_safe=False)
            await journal.stage_receipts.begin(("run", "model_step", 0),
                                              fingerprint="f", attempt_id="a")
            async with journal.execution_guard("run"):
                first = await journal.purge_thread_run(
                    "run", checkpoint_thread_id("run"), thread_id="t", deletion_id="d")
                assert first.stage_unknown == 1 and first.tool_unknown == 1
        finally:
            await journal.aclose()
        reopened = SqliteToolExecutionJournal(path)
        try:
            async with reopened.execution_guard("run"):
                again = await reopened.purge_thread_run(
                    "run", checkpoint_thread_id("run"), thread_id="t", deletion_id="d")
                assert again.stage_unknown == 1 and again.tool_unknown == 1
        finally:
            await reopened.aclose()

    _run(tmp_path, body)


def test_legacy_purge_marker_without_unknown_columns_is_not_zero(tmp_path):
    path = tmp_path / "site.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE heritage_thread_purges ("
            "run_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, deletion_id TEXT NOT NULL,"
            "checkpoint_rows INTEGER NOT NULL, write_rows INTEGER NOT NULL,"
            "tool_receipts INTEGER NOT NULL, stage_receipts INTEGER NOT NULL,"
            "retirement_markers INTEGER NOT NULL, created_at TEXT NOT NULL)")
        conn.execute(
            "INSERT INTO heritage_thread_purges VALUES "
            "('run','t','d',1,0,1,1,0,'2026-10-27T00:00:00+00:00')")
        conn.commit()

    async def body():
        journal = SqliteToolExecutionJournal(path)
        try:
            async with journal.execution_guard("run"):
                marker = await journal.purge_thread_run(
                    "run", checkpoint_thread_id("run"), thread_id="t", deletion_id="d")
                assert marker.stage_unknown is None
                assert marker.tool_unknown is None
        finally:
            await journal.aclose()

    asyncio.run(body())
