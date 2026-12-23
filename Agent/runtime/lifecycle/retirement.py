"""Retirement proof and cross-owner cleanup coordination for execution sites.

The Run lifecycle owner decides eligibility; the archive, transcript, event and
report owners provide read-only evidence. This module only orchestrates: it
never changes Run state, leases, completion receipts or business results, and
it never calls a model or a write tool.

Four proof paths are deliberate and must not share an accidental shortcut:

- fresh retirement: full proof -> durable intent -> atomic site delete;
- retry before the site delete committed: the site is still present, so the
  full proof is rebuilt and must match the stored binding before deleting;
- retry after the site delete committed: the marker, binding, counts, absence
  and retained-owner facts are verified; the stored proof is never rewritten;
- repeat of a retired request: the same post-delete verification runs again and
  the completion is idempotent.
"""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from typing import Protocol

from Agent.core.contracts import ErrorCode, EventType, RunStatus, ThreadStatus
from Agent.core.contracts.errors import HarnessRuntimeError
from Agent.core.contracts.immutable import unfreeze_json
from Agent.runtime.checkpointing.checkpoint import checkpoint_thread_id, execution_scope
from Agent.core.contracts.completion import decode_completion

_LOG = logging.getLogger(__name__)

RETIREMENT_VERSION = 2
RETIREMENT_PHASES = frozenset({"retiring", "retired"})
RETIREMENT_STAGES = frozenset({"precheck", "intent", "deleting", "deleted",
                               "completing", "unknown"})
_STAGE_MESSAGES = {
    "precheck": "该运行现场当前不能退休，未删除任何记录",
    "intent": "退休意图未安全提交，执行现场未删除；请核对退休台账后重试",
    "deleting": "执行现场删除结果未知，未记为成功；请核对站点标记后重试",
    "deleted": "执行现场已删除，但退休尚未完成核验；请核对站点标记与退休台账",
    "completing": "执行现场已删除；退休完成记录提交结果未知，请核对台账后重试",
    "unknown": "退休状态无法判定；未重复删除，请核对退休台账与站点标记",
}
RETIREMENT_REASONS = frozenset({
    "not_terminal", "pending_interaction", "lease_active", "site_missing",
    "state_invalid", "scope_missing", "scope_invalid", "scope_mismatch",
    "archive_legacy", "archive_missing", "archive_invalid", "archive_truncated",
    "stage_outcome_unknown", "tool_outcome_unknown",
    "output_not_persisted", "output_mismatch",
    "completion_proof_missing", "completion_receipt_invalid", "completion_mismatch",
    "report_open", "site_busy", "retirement_conflict", "proof_stale",
    "ledger_invalid", "site_unproven", "partial_site", "marker_invalid",
    "site_mismatch", "retirement_store_failed", "spill_cleanup_failed",
})
_TERMINAL = frozenset({RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED})
_MAX_REPORT_OPERATIONS = 8
_BINDING_FIELDS = (
    "run_id", "thread_id", "actor_user_id", "run_status", "run_updated_at",
    "archive_version", "archive_entries", "archive_digest",
    "checkpoint_entries", "checkpoint_history_digest",
    "checkpoint_content_digest", "checkpoint_scope_digest", "site_identity",
    "checkpoints", "writes", "tool_receipts", "stage_receipts",
    "tool_unknown", "stage_unknown",
    "output_digest", "output_present", "completion_receipt_digest",
)


def retirement_error(reason, *, stage=None, message=None, retryable=False):
    if reason not in RETIREMENT_REASONS:
        raise ValueError("Unknown retirement failure")
    if stage is not None and stage not in RETIREMENT_STAGES:
        raise ValueError("Unknown retirement stage")
    if message is None:
        message = _STAGE_MESSAGES.get(stage or "", "退休未完成；请核对退休台账与现场标记")
    details = {"reason": reason}
    if stage is not None:
        details["stage"] = stage
    return HarnessRuntimeError.from_error(
        code=ErrorCode.RETIREMENT_REFUSED,
        message=message,
        retryable=retryable,
        details=details,
    )


def restage(error, stage, *, message=None):
    """Attach the actual stage to a refusal without inventing a second code."""
    if not isinstance(error, HarnessRuntimeError):
        return retirement_error("retirement_store_failed", stage=stage, message=message)
    if error.code is not ErrorCode.RETIREMENT_REFUSED:
        return error
    details = {**(error.error.details or {}), "stage": stage}
    return HarnessRuntimeError.from_error(
        code=error.code,
        message=(message or _STAGE_MESSAGES.get(stage) or error.error.message),
        retryable=error.retryable,
        details=details,
    )


def forbidden():
    return HarnessRuntimeError.from_error(
        code=ErrorCode.THREAD_FORBIDDEN, message="无权退休该执行现场"
    )


def canonical(value):
    return json.dumps(unfreeze_json(value), ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def _text_digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SiteCounts:
    """Rows owned by the execution site for exactly one Run."""

    checkpoints: int = 0
    writes: int = 0
    tool_receipts: int = 0
    stage_receipts: int = 0
    tool_unknown: int = 0
    stage_unknown: int = 0

    @property
    def total(self):
        return self.checkpoints + self.writes + self.tool_receipts + self.stage_receipts

    def payload(self):
        return {"checkpoints": self.checkpoints, "writes": self.writes,
                "tool_receipts": self.tool_receipts, "stage_receipts": self.stage_receipts,
                "tool_unknown": self.tool_unknown, "stage_unknown": self.stage_unknown}

    @classmethod
    def from_payload(cls, payload):
        return cls(**{key: payload[key] for key in (
            "checkpoints", "writes", "tool_receipts", "stage_receipts",
            "tool_unknown", "stage_unknown")})


@dataclass(frozen=True)
class SiteMarker:
    retirement_id: str
    proof_digest: str
    checkpoint_thread: str
    site_identity: str
    counts: SiteCounts


@dataclass(frozen=True)
class SiteState:
    counts: SiteCounts
    marker: SiteMarker | None = None

    @property
    def present(self):
        return self.counts.total > 0


@dataclass(frozen=True)
class RetirementProof:
    payload: dict
    binding_digest: str
    digest: str
    retirement_id: str


@dataclass(frozen=True)
class RetirementRecord:
    run_id: str
    retirement_id: str
    proof_digest: str
    binding_digest: str
    phase: str
    proof: dict
    counts: SiteCounts | None = None


@dataclass(frozen=True)
class RetirementResult:
    run_id: str
    retirement_id: str
    proof_digest: str
    counts: SiteCounts
    already_retired: bool


class RetirementLedger(Protocol):
    """Durable intent/completion in MySQL; never a second Run truth."""

    def get(self, run_id): ...
    def begin(self, proof): ...
    def complete(self, *, run_id, retirement_id, proof_digest, counts): ...


class RetirementSite(Protocol):
    """Execution-site rows behind the same OS Run lock as execution."""

    namespace: str

    def guard(self, run_id): ...
    async def state(self, run_id, checkpoint_thread): ...
    async def retire(self, run_id, checkpoint_thread, *, retirement_id, proof_digest): ...


def binding_payload(payload):
    return {key: payload[key] for key in _BINDING_FIELDS}


def validate_record(record):
    """Recompute every stored digest; a row is not trusted because it exists."""
    try:
        payload = record.proof
        if not isinstance(payload, dict) or payload.get("version") != RETIREMENT_VERSION:
            raise ValueError()
        if payload.get("run_id") != record.run_id:
            raise ValueError()
        if digest(payload) != record.proof_digest:
            raise ValueError()
        if digest(binding_payload(payload)) != record.binding_digest:
            raise ValueError()
        derived = hashlib.sha256(
            ("retire:" + record.run_id + ":" + record.proof_digest).encode("utf-8")
        ).hexdigest()
        if derived != record.retirement_id:
            raise ValueError()
        if record.phase not in RETIREMENT_PHASES:
            raise ValueError()
        expected = SiteCounts.from_payload(payload)
        if record.counts is not None and record.counts != expected:
            raise ValueError()
        if record.counts is not None and record.phase != "retired":
            raise ValueError()
    except (KeyError, TypeError, ValueError):
        raise retirement_error(
            "ledger_invalid", stage="unknown",
            message="退休台账证明不完整或已被改写；未重复删除，请核对台账与站点标记",
        ) from None


def _content_parts(state):
    parts = state.get("content_parts", [])
    if not isinstance(parts, list) or any(not isinstance(part, str) for part in parts):
        raise retirement_error("state_invalid", stage="precheck")
    return "".join(parts)


def _history(state):
    history = state.get("model_history", [])
    if not isinstance(history, list) or any(not isinstance(entry, dict) for entry in history):
        raise retirement_error("state_invalid", stage="precheck")
    return [unfreeze_json(entry) for entry in history]


def _persisted_output(transcript_repo, run):
    messages = [message for message in transcript_repo.list_messages(run.thread_id)
                if message.run_id == run.run_id
                and (message.provenance or {}).get("kind") == "visible_output"]
    return "".join(message.content or "" for message in messages)


def _report_records(report_lookup, run_id, actor):
    if report_lookup is None:
        return []
    try:
        records = report_lookup(run_id, actor)
    except HarnessRuntimeError:
        raise
    except Exception:
        raise retirement_error("retirement_store_failed", stage="precheck") from None
    if not records:
        return []
    if isinstance(records, dict):
        records = [records]
    if not isinstance(records, (list, tuple)) or any(not isinstance(row, dict) for row in records):
        raise retirement_error("retirement_store_failed", stage="precheck")
    return list(records)


def _report_open(report_open_lookup, records, run_id, actor):
    if report_open_lookup is not None:
        try:
            return bool(report_open_lookup(run_id, actor))
        except HarnessRuntimeError:
            raise
        except Exception:
            raise retirement_error("retirement_store_failed", stage="precheck") from None
    return any(row.get("status") == "open" for row in records)


class RunRetirementCoordinator:
    def __init__(self, *, run_store, thread_repo, transcript_repo, event_store, archive,
                 site, ledger, checkpoint_state, checkpoint_absent,
                 report_lookup=None, report_open_lookup=None, spill_store=None):
        self._run_store = run_store
        self._thread_repo = thread_repo
        self._transcript_repo = transcript_repo
        self._event_store = event_store
        self._archive = archive
        self._site = site
        self._ledger = ledger
        self._checkpoint_state = checkpoint_state
        self._checkpoint_absent = checkpoint_absent
        self._report_lookup = report_lookup
        self._report_open_lookup = report_open_lookup
        # 落盘外置 owner：退休语义与执行现场一致（全量工具结果原本就随站点
        # 消失，spill 文件不越界保留）；幂等，失败阻塞完成。
        self._spill_store = spill_store

    # ── public ──────────────────────────────────────────────────────────
    async def retire(self, *, run_id, actor_user_id):
        self._authorize(run_id, actor_user_id)  # cheap ownership precheck
        async with self._site.guard(run_id):
            run, _ = self._authorize(run_id, actor_user_id)
            record = self._read_record(run_id)
            state = await self._read_site(run_id, record)
            if record is not None and record.phase == "retired":
                return await self._complete_deleted(run, record, state)
            if record is not None:
                if state.marker is not None:
                    if state.present:
                        raise retirement_error(
                            "partial_site", stage="deleted",
                            message="执行现场仍有残留且退休标记已存在；未再次删除，请核对")
                    return await self._complete_deleted(run, record, state)
                if not state.present:
                    raise retirement_error(
                        "site_unproven", stage="deleted",
                        message="退休意图存在，但现场与删除标记都无法证明删除；未记为完成")
                return await self._resume_present(run, record, state)
            if state.marker is not None:
                raise retirement_error(
                    "site_unproven", stage="unknown",
                    message="站点标记存在但没有对应的退休意图；未删除，请核对")
            if not state.present:
                raise retirement_error(
                    "site_missing", stage="precheck",
                    message="执行现场不存在，未删除任何记录")
            return await self._start(run, actor_user_id, state)

    # ── stages ──────────────────────────────────────────────────────────
    def _authorize(self, run_id, actor):
        run = self._run_store.get(run_id)
        if run is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.RUN_NOT_FOUND, message="Run 不存在")
        if run.user_id != actor:
            raise forbidden()
        thread = self._thread_repo.get(run.thread_id)
        if thread is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_NOT_FOUND, message="Thread 不存在")
        if thread.user_id != actor:
            raise forbidden()
        if thread.status is ThreadStatus.DELETED:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_NOT_FOUND, message="Thread 已删除")
        return run, thread

    def _read_record(self, run_id):
        try:
            record = self._ledger.get(run_id)
        except HarnessRuntimeError as error:
            raise restage(error, "unknown") from None
        if record is not None:
            validate_record(record)
        return record

    async def _read_site(self, run_id, record):
        try:
            return await self._site.state(run_id, checkpoint_thread_id(run_id))
        except HarnessRuntimeError as error:
            _LOG.warning("retirement site read failed: reason=%s",
                         (error.error.details or {}).get("reason"))
            stage = "unknown" if record is not None else "precheck"
            if record is not None:
                raise restage(error, "unknown") from None
            raise restage(error, "precheck",
                          message="执行现场不可读，未删除任何记录") from None
        except Exception:
            if record is not None:
                raise retirement_error("retirement_store_failed", stage="unknown") from None
            raise retirement_error(
                "retirement_store_failed", stage="precheck",
                message="执行现场不可读，未删除任何记录") from None

    async def _start(self, run, actor, state):
        proof = await self._proof(run, actor, state.counts)
        try:
            record = self._ledger.begin(proof)
        except HarnessRuntimeError as error:
            raise restage(error, "intent") from None
        except Exception:
            raise retirement_error("retirement_store_failed", stage="intent") from None
        marker = await self._delete(run.run_id, record, state.counts)
        await self._require_absent(run.run_id)
        return await self._complete(run, record, marker.counts)

    async def _resume_present(self, run, record, state):
        """The site is still present: the original proof is not a delete license."""
        proof = await self._proof(run, run.user_id, state.counts)
        if proof.binding_digest != record.binding_digest:
            raise retirement_error(
                "proof_stale", stage="precheck",
                message="首次证明与当前现场不再一致，现场仍在，未删除任何记录")
        marker = await self._delete(run.run_id, record, state.counts)
        await self._require_absent(run.run_id)
        return await self._complete(run, record, marker.counts)

    async def _delete(self, run_id, record, expected):
        try:
            marker = await self._site.retire(
                run_id, checkpoint_thread_id(run_id),
                retirement_id=record.retirement_id,
                proof_digest=record.proof_digest)
        except HarnessRuntimeError as error:
            raise await self._classify_delete_failure(run_id, record, expected, error) from None
        except Exception:
            raise retirement_error("retirement_store_failed", stage="deleting") from None
        self._verify_marker(run_id, record, marker)
        if marker.counts != expected:
            raise retirement_error(
                "marker_invalid", stage="deleted",
                message="删除标记的计数与首次证明不一致；现场已删除，未记为完成")
        return marker

    async def _classify_delete_failure(self, run_id, record, expected, error):
        try:
            after = await self._site.state(run_id, checkpoint_thread_id(run_id))
        except Exception:
            return restage(error, "deleting")
        if after.marker is not None:
            return restage(error, "deleted")
        if not after.present:
            return restage(error, "deleting")
        if after.counts == expected:
            return restage(error, "precheck",
                           message="执行现场删除未执行，未删除任何记录；可重试")
        return restage(error, "deleting")

    async def _complete_deleted(self, run, record, state):
        """Marker-based completion: no re-proof, no re-delete, no rewrite."""
        self._verify_immutable(run, record.proof)
        self._verify_archive_full(run, record.proof)
        self._verify_output(run, record.proof)
        self._verify_marker(run.run_id, record, state.marker)
        if state.present:
            raise retirement_error(
                "partial_site", stage="deleted",
                message="执行现场仍有残留且退休标记已存在；未再次删除，请核对")
        await self._require_absent(run.run_id)
        return await self._complete(run, record, state.marker.counts)

    async def _complete(self, run, record, counts):
        if self._spill_store is not None:
            # 按 run 前缀删除落盘内容（幂等；失败不静默——重试路径经
            # _complete_deleted 再次进入本步，目录已删即 noop）。
            try:
                self._spill_store.delete_run(run.thread_id, run.run_id)
            except Exception:
                raise retirement_error(
                    "spill_cleanup_failed", stage="completing",
                    message="落盘内容清理失败，未记为退休完成；请重试") from None
        try:
            completed = self._ledger.complete(
                run_id=run.run_id, retirement_id=record.retirement_id,
                proof_digest=record.proof_digest, counts=counts)
        except HarnessRuntimeError as error:
            raise restage(error, "completing") from None
        except Exception:
            raise retirement_error("retirement_store_failed", stage="completing") from None
        return RetirementResult(
            run_id=run.run_id, retirement_id=completed.retirement_id,
            proof_digest=completed.proof_digest,
            counts=completed.counts or counts,
            already_retired=record.phase == "retired")

    # ── verification ────────────────────────────────────────────────────
    def _verify_marker(self, run_id, record, marker):
        if marker is None:
            raise retirement_error(
                "site_unproven", stage="deleted",
                message="缺少站点删除标记，无法证明现场已删除；未记为完成")
        if (marker.retirement_id, marker.proof_digest) != (
                record.retirement_id, record.proof_digest):
            raise retirement_error(
                "retirement_conflict", stage="deleted",
                message="站点删除标记与退休意图不一致；未记为完成")
        if marker.checkpoint_thread != checkpoint_thread_id(run_id):
            raise retirement_error(
                "marker_invalid", stage="deleted",
                message="站点删除标记绑定了其他执行现场；未记为完成")
        if marker.site_identity != record.proof.get("site_identity"):
            raise retirement_error(
                "site_mismatch", stage="deleted",
                message="站点删除标记绑定了其他站点；未记为完成")
        expected = SiteCounts.from_payload(record.proof)
        if marker.counts != expected:
            raise retirement_error(
                "marker_invalid", stage="deleted",
                message="删除标记的计数与原始证明不一致；未记为完成")

    def _verify_immutable(self, run, proof):
        if (run.status.value != proof.get("run_status")
                or run.status not in _TERMINAL
                or run.execution_token is not None
                or run.updated_at != proof.get("run_updated_at")):
            raise retirement_error(
                "proof_stale", stage="deleted",
                message="Run 状态或租约在退休后发生变化；现场已删除，未记为完成")
        if self._site_identity() != proof.get("site_identity"):
            raise retirement_error(
                "site_mismatch", stage="deleted",
                message="当前执行站点与退休证明不一致；未记为完成")
        try:
            page = self._archive.page(run_id=run.run_id, thread_id=run.thread_id,
                                      actor_user_id=run.user_id, start_index=0, limit=1)
        except HarnessRuntimeError as error:
            reason = (error.error.details or {}).get("reason")
            raise retirement_error(
                "archive_missing" if reason == "archive_missing" else "archive_invalid",
                stage="deleted",
                message="原始归档在退休后不可验证；现场已删除，未记为完成") from None
        if (page.head.count != proof.get("archive_entries")
                or page.head.digest != proof.get("archive_digest")):
            raise retirement_error(
                "proof_stale", stage="deleted",
                message="原始归档头在退休后发生变化；现场已删除，未记为完成")

    def _verify_archive_full(self, run, proof):
        try:
            audit = self._archive.verify(
                run_id=run.run_id, thread_id=run.thread_id,
                actor_user_id=run.user_id, expected_prefix=None)
        except HarnessRuntimeError as error:
            reason = (error.error.details or {}).get("reason")
            if reason == "archive_unavailable":
                raise retirement_error("retirement_store_failed", stage="deleted") from None
            raise retirement_error("archive_invalid", stage="deleted") from None
        except Exception:
            raise retirement_error("archive_invalid", stage="deleted") from None
        if (audit.entries != proof.get("archive_entries")
                or audit.digest != proof.get("archive_digest")):
            raise retirement_error(
                "archive_invalid", stage="deleted",
                message="原始归档正文或链与证明不一致；未记为完成")

    def _verify_output(self, run, proof):
        persisted = _persisted_output(self._transcript_repo, run)
        if (bool(persisted) != proof.get("output_present")
                or _text_digest(persisted) != proof.get("output_digest")):
            raise retirement_error(
                "output_mismatch", stage="deleted",
                message="公开回复在退休后与证明不一致；未记为完成")

    async def _require_absent(self, run_id):
        try:
            absent = await self._checkpoint_absent(checkpoint_thread_id(run_id))
        except HarnessRuntimeError:
            raise
        except Exception:
            raise retirement_error("retirement_store_failed", stage="deleted") from None
        if not absent:
            raise retirement_error(
                "retirement_store_failed", stage="deleted",
                message="删除后执行现场仍可读；未记为完成")

    # ── proof ───────────────────────────────────────────────────────────
    async def _proof(self, run, actor, counts):
        try:
            return await self._build_proof(run, actor, counts)
        except HarnessRuntimeError as error:
            if error.code is ErrorCode.RETIREMENT_REFUSED:
                raise restage(error, "precheck") from None
            raise

    async def _build_proof(self, run, actor, counts):
        run, thread = self._authorize(run.run_id, actor)
        if run.status not in _TERMINAL:
            raise retirement_error("not_terminal", stage="precheck",
                                   message="运行尚未终结，未删除任何记录")
        if run.execution_token is not None:
            raise retirement_error("lease_active", stage="precheck",
                                   message="执行租约仍在，未删除任何记录")
        if run.interaction is not None:
            raise retirement_error("pending_interaction", stage="precheck",
                                   message="待答交互尚未结算，未删除任何记录")
        state = await self._state(run)
        history = _history(state)
        marker = state.get("execution_archive_version")
        if marker is None:
            raise retirement_error("archive_legacy", stage="precheck",
                                   message="旧执行现场没有独立归档证明，未删除任何记录")
        if type(marker) is not int or marker != 1:
            raise retirement_error("archive_invalid", stage="precheck")
        scope_digest = self._validate_scope(run, state)
        audit = self._verify_archive(run, history)
        if counts.stage_unknown or counts.tool_unknown:
            raise retirement_error(
                "stage_outcome_unknown" if counts.stage_unknown else "tool_outcome_unknown",
                stage="precheck",
                message="存在结果未知的调用，未删除现场；请先由原归属方核对")
        state_output = _content_parts(state)
        persisted = _persisted_output(self._transcript_repo, run)
        if state_output and not persisted:
            raise retirement_error("output_not_persisted", stage="precheck",
                                   message="公开回复尚未持久化，未删除任何记录")
        if persisted != state_output:
            raise retirement_error("output_mismatch", stage="precheck")
        completion = self._completion(run)
        events = self._event_store.list_events(run.run_id)
        done = [event for event in events if event.type is EventType.DONE]
        if len(done) > 1:
            raise retirement_error("completion_mismatch", stage="precheck")
        if done and completion is not None and dict(done[0].payload) != completion:
            raise retirement_error("completion_mismatch", stage="precheck")
        records = _report_records(self._report_lookup, run.run_id, run.user_id)
        if _report_open(self._report_open_lookup, records, run.run_id, run.user_id):
            raise retirement_error("report_open", stage="precheck",
                                   message="报告任务尚未由业务归属方结算，未删除任何记录")
        reports = [{"operation_id": str(row.get("operation_id") or "")[:64],
                    "status": str(row.get("status") or "")[:32],
                    "assessment": (str(row["assessment"])[:32]
                                   if row.get("assessment") else None)}
                   for row in records[:_MAX_REPORT_OPERATIONS]]
        usage = [event for event in events if event.type is EventType.MODEL_USAGE]
        payload = {
            "version": RETIREMENT_VERSION,
            "run_id": run.run_id,
            "thread_id": run.thread_id,
            "actor_user_id": run.user_id,
            "run_status": run.status.value,
            "run_updated_at": run.updated_at,
            "archive_version": marker,
            "archive_entries": audit.entries,
            "archive_digest": audit.digest,
            "checkpoint_entries": len(history),
            "checkpoint_history_digest": digest(history),
            "checkpoint_content_digest": _text_digest(state_output),
            "checkpoint_scope_digest": scope_digest,
            "site_identity": self._site_identity(),
            "output_digest": _text_digest(persisted),
            "output_present": bool(persisted),
            "completion_receipt_digest": (
                _text_digest(run.completion_event)
                if run.completion_event is not None else None),
            "done_event_id": done[0].event_id if done else None,
            **counts.payload(),
            "report_operations": reports,
            "usage_events": len(usage),
            "last_event_id": events[-1].event_id if events else 0,
        }
        proof_digest = digest(payload)
        return RetirementProof(
            payload=payload, binding_digest=digest(binding_payload(payload)),
            digest=proof_digest,
            retirement_id=hashlib.sha256(
                ("retire:" + run.run_id + ":" + proof_digest).encode("utf-8")).hexdigest())

    def _validate_scope(self, run, state):
        if "execution_scope" not in state:
            raise retirement_error(
                "scope_missing", stage="precheck",
                message="执行现场缺少执行归属，不能证明属于当前 Run；未删除任何记录")
        scope = state.get("execution_scope")
        expected = execution_scope(
            run_id=run.run_id, thread_id=run.thread_id,
            actor_user_id=run.user_id, journal=self._site_identity())
        if (not isinstance(scope, dict) or set(scope) != set(expected)
                or any(not isinstance(scope[key], str) for key in expected)):
            raise retirement_error(
                "scope_invalid", stage="precheck",
                message="执行现场的执行归属格式不受支持；未删除任何记录")
        if scope != expected:
            raise retirement_error(
                "scope_mismatch", stage="precheck",
                message="执行现场的执行归属与当前 Run/Thread/actor/站点不一致；未删除任何记录")
        return digest(scope)

    def _site_identity(self):
        namespace = getattr(self._site, "namespace", None)
        if not isinstance(namespace, str) or not namespace:
            raise retirement_error(
                "site_missing", stage="precheck",
                message="执行站点未提供可绑定的身份，未退休")
        return namespace

    async def _state(self, run):
        try:
            state = await self._checkpoint_state(checkpoint_thread_id(run.run_id))
        except HarnessRuntimeError:
            raise
        except Exception:
            raise retirement_error("site_missing", stage="precheck",
                                   message="执行现场不可读，未退休") from None
        if not state:
            raise retirement_error(
                "site_missing", stage="precheck",
                message="执行现场不存在，未删除任何记录")
        return state

    def _verify_archive(self, run, history):
        try:
            return self._archive.verify(
                run_id=run.run_id, thread_id=run.thread_id,
                actor_user_id=run.user_id, expected_prefix=history)
        except HarnessRuntimeError as error:
            reason = (error.error.details or {}).get("reason")
            if reason == "archive_missing":
                raise retirement_error("archive_missing", stage="precheck",
                                       message="原始归档缺失，未删除任何记录") from None
            if reason == "archive_truncated":
                raise retirement_error("archive_truncated", stage="precheck") from None
            if reason == "archive_unavailable":
                raise retirement_error("retirement_store_failed", stage="precheck") from None
            raise retirement_error("archive_invalid", stage="precheck") from None
        except Exception:
            raise retirement_error("archive_invalid", stage="precheck") from None

    def _completion(self, run):
        if run.status is RunStatus.COMPLETED:
            if run.completion_event is None:
                raise retirement_error("completion_proof_missing", stage="precheck")
            try:
                return decode_completion(run.completion_event)
            except HarnessRuntimeError:
                raise retirement_error("completion_receipt_invalid", stage="precheck") from None
        if run.completion_event is not None:
            raise retirement_error("completion_mismatch", stage="precheck")
        return None


class InMemoryRetirementLedger:
    """Test-only ledger; never durable, never a production fallback."""

    def __init__(self):
        self._rows = {}

    def get(self, run_id):
        return self._rows.get(run_id)

    def begin(self, proof):
        current = self._rows.get(proof.payload["run_id"])
        if current is not None:
            if current.binding_digest == proof.binding_digest:
                return current
            raise retirement_error("retirement_conflict", stage="intent")
        record = RetirementRecord(run_id=proof.payload["run_id"],
                                  retirement_id=proof.retirement_id,
                                  proof_digest=proof.digest,
                                  binding_digest=proof.binding_digest,
                                  phase="retiring", proof=dict(proof.payload))
        self._rows[record.run_id] = record
        return record

    def complete(self, *, run_id, retirement_id, proof_digest, counts):
        current = self._rows.get(run_id)
        if current is None or (current.retirement_id, current.proof_digest) != (retirement_id, proof_digest):
            raise retirement_error("retirement_conflict", stage="completing")
        record = RetirementRecord(run_id=run_id, retirement_id=retirement_id,
                                  proof_digest=proof_digest,
                                  binding_digest=current.binding_digest,
                                  phase="retired", proof=current.proof, counts=counts)
        self._rows[run_id] = record
        return record


class InMemoryRetirementSite:
    """Test-only site; enforces one exclusive holder per Run like the OS lock."""

    def __init__(self, counts=None, on_delete=None, namespace="memory:test"):
        self.namespace = namespace
        self._held = set()
        self._markers = {}
        self._counts = dict(counts or {})
        self._on_delete = on_delete

    def guard(self, run_id):
        site = self

        class _Guard:
            async def __aenter__(self):
                if run_id in site._held:
                    raise retirement_error("site_busy", stage="precheck", retryable=True)
                site._held.add(run_id)
                return self

            async def __aexit__(self, *exc):
                site._held.discard(run_id)
                return False

        return _Guard()

    async def state(self, run_id, checkpoint_thread):
        return SiteState(self._counts.get(run_id, SiteCounts()),
                         self._markers.get(run_id))

    async def inspect(self, run_id, checkpoint_thread):
        return (await self.state(run_id, checkpoint_thread)).counts

    async def retire(self, run_id, checkpoint_thread, *, retirement_id, proof_digest):
        if run_id not in self._held:
            raise retirement_error("site_missing", stage="precheck")
        if run_id in self._markers:
            raise retirement_error("retirement_conflict", stage="deleted")
        counts = self._counts.get(run_id, SiteCounts())
        if counts.total == 0:
            raise retirement_error("site_missing", stage="precheck")
        marker = SiteMarker(retirement_id, proof_digest, checkpoint_thread,
                            self.namespace, counts)
        self._markers[run_id] = marker
        self._counts.pop(run_id, None)
        if self._on_delete is not None:
            self._on_delete(run_id)
        return marker

    def rows(self, run_id):
        return self._markers.get(run_id)
