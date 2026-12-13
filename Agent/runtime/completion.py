"""Safe completion intent owned by the Run, independently replayable as an event."""
import json
import logging

from Agent.core.contracts import ErrorCode, RunStatus
from Agent.runtime.errors import HarnessRuntimeError

_LOG = logging.getLogger(__name__)
_FIELDS = frozenset({"operation_id", "business_outcome", "assessment", "resume_kind"})
_RESUME_KINDS = frozenset({"planning_budget", "planning_continue"})


def _invalid():
    return HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
        message="完成记录无法安全读取，原执行成果已保留",
        details={"reason": "completion_receipt_invalid"})


def _payload(value):
    if (not isinstance(value, dict) or not set(value) <= _FIELDS
            or any(item is not None and (not isinstance(item, str) or len(item) > 128) for item in value.values())
            or value.get("resume_kind") is not None
            and value.get("resume_kind") not in _RESUME_KINDS):
        raise _invalid()
    return value


def encode_completion(payload=None):
    # version 2 起携带 resume_kind 恢复契约；解码兼容 version 1（无该字段）。
    return json.dumps({"version": 2, "payload": _payload({} if payload is None else payload)},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def decode_completion(text):
    try:
        if not isinstance(text, str) or len(text) > 2048:
            raise ValueError()
        value = json.loads(text)
        if (not isinstance(value, dict) or set(value) != {"version", "payload"}
                or type(value["version"]) is not int or value["version"] not in (1, 2)):
            raise ValueError()
        return _payload(value["payload"])
    except (ValueError, TypeError, KeyError):
        raise _invalid() from None


def reconcile_completion(projector, run):
    """Never changes Run state, lease, transcript or business artifacts."""
    if run.status is not RunStatus.COMPLETED or run.completion_event is None:
        return
    payload = decode_completion(run.completion_event)
    from .events import project_done_once
    try:
        project_done_once(projector, run_id=run.run_id, thread_id=run.thread_id, payload=payload)
    except Exception as error:
        # Completion was already committed. Preserve it and its repair intent.
        _LOG.error("completion_projection_failed run=%s type=%s", run.run_id, type(error).__name__)
        raise HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
            message="完成事件暂时不可用，请重新连接；已保存成果保留",
            details={"reason": "completion_projection_failed"}) from None
