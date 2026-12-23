"""SQLite execution-journal adapter beside the existing graph checkpoint tables."""
import asyncio
import hashlib
import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite

from Agent.core.contracts.errors import HarnessRuntimeError

from Agent.runtime.checkpointing.tool_journal import ToolReceipt, claim_existing, journal_error, outcome_usage, ExecutionSiteLease
from Agent.runtime.checkpointing.stage_journal import StageReceipt, read_receipt, seal, stage_error
from Agent.runtime.checkpointing.checkpoint import checkpoint_thread_id
from Agent.runtime.lifecycle.retirement import (SiteCounts, SiteMarker, SiteState, retirement_error)
from Agent.runtime.lifecycle.thread_deletion import (SCOPE_PAGE_LIMIT, ThreadSitePurge,
                              ThreadSiteReceipt)


def _decode_outcome(text):
    try:
        result = json.loads(text)
        outcome_usage(result)
        return result
    except (TypeError, ValueError):
        raise journal_error("tool_receipt_invalid") from None


class SqliteToolExecutionJournal:
    durable = True
    def __init__(self, path):
        self.path = Path(path).resolve()
        canonical = os.path.normcase(str(self.path))
        self.namespace = "sqlite:"+hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        self._connection = None
        self._lock = asyncio.Lock()
        self._closed = False
        self._active_sites = {}
        self.stage_receipts = SqliteStageJournal(self._transaction)

    def require_site(self, site, run_id):
        if (self._closed or not isinstance(site, ExecutionSiteLease)
                or self._active_sites.get(run_id) is not site):
            raise journal_error("execution_site_closed")
        site.require(namespace=self.namespace, run_id=run_id)

    async def _open(self):
        if self._closed:
            raise journal_error("execution_site_closed")
        if self._connection is None:
            connection = await aiosqlite.connect(str(self.path), isolation_level=None)
            try:
                await connection.execute("PRAGMA journal_mode=WAL")
                await connection.execute("PRAGMA busy_timeout=5000")
                await connection.execute("""CREATE TABLE IF NOT EXISTS heritage_tool_receipts (
                    run_id TEXT NOT NULL, round_index INTEGER NOT NULL, call_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL, attempt_id TEXT NOT NULL, outcome TEXT NULL,
                    PRIMARY KEY (run_id, round_index, call_id))""")
                await connection.execute("""CREATE TABLE IF NOT EXISTS heritage_stage_receipts (
                    run_id TEXT NOT NULL, node TEXT NOT NULL, graph_step INTEGER NOT NULL,
                    fingerprint TEXT NOT NULL, attempt_id TEXT NOT NULL, output TEXT NULL,
                    PRIMARY KEY (run_id, node, graph_step))""")
                await connection.execute("""CREATE TABLE IF NOT EXISTS heritage_retirements (
                    run_id TEXT NOT NULL PRIMARY KEY,
                    retirement_id TEXT NOT NULL,
                    proof_digest TEXT NOT NULL,
                    checkpoint_thread TEXT NULL,
                    site_identity TEXT NULL,
                    checkpoint_rows INTEGER NOT NULL,
                    write_rows INTEGER NOT NULL,
                    tool_receipts INTEGER NOT NULL,
                    stage_receipts INTEGER NOT NULL,
                    created_at TEXT NOT NULL)""")
                await _ensure_retirement_columns(connection)
                await connection.execute("""CREATE TABLE IF NOT EXISTS heritage_thread_purges (
                    run_id TEXT NOT NULL PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    deletion_id TEXT NOT NULL,
                    checkpoint_rows INTEGER NOT NULL,
                    write_rows INTEGER NOT NULL,
                    tool_receipts INTEGER NOT NULL,
                    stage_receipts INTEGER NOT NULL,
                    retirement_markers INTEGER NOT NULL,
                    stage_unknown INTEGER NULL,
                    tool_unknown INTEGER NULL,
                    created_at TEXT NOT NULL)""")
                await _ensure_thread_purge_columns(connection)
            except BaseException:
                await connection.close()
                raise
            self._connection = connection
        return self._connection

    @asynccontextmanager
    async def _transaction(self):
        async with self._lock:
            connection = await self._open()
            await connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                await connection.commit()
            except BaseException:
                await connection.rollback()
                raise

    async def begin(self, key, *, fingerprint, attempt_id, recovery_safe):
        async with self._transaction() as connection:
            async with connection.execute("SELECT fingerprint,attempt_id,outcome FROM heritage_tool_receipts "
                    "WHERE run_id=? AND round_index=? AND call_id=?", key) as cursor:
                row = await cursor.fetchone()
            if row:
                receipt = ToolReceipt(row[0], row[1], _decode_outcome(row[2]) if row[2] is not None else None)
                outcome = claim_existing(receipt, fingerprint=fingerprint, attempt_id=attempt_id,
                                         recovery_safe=recovery_safe)
                if outcome is not None:
                    return outcome
                await connection.execute("UPDATE heritage_tool_receipts SET attempt_id=? "
                    "WHERE run_id=? AND round_index=? AND call_id=?", (attempt_id, *key))
            else:
                await connection.execute("INSERT INTO heritage_tool_receipts VALUES (?,?,?,?,?,NULL)",
                    (*key, fingerprint, attempt_id))
        return None

    async def check(self, key, *, fingerprint, attempt_id, recovery_safe):
        async with self._transaction() as connection:
            async with connection.execute("SELECT fingerprint,attempt_id,outcome IS NOT NULL FROM heritage_tool_receipts "
                    "WHERE run_id=? AND round_index=? AND call_id=?", key) as cursor:
                row = await cursor.fetchone()
        if row:
            receipt = ToolReceipt(row[0], row[1], {} if row[2] else None)
            claim_existing(receipt, fingerprint=fingerprint, attempt_id=attempt_id, recovery_safe=recovery_safe)

    async def finish(self, key, *, fingerprint, attempt_id, outcome):
        outcome_usage(outcome)
        body = json.dumps(outcome, ensure_ascii=False, allow_nan=False)
        async with self._transaction() as connection:
            cursor = await connection.execute("UPDATE heritage_tool_receipts SET outcome=? "
                "WHERE run_id=? AND round_index=? AND call_id=? AND fingerprint=? AND attempt_id=? AND outcome IS NULL",
                (body, *key, fingerprint, attempt_id))
            if cursor.rowcount != 1:
                raise journal_error("tool_receipt_attempt_stale")

    async def resolve(self, key, *, fingerprint, attempt_id, outcome):
        outcome_usage(outcome)
        body = json.dumps(outcome, ensure_ascii=False, allow_nan=False)
        async with self._transaction() as connection:
            cursor = await connection.execute("UPDATE heritage_tool_receipts SET attempt_id=?,outcome=? "
                "WHERE run_id=? AND round_index=? AND call_id=? AND fingerprint=? AND attempt_id<>? AND outcome IS NULL",
                (attempt_id, body, *key, fingerprint, attempt_id))
            if cursor.rowcount != 1:
                raise journal_error("tool_receipt_attempt_stale")

    async def completed_usage(self, run_id, round_index):
        async with self._transaction() as connection:
            async with connection.execute("SELECT call_id,outcome FROM heritage_tool_receipts "
                    "WHERE run_id=? AND round_index=? AND outcome IS NOT NULL", (run_id, round_index)) as cursor:
                rows = await cursor.fetchall()
        return {row[0]: outcome_usage(_decode_outcome(row[1])) for row in rows}

    # ── 退休：只删除本 Run 的行，绝不删除共享 SQLite 文件 ────────────────
    @staticmethod
    async def _table_count(connection, table, column, value, *, unknown_column=None):
        async with connection.execute("SELECT COUNT(*) FROM sqlite_master "
                "WHERE type='table' AND name=?", (table,)) as cursor:
            if not (await cursor.fetchone())[0]:
                return 0, 0
        if unknown_column is None:
            async with connection.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE {column}=?", (value,)) as cursor:
                return int((await cursor.fetchone())[0]), 0
        async with connection.execute(f"SELECT COUNT(*), COALESCE(SUM({unknown_column} IS NULL),0) "
                f"FROM {table} WHERE {column}=?", (value,)) as cursor:
            total, unknown = await cursor.fetchone()
        return int(total), int(unknown)

    async def inspect_site(self, run_id, checkpoint_thread):
        return (await self.site_state(run_id, checkpoint_thread)).counts

    async def site_state(self, run_id, checkpoint_thread):
        async with self._transaction() as connection:
            counts = await self._counts(connection, run_id, checkpoint_thread)
            async with connection.execute(
                    "SELECT retirement_id,proof_digest,checkpoint_thread,site_identity,"
                    "checkpoint_rows,write_rows,tool_receipts,stage_receipts "
                    "FROM heritage_retirements WHERE run_id=?", (run_id,)) as cursor:
                row = await cursor.fetchone()
        if row is None:
            return SiteState(counts)
        return SiteState(counts, SiteMarker(
            retirement_id=row[0], proof_digest=row[1],
            checkpoint_thread=row[2] or "", site_identity=row[3] or "",
            counts=SiteCounts(checkpoints=row[4], writes=row[5],
                              tool_receipts=row[6], stage_receipts=row[7])))

    @classmethod
    async def _counts(cls, connection, run_id, checkpoint_thread):
        checkpoints, _ = await cls._table_count(connection, "checkpoints", "thread_id", checkpoint_thread)
        writes, _ = await cls._table_count(connection, "writes", "thread_id", checkpoint_thread)
        tools, tool_unknown = await cls._table_count(
            connection, "heritage_tool_receipts", "run_id", run_id, unknown_column="outcome")
        stages, stage_unknown = await cls._table_count(
            connection, "heritage_stage_receipts", "run_id", run_id, unknown_column="output")
        return SiteCounts(checkpoints=checkpoints, writes=writes, tool_receipts=tools,
                          stage_receipts=stages, tool_unknown=tool_unknown,
                          stage_unknown=stage_unknown)

    async def retire_site(self, run_id, checkpoint_thread, *, retirement_id, proof_digest):
        """Delete one Run's site rows under the held OS lease, atomically.

        Marker and deletions share one SQLite transaction: a crash rolls the
        whole step back; a retry either deletes fresh rows or returns the
        counts recorded by the committed marker. Unknown receipts are never
        deleted (they are evidence of an unconfirmed call).
        """
        site = self._active_sites.get(run_id)
        if self._closed or not isinstance(site, ExecutionSiteLease) or not site.active:
            raise journal_error("execution_site_closed")
        site.require(namespace=self.namespace, run_id=run_id)
        async with self._transaction() as connection:
            async with connection.execute(
                    "SELECT retirement_id,proof_digest FROM heritage_retirements WHERE run_id=?",
                    (run_id,)) as cursor:
                row = await cursor.fetchone()
            if row is not None:
                raise retirement_error(
                    "retirement_conflict",
                    message="该执行现场已有删除标记，不能再次删除")
            counts = await self._counts(connection, run_id, checkpoint_thread)
            if counts.total == 0:
                raise retirement_error("site_missing")
            if counts.stage_unknown:
                raise retirement_error("stage_outcome_unknown")
            if counts.tool_unknown:
                raise retirement_error("tool_outcome_unknown")
            await connection.execute(
                "INSERT INTO heritage_retirements (run_id,retirement_id,proof_digest,"
                "checkpoint_thread,site_identity,checkpoint_rows,write_rows,tool_receipts,"
                "stage_receipts,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (run_id, retirement_id, proof_digest, checkpoint_thread, self.namespace,
                 counts.checkpoints, counts.writes, counts.tool_receipts,
                 counts.stage_receipts, datetime.now(timezone.utc).isoformat()))
            await _delete_rows(connection, "checkpoints", "thread_id", checkpoint_thread)
            await _delete_rows(connection, "writes", "thread_id", checkpoint_thread)
            await connection.execute("DELETE FROM heritage_tool_receipts WHERE run_id=?", (run_id,))
            await connection.execute("DELETE FROM heritage_stage_receipts WHERE run_id=?", (run_id,))
            remaining = await self._counts(connection, run_id, checkpoint_thread)
            if remaining.total:
                raise retirement_error("retirement_store_failed")
        return SiteMarker(retirement_id=retirement_id, proof_digest=proof_digest,
                          checkpoint_thread=checkpoint_thread,
                          site_identity=self.namespace, counts=counts)

    async def purge_thread_run(self, run_id, checkpoint_thread, *, thread_id, deletion_id):
        """Delete one Run's site rows for Thread deletion under the held lease.

        The marker binds the Run, Thread, deletion request and deleted counts.
        It never deletes the shared SQLite file and never touches another Run.
        """
        site = self._active_sites.get(run_id)
        if self._closed or not isinstance(site, ExecutionSiteLease) or not site.active:
            raise journal_error("execution_site_closed")
        site.require(namespace=self.namespace, run_id=run_id)
        async with self._transaction() as connection:
            async with connection.execute(
                    "SELECT thread_id,deletion_id,checkpoint_rows,write_rows,tool_receipts,"
                    "stage_receipts,retirement_markers,stage_unknown,tool_unknown "
                    "FROM heritage_thread_purges WHERE run_id=?", (run_id,)) as cursor:
                row = await cursor.fetchone()
            if row is not None:
                if (row[0], row[1]) != (thread_id, deletion_id):
                    raise retirement_error("retirement_conflict")
                remaining = await self._counts(connection, run_id, checkpoint_thread)
                if remaining.total or await self._marker_count(connection, run_id):
                    raise retirement_error("retirement_store_failed")
                return ThreadSitePurge(checkpoints=row[2], writes=row[3],
                                       tool_receipts=row[4], stage_receipts=row[5],
                                       retirement_markers=row[6],
                                       stage_unknown=row[7], tool_unknown=row[8])
            counts = await self._counts(connection, run_id, checkpoint_thread)
            markers = await self._marker_count(connection, run_id)
            await connection.execute(
                "INSERT INTO heritage_thread_purges (run_id,thread_id,deletion_id,"
                "checkpoint_rows,write_rows,tool_receipts,stage_receipts,"
                "retirement_markers,stage_unknown,tool_unknown,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, thread_id, deletion_id, counts.checkpoints, counts.writes,
                 counts.tool_receipts, counts.stage_receipts, markers,
                 counts.stage_unknown, counts.tool_unknown,
                 datetime.now(timezone.utc).isoformat()))
            await _delete_rows(connection, "checkpoints", "thread_id", checkpoint_thread)
            await _delete_rows(connection, "writes", "thread_id", checkpoint_thread)
            await connection.execute("DELETE FROM heritage_tool_receipts WHERE run_id=?", (run_id,))
            await connection.execute("DELETE FROM heritage_stage_receipts WHERE run_id=?", (run_id,))
            await connection.execute("DELETE FROM heritage_retirements WHERE run_id=?", (run_id,))
            remaining = await self._counts(connection, run_id, checkpoint_thread)
            if remaining.total or await self._marker_count(connection, run_id):
                raise retirement_error("retirement_store_failed")
        return ThreadSitePurge(checkpoints=counts.checkpoints, writes=counts.writes,
                               tool_receipts=counts.tool_receipts,
                               stage_receipts=counts.stage_receipts,
                               retirement_markers=markers,
                               tool_unknown=counts.tool_unknown,
                               stage_unknown=counts.stage_unknown)

    _PURGE_COLUMNS = ("thread_id,deletion_id,checkpoint_rows,write_rows,tool_receipts,"
                      "stage_receipts,retirement_markers,stage_unknown,tool_unknown")

    async def thread_purge_receipt(self, run_id):
        """Read one committed Thread-purge marker and verify absence.

        The marker is written in the same SQLite transaction that deletes the
        rows, so it is the durable receipt a retry uses after the Run row is
        gone. A marker whose rows are still present is not a success.
        """
        async with self._transaction() as connection:
            async with connection.execute(
                    f"SELECT run_id,{self._PURGE_COLUMNS} FROM heritage_thread_purges "
                    "WHERE run_id=?", (run_id,)) as cursor:
                row = await cursor.fetchone()
            if row is None:
                return None
            return await self._purge_receipt(connection, row)

    async def thread_purge_receipts(self, thread_id):
        """All committed purge markers bound to one Thread, keyed by Run."""
        async with self._transaction() as connection:
            async with connection.execute(
                    f"SELECT run_id,{self._PURGE_COLUMNS} FROM heritage_thread_purges "
                    "WHERE thread_id=? ORDER BY run_id", (thread_id,)) as cursor:
                rows = await cursor.fetchall()
            return {row[0]: await self._purge_receipt(connection, row) for row in rows}

    async def thread_purge_receipt_page(self, thread_id, *, after_run_id="",
                                        limit=128):
        """Bounded marker scan for scope discovery (run_id keyset)."""
        if (isinstance(limit, bool) or not isinstance(limit, int)
                or not 1 <= limit <= SCOPE_PAGE_LIMIT):
            raise ValueError("marker page limit is out of bounds")
        async with self._transaction() as connection:
            async with connection.execute(
                    f"SELECT run_id,{self._PURGE_COLUMNS} FROM heritage_thread_purges "
                    "WHERE thread_id=? AND run_id>? ORDER BY run_id LIMIT ?",
                    (thread_id, after_run_id, limit)) as cursor:
                rows = await cursor.fetchall()
            return [await self._purge_receipt(connection, row) for row in rows]

    async def _purge_receipt(self, connection, row):
        run_id, receipt_thread, deletion, checkpoints, writes, tools, stages, markers, \
            stage_unknown, tool_unknown = row
        remaining = await self._counts(connection, run_id,
                                       checkpoint_thread_id(run_id))
        if remaining.total or await self._marker_count(connection, run_id):
            raise retirement_error("retirement_store_failed")
        return ThreadSiteReceipt(
            run_id=run_id, thread_id=receipt_thread, deletion_id=deletion,
            purge=ThreadSitePurge(checkpoints=checkpoints, writes=writes,
                                  tool_receipts=tools, stage_receipts=stages,
                                  retirement_markers=markers,
                                  stage_unknown=stage_unknown,
                                  tool_unknown=tool_unknown))

    @staticmethod
    async def _marker_count(connection, run_id):
        async with connection.execute(
                "SELECT COUNT(*) FROM heritage_retirements WHERE run_id=?", (run_id,)) as cursor:
            return int((await cursor.fetchone())[0])

    @asynccontextmanager
    async def execution_guard(self, run_id):
        if self._closed:
            raise journal_error("execution_site_closed")
        # No TTL/PID heuristic: the OS releases this lock on actual process death.
        directory = self.path.with_name(self.path.name+".run-locks")
        if os.name == "nt":
            # Only the I/O spelling changes: keep namespace, location and full
            # collision-resistant filename identical across processes.
            absolute = str(directory)
            if not absolute.startswith("\\\\?\\"):
                directory = Path("\\\\?\\UNC\\"+absolute[2:] if absolute.startswith("\\\\") else "\\\\?\\"+absolute)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / (hashlib.sha256(run_id.encode("utf-8")).hexdigest()+".lock")
        handle = path.open("a+b")
        acquired = False
        site = ExecutionSiteLease(self.namespace, run_id, active=False)
        try:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                site.active = True
                self._active_sites[run_id] = site
            except OSError:
                raise journal_error("execution_site_busy") from None
            yield site
        finally:
            site.active = False
            if acquired:
                self._active_sites.pop(run_id, None)
            if acquired:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()
        # Never unlink a lock inode while another process might have it open.

    async def aclose(self):
        async with self._lock:
            self._closed = True
            if self._connection is not None:
                await self._connection.close()
                self._connection = None


class SqliteStageJournal:
    """Shares the execution site's connection, transaction lock and close owner."""
    def __init__(self, transaction):
        self._transaction = transaction

    async def begin(self, key, *, fingerprint, attempt_id):
        async with self._transaction() as connection:
            async with connection.execute("SELECT fingerprint,attempt_id,output FROM heritage_stage_receipts "
                    "WHERE run_id=? AND node=? AND graph_step=?", key) as cursor:
                row = await cursor.fetchone()
            if row:
                return read_receipt(StageReceipt(*row), fingerprint)
            await connection.execute("INSERT INTO heritage_stage_receipts VALUES (?,?,?,?,?,NULL)",
                                     (*key, fingerprint, attempt_id))
        return None

    async def finish(self, key, *, fingerprint, attempt_id, output):
        async with self._transaction() as connection:
            cursor = await connection.execute("UPDATE heritage_stage_receipts SET output=? "
                "WHERE run_id=? AND node=? AND graph_step=? AND fingerprint=? AND attempt_id=? AND output IS NULL",
                (seal(output), *key, fingerprint, attempt_id))
            if cursor.rowcount != 1:
                raise stage_error("stage_attempt_stale")


class SqliteRetirementSite:
    """Retirement port over the shared execution site and its OS Run lock."""

    def __init__(self, journal):
        self.journal = journal
        self.namespace = journal.namespace

    def guard(self, run_id):
        return self.journal.execution_guard(run_id)

    async def state(self, run_id, checkpoint_thread):
        try:
            return await self.journal.site_state(run_id, checkpoint_thread)
        except HarnessRuntimeError:
            raise
        except Exception:
            raise retirement_error("retirement_store_failed") from None

    async def inspect(self, run_id, checkpoint_thread):
        return (await self.state(run_id, checkpoint_thread)).counts

    async def retire(self, run_id, checkpoint_thread, *, retirement_id, proof_digest):
        try:
            return await self.journal.retire_site(
                run_id, checkpoint_thread, retirement_id=retirement_id,
                proof_digest=proof_digest)
        except HarnessRuntimeError:
            raise
        except Exception:
            raise retirement_error("retirement_store_failed") from None


async def checkpoint_site_matches(saver, path):
    """Prove the graph saver and the receipt journal share one SQLite file.

    Retirement deletes rows through the journal connection and verifies
    absence through the saver. If they point at different files, deletion
    would touch the wrong site; refuse before any destructive step.
    """
    connection = getattr(saver, "conn", None)
    if connection is None or path is None:
        return False
    try:
        async with connection.execute("PRAGMA database_list") as cursor:
            rows = await cursor.fetchall()
    except Exception:
        return False
    filename = next((row[2] for row in rows if row[1] == "main"), "")
    if not filename:
        return False
    return (os.path.normcase(os.path.realpath(filename))
            == os.path.normcase(os.path.realpath(os.path.abspath(str(path)))))


async def _ensure_retirement_columns(connection):
    """Forward-compatible columns for markers written by earlier builds.

    Older rows keep NULLs; retirement treats a NULL checkpoint_thread or
    site_identity as unproven instead of silently trusting it.
    """
    async with connection.execute("PRAGMA table_info(heritage_retirements)") as cursor:
        columns = {row[1] for row in await cursor.fetchall()}
    for name in ("checkpoint_thread", "site_identity"):
        if name not in columns:
            await connection.execute(
                f"ALTER TABLE heritage_retirements ADD COLUMN {name} TEXT NULL")


async def _ensure_thread_purge_columns(connection):
    """Persist unknown receipt counts in the same transaction as the deletion.

    Markers written by earlier builds lack these columns; NULL means the
    original count cannot be proven and is never interpreted as zero.
    """
    async with connection.execute("PRAGMA table_info(heritage_thread_purges)") as cursor:
        columns = {row[1] for row in await cursor.fetchall()}
    for name in ("stage_unknown", "tool_unknown"):
        if name not in columns:
            await connection.execute(
                f"ALTER TABLE heritage_thread_purges ADD COLUMN {name} INTEGER NULL")


async def _delete_rows(connection, table, column, value):
    """Delete from an optional site table (a receipts-only site has no saver)."""
    async with connection.execute("SELECT COUNT(*) FROM sqlite_master "
            "WHERE type='table' AND name=?", (table,)) as cursor:
        if not (await cursor.fetchone())[0]:
            return
    await connection.execute(f"DELETE FROM {table} WHERE {column}=?", (value,))
