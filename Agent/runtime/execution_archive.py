"""Append-only native execution owner, independent of graph checkpoints."""
import hashlib
import json
from dataclasses import dataclass
from threading import Lock
from typing import Protocol

from Agent.core.contracts import ErrorCode
from Agent.core.contracts.errors import HarnessRuntimeError
from Agent.core.contracts.immutable import unfreeze_json

ARCHIVE_VERSION = 1
EMPTY_DIGEST = hashlib.sha256(b"heritage-execution-v1").hexdigest()
ARCHIVE_REASONS = frozenset({"archive_invalid", "archive_conflict", "archive_missing", "archive_ahead",
    "archive_truncated", "archive_unavailable", "archive_write_failed"})


def archive_error(reason):
    if reason not in ARCHIVE_REASONS:
        raise ValueError("Unknown archive failure")
    return HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
        message="执行归档无法安全提交或读取，已有记录与费用已保留",
        details={"reason": reason})


def forbidden():
    return HarnessRuntimeError.from_error(code=ErrorCode.THREAD_FORBIDDEN, message="无权访问该执行归档")


def canonical(value):
    return json.dumps(unfreeze_json(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def entry_digest(body):
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def chain(previous, content_digest):
    return hashlib.sha256((previous+":"+content_digest).encode("ascii")).hexdigest()


def encode_entries(entries):
    try:
        if not isinstance(entries, (list, tuple)) or any(not isinstance(unfreeze_json(value), dict) for value in entries):
            raise ValueError()
        return [canonical(value) for value in entries]
    except (ValueError, TypeError, UnicodeError):
        raise archive_error("archive_invalid") from None


def validate_metadata(rows, count, head_digest):
    previous = EMPTY_DIGEST
    if type(count) is not int or count < 0 or len(rows) != count:
        raise archive_error("archive_invalid")
    for position, (index, content_digest, prefix_digest) in enumerate(rows):
        if type(index) is not int or index != position:
            raise archive_error("archive_invalid")
        try:
            previous = chain(previous, content_digest)
        except (TypeError, UnicodeError):
            raise archive_error("archive_invalid") from None
        if prefix_digest != previous:
            raise archive_error("archive_invalid")
    if previous != head_digest:
        raise archive_error("archive_invalid")


@dataclass(frozen=True)
class ArchiveHead:
    count: int
    digest: str


@dataclass(frozen=True)
class ArchiveAudit:
    """Full-range verification result; carries no entry bodies."""

    entries: int
    digest: str


@dataclass(frozen=True)
class ArchivePage:
    head: ArchiveHead
    entries: tuple


class ExecutionArchive(Protocol):
    def sync(self, *, run_id, thread_id, actor_user_id, execution_token, entries) -> ArchiveHead: ...
    def page(self, *, run_id, thread_id, actor_user_id, start_index, limit) -> ArchivePage: ...
    def verify(self, *, run_id, thread_id, actor_user_id, expected_prefix=None) -> ArchiveAudit: ...


class InMemoryExecutionArchive:
    def __init__(self):
        self._lock = Lock()
        self._rows = {}

    def sync(self, *, run_id, thread_id, actor_user_id, execution_token=None, entries):
        bodies = encode_entries(entries)
        if not actor_user_id:
            raise forbidden()
        with self._lock:
            current = self._rows.get(run_id)
            if current is not None and current[0] != (thread_id, actor_user_id):
                raise forbidden()
            before = current[1] if current else []
            if before[:min(len(before), len(bodies))] != bodies[:min(len(before), len(bodies))]:
                raise archive_error("archive_conflict")
            stored = bodies if len(bodies) > len(before) else before
            self._rows[run_id] = ((thread_id, actor_user_id), list(stored))
            digest = EMPTY_DIGEST
            for body in stored:
                digest = chain(digest, entry_digest(body))
            return ArchiveHead(len(stored), digest)

    def page(self, *, run_id, thread_id, actor_user_id, start_index, limit):
        if type(start_index) is not int or start_index < 0 or type(limit) is not int or not 1 <= limit <= 11:
            raise archive_error("archive_invalid")
        with self._lock:
            current = self._rows.get(run_id)
            if current is None:
                raise archive_error("archive_missing")
            if not actor_user_id or current[0] != (thread_id, actor_user_id):
                raise forbidden()
            digest = EMPTY_DIGEST
            for body in current[1]:
                digest = chain(digest, entry_digest(body))
            return ArchivePage(ArchiveHead(len(current[1]), digest),
                tuple(json.loads(body) for body in current[1][start_index:start_index+limit]))

    def verify(self, *, run_id, thread_id, actor_user_id, expected_prefix=None):
        prefix = encode_entries(expected_prefix or [])
        with self._lock:
            current = self._rows.get(run_id)
            if current is None:
                raise archive_error("archive_missing")
            if not actor_user_id or current[0] != (thread_id, actor_user_id):
                raise forbidden()
            bodies = current[1]
            if len(prefix) > len(bodies):
                raise archive_error("archive_truncated")
            for position, body in enumerate(prefix):
                if entry_digest(body) != entry_digest(bodies[position]):
                    raise archive_error("archive_truncated")
            digest = EMPTY_DIGEST
            for body in bodies:
                digest = chain(digest, entry_digest(body))
            return ArchiveAudit(len(bodies), digest)
