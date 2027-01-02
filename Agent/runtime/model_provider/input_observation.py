"""主模型组装边界的有界摘要。只输出枚举、计数和目录标识，不缓存请求。"""
from collections.abc import Mapping
from hashlib import sha256

from Agent.core.contracts import ContextSource
from Agent.runtime.models.model_accounting import AttemptAccounting

_KINDS = {"loaded_skills", "run_summary", "system_core", "dynamic_reminder"}
_ROLES = {"system", "assistant", "user", "tool"}
_HISTORY = {"tool_exchange", "assistant", "system_note", "interaction"}
_LIMIT = 48


class ObservedAttempts(AttemptAccounting):
    """仅记录本次已成功预留的键，原会计负责全部限额和异常处理。"""

    def __init__(self, budget, input_estimate):
        super().__init__(budget, input_estimate)
        self.observed_ids = []
        self.truncated = False

    def reserve(self):
        super().reserve()
        if len(self.observed_ids) < 32:
            self.observed_ids.append(self.call_id)
        else:
            self.truncated = True


def _choice(value, allowed):
    return value if type(value) is str and value in allowed else "other"


def _section(section):
    origin = section.get("provenance") or {}
    kind = origin.get("kind") or origin.get("prompt_kind")
    source = ContextSource(section["source"]).value
    return [source, _choice(kind, _KINDS), len(section["text"])]


def _history(entry):
    if not isinstance(entry, Mapping):
        return ["other", 0, 0, 0]
    results = entry.get("results") or ()
    pointers = projections = 0
    for result in results[:_LIMIT]:
        body = result.get("content")
        if isinstance(body, Mapping):
            pointers += body.get("asset_in_context_manifest") is True
            projections += "projection" in body
    return [_choice(entry.get("kind"), _HISTORY), len(results), pointers, projections]


def _tool(spec):
    # 仅对受控目录名计算标识，不散列用户文本或 schema 中的值。
    return [sha256(spec.name.encode()).hexdigest()[:16], len(spec.description),
            len(spec.input_schema.get("properties") or {})]


def emit_input_observation(request, call, accounting, *, streaming, fallback):
    """结算后按物理预留顺序关联。失败不得写出原始异常或干扰主链。"""
    try:
        sections = request.context.sections if request.context is not None else ()
        history = request.model_history or ()
        raw = request.raw_history_length
        ids = accounting.observed_ids
        if not ids:
            return
        request.context_event_sink({
            "scope": "model_input", "version": 1, "boundary": "prepared",
            "route": "fallback" if fallback else "primary", "streaming": streaming,
            "task_active": request.task_key is not None,
            "call_ids": ids, "input_estimate": accounting.input_estimate,
            "raw_entries": raw if type(raw) is int and raw >= 0 else None,
            "history_mode": "legacy" if request.model_history is None else "projected",
            "discovered_count": len(request.discovered_tool_names),
            "counts": [len(sections), len(history), len(call.messages), len(call.tools)],
            "sections": [_section(x) for x in sections[:_LIMIT]],
            "history": [_history(x) for x in history[:_LIMIT]],
            "messages": [[_choice(x.role, _ROLES), len(x.content), len(x.tool_calls)]
                         for x in call.messages[:_LIMIT]],
            "tools": [_tool(x) for x in call.tools[:_LIMIT]],
            "truncated": any(len(x) > _LIMIT for x in (sections, history, call.messages, call.tools))
                         or any(isinstance(e, Mapping) and len(e.get("results") or ()) > _LIMIT
                                for e in history[:_LIMIT])
                         or accounting.truncated,
        })
    except Exception:
        # 丢失可由 model_usage.reserved 与 call_ids 的差集检测。不能回写用量。
        return
