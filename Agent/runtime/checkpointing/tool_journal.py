"""Per-call execution receipts: derived runtime state, never business truth."""
from __future__ import annotations

import hashlib
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Protocol
from uuid import uuid4

from Agent.core.contracts import ErrorCode
from Agent.core.contracts.errors import HarnessRuntimeError
from Agent.core.contracts.immutable import unfreeze_json
from Agent.runtime.checkpointing.stage_journal import InMemoryStageJournal

RECOVERY_REASONS = frozenset({"tool_receipt_identity_mismatch", "tool_execution_outcome_unknown",
    "tool_receipt_attempt_stale", "tool_receipt_invalid", "execution_site_closed", "execution_site_busy",
    "tool_reconciliation_failed"})


@dataclass
class ExecutionSiteLease:
    namespace: str
    run_id: str
    active: bool = True

    def require(self, *, namespace, run_id):
        if not self.active or (self.namespace, self.run_id) != (namespace, run_id):
            raise journal_error("execution_site_closed")


def journal_error(reason):
    if reason not in RECOVERY_REASONS:
        raise ValueError("unknown execution-recovery reason")
    return HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
        message=("上次工具调用的结果尚未确认，已停止重复执行；请先核对现有成果。"
                 if reason == "tool_execution_outcome_unknown" else "工具执行回执无法安全恢复，已保留执行记录"),
        details={"reason": reason})


def call_fingerprint(*, run_id, thread_id, actor_user_id, round_index, call, descriptor):
    # persists_research 是执行分类元数据，不参与调用身份：排除它可保持与
    # 旧版本持久回执的指纹兼容（否则升级部署时在途 Run 会因字段新增而
    # identity_mismatch fail-closed）。
    descriptor_payload = descriptor.model_dump(
        mode="json", exclude={"persists_research"})
    value = dict(run_id=run_id, thread_id=thread_id, actor_user_id=actor_user_id,
        round_index=round_index, call=dict(tool_call_id=call.tool_call_id, name=call.name,
        arguments=unfreeze_json(call.arguments)), descriptor=descriptor_payload)
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ToolReceipt:
    fingerprint: str
    attempt_id: str
    outcome: dict | None = None


class ToolExecutionJournal(Protocol):
    namespace: str
    def execution_guard(self, run_id): ...
    def require_site(self, site, run_id): ...
    async def begin(self, key, *, fingerprint, attempt_id, recovery_safe): ...
    async def finish(self, key, *, fingerprint, attempt_id, outcome): ...
    async def completed_usage(self, run_id, round_index): ...
    async def check(self, key, *, fingerprint, attempt_id, recovery_safe): ...
    async def resolve(self, key, *, fingerprint, attempt_id, outcome): ...
    async def aclose(self): ...


def claim_existing(receipt, *, fingerprint, attempt_id, recovery_safe):
    if receipt.fingerprint != fingerprint:
        raise journal_error("tool_receipt_identity_mismatch")
    if receipt.outcome is not None:
        return receipt.outcome
    if receipt.attempt_id == attempt_id or not recovery_safe:
        raise journal_error("tool_execution_outcome_unknown")
    return None


def outcome_usage(outcome):
    try:
        values = tuple(outcome[k] for k in ("auxiliary_tokens", "auxiliary_steps"))
        if any(type(value) is not int or value < 0 for value in values):
            raise ValueError("invalid usage")
        return values
    except (KeyError, TypeError, ValueError):
        raise journal_error("tool_receipt_invalid") from None


class InMemoryToolExecutionJournal:
    durable = False
    def __init__(self):
        self.namespace = f"memory:{uuid4().hex}"
        self._receipts = {}
        self._executing = set()
        self._active_sites = {}
        self._closed = False
        self.stage_receipts = InMemoryStageJournal(self._require_open)

    def _require_open(self):
        if self._closed:
            raise journal_error("execution_site_closed")

    def require_site(self, site, run_id):
        self._require_open()
        if self._active_sites.get(run_id) is not site or not isinstance(site, ExecutionSiteLease):
            raise journal_error("execution_site_closed")
        site.require(namespace=self.namespace, run_id=run_id)

    @asynccontextmanager
    async def execution_guard(self, run_id):
        self._require_open()
        if run_id in self._executing:
            raise journal_error("execution_site_busy")
        self._executing.add(run_id)
        site = ExecutionSiteLease(self.namespace, run_id)
        self._active_sites[run_id] = site
        try:
            yield site
        finally:
            site.active = False
            self._active_sites.pop(run_id, None)
            self._executing.remove(run_id)

    async def begin(self, key, *, fingerprint, attempt_id, recovery_safe):
        self._require_open()
        current = self._receipts.get(key)
        if current:
            outcome = claim_existing(current, fingerprint=fingerprint, attempt_id=attempt_id,
                                     recovery_safe=recovery_safe)
            if outcome is not None:
                return json.loads(json.dumps(outcome))
        self._receipts[key] = ToolReceipt(fingerprint, attempt_id)
        return None

    async def check(self, key, *, fingerprint, attempt_id, recovery_safe):
        self._require_open()
        current = self._receipts.get(key)
        if current:
            claim_existing(current, fingerprint=fingerprint, attempt_id=attempt_id, recovery_safe=recovery_safe)

    async def finish(self, key, *, fingerprint, attempt_id, outcome):
        self._require_open()
        outcome_usage(outcome)
        current = self._receipts.get(key)
        if not current or (current.fingerprint, current.attempt_id) != (fingerprint, attempt_id) or current.outcome is not None:
            raise journal_error("tool_receipt_attempt_stale")
        self._receipts[key] = ToolReceipt(fingerprint, attempt_id, json.loads(json.dumps(outcome)))

    async def resolve(self, key, *, fingerprint, attempt_id, outcome):
        self._require_open()
        outcome_usage(outcome)
        current = self._receipts.get(key)
        if (current is None or current.fingerprint != fingerprint or current.attempt_id == attempt_id
                or current.outcome is not None):
            raise journal_error("tool_receipt_attempt_stale")
        self._receipts[key] = ToolReceipt(fingerprint, attempt_id, json.loads(json.dumps(outcome, allow_nan=False)))

    async def aclose(self):
        self._closed = True

    async def completed_usage(self, run_id, round_index):
        self._require_open()
        return {key[2]: outcome_usage(value.outcome) for key, value in self._receipts.items()
                if key[:2] == (run_id, round_index) and value.outcome is not None}
