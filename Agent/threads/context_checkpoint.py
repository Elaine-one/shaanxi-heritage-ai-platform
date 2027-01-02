"""Versioned conversation projections. Transcript and business state remain canonical."""
from __future__ import annotations

import hashlib
import json
from threading import Lock
from typing import Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from Agent.core.contracts import ErrorCode, ThreadStatus
from Agent.core.contracts.errors import HarnessRuntimeError
from Agent.core.contracts.immutable import unfreeze_json


def require_thread_owner(thread_repo, thread_id: str, actor_user_id: str):
    metadata = thread_repo.get(thread_id)
    if (not actor_user_id or metadata is None or metadata.user_id != actor_user_id
            or metadata.status == ThreadStatus.DELETED):
        raise HarnessRuntimeError.from_error(code=ErrorCode.THREAD_FORBIDDEN,
                                             message="无权读取该会话上下文")
    return metadata


def transcript_body(message) -> str:
    if message.structured_content is None:
        return message.content or ""
    return json.dumps({"text": message.content, "structured_content": unfreeze_json(message.structured_content)},
                      ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def transcript_digest(messages, *, version=1) -> str:
    # Exact content/identity/order, excluding mutable metadata and retrieval time.
    value = [[m.sequence, m.message_id, m.role.value, m.content] for m in messages]
    if version == 2:
        value = [row + [unfreeze_json(m.structured_content)] for row, m in zip(value, messages)]
    return transcript_values_digest(value)


def transcript_values_digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode("utf-8")).hexdigest()


class SummaryItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    kind: Literal["goal", "constraint", "decision", "open_question", "evidence", "next_action"]
    text: str = Field(min_length=1, max_length=800)
    source_sequences: list[int] = Field(min_length=1, max_length=32)

    @field_validator("source_sequences")
    @classmethod
    def valid_sequences(cls, values):
        if any(type(v) is not int or v < 1 for v in values) or len(set(values)) != len(values):
            raise ValueError("摘要来源必须是无重复的正 sequence")
        return values


class SummaryContent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    items: tuple[SummaryItem, ...] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def bounded(self):
        if sum(len(item.text) for item in self.items) > 6000:
            raise ValueError("摘要正文超过上界")
        return self


class ConversationSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    summary_id: str
    thread_id: str
    owner_user_id: str
    created_run_id: str
    previous_summary_id: str | None = None
    from_sequence: Literal[1] = 1
    through_sequence: int = Field(ge=1)
    source_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    digest_version: Literal[1, 2] = 1
    content: SummaryContent

    @field_validator("summary_id", "thread_id", "created_run_id", "previous_summary_id")
    @classmethod
    def canonical_id(cls, value):
        if value is not None and str(UUID(value)) != value:
            raise ValueError("摘要身份必须是 canonical UUID")
        return value

    @model_validator(mode="after")
    def sources_within_coverage(self):
        if any(seq > self.through_sequence for item in self.content.items for seq in item.source_sequences):
            raise ValueError("摘要引用超出覆盖范围")
        return self


class ConversationSummaryStore(Protocol):
    def head(self, *, thread_id: str, actor_user_id: str) -> ConversationSummary | None: ...

    def install(self, candidate: ConversationSummary, *, expected_summary_id: str | None) -> bool: ...


def valid_successor(candidate, current, expected_summary_id):
    candidate = ConversationSummary.model_validate(candidate.model_dump())
    if candidate.previous_summary_id != expected_summary_id:
        raise ValueError("摘要父引用与安装条件不一致")
    if (current.summary_id if current else None) != expected_summary_id:
        return False
    if current and candidate.through_sequence <= current.through_sequence:
        raise ValueError("摘要安装必须推进覆盖范围")
    return True


class InMemoryConversationSummaryStore:
    """Test backend with the same atomic head semantics as MySQL."""
    def __init__(self, thread_repo, transcript_repo):
        self._threads = thread_repo
        self._transcript = transcript_repo
        self._lock = Lock()
        self._heads = {}
        self._versions = {}

    def head(self, *, thread_id, actor_user_id):
        require_thread_owner(self._threads, thread_id, actor_user_id)
        with self._lock:
            value = self._heads.get(thread_id)
            return ConversationSummary.model_validate(value.model_dump()) if value else None

    def install(self, candidate, *, expected_summary_id):
        candidate = ConversationSummary.model_validate(candidate.model_dump())
        require_thread_owner(self._threads, candidate.thread_id, candidate.owner_user_id)
        with self._lock:
            current = self._heads.get(candidate.thread_id)
            if not valid_successor(candidate, current, expected_summary_id):
                return False
            raw = list(self._transcript.list_messages(candidate.thread_id))[:candidate.through_sequence]
            if (len(raw) != candidate.through_sequence
                    or transcript_digest(raw, version=candidate.digest_version) != candidate.source_digest):
                raise ValueError("摘要来源指纹不一致")
            if candidate.summary_id in self._versions:
                raise ValueError("摘要 ID 已存在")
            stored = ConversationSummary.model_validate(candidate.model_dump())
            self._versions[stored.summary_id] = stored
            self._heads[stored.thread_id] = stored
            return True
