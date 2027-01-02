"""Read-only verification before integration fixtures perform any database writes."""
from __future__ import annotations


def verify_isolated_mysql(cursor, *, expected_uuid: str, expected_marker: str) -> None:
    if not expected_uuid or not expected_marker:
        raise RuntimeError("MySQL integration requires explicit isolated instance UUID and marker")
    cursor.execute("SELECT @@server_uuid, DATABASE()")
    row = cursor.fetchone()
    if row != (expected_uuid, "heritage_agent_v1"):
        raise RuntimeError("Refusing integration writes: MySQL instance identity mismatch")
    cursor.execute("SELECT marker FROM harness_test_control.instance_identity")
    if cursor.fetchone() != (expected_marker,):
        raise RuntimeError("Refusing integration writes: isolated test marker mismatch")
