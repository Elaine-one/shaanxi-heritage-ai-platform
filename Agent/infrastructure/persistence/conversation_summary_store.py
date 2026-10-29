"""Atomic summary version/head install; original Transcript remains append-only."""
import json
from Agent.core.contracts import ErrorCode, utc_now
from Agent.core.contracts.errors import HarnessRuntimeError
from Agent.threads.context_checkpoint import ConversationSummary, valid_successor, transcript_values_digest


class MySqlConversationSummaryStore:
    def __init__(self, pool):
        self._pool = pool

    def _authorize(self, cur, thread_id, actor_user_id, *, lock=False):
        cur.execute("SELECT user_id, status FROM threads WHERE thread_id=%s" +
                    (" FOR UPDATE" if lock else ""), (thread_id,))
        row = cur.fetchone()
        if not row or row[0] != actor_user_id or row[1] == "deleted":
            raise HarnessRuntimeError.from_error(code=ErrorCode.THREAD_FORBIDDEN,
                                                 message="无权读取该会话上下文")

    def _head(self, cur, thread_id):
        cur.execute("SELECT h.summary_id, s.payload FROM conversation_summary_heads h "
                    "LEFT JOIN conversation_summaries s ON s.summary_id=h.summary_id "
                    "AND s.thread_id=h.thread_id WHERE h.thread_id=%s", (thread_id,))
        row = cur.fetchone()
        if row is None:
            return None
        if row[1] is None:
            raise HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
                                                 message="摘要指针缺少对应正文")
        result = ConversationSummary.model_validate_json(row[1])
        if result.summary_id != row[0] or result.thread_id != thread_id:
            raise HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
                                                 message="摘要指针与正文不一致")
        return result

    def head(self, *, thread_id, actor_user_id):
        with self._pool.transaction() as cur:
            self._authorize(cur, thread_id, actor_user_id)
            result = self._head(cur, thread_id)
            if result and (result.thread_id != thread_id or result.owner_user_id != actor_user_id):
                raise HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
                                                     message="摘要归属不一致")
            return result

    def install(self, candidate, *, expected_summary_id):
        candidate = ConversationSummary.model_validate(candidate.model_dump())
        # The Thread row serializes the very first head too (no missing-row race).
        with self._pool.transaction() as cur:
            self._authorize(cur, candidate.thread_id, candidate.owner_user_id, lock=True)
            current = self._head(cur, candidate.thread_id)
            if not valid_successor(candidate, current, expected_summary_id):
                return False
            cur.execute("SELECT sequence, message_id, role, content, structured_content FROM transcript_messages "
                        "WHERE thread_id=%s AND sequence<=%s ORDER BY sequence",
                        (candidate.thread_id, candidate.through_sequence))
            raw = [list(row) for row in cur.fetchall()]
            raw = [row[:4] + [json.loads(row[4]) if isinstance(row[4], str) else row[4]]
                   if candidate.digest_version == 2 else row[:4] for row in raw]
            if ([row[0] for row in raw] != list(range(1, candidate.through_sequence+1))
                    or transcript_values_digest(raw) != candidate.source_digest):
                raise ValueError("摘要来源指纹不一致")
            cur.execute("INSERT INTO conversation_summaries "
                "(summary_id, thread_id, owner_user_id, through_sequence, payload, created_at) "
                "VALUES (%s,%s,%s,%s,%s,%s)", (candidate.summary_id, candidate.thread_id,
                    candidate.owner_user_id, candidate.through_sequence,
                    candidate.model_dump_json(), utc_now().isoformat()))
            cur.execute("INSERT INTO conversation_summary_heads (thread_id, summary_id) VALUES (%s,%s) "
                "ON DUPLICATE KEY UPDATE summary_id=VALUES(summary_id)",
                (candidate.thread_id, candidate.summary_id))
            return True

    def clear_thread(self, thread_id):
        with self._pool.transaction() as cur:
            return self.clear_thread_in(cur, thread_id)

    def clear_thread_in(self, cur, thread_id):
        """Same deletion on the caller's transaction (receipt stays atomic)."""
        cur.execute("DELETE FROM conversation_summary_heads WHERE thread_id=%s", (thread_id,))
        cur.execute("DELETE FROM conversation_summaries WHERE thread_id=%s", (thread_id,))
        return int(cur.rowcount or 0)
