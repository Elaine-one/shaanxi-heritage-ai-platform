"""The destructive integration suite must reject a developer instance before DDL."""
import pytest

from Agent.tests.integration.mysql_safety import verify_isolated_mysql


class Cursor:
    def __init__(self, rows):
        self.rows = iter(rows)
        self.statements = []

    def execute(self, sql):
        self.statements.append(sql)

    def fetchone(self):
        return next(self.rows)


@pytest.mark.parametrize("server,database,marker", [
    ("developer", "heritage_agent_v1", "test"),
    ("isolated", "heritage_db", "test"),
    ("isolated", "heritage_agent_v1", "other"),
])
def test_guard_rejects_wrong_identity_before_any_write(server, database, marker):
    cursor = Cursor([(server, database), (marker,)])
    with pytest.raises(RuntimeError):
        verify_isolated_mysql(cursor, expected_uuid="isolated", expected_marker="test")
    assert all(sql.startswith("SELECT ") for sql in cursor.statements)


@pytest.mark.parametrize("server,marker", [("", "test"), ("isolated", ""), ("", "")])
def test_guard_missing_explicit_identity_does_not_even_connect(server, marker):
    cursor = Cursor([])
    with pytest.raises(RuntimeError):
        verify_isolated_mysql(cursor, expected_uuid=server, expected_marker=marker)
    assert cursor.statements == []


def test_guard_accepts_exact_test_instance_using_only_reads():
    cursor = Cursor([("isolated", "heritage_agent_v1"), ("test",)])
    verify_isolated_mysql(cursor, expected_uuid="isolated", expected_marker="test")
    assert len(cursor.statements) == 2
