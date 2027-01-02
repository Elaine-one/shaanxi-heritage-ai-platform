"""Delete only registered synthetic fixture archives, after the isolation gate."""


def clear_fixture_archives(cursor, *, thread_id=None, run_id=None):
    if bool(thread_id) == bool(run_id):
        raise ValueError("Exactly one registered fixture scope is required")
    if thread_id:
        cursor.execute("DELETE FROM execution_archive_entries WHERE run_id IN "
            "(SELECT run_id FROM execution_archive_heads WHERE thread_id=%s)", (thread_id,))
        cursor.execute("DELETE FROM execution_archive_heads WHERE thread_id=%s", (thread_id,))
    else:
        cursor.execute("DELETE FROM execution_archive_entries WHERE run_id=%s", (run_id,))
        cursor.execute("DELETE FROM execution_archive_heads WHERE run_id=%s", (run_id,))
