"""Object-backed reports retain version, ownership and readable content."""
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
    assert "updated_at,content" not in insert.args[0]
    assert len(args) == 11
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


def reader(objects, owner="u", metadata=None):
    pool = Pool([(owner, "html", "thread", json.dumps(metadata or {}))])
    store = MySqlArtifactStore(pool, Mock(), objects=objects)
    store._require_active_thread = Mock()
    return store


def test_missing_object_reference_is_not_a_ready_report():
    with pytest.raises(HarnessRuntimeError):
        reader(None).get_content("a", "u")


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


def test_object_store_unavailable_is_retryable_and_missing_is_not_found():
    from Agent.core.contracts import ErrorCode
    from Agent.infrastructure.object_store import ObjectNotFound, ObjectStoreError
    original = b"<html>ok</html>"
    storage = dict(backend="minio", key="key", size=len(original),
                   sha256=hashlib.sha256(original).hexdigest())
    objects = Mock()
    objects.get.side_effect = ObjectStoreError("down")
    store = reader(objects, metadata={"body_storage": storage})
    with pytest.raises(HarnessRuntimeError) as exc:
        store.get_content("a", "u")
    assert exc.value.code is ErrorCode.TOOL_ERROR
    assert exc.value.retryable is True
    assert "稍后重试" in exc.value.error.message

    objects2 = Mock()
    objects2.get.side_effect = ObjectNotFound("missing")
    store2 = reader(objects2, metadata={"body_storage": storage})
    with pytest.raises(HarnessRuntimeError) as exc2:
        store2.get_content("a", "u")
    assert exc2.value.code is ErrorCode.PLAN_REVISION_NOT_FOUND
    assert exc2.value.retryable is False
