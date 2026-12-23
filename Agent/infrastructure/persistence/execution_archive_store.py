"""Native execution rows survive independently of a graph checkpoint file."""
import json
from contextlib import contextmanager
from Agent.core.contracts.errors import HarnessRuntimeError

from Agent.core.contracts.execution_archive import (ArchiveAudit, ArchiveHead, ArchivePage, EMPTY_DIGEST,
    archive_error, forbidden, encode_entries, entry_digest, chain, validate_metadata)


class MySqlExecutionArchive:
    def __init__(self, pool):
        self._pool = pool

    @contextmanager
    def _transaction(self, *, writing=False):
        try:
            with self._pool.transaction() as cursor:
                yield cursor
        except HarnessRuntimeError:
            raise
        except Exception:
            raise archive_error("archive_write_failed" if writing else "archive_unavailable") from None

    @staticmethod
    def _authorize(cursor, run_id, thread_id, actor, *, token=None, writing=False):
        cursor.execute("SELECT r.thread_id,r.user_id,r.status,r.execution_token,t.user_id,t.status "
            "FROM runs r JOIN threads t ON t.thread_id=r.thread_id WHERE r.run_id=%s" +
            (" FOR UPDATE" if writing else ""), (run_id,))
        row = cursor.fetchone()
        if (not actor or row is None or row[0] != thread_id or row[1] != actor or row[4] != actor
                or row[5] == "deleted" or writing and (row[2] != "running" or not token or row[3] != token)):
            raise forbidden()

    @staticmethod
    def _metadata(cursor, run_id):
        cursor.execute("SELECT thread_id,actor_user_id,entry_count,head_digest FROM execution_archive_heads WHERE run_id=%s", (run_id,))
        head = cursor.fetchone()
        if head is None:
            return None, []
        cursor.execute("SELECT entry_index,entry_digest,prefix_digest FROM execution_archive_entries WHERE run_id=%s ORDER BY entry_index", (run_id,))
        rows = cursor.fetchall()
        validate_metadata(rows, head[2], head[3])
        return head, rows

    def sync(self, *, run_id, thread_id, actor_user_id, execution_token, entries):
        bodies = encode_entries(entries)
        with self._transaction(writing=True) as cursor:
            self._authorize(cursor, run_id, thread_id, actor_user_id, token=execution_token, writing=True)
            head, rows = self._metadata(cursor, run_id)
            if head and head[:2] != (thread_id, actor_user_id):
                raise forbidden()
            count, digest = (head[2], head[3]) if head else (0, EMPTY_DIGEST)
            for index in range(min(count, len(bodies))):
                if entry_digest(bodies[index]) != rows[index][1]:
                    raise archive_error("archive_conflict")
            for index in range(count, len(bodies)):
                content_digest = entry_digest(bodies[index])
                digest = chain(digest, content_digest)
                cursor.execute("INSERT INTO execution_archive_entries "
                    "(run_id,entry_index,body,entry_digest,prefix_digest) VALUES (%s,%s,%s,%s,%s)",
                    (run_id, index, bodies[index], content_digest, digest))
            count = max(count, len(bodies))
            if head:
                cursor.execute("UPDATE execution_archive_heads SET entry_count=%s,head_digest=%s WHERE run_id=%s",
                    (count, digest, run_id))
            else:
                cursor.execute("INSERT INTO execution_archive_heads (run_id,thread_id,actor_user_id,entry_count,head_digest) VALUES (%s,%s,%s,%s,%s)",
                    (run_id, thread_id, actor_user_id, count, digest))
            return ArchiveHead(count, digest)

    def page(self, *, run_id, thread_id, actor_user_id, start_index, limit):
        if type(start_index) is not int or start_index < 0 or type(limit) is not int or not 1 <= limit <= 11:
            raise archive_error("archive_invalid")
        with self._transaction() as cursor:
            self._authorize(cursor, run_id, thread_id, actor_user_id)
            head, rows = self._metadata(cursor, run_id)
            if head is None:
                raise archive_error("archive_missing")
            if head[:2] != (thread_id, actor_user_id):
                raise forbidden()
            cursor.execute("SELECT entry_index,body FROM execution_archive_entries WHERE run_id=%s AND entry_index>=%s ORDER BY entry_index LIMIT %s",
                (run_id, start_index, limit))
            values = []
            for index, body in cursor.fetchall():
                if entry_digest(body) != rows[index][1]:
                    raise archive_error("archive_invalid")
                try:
                    value = json.loads(body)
                    if not isinstance(value, dict):
                        raise ValueError()
                except (ValueError, TypeError):
                    raise archive_error("archive_invalid") from None
                values.append(value)
            return ArchivePage(ArchiveHead(head[2], head[3]), tuple(values))

    def purge_thread(self, thread_id):
        """Delete this Thread's original execution archive (Thread deletion).

        Rows are removed by the Thread's heads and by its Runs (the second
        catches a head missing for a known Run), in one transaction. The
        Thread must already be marked deleted; this is not a public read path.
        """
        with self._pool.transaction() as cursor:
            return self.purge_thread_in(cursor, thread_id)

    def purge_thread_in(self, cursor, thread_id):
        """Same deletion on the caller's transaction (receipt stays atomic)."""
        cursor.execute("SELECT status FROM threads WHERE thread_id=%s FOR UPDATE",
                       (thread_id,))
        thread = cursor.fetchone()
        if thread is None or thread[0] != "deleted":
            raise forbidden()
        cursor.execute("SELECT COUNT(*) FROM execution_archive_heads WHERE thread_id=%s",
                       (thread_id,))
        heads = int(cursor.fetchone()[0])
        cursor.execute("DELETE FROM execution_archive_entries WHERE run_id IN "
                       "(SELECT run_id FROM execution_archive_heads WHERE thread_id=%s)",
                       (thread_id,))
        entries = int(cursor.rowcount or 0)
        cursor.execute("DELETE FROM execution_archive_entries WHERE run_id IN "
                       "(SELECT run_id FROM runs WHERE thread_id=%s)", (thread_id,))
        entries += int(cursor.rowcount or 0)
        cursor.execute("DELETE FROM execution_archive_heads WHERE thread_id=%s",
                       (thread_id,))
        return {"entries": entries, "heads": heads}

    def verify(self, *, run_id, thread_id, actor_user_id, expected_prefix=None):
        """Verify the whole range, including each stored body and its chain.

        Head/count agreement alone is not a content proof. Everything happens in
        one read transaction (consistent snapshot); only bounded metadata and
        one body chunk are held at a time. No body is returned to the caller.
        """
        prefix = encode_entries(expected_prefix or [])
        with self._transaction() as cursor:
            self._authorize(cursor, run_id, thread_id, actor_user_id)
            head, rows = self._metadata(cursor, run_id)
            if head is None:
                raise archive_error("archive_missing")
            if head[:2] != (thread_id, actor_user_id):
                raise forbidden()
            if len(prefix) > len(rows):
                raise archive_error("archive_truncated")
            for index, body in enumerate(prefix):
                if entry_digest(body) != rows[index][1]:
                    raise archive_error("archive_truncated")
            position = 0
            while position < len(rows):
                cursor.execute("SELECT entry_index,body FROM execution_archive_entries "
                    "WHERE run_id=%s AND entry_index>=%s ORDER BY entry_index LIMIT 200",
                    (run_id, position))
                batch = cursor.fetchall()
                if not batch:
                    raise archive_error("archive_invalid")
                for index, body in batch:
                    if index != position or entry_digest(body) != rows[index][1]:
                        raise archive_error("archive_invalid")
                    try:
                        if not isinstance(json.loads(body), dict):
                            raise ValueError()
                    except (TypeError, ValueError):
                        raise archive_error("archive_invalid") from None
                    position += 1
            if position != len(rows):
                raise archive_error("archive_invalid")
            return ArchiveAudit(len(rows), head[3])
