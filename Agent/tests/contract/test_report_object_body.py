"""Object-backed publishing must retain version, ownership and legacy reads."""
from contextlib import contextmanager
import hashlib
import json
from unittest.mock import Mock

import pytest

from Agent.infrastructure.object_store import InMemoryReportObjectStore
from Agent.infrastructure.persistence.report_store import MySqlReportStore
from Agent.infrastructure.persistence.artifact_store import MySqlArtifactStore
from Agent.runtime import HarnessRuntimeError


class Pool:
    def __init__(self, rows):
        self.cur = Mock()
        self.cur.fetchone.side_effect = rows

    @contextmanager
    def transaction(self):
        yield self.cur

    @contextmanager
    def connection(self):
        yield self

    @contextmanager
    def cursor(self):
        yield self.cur


def publisher(objects, *, stale=False):
    pool = Pool([("old" if stale else "revision", None), (2,), (1,)])
    store = MySqlReportStore(pool, objects=objects)
    scope = dict(status="open", goal_state="formed", thread_id="thread",
                 plan_id="plan", run_id="run", execution_token="token",
                 source_revision_id="revision", expected_latest_report_id=None,
                 requirements_version=2)
    store.get = Mock(return_value=scope)
    store._operation = Mock(return_value=scope)
    store._lock_active_thread = Mock()
    store._run = Mock()
    return store, pool


def publish(store):
    return store.publish(operation_id="operation", actor="u", run_id="run",
                         execution_token="token", content="<html>攻略</html>",
                         metadata={"title": "行程"}, assessment="complete",
                         request_parameters={"commentary": {"overview": "保留的原文"}})


def test_publish_keeps_only_object_reference_and_editable_source_in_sql():
    objects = InMemoryReportObjectStore()
    store, pool = publisher(objects)
    assert publish(store)["status"] == "saved"
    insert = next(c for c in pool.cur.execute.call_args_list if c.args[0].startswith("INSERT INTO artifacts"))
    args = insert.args[1]
    assert args[9] is None
    metadata = json.loads(args[6])
    assert objects.get(metadata["body_storage"]["key"]) == "<html>攻略</html>".encode()
    assert json.loads(args[5])["commentary"]["overview"] == "保留的原文"


def test_upload_failure_does_not_insert_or_advance_latest_report():
    objects = Mock()
    objects.put.side_effect = OSError("unavailable")
    store, pool = publisher(objects)
    with pytest.raises(HarnessRuntimeError):
        publish(store)
    assert not any("INSERT INTO artifacts" in c.args[0] or "UPDATE plans" in c.args[0]
                   for c in pool.cur.execute.call_args_list)


def test_superseded_plan_does_not_upload():
    objects = Mock()
    store, _ = publisher(objects, stale=True)
    assert publish(store)["status"] == "superseded"
    objects.put.assert_not_called()


def test_saved_operation_retry_does_not_upload_again():
    objects = Mock()
    store, _ = publisher(objects)
    store.get.return_value["status"] = "saved"
    assert publish(store)["status"] == "saved"
    objects.put.assert_not_called()


def reader(objects, owner="u", content=None, metadata=None):
    pool = Pool([(owner, "html", content, "thread", json.dumps(metadata or {}))])
    store = MySqlArtifactStore(pool, Mock(), objects=objects)
    store._require_active_thread = Mock()
    return store


def test_legacy_body_remains_readable():
    assert reader(None, content="old").get_content("a", "u") == ("html", "old")


def test_private_object_read_checks_ownership_first():
    objects = Mock()
    with pytest.raises(HarnessRuntimeError):
        reader(objects, owner="other", metadata={"body_storage": {}}).get_content("a", "u")
    objects.get.assert_not_called()


@pytest.mark.parametrize("payload", [b"<html>ok</html>", b"corrupted"])
def test_object_read_checks_digest(payload):
    original = b"<html>ok</html>"
    storage = dict(backend="minio", key="key", size=len(original),
                   sha256=hashlib.sha256(original).hexdigest())
    objects = Mock()
    objects.get.return_value = payload
    store = reader(objects, metadata={"body_storage": storage})
    if payload == original:
        assert store.get_content("a", "u") == ("html", original.decode())
    else:
        with pytest.raises(HarnessRuntimeError):
            store.get_content("a", "u")


def test_migration_preview_never_touches_object_store():
    from Agent.scripts.migrate_report_bodies import migrate_batch
    pool = Pool([])
    pool.cur.fetchall.return_value = [("old",)]
    objects = Mock()
    assert migrate_batch(pool, objects)["migrated"] == 0
    objects.put.assert_not_called()
    assert not any(c.args[0].startswith("UPDATE") for c in pool.cur.execute.call_args_list)


def test_migration_verifies_file_before_replacing_legacy_body():
    from Agent.scripts.migrate_report_bodies import migrate_batch
    pool = Pool([("旧攻略", "{}", "u", "2026-12-22T12:00:00Z", 1)])
    pool.cur.fetchall.return_value = [("old",)]
    objects = InMemoryReportObjectStore()
    assert migrate_batch(pool, objects, apply=True)["migrated"] == 1
    update = next(c for c in pool.cur.execute.call_args_list if c.args[0].startswith("UPDATE"))
    storage = json.loads(update.args[1][0])["body_storage"]
    assert objects.get(storage["key"]).decode() == "旧攻略"


def test_migration_failure_keeps_legacy_body():
    from Agent.scripts.migrate_report_bodies import migrate_batch
    pool = Pool([("旧攻略", "{}", "u", "2026-12-22T12:00:00Z", 1)])
    pool.cur.fetchall.return_value = [("old",)]
    objects = Mock()
    objects.put.side_effect = OSError("unavailable")
    with pytest.raises(HarnessRuntimeError):
        migrate_batch(pool, objects, apply=True)
    assert not any(c.args[0].startswith("UPDATE") for c in pool.cur.execute.call_args_list)
