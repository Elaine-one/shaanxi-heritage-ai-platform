"""MySQL ledger for execution-site retirement.

Stores only a bounded, credential-free proof summary plus phases and row
counts. It never replaces the Run lifecycle, the archive, the transcript,
events or report business rows: those owners are read-only participants here
(``runs`` is locked with ``FOR UPDATE`` during proof checks, but its business
columns are not modified).
"""
from __future__ import annotations

import json
from dataclasses import replace

import pymysql

from Agent.core.contracts import utc_now
from Agent.core.contracts.errors import HarnessRuntimeError
from Agent.runtime.lifecycle.retirement import (SiteCounts, retirement_error,
                                      validate_record)

from .connection import PersistenceConnectionPool

__all__ = ["MySqlRunRetirementStore"]

_COLUMNS = ("run_id,retirement_id,proof_digest,binding_digest,phase,proof,"
            "checkpoint_rows,write_rows,tool_receipts,stage_receipts")
_TERMINAL = ("completed", "failed", "cancelled")


def _record(row):
    if row is None:
        return None
    from Agent.runtime.lifecycle.retirement import RetirementRecord
    counts = None
    if row[6] is not None:
        counts = SiteCounts(checkpoints=int(row[6]), writes=int(row[7]),
                            tool_receipts=int(row[8]), stage_receipts=int(row[9]))
    try:
        proof = json.loads(row[5])
    except (TypeError, ValueError):
        raise retirement_error(
            "ledger_invalid", stage="unknown",
            message="退休台账证明无法解析；未重复删除，请核对台账与站点标记") from None
    if not isinstance(proof, dict):
        raise retirement_error(
            "ledger_invalid", stage="unknown",
            message="退休台账证明格式不受支持；未重复删除，请核对台账与站点标记")
    record = RetirementRecord(run_id=row[0], retirement_id=row[1], proof_digest=row[2],
                              binding_digest=row[3], phase=row[4], proof=proof,
                              counts=counts)
    validate_record(record)
    return record


class MySqlRunRetirementStore:
    def __init__(self, pool: PersistenceConnectionPool) -> None:
        self._pool = pool

    def purge_thread(self, thread_id):
        """Delete retirement rows for a Thread being deleted (no content)."""
        with self._pool.transaction() as cursor:
            return self.purge_thread_in(cursor, thread_id)

    def purge_thread_in(self, cursor, thread_id):
        """Same deletion on the caller's transaction (receipt stays atomic)."""
        cursor.execute("DELETE FROM run_retirements WHERE thread_id=%s", (thread_id,))
        return int(cursor.rowcount or 0)

    def get(self, run_id):
        try:
            with self._pool.connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute(f"SELECT {_COLUMNS} FROM run_retirements WHERE run_id=%s", (run_id,))
                    row = cursor.fetchone()
            return _record(row)
        except HarnessRuntimeError:
            raise
        except Exception:
            raise retirement_error("retirement_store_failed") from None

    @staticmethod
    def _verify_bound(cursor, proof):
        run_id = proof.payload["run_id"]
        cursor.execute("SELECT thread_id,user_id,status,execution_token,updated_at "
                       "FROM runs WHERE run_id=%s FOR UPDATE", (run_id,))
        row = cursor.fetchone()
        if (not row or row[0] != proof.payload["thread_id"]
                or row[1] != proof.payload["actor_user_id"]
                or row[2] != proof.payload["run_status"] or row[2] not in _TERMINAL
                or row[3] is not None or row[4] != proof.payload["run_updated_at"]):
            raise retirement_error("proof_stale")
        cursor.execute("SELECT thread_id,actor_user_id,entry_count,head_digest "
                       "FROM execution_archive_heads WHERE run_id=%s", (run_id,))
        head = cursor.fetchone()
        if (not head or head[0] != proof.payload["thread_id"]
                or head[1] != proof.payload["actor_user_id"]
                or int(head[2]) != proof.payload["archive_entries"]
                or head[3] != proof.payload["archive_digest"]):
            raise retirement_error("proof_stale")

    def begin(self, proof):
        run_id = proof.payload["run_id"]
        try:
            with self._pool.transaction() as cursor:
                self._verify_bound(cursor, proof)
                cursor.execute(f"SELECT {_COLUMNS} FROM run_retirements WHERE run_id=%s", (run_id,))
                current = _record(cursor.fetchone())
                if current is not None:
                    if current.binding_digest != proof.binding_digest:
                        raise retirement_error("retirement_conflict")
                    return current
                cursor.execute(
                    "INSERT INTO run_retirements (run_id,retirement_id,thread_id,actor_user_id,"
                    "proof_digest,binding_digest,phase,proof,created_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,'retiring',%s,%s)",
                    (run_id, proof.retirement_id, proof.payload["thread_id"],
                     proof.payload["actor_user_id"], proof.digest, proof.binding_digest,
                     json.dumps(proof.payload, ensure_ascii=False, sort_keys=True,
                                separators=(",", ":")), utc_now().isoformat()))
        except HarnessRuntimeError:
            raise
        except pymysql.err.IntegrityError as error:
            if error.args[0] != 1062:
                raise retirement_error("retirement_store_failed") from None
            current = self.get(run_id)
            if current is not None and current.binding_digest == proof.binding_digest:
                return current
            raise retirement_error("retirement_conflict") from None
        except Exception:
            raise retirement_error("retirement_store_failed") from None
        return self.get(run_id)

    def complete(self, *, run_id, retirement_id, proof_digest, counts):
        try:
            with self._pool.transaction() as cursor:
                cursor.execute(f"SELECT {_COLUMNS} FROM run_retirements WHERE run_id=%s FOR UPDATE",
                               (run_id,))
                current = _record(cursor.fetchone())
                if current is None or (current.retirement_id, current.proof_digest) != (
                        retirement_id, proof_digest):
                    raise retirement_error("retirement_conflict")
                if current.phase == "retired":
                    return current
                from Agent.runtime.lifecycle.retirement import RetirementProof
                proof = RetirementProof(payload=current.proof, binding_digest=current.binding_digest,
                                        digest=current.proof_digest, retirement_id=current.retirement_id)
                self._verify_bound(cursor, proof)
                cursor.execute("UPDATE run_retirements SET phase='retired',checkpoint_rows=%s,"
                    "write_rows=%s,tool_receipts=%s,stage_receipts=%s,completed_at=%s "
                    "WHERE run_id=%s AND retirement_id=%s AND proof_digest=%s AND phase='retiring'",
                    (counts.checkpoints, counts.writes, counts.tool_receipts,
                     counts.stage_receipts, utc_now().isoformat(), run_id, retirement_id,
                     proof_digest))
                if cursor.rowcount != 1:
                    raise retirement_error("retirement_conflict")
                # Build the committed view directly: reading through another
                # pool connection inside this transaction could miss the update.
                return replace(current, phase="retired", counts=counts)
        except HarnessRuntimeError:
            raise
        except Exception:
            raise retirement_error("retirement_store_failed") from None
