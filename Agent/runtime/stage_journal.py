"""Derived phase receipts; never a second model, transcript or business owner."""
import hashlib
import json
from dataclasses import dataclass
from typing import Protocol

from Agent.core.contracts import ErrorCode, EventType
from Agent.core.contracts.errors import HarnessRuntimeError
from Agent.core.contracts.immutable import unfreeze_json
from .model_accounting import ModelUsageReceipts

STAGE_VERSION = 1
RECORDED_STAGES = frozenset({"context_step", "model_step"})
STAGE_RECOVERY_REASONS = frozenset({"stage_outcome_unknown", "stage_identity_mismatch", "stage_receipt_invalid",
    "stage_attempt_stale", "stage_commit_failed", "stage_execution_failed", "stage_accounting_unavailable"})


def stage_error(reason):
    if reason not in STAGE_RECOVERY_REASONS:
        raise ValueError("unknown phase-recovery reason")
    return HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
        message=("上次模型或上下文处理的结果尚未确认，已保留费用及公开内容，未重复调用。"
                 if reason == "stage_outcome_unknown" else "执行阶段记录无法安全恢复，已保留原始记录。"),
        details={"reason": reason})


def canonical(value):
    return json.dumps(unfreeze_json(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def stage_id(namespace, key):
    return digest([namespace, *key])


def pack_output(state, output):
    changes = {}
    for key, value in output.items():
        before = state.get(key)
        if isinstance(value, list) and isinstance(before, list) and value[:len(before)] == before:
            changes[key] = dict(append=value[len(before):], base_length=len(before), base_digest=digest(before))
        else:
            changes[key] = {"value": value}
    return {"version": STAGE_VERSION, "changes": changes}


def unpack_output(state, packed):
    try:
        if set(packed) != {"version", "changes"} or packed["version"] != STAGE_VERSION or not isinstance(packed["changes"], dict):
            raise ValueError("invalid phase output")
        result = {}
        for key, change in packed["changes"].items():
            if set(change) == {"value"}:
                result[key] = change["value"]
            elif set(change) == {"append", "base_length", "base_digest"}:
                before = state[key]
                if (not isinstance(before, list) or not isinstance(change["append"], list)
                        or len(before) != change["base_length"] or digest(before) != change["base_digest"]):
                    raise ValueError("changed phase base")
                result[key] = before + change["append"]
            else:
                raise ValueError("invalid phase change")
        return result
    except (KeyError, TypeError, ValueError):
        raise stage_error("stage_receipt_invalid") from None


def _validate_packed(output):
    if (not isinstance(output, dict) or set(output) != {"version", "changes"}
            or type(output["version"]) is not int or output["version"] != STAGE_VERSION
            or not isinstance(output["changes"], dict)):
        raise stage_error("stage_receipt_invalid")
    for key, value in output["changes"].items():
        if not isinstance(key, str) or not isinstance(value, dict):
            raise stage_error("stage_receipt_invalid")
        if set(value) == {"value"}:
            continue
        if (set(value) != {"append", "base_length", "base_digest"} or not isinstance(value["append"], list)
                or type(value["base_length"]) is not int or value["base_length"] < 0
                or not isinstance(value["base_digest"], str) or len(value["base_digest"]) != 64):
            raise stage_error("stage_receipt_invalid")


def seal(output):
    _validate_packed(output)
    try:
        return canonical({"output": output, "sha256": digest(output)})
    except (ValueError, TypeError):
        raise stage_error("stage_receipt_invalid") from None


def unseal(text):
    try:
        value = json.loads(text)
        if set(value) != {"output", "sha256"} or digest(value["output"]) != value["sha256"]:
            raise ValueError("invalid phase checksum")
        _validate_packed(value["output"])
        return value["output"]
    except (KeyError, TypeError, ValueError):
        raise stage_error("stage_receipt_invalid") from None


def stage_usage(events, identity):
    receipts, invocations = ModelUsageReceipts(), set()
    for event in events:
        data = dict(event.payload)
        if event.type is not EventType.MODEL_USAGE or data.get("execution_stage_id") != identity:
            continue
        raw = str(data.get("phase") or "")
        phase = raw.split(":")[-1]
        if phase not in {"reserved", "unknown", "settled", "exceeded"}:
            continue
        field = "actual_tokens" if phase in {"settled", "exceeded"} else "reserved_tokens"
        if type(data.get(field)) is not int or data[field] < 0:
            raise stage_error("stage_receipt_invalid")
        try:
            receipts.record({**data, "phase": phase})
        except ValueError:
            raise stage_error("stage_receipt_invalid") from None
        invocations.add(data.get("logical_call_id") or raw.rpartition(":")[0] or "main")
    return receipts.total_tokens, len(invocations)


class StageExecutionJournal(Protocol):
    async def begin(self, key, *, fingerprint, attempt_id): ...
    async def finish(self, key, *, fingerprint, attempt_id, output): ...


@dataclass(frozen=True)
class StageReceipt:
    fingerprint: str
    attempt_id: str
    output: str | None = None


def read_receipt(receipt, fingerprint):
    if receipt.fingerprint != fingerprint:
        raise stage_error("stage_identity_mismatch")
    if receipt.output is None:
        raise stage_error("stage_outcome_unknown")
    return unseal(receipt.output)


class InMemoryStageJournal:
    def __init__(self, check_open):
        self._check_open = check_open
        self._receipts = {}

    async def begin(self, key, *, fingerprint, attempt_id):
        self._check_open()
        current = self._receipts.get(key)
        if current:
            return read_receipt(current, fingerprint)
        self._receipts[key] = StageReceipt(fingerprint, attempt_id)
        return None

    async def finish(self, key, *, fingerprint, attempt_id, output):
        self._check_open()
        current = self._receipts.get(key)
        if current is None or (current.fingerprint, current.attempt_id, current.output) != (fingerprint, attempt_id, None):
            raise stage_error("stage_attempt_stale")
        self._receipts[key] = StageReceipt(fingerprint, attempt_id, seal(output))
