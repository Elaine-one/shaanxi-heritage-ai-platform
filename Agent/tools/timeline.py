"""同一套定序约束支持独立试算和按版本生成可提交的改时方案。"""
from __future__ import annotations

from hashlib import sha256
import json
import re

from Agent.core.contracts import ErrorCode, HarnessRuntimeError, ToolDescriptor
from Agent.domain.itinerary.timeline import Slot, solve
from Agent.domain.itinerary.working_plan import working_snapshot
from Agent.runtime.tooling.tools import AsyncTool
from Agent.runtime.tooling.tool_names import PREVIEW_TIMELINE, READ_WORKING_DRAFT
from Agent.tools.route_bindings import RouteEvidence


def _invalid(message):
    raise HarnessRuntimeError.from_error(
        code=ErrorCode.VALIDATION_ERROR, message=message,
        details={"kind": "timeline_input"})


def preview_descriptor():
    time = {"type": "string", "pattern": r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"}
    slot = {"type": "object", "additionalProperties": False, "properties": {
        "minutes": {"type": "integer", "minimum": 1, "maximum": 1440},
        "at": {**time, "description": "固定开始"},
        "earliest": {**time, "description": "最早开始"},
        "finish_by": {"type": "string", "description": "最晚结束 HH:MM，可用24:00"},
        "gap_before": {"type": "integer", "minimum": 0, "maximum": 1440,
                       "description": "距上一项结束至少几分钟"},
        "flex": {"type": "boolean", "description": "允许移动原开始时间"},
    }}
    return ToolDescriptor(
        name=PREVIEW_TIMELINE, timeout_seconds=5, idempotent=True, recovery_safe=True,
        finalization=True,
        description=(
            "只读试算单日定序时间线。返回可行排程及各项独立范围，或首个冲突差几分钟。"
            "独立试算每项必填 minutes，首项指定 at 或 earliest。"
            "改稿时先 read_working_draft，再传 day_index，slots 与该天全部活动逐项对应，"
            "{}保持原时刻和时长，改时填 at 或 flex=true，改时长才填 minutes。"
            "优先最少移动项，再最小总位移。未保存，未核验现实条件。"),
        input_schema={"type": "object", "additionalProperties": False, "required": ["slots"],
                      "properties": {"day_index": {"type": "integer", "minimum": 1, "maximum": 366},
                                     "min_gap": {"type": "integer", "minimum": 0, "maximum": 1440,
                                                 "description": "所有相邻项之间的最小间隔分钟数，含固定场次前。与单项 gap_before 取较大值。"},
                                     "slots": {"type": "array", "minItems": 1,
                                               "maxItems": 100, "items": slot}}})


def _minute(value, *, end=False):
    if end and value == "24:00":
        return 1440
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        _invalid("请用 HH:MM 提供同日时刻")
    return int(value[:2]) * 60 + int(value[-2:])


def _slot(row, i, old=None, routes=None):
    fixed = _minute(row["at"]) if "at" in row else None
    preferred = None
    minutes = row.get("minutes")
    if row.get("flex") and (fixed is not None or old is None):
        _invalid(f"第{i}项 flex 只用于松开原稿时刻，不能与 at 并用")
    if old is not None:
        preferred = old.start_minute
        if fixed is None and not row.get("flex"):
            if preferred is None:
                _invalid(f"第{i}项没有原开始时刻，请指定 at 或允许 flex")
            fixed = preferred
        duration = old.schedule.duration_minutes if old.schedule else old.duration_minutes
        if old.route_record_id:
            estimate = routes.durations.get(old.route_record_id)
            if not estimate or duration not in (None, estimate):
                _invalid(f"第{i}项缺少一致且有效的路线耗时，需先核实交通")
            duration = estimate
        minutes = duration if minutes is None else minutes
        if old.kind == "transport" and minutes != duration:
            _invalid(f"第{i}项交通时长须按实际证据另行修改")
        if old.schedule:
            if fixed is not None and fixed != preferred:
                _invalid(f"第{i}项为固定班次，不可改时")
            fixed = preferred
    if not minutes:
        _invalid(f"第{i}项缺少正时长，请明确 minutes，不推测未知时长")
    return Slot(minutes=int(minutes), fixed=fixed, preferred=preferred,
                earliest=_minute(row.get("earliest", "00:00")),
                finish_by=_minute(row.get("finish_by", "24:00"), end=True),
                gap_before=int(row.get("gap_before", 0)))


def _proposal_id(run_id, proposal):
    raw = json.dumps([run_id, proposal], sort_keys=True, separators=(",", ":"))
    return sha256(raw.encode()).hexdigest()[:16]


def build_preview_tool(resolver):
    async def preview(slots, day_index=None, min_gap=0, *, actor_user_id=None, thread_id=None,
                      run_id=None, execution_context=None):
        if slots[0].get("gap_before"):
            _invalid("第一项没有前序活动，请用 earliest 指定下限")
        if min_gap:
            slots = [slots[0], *[dict(r, gap_before=max(min_gap, r.get("gap_before", 0)))
                                 for r in slots[1:]]]
        if day_index is None:
            if not (slots[0].get("at") or slots[0].get("earliest")):
                _invalid("独立试算请给出首项 at 或 earliest")
            return {"saved": False, **solve([_slot(r, i) for i, r in enumerate(slots, 1)])}

        context = execution_context or {}
        basis = (context.get("_working_receipts") or {}).get("read") or {}
        allowed = context.get("_allowed_tool_names")
        if (not actor_user_id or not thread_id or not run_id or not basis.get("revision_id")
                or (allowed is not None and READ_WORKING_DRAFT not in allowed)):
            _invalid("试排已有行程需本轮先获准并成功调用 read_working_draft")
        store = resolver().persistence
        draft, _, revision, plan = working_snapshot(
            store.planning_store, store.plan_store, thread_id, actor_user_id)
        if (not revision or revision.revision_id != basis["revision_id"]
                or draft.version != basis.get("requirements_version")
                or plan.requirements_version != draft.version):
            _invalid("行程或需求已变化，请重新读稿后试算")
        day = next((d for d in plan.days if d.day_index == day_index), None)
        if not day or len(day.items) != len(slots):
            _invalid("slots 需按原顺序覆盖指定日全部活动，保留项也要填 {}")
        routes = RouteEvidence(store, draft, actor_user_id).bound_routes([day])
        if routes.issues:
            _invalid("绑定的路线与行程不匹配或不可用，请先核实交通")
        constraints = [_slot(r, i, item, routes) for i, (r, item) in
                       enumerate(zip(slots, day.items, strict=True), 1)]
        result = {"saved": False, **solve(constraints)}
        if not result["feasible"]:
            return result
        changes = []
        for old, spec, row in zip(day.items, constraints, result["timeline"], strict=True):
            fields = {}
            if old.start_time != row["start"]:
                if old.time_note:
                    _invalid(f"第{row['item']}项有时间说明，请用 update_activity 一并核对修改")
                fields["start_time"] = row["start"]
            if old.route_record_id:
                row["basis"] = "路线估算，非实时核验"
            if old.schedule:
                row["basis"] = old.schedule.basis
            if old.kind != "transport" and old.duration_minutes != spec.minutes:
                fields["duration_minutes"] = spec.minutes
            if fields:
                changes.append({"item": row["item"], **fields})
        if changes:
            proposal = {"revision_id": revision.revision_id, "requirements_version": draft.version,
                        "day_index": int(day_index), "changes": changes}
            if routes.durations:
                proposal["route_minutes"] = routes.durations
            result.update(proposal=proposal, proposal_id=_proposal_id(run_id, proposal))
        return result
    return AsyncTool(preview_descriptor(), preview)


def resolve_proposal(receipts, run_id, proposal_id):
    proposal = (receipts or {}).get("timing_proposals", {}).get(proposal_id)
    if not proposal or _proposal_id(run_id, proposal) != proposal_id:
        _invalid("未找到本轮有效试算，请先 preview_timeline 并使用返回的 proposal_id")
    return proposal
