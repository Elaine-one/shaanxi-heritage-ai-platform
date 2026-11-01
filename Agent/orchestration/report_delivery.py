"""C71 domain delivery commands. The main Agent supplies expression, never a private loop."""
from datetime import date
import hashlib
import json
import logging
from uuid import uuid4

from Agent.core.contracts import ErrorCode, EventType, RunStatus, ArtifactStatus, utc_now
from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.itinerary.return_facts import derive_return_fact
from Agent.domain.itinerary.working_plan import delivery_status, working_snapshot
from Agent.orchestration.place_scope import build_place_scope
from Agent.domain.plan_artifacts.report_document import (
    ReportContentConflict, ReportNotes, audit_claims, audit_requirement_bindings,
    audit_update_preservation, build_report_document,
    quote_field as _quote_field, quote_window as _window,
    unwrapped_result as _unwrapped_result)
from Agent.domain.plan_artifacts.report_operation import (
    ReportGoal, public_operation, MAX_REVIEW_CONFLICTS, review_repair_feedback,
    classify_review_outcome, latest_review_diagnosis,
)
from Agent.infrastructure.rendering.activity_report_renderer import TEMPLATE_VERSION, render_activity_report
from Agent.runtime import HarnessRuntimeError
from Agent.runtime.events import RuntimeEventProjector
from Agent.core.contracts.immutable import compact_json, unfreeze_json

_LOG = logging.getLogger(__name__)

_ASSESSMENT_SEVERITY = {"complete": 0, "partial": 1, "needs_decision": 2}
# 审阅输入另有 UTF-8 字节硬界；不与 provider 的 token 预估混为一谈。
# 16k 在一次真实 7 天/7 活动行程上会丢掉整天事实；24k 仍是有界投影，
# 且保留在收尾预留内（见 report_task_policy 的推导注释）。
_REVIEW_INPUT_BYTE_BUDGET = 24000


def _error(code, message, *, details=None):
    return HarnessRuntimeError.from_error(code=code, message=message, details=details)


def public_review(metadata):
    """Bounded projection of the review that supported an Artifact."""
    review = (metadata or {}).get("review") or {}
    return {key: review.get(key) for key in (
        "review_id", "status", "coverage", "coverage_details", "coverage_compacted", "gaps",
        "unsupported_core", "core_supported", "reviewed_source_revision_id",
        "reviewed_expression_sha256", "baseline_artifact_id", "baseline_diff",
        "conflicts_blocked", "reviewed_at", "reason", "return", "evidence", "update")
        if key in review}


_PREVIOUS_REPORT_BYTE_BUDGET = 12000


def previous_report_projection(artifact_id, metadata, notes):
    """上一版被审阅的表达（有界）；更新时模型据此保留未变内容。

    只投影已保存、已审阅的同一个 owner 的事实，不重新解读旧 HTML，也不
    伪造缺失内容：没有存过表达时 ``available=false``。
    """
    if notes is None:
        return {"artifact_id": artifact_id, "available": False,
                "reason": "previous_expression_missing"}
    payload = {"artifact_id": artifact_id, "available": True,
               "report_version": (metadata or {}).get("report_version"),
               "expression": notes.model_dump(mode="json")}
    expression = payload["expression"]
    truncated = False

    def size():
        return len(compact_json(payload).encode("utf-8"))

    if size() > _PREVIOUS_REPORT_BYTE_BUDGET:
        overview = expression.get("overview") or ""
        truncated |= len(overview) > 300
        expression["overview"] = overview[:300]
        for note in expression.get("activity_notes") or ():
            insight, tips = note.get("insight") or "", note.get("tips") or ""
            truncated |= len(insight) > 400 or len(tips) > 200
            note["insight"], note["tips"] = insight[:400], tips[:200]
        for claim in expression.get("core_evidence") or ():
            text = claim.get("claim") or ""
            truncated |= len(text) > 80
            claim["claim"] = text[:80]
    if size() > _PREVIOUS_REPORT_BYTE_BUDGET:
        truncated |= bool(expression.get("checklist"))
        expression["checklist"] = []
    dropped = []
    while size() > _PREVIOUS_REPORT_BYTE_BUDGET and expression.get("core_evidence"):
        dropped.append(expression["core_evidence"].pop().get("activity_id"))
        truncated = True
    while size() > _PREVIOUS_REPORT_BYTE_BUDGET and expression.get("activity_notes"):
        dropped.append(expression["activity_notes"].pop().get("activity_id"))
        truncated = True
    if size() > _PREVIOUS_REPORT_BYTE_BUDGET:
        # 宁可如实说“拿不到完整上一版”，也不给一份会让保留规则误判的残稿。
        return {"artifact_id": artifact_id, "available": False,
                "reason": "previous_expression_too_large"}
    payload["truncated"] = truncated
    if dropped:
        payload["dropped_activity_ids"] = sorted({key for key in dropped if key})[:20]
    return payload


def _expression_sha256(notes):
    return hashlib.sha256(json.dumps(notes.model_dump(mode="json"), ensure_ascii=False,
        sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _performance_supported(audit, activity_ids):
    for check in (audit or {}).get("checks", ()):
        if (check.get("basis") == "performance" and check.get("status") == "matched"
                and check.get("activity_id") in activity_ids and check.get("performance_ok")):
            return True
    return False


def _return_details(fact):
    return {"return_status": fact.status,
            "return_day": fact.day_index,
            "return_activity_id": fact.activity_id,
            "return_target": fact.target,
            "departure_city": fact.departure_city,
            "departure_province": fact.departure_province,
            "return_basis": fact.basis,
            "return_segments": list(fact.segments),
            "ambiguous_days": list(fact.ambiguous_days),
            "unverified_days": list(fact.unverified_days),
            "open_since": fact.open_since}


def verify_goal_against_plan(plan, goal, *, return_fact=None):
    """Deterministic check for a frozen day-bound return requirement.

    The same :class:`ReturnFact` drives the date, the activity to move, the
    report expression and the review input. Ambiguous place membership is an
    actionable verification error, not a guessed same-city/away verdict.
    """
    fact = return_fact if return_fact is not None else derive_return_fact(plan)
    for requirement in goal.core_requirements:
        if requirement.kind != "return" or requirement.day_index is None:
            continue
        required = requirement.day_index
        if fact.status == "known" and fact.day_index == required:
            continue
        if fact.status == "not_required":
            message = f"核心要求是第 {required} 天返回，但工作稿尚未记录出发地，无法核对返程"
            next_step = ("先在工作稿写明确出发地（departure），并核实地点的城市归属；"
                         "再用当前 expected_revision_id 与 supersedes_operation_id 重绑定来源。")
        elif fact.status == "ambiguous":
            places = "、".join(sorted({str(row.get("place") or "未知地点")
                                      for row in (fact.ambiguous_days or fact.unverified_days)}))[:200]
            message = (f"核心要求是第 {required} 天返回，但返程地点归属无法确认"
                       f"（{places or '部分地点'}）")
            next_step = (f"先用 lookup_travel_location 核实 {places or '相关地点'} 的城市归属；"
                         "不要按名称猜同城或跨城。核实后用 edit_working_draft 调整返程交通，"
                         "再用当前 expected_revision_id 与 supersedes_operation_id 重绑定来源。")
        elif fact.status == "unclosed":
            detail = (f"工作稿最后一次返程在第 {fact.day_index} 天，但第 {fact.open_since} 天起"
                      "再次离城且尚未返回" if fact.day_index is not None
                      else f"工作稿尚未安排明确返程（自第 {fact.open_since} 天起在外地）")
            message = f"核心要求是第 {required} 天返回，{detail}"
            next_step = (f"用 add 在第 {required} 天新增返回出发地的交通活动，并让该天结束在"
                         "出发城市；不要移动更早旅程段的返程。修改后用当前 expected_revision_id "
                         "与 supersedes_operation_id 重绑定来源再提交。")
        elif fact.status == "absent":
            message = f"核心要求是第 {required} 天返回，但工作稿尚未安排明确返程"
            next_step = (f"用 add 在第 {required} 天新增 origin=外地、destination=出发地的交通活动；"
                         "修改后用当前 expected_revision_id 与 supersedes_operation_id 重绑定来源。")
        else:  # known mismatch
            message = f"核心要求是第 {required} 天返回，工作稿最终在第 {fact.day_index} 天返回"
            if fact.activity_id:
                next_step = (f"用 move 把 activity_id={fact.activity_id} 的返程交通移到第 "
                             f"{required} 天（或把第 {fact.day_index} 天改为外地住宿、第 "
                             f"{required} 天再返程）；保持 origin/destination 与前后落点一致；"
                             "修改后用当前 expected_revision_id 与 supersedes_operation_id "
                             "重新绑定报告来源再提交。不要整日替换。")
            else:
                next_step = (f"用 add 在第 {required} 天新增 origin=外地、destination=出发地的"
                             "交通活动；修改后用当前 expected_revision_id 与 "
                             "supersedes_operation_id 重新绑定报告来源再提交。")
        error = ReportContentConflict(message, field="activity_facts.return_day",
            activity_id=(fact.activity_id if fact.status == "known" else None),
            next_step=next_step)
        error.details.update(required_day=required, **_return_details(fact))
        raise error


def assess_delivery(plan, goal, notes, observations, *, return_fact=None, claim_audit=None,
                    baseline=None):
    # Presence of a saved file or confident prose never participates here.
    fact = return_fact if return_fact is not None else derive_return_fact(plan)
    verify_goal_against_plan(plan, goal, return_fact=fact)
    audit = claim_audit if claim_audit is not None else audit_claims(
        plan, notes, observations, core_count=len(goal.core_requirements),
        return_fact=fact)
    if plan.requested_days and set(range(1, plan.requested_days + 1)) - {day.day_index for day in plan.days}:
        return "partial"
    items = {item.activity_id: item for day in plan.days for item in day.items}
    bindings = {binding.core_index: binding for binding in notes.requirement_bindings}
    if set(bindings) - set(range(len(goal.core_requirements))):
        raise ReportContentConflict("核心要求绑定超出原目标", field="requirement_bindings.core_index",
            next_step="按当前 TaskContract 冻结目标的索引重建绑定，不新增或改写核心要求。")
    binding_audit = audit_requirement_bindings(plan, notes, baseline, claim_audit=audit)
    invalid = {row["core_index"] for row in binding_audit["errors"]}
    for index, requirement in enumerate(goal.core_requirements):
        binding = bindings.get(index)
        if binding is None or index in invalid:
            # 没有绑定或绑定与证据不同源：不满足，但 compose 已在文档层拒绝无效绑定。
            return "needs_decision"
        current_ids = binding.current_activity_ids()
        if requirement.kind == "return" and fact.status != "known":
            return "needs_decision"
        if requirement.kind == "include_heritage":
            if not any(items[key].kind == "heritage" for key in current_ids if key in items):
                return "needs_decision"
        if goal.purpose == "executable" and requirement.kind == "performance":
            if not _performance_supported(audit, current_ids):
                return "partial"
        if goal.purpose == "executable" and requirement.kind == "other":
            return "needs_decision"
    if plan.round_trip_required and fact.status != "known":
        return "partial"
    return "complete"


_DIFF_ROW_LIMIT = 40
_DIFF_FIELD_LIMIT = 160
_DIFF_FIELDS = ("day_index", "date", "kind", "title", "start_time", "duration_minutes",
                "place", "origin", "destination", "mode", "heritage_id")


def _activity_diff_fact(item, day):
    return {"activity_id": item.activity_id, "day_index": day.day_index,
            "date": day.plan_date, "kind": item.kind, "title": item.title[:_DIFF_FIELD_LIMIT],
            "start_time": item.start_time, "duration_minutes": item.duration_minutes,
            "place": item.place.name if item.place else None,
            "origin": item.origin.name if item.origin else None,
            "destination": item.destination.name if item.destination else None,
            "mode": item.mode, "heritage_id": item.heritage_id}


def derive_plan_diff(baseline_plan, current_plan):
    """Structured baseline/current difference; identities are activity ids.

    The old report prose is never read here: only the baseline revision's
    structured activities are compared, so a legitimate deletion is visible
    instead of being judged "never existed".
    """
    def index(plan):
        return {item.activity_id: (day, _activity_diff_fact(item, day))
                for day in plan.days for item in day.items}

    before, after = index(baseline_plan), index(current_plan)
    removed = [fact for key, (_, fact) in before.items() if key not in after]
    added = [fact for key, (_, fact) in after.items() if key not in before]
    changed = []
    for key in sorted(before.keys() & after.keys()):
        old, new = before[key][1], after[key][1]
        for field in _DIFF_FIELDS:
            if old.get(field) != new.get(field):
                changed.append({"activity_id": key, "day_index": new["day_index"],
                                "field": field,
                                "before": old.get(field), "after": new.get(field)})
    days = []
    old_days = {day.day_index: day for day in baseline_plan.days}
    new_days = {day.day_index: day for day in current_plan.days}
    for index_ in sorted(set(old_days) | set(new_days)):
        old, new = old_days.get(index_), new_days.get(index_)
        if old is None or new is None:
            days.append({"day_index": index_, "change": "added" if old is None else "removed"})
            continue
        if (old.plan_date or None) != (new.plan_date or None):
            days.append({"day_index": index_, "field": "date",
                         "before": old.plan_date, "after": new.plan_date})
        if (old.theme or None) != (new.theme or None):
            days.append({"day_index": index_, "field": "theme",
                         "before": (old.theme or "")[:120], "after": (new.theme or "")[:120]})
    counts = {"removed": len(removed), "added": len(added),
              "changed": len(changed), "days": len(days)}
    truncated = any(len(rows) > _DIFF_ROW_LIMIT for rows in (removed, added, changed, days))
    return {"diff": {"removed": removed[:_DIFF_ROW_LIMIT], "added": added[:_DIFF_ROW_LIMIT],
                     "changed": changed[:_DIFF_ROW_LIMIT], "days": days[:_DIFF_ROW_LIMIT]},
            "counts": counts, "diff_truncated": truncated}


def _project_observation(row, quote, cited_by, proofs=()):
    """Per-tool evidence projection; never assumes every result is webpage text.

    ``proofs`` 是引用该记录的证明通道：``record`` 表示结构化事实已由服务端
    核验（天气窗口/非遗身份），这类记录没有 quote 也**不算**证据缺口。
    """
    structured = "record" in set(proofs or ())
    base = {"record_id": None, "tool_name": row.get("tool_name"),
            "queried_at": row.get("queried_at"), "query": row.get("query"),
            "cited_by": cited_by, "quote": quote, "quote_matched": False,
            "proof": "record" if structured else "quote",
            "kind": "generic", "excerpt": ""}
    payload = _unwrapped_result(row)
    if isinstance(payload, dict) and isinstance(payload.get("windows"), list):
        windows = [window for window in payload["windows"] if isinstance(window, dict)]
        base.update(kind="weather",
                    windows=[{key: window.get(key) for key in
                              ("date_start", "date_end", "summary", "information_status")}
                             for window in windows[:7]],
                    location=payload.get("location"))
        if structured:
            base["quote_matched"] = True  # 服务端核验即证明，无需 quote
            base["excerpt"] = "；".join(
                f"{window.get('date_start')}~{window.get('date_end')} "
                f"{window.get('summary') or '（不可用）'}"
                f"（{window.get('information_status')}）" for window in windows[:3])
        elif quote:
            text = compact_json(payload)
            base["quote_matched"] = quote in text
            base["note"] = ("引用原文未出现在天气记录中" if not base["quote_matched"] else "")
        return base
    if isinstance(payload, dict) and isinstance(payload.get("items"), list):
        items = [item for item in payload["items"] if isinstance(item, dict)]
        identities = [{key: item[key] for key in
                       ("heritage_id", "name", "category", "region") if item.get(key)}
                      for item in items[:8]]
        if not items:
            base.update(kind="empty_result", items=[],
                        note="查询返回 0 条项目（空结果，不等于引用未命中）")
            return base
        matched, field = None, None
        for item in items:
            field = _quote_field(item, quote)
            if field:
                body = item[field]
                matched = {"heritage_id": item.get("heritage_id"), "name": item.get("name"),
                           "field": field, "excerpt": _window(body, quote)}
                break
        if structured and not matched:
            base.update(kind="heritage_items", items=identities, matched_item=None,
                        quote_matched=True,
                        excerpt="〔资料库身份字段〕" + " | ".join(
                            " · ".join(f"{key}={item[key]}" for key in
                                       ("name", "level", "batch", "category", "region")
                                       if item.get(key))
                            for item in items[:3]))
            return base
        base.update(kind="heritage_items", items=identities, matched_item=matched,
                    quote_matched=bool(matched))
        if matched:
            base["excerpt"] = f"〔资料库〕{matched['excerpt']}"
        else:
            base["note"] = ("引用原文未出现在该查询返回的项目字段中" if quote
                            else "该证据未提供引用原文")
        return base
    if isinstance(payload, dict) and isinstance(payload.get("text"), str):
        text = payload["text"]
        base.update(kind="text", text_characters=len(text), url=payload.get("url"))
        if structured:
            base.update(quote_matched=True,
                        excerpt=f"〔外部资料〕{text[:400]}")
            return base
        if quote and quote in text:
            base.update(quote_matched=True, excerpt=f"〔外部资料〕{_window(text, quote)}")
        else:
            base["excerpt"] = f"〔外部资料〕{text[:600]}"
            base["note"] = ("引用原文未出现在该网页文本中" if quote
                            else "该证据未提供引用原文")
        return base
    if isinstance(payload, dict) and any(key in payload for key in
            ("distance_km", "duration_minutes", "information_status")):
        # 路线记录的两端在 `endpoints` 下（lookup_travel_route 的输出契约）；
        # 顶层只有距离/时长/状态。这里显式取 endpoints，并兼容早期把两端
        # 写在顶层的记录——否则审阅投影的 route 证据永远缺起终点。
        route = {key: payload.get(key) for key in
                 ("distance_km", "duration_minutes", "information_status")
                 if key in payload}
        endpoints = payload.get("endpoints")
        if isinstance(endpoints, dict):
            for key in ("origin", "destination"):
                if key in endpoints:
                    route[key] = endpoints[key]
        else:
            for key in ("origin", "destination"):
                if key in payload:
                    route[key] = payload[key]
        base.update(kind="route", route=route,
                    quote_matched=bool(quote and quote in compact_json(payload)))
        return base
    serialized = compact_json(payload)
    base.update(kind="generic", excerpt="",
                note=("引用原文未出现在该记录结果中" if quote else "该证据未提供引用原文"))
    if quote and quote in serialized:
        position = serialized.find(quote)
        base.update(quote_matched=True,
                    excerpt="〔资料〕" + serialized[max(0, position - 200):position + len(quote) + 200])
    return base


def _evidence_summary(cited):
    return {"observations": len(cited),
            "quote_matched": sum(1 for item in cited if item.get("quote_matched")),
            "quote_unmatched": [item["record_id"] for item in cited
                                if item.get("quote") and not item.get("quote_matched")
                                and item.get("kind") != "empty_result"],
            "quote_missing": [item["record_id"] for item in cited
                              if not item.get("quote")
                              and item.get("proof") != "record"
                              and item.get("kind") != "empty_result"],
            "empty_results": [item["record_id"] for item in cited
                              if item.get("kind") == "empty_result"]}


def _requirement_checks(plan, goal, notes, fact, audit, baseline=None):
    """每条核心要求的证明来源：绑定对象 + 结构化事实 vs 原文 vs 未证明。

    绑定对象域与 ``build_report_document`` 用同一个 ``audit_requirement_bindings``：
    删除类要求指向上一版对象（``change=removed``），不再借用存续活动。
    """
    items = {item.activity_id: (day, item) for day in plan.days for item in day.items}
    bindings = {binding.core_index: binding for binding in notes.requirement_bindings}
    binding_audit = audit_requirement_bindings(plan, notes, baseline, claim_audit=audit)
    binding_rows = {row["core_index"]: row for row in binding_audit["checks"]}
    checks = []
    for index, requirement in enumerate(goal.core_requirements):
        binding = bindings.get(index)
        row = {"core_index": index, "kind": requirement.kind,
               "statement": requirement.statement, "day_index": requirement.day_index,
               "binding": _binding_projection(binding, binding_rows.get(index)),
               "binding_activity_ids": (list(binding.current_activity_ids()[:8])
                                        if binding is not None else []),
               "proof": "structured", "server_check": {"status": "not_applicable", "detail": ""},
               "evidence_claim_indexes": (binding_rows.get(index) or {}).get(
                   "evidence_claim_indexes", [])}
        current_ids = binding.current_activity_ids() if binding is not None else ()
        binding_row = binding_rows.get(index) or {}
        if binding is not None and binding_row.get("status") not in {None, "ok"}:
            row["server_check"] = {"status": "needs_decision",
                                   "detail": f"绑定不成立：{binding_row.get('reason')}",
                                   "binding_status": binding_row.get("status")}
        elif requirement.kind in {"return", "date", "schedule", "transport", "include_heritage"}:
            if requirement.kind == "return":
                row["server_check"] = {
                    "status": ("satisfied" if fact.status == "known"
                               and (requirement.day_index is None
                                    or fact.day_index == requirement.day_index)
                               else "needs_decision"),
                    "detail": f"return_fact.status={fact.status}, day={fact.day_index}, "
                              f"basis={fact.basis}"}
            elif requirement.kind == "date":
                present = (requirement.day_index is None
                           or requirement.day_index in {day.day_index for day in plan.days})
                row["server_check"] = {"status": "satisfied" if present else "needs_decision",
                                       "detail": "结构化日序事实"}
            elif requirement.kind == "include_heritage":
                satisfied = bool(current_ids) and any(
                    items.get(key, (None, None))[1] is not None
                    and items[key][1].kind == "heritage" for key in current_ids)
                row["server_check"] = {"status": "satisfied" if satisfied else "needs_decision",
                                       "detail": "结构化活动身份"}
            else:
                row["server_check"] = {
                    "status": "satisfied" if (current_ids or binding_row.get("status") == "ok")
                    else "needs_decision",
                    "detail": ("结构化日序/交通事实" if current_ids
                               else "版本变更已由基线差异核对")}
        elif requirement.kind == "performance":
            row["proof"] = "quote"
            matched = [check["claim_index"] for check in audit.get("checks", ())
                       if check.get("basis") == "performance"
                       and check.get("status") == "matched"
                       and check.get("activity_id") in current_ids]
            row["evidence_claim_indexes"] = matched[:8]
            row["server_check"] = {"status": "satisfied" if matched else "needs_decision",
                                   "detail": "演出日期/名称/时刻须由原文同时支持"}
        else:
            row["proof"] = "mixed"
            row["server_check"] = {
                "status": "satisfied" if (current_ids or binding_row.get("status") == "ok")
                else "needs_decision",
                "detail": ("仅证明有绑定活动；语义由审阅判断" if current_ids
                           else "版本变更已由基线差异核对；语义由审阅判断")}
        checks.append(row)
    return checks


def _binding_projection(binding, row):
    """绑定对象域的公开投影：成品诊断、审阅材料与模型反馈共用这一份。"""
    if binding is None:
        return None
    row = row or {}
    return {"core_index": binding.core_index, "change": binding.change,
            "baseline_activity_id": binding.baseline_activity_id or None,
            "related_activity_id": binding.related_activity_id or None,
            "declared_activity_ids": list(binding.activity_ids),
            "current_activity_ids": list(binding.current_activity_ids()),
            "status": row.get("status"), "verified": list(row.get("verified") or ()),
            "evidence_claim_indexes": list(row.get("evidence_claim_indexes") or ())}


def expression_change(baseline_notes, notes, preservation):
    """上一版表达与当前表达的差异摘要（只作审阅材料，不改写正文）。"""
    if baseline_notes is None:
        return None
    before = {note.activity_id: note for note in baseline_notes.activity_notes}
    after = {note.activity_id: note for note in notes.activity_notes}
    retired = {}
    for row in (preservation or {}).get("retired") or ():
        retired.setdefault(row["activity_id"], []).append(
            {"field": row.get("field"), "reason": (row.get("reason") or "")[:160]})
    rows = []
    for activity_id in sorted(set(before) | set(after)):
        old, new = before.get(activity_id), after.get(activity_id)
        row = {"activity_id": activity_id,
               "before_insight": (old.insight[:120] if old else ""),
               "after_insight": (new.insight[:120] if new else ""),
               "before_tips": (old.tips[:60] if old else ""),
               "after_tips": (new.tips[:60] if new else "")}
        if old is None:
            row["status"] = "added"
        elif new is None:
            row["status"] = "dropped"
        elif (old.insight, old.tips) == (new.insight, new.tips):
            row["status"] = "kept"
        else:
            row["status"] = "rewritten"
        if activity_id in retired:
            row["retired"] = retired[activity_id]
        if row["status"] != "kept" or activity_id in retired:
            rows.append(row)
    return {"notes": rows[:12],
            "preserved_notes": len((preservation or {}).get("preserved") or ()),
            "preserved_evidence": list((preservation or {}).get("preserved_evidence") or ())[:20],
            "preservation": (preservation or {}).get("preservation")}


def build_review_input(plan, goal, notes, observations, snapshot, user_request_text,
                       baseline=None, *, return_fact=None, claim_audit=None,
                       preservation=None, baseline_notes=None):
    """C71 §7 审阅输入的确定性投影：请求、需求、目标、活动、表达、证据、基线。

    只做截取与标注，不做结论——实体/日期/引用的确定性校验仍在服务端，
    审阅补充的是它们覆盖不到的语义一致性判断。总量受 UTF-8 字节预算约束。
    """
    fact = return_fact if return_fact is not None else plan.return_fact()
    audit = claim_audit if claim_audit is not None else audit_claims(
        plan, notes, observations, baseline=baseline,
        core_count=len(goal.core_requirements), return_fact=fact)
    facts = []
    for day in plan.days:
        items = [{"activity_id": item.activity_id, "kind": item.kind, "title": item.title,
                  "start_time": item.start_time, "duration_minutes": item.duration_minutes,
                  "place": item.place.name if item.place else None,
                  "origin": item.origin.name if item.origin else None,
                  "destination": item.destination.name if item.destination else None,
                  "mode": item.mode, "route_record_id": item.route_record_id,
                  "observation_ids": list(item.observation_ids)}
                 for item in day.items]
        facts.append({"day_index": day.day_index, "date": day.plan_date, "items": items})
    expression = {"title": notes.title, "overview": notes.overview,
                  "activity_notes": [{"activity_id": note.activity_id,
                                      "insight": note.insight, "tips": note.tips}
                                     for note in notes.activity_notes],
                  "checklist": [{"action": item.action, "channel": item.channel,
                                 "days_before": item.days_before} for item in notes.checklist]}
    # 引用通道：quote=自由文本逐字；record=结构化事实（服务端核验，无 quote）。
    quotes = {claim.record_id: claim.quote for claim in notes.core_evidence
              if claim.record_id}
    channels = {}
    for claim in notes.core_evidence:
        if not claim.record_id:
            continue
        channels.setdefault(claim.record_id, set()).add(claim.proof)
    activity_refs, claim_refs = {}, {}
    for day in plan.days:
        for item in day.items:
            for key in item.observation_ids:
                activity_refs.setdefault(key, []).append(item.activity_id)
    for claim in notes.core_evidence:
        if claim.record_id:
            claim_refs.setdefault(claim.record_id, []).append(claim.core_index)
    cited = []
    for key in sorted(observations, key=lambda value: (
            0 if claim_refs.get(value) else 1, 0 if activity_refs.get(value) else 1, value)):
        row = _project_observation(observations[key], quotes.get(key), {
            "activities": activity_refs.get(key, [])[:5],
            "core_requirements": claim_refs.get(key, [])[:5]},
            proofs=channels.get(key, set()))
        row["record_id"] = key
        cited.append(row)
    coverage = {"complete": True, "truncated": [], "compacted": [], "dropped": {}}
    if baseline is not None and not baseline.get("available"):
        coverage["complete"] = False
        coverage["truncated"].append("baseline_unavailable")
    if not (user_request_text or "").strip():
        coverage["complete"] = False
        coverage["truncated"].append("user_request_missing")
    elif len(user_request_text) > 2000:
        coverage["complete"] = False
        coverage["truncated"].append("user_request")
    if (fact.status == "known" and fact.basis != "verified_city"
            and (plan.round_trip_required
                 or any(requirement.kind == "return" for requirement in goal.core_requirements))):
        coverage["complete"] = False
        coverage["truncated"].append("return_place_unverified")
    evidence_summary = _evidence_summary(cited)
    evidence_summary["claims"] = dict(audit.get("summary") or {})
    review_input = {"user_request": {"source_message_id": goal.source_message_id,
                                     "text": (user_request_text or "")[:2000]},
                    "requirements_snapshot": snapshot or {},
                    "goal": {"purpose": goal.purpose,
                             "core_requirements": [requirement.model_dump(mode="json", exclude_none=True) for requirement in goal.core_requirements]},
                    "activity_facts": {"departure": plan.departure.name if plan.departure else None,
                                       "departure_date": plan.departure_date,
                                       "requested_days": plan.requested_days,
                                       "round_trip_required": plan.round_trip_required,
                                       "return_fact": fact.to_payload(),
                                       "days": facts},
                    "requirement_checks": _requirement_checks(plan, goal, notes, fact, audit,
                                                              baseline=baseline),
                    "evidence_policy": {
                        "structured_proof": ["return", "date", "schedule", "transport",
                                             "include_heritage"],
                        # 2026-11-01 v3：身份/天气走 record（服务端按记录字段核验），
                        # 不再要求模型逐字复述；自由文本仍要求 quote。
                        "record_proof": ["heritage_identity", "weather"],
                        "quote_proof": ["knowledge", "performance", "opening",
                                        "ticket_price", "external_fact"],
                        "baseline_proves_change": True,
                        # 封闭表：主张类型决定允许的证明来源。
                        "claim_proof_matrix": {
                            "activity_fact": ["plan_date", "plan_time", "plan_schedule",
                                              "plan_transport", "plan_return"],
                            "baseline": ["activity_change"],
                            "record": ["heritage_identity", "weather"],
                            "quote": ["heritage_identity", "knowledge", "performance",
                                      "opening", "ticket_price", "weather", "external_fact"],
                        },
                        "claim_proof": {
                            "quote": "原文已按项目/字段匹配；仍需判断原文是否支持具体主张",
                            "baseline": "由服务端版本差异证明，不需要外部原文",
                            "record": ("服务端已从记录取值核验（天气窗口覆盖/非遗身份字段），"
                                       "模型没有复述值；核对叙述与 verified/excerpt 是否一致即可"),
                            "activity_fact": ("只证明工作稿中的计划事实（verified 列出的字段），"
                                              "不证明外部现实；开放/演出/票价等自由文本事实必须有 quote"),
                        },
                        "rules": [
                            "日期、时间、交通连续性、返程由 activity_facts/return_fact 证明，"
                            "不要求外部原文。",
                            "本次删除/修改由 baseline.diff 证明；diff 中的对象可以是上一版已删除、"
                            "当前稿已不存在的活动，不得据此判为“活动不存在”或“从未发生”；"
                            "也不得用版本差异证明某场演出真实存在。",
                            "非遗身份、天气由 record 通道按记录字段核验（proof=record，"
                            "无 quote）；知识性描述、演出/开放/票价必须有 record_id 的逐字原文；"
                            "引用合法但不支持具体主张仍应记为 gap 或 contradiction。",
                            "activity_fact 证据的 verified 字段列出服务端实际核对过的计划字段，"
                            "不代表整句主张已获证明；表达里出现未经原文支持的外部事实，"
                            "即使有 activity_fact 证据也要记为 contradiction。",
                            "claim_audit.quote 是逐字原文；cited_observations.excerpt 是包含它的"
                            "上下文窗口（可能更长），不是另一份引用，不得因两者长度不同判为不一致。",
                            "activity_notes.tips 是计划建议，不是已核实事实。",
                            "更新任务默认继承未受影响活动的说明与引用；baseline.expression_change "
                            "列出被改写/删除的内容与模型给出的 retired 理由，判断理由是否成立。",
                        ],
                    },
                    "claim_audit": {
                        "checks": [{key: check.get(key) for key in (
                            "claim_index", "core_index", "claim", "activity_id", "proof",
                            "basis", "scope", "status", "record_id", "field", "heritage_id",
                            "quote", "verified", "change", "detected_change",
                            "related_activity_id", "related_title", "performance_ok",
                            "day_index", "activity_title")}
                            for check in (audit.get("checks") or [])[:20]],
                        "summary": audit.get("summary", {})},
                    "report_expression": expression,
                    "cited_observations": cited,
                    "evidence_summary": evidence_summary,
                    "coverage": coverage}
    if baseline is not None:
        review_input["baseline"] = baseline
        change = expression_change(baseline_notes, notes, preservation)
        if change is not None:
            review_input["baseline"]["expression_change"] = change
    _fit_review_input(review_input, coverage,
                      core_note_ids={item.activity_id for day in plan.days
                                     for item in day.items
                                     if item.kind in {"heritage", "poi"}})
    return review_input


def _fit_review_input(payload, coverage, *, core_note_ids=None):
    """确定性收紧投影到字节预算内；只截取，不改写事实或结论。

    字段级压缩（长标题、重复引用 ID、上下文窗口）记为 ``compacted``，
    不冒充核心事实缺失；只有真的丢掉整天/活动/观察或截断关键原文时才记
    ``truncated`` 并设置 ``projection_truncated``。核心活动事实优先保留：
    即使 7 天每天 7 个活动，也应先压缩冗余字段，再考虑丢天。
    """
    coverage.setdefault("compacted", [])

    def size():
        return len(compact_json(payload).encode("utf-8"))

    def mark(location):
        if location not in coverage["truncated"]:
            coverage["truncated"].append(location)
        coverage["complete"] = False
        payload["projection_truncated"] = True

    def mark_compact(location):
        if location not in coverage["compacted"]:
            coverage["compacted"].append(location)

    def clamp_strings(value, limit=500):
        if isinstance(value, str):
            return value[:limit]
        if isinstance(value, list):
            return [clamp_strings(item, limit) for item in value[:20]]
        if isinstance(value, dict):
            return {key: clamp_strings(item, limit) for key, item in list(value.items())[:20]}
        return value

    if size() <= _REVIEW_INPUT_BYTE_BUDGET:
        return

    def over():
        return size() > _REVIEW_INPUT_BYTE_BUDGET

    # 1) 冗余字段先压缩：活动身份/时间/地点/两端保留，标题与引用 ID 缩短。
    if over():
        for day in payload["activity_facts"]["days"]:
            for item in day["items"]:
                item.pop("observation_ids", None)
                item.pop("route_record_id", None)
                if isinstance(item.get("title"), str) and len(item["title"]) > 60:
                    item["title"] = item["title"][:60]
                for key in ("place", "origin", "destination"):
                    if isinstance(item.get(key), str) and len(item[key]) > 60:
                        item[key] = item[key][:60]
                for key in list(item):
                    if item[key] is None:
                        item.pop(key)
        mark_compact("activity_fact_reference_fields")

    # 2) 需求快照与观察上下文窗口压缩；核心目标/用户原文最后才动。
    original_snapshot = payload.get("requirements_snapshot")
    clamped = clamp_strings(original_snapshot)
    if clamped != original_snapshot:
        payload["requirements_snapshot"] = clamped
        mark_compact("requirements_snapshot")
    snapshot = payload["requirements_snapshot"] or {}
    claim_checks = (payload.get("claim_audit") or {}).get("checks", ())
    claimed_records = {check.get("record_id") for check in claim_checks
                       if check.get("record_id")}
    for item in payload["cited_observations"]:
        if over() and len(item.get("excerpt") or "") > 200:
            item["excerpt"] = item["excerpt"][:200]
            mark_compact("excerpt")
        if over() and item.get("quote") and len(item["quote"]) > 400:
            item["quote"] = item["quote"][:400]
            mark("quote")
        if over() and item.get("record_id") in claimed_records and "items" in item:
            # 项目身份已在 claim_audit 中（heritage_id/name），不重复占预算。
            item.pop("items", None)
            mark_compact("duplicate_observation_identity")
    for check in claim_checks:
        if over() and check.get("quote") and len(check["quote"]) > 600:
            check["quote"] = check["quote"][:600]
            mark("claim_quote")
        if over() and len(check.get("claim") or "") > 80:
            check["claim"] = check["claim"][:80]
            mark_compact("claim_text")
        if over() and len(check.get("activity_title") or "") > 40:
            check["activity_title"] = check["activity_title"][:40]
            mark_compact("claim_activity_title")
    if over() and claimed_records:
        # claim_audit 已携带逐字 quote/record_id/heritage_id；被主张引用的
        # 观察不重复占预算，避免审阅把同一证据看两遍（曾误判 excerpt 与 quote 不一致）。
        before = len(payload["cited_observations"])
        payload["cited_observations"] = [item for item in payload["cited_observations"]
                                         if item.get("record_id") not in claimed_records]
        if len(payload["cited_observations"]) != before:
            mark_compact("duplicate_claimed_observations")
    expression_change = (payload.get("baseline") or {}).get("expression_change") or {}
    while over() and expression_change.get("notes"):
        # 保留数量与模型给出的停用理由优先于逐条前后对照。
        expression_change["notes"].pop()
        mark_compact("baseline_expression_change")

    # 3) 表达先让步：清单可删；非遗/POI 的逐条解释是核对知识主张的核心，
    #    先过滤掉休息/餐饮/交通等建议性解释并缩短，再考虑删除。
    while over() and payload["report_expression"]["checklist"]:
        payload["report_expression"]["checklist"].pop()
        mark_compact("checklist")
    if over() and core_note_ids is not None:
        notes = payload["report_expression"]["activity_notes"]
        kept = [note for note in notes if note.get("activity_id") in core_note_ids]
        if len(kept) != len(notes):
            payload["report_expression"]["activity_notes"] = kept
            mark_compact("activity_notes_filtered")
        for note in kept:
            if isinstance(note.get("insight"), str) and len(note["insight"]) > 240:
                note["insight"] = note["insight"][:240]
                mark_compact("activity_notes_shortened")
            if isinstance(note.get("tips"), str) and len(note["tips"]) > 120:
                note["tips"] = note["tips"][:120]
                mark_compact("activity_notes_shortened")
    if over() and len(payload["report_expression"]["overview"]) > 800:
        payload["report_expression"]["overview"] = payload["report_expression"]["overview"][:800]
        mark("report_expression")
    if over() and len(payload["user_request"]["text"]) > 800:
        payload["user_request"]["text"] = payload["user_request"]["text"][:800]
        mark("user_request")

    # 4) 观察与偏好继续收紧，但核心活动事实仍完整保留。
    while over() and len(payload["cited_observations"]) > 8:
        dropped = payload["cited_observations"].pop()
        coverage["dropped"].setdefault("observations", []).append(dropped.get("record_id"))
        mark("observations")
    for field in ("favorite_preferences", "manual_preferences"):
        while over() and snapshot.get(field):
            snapshot[field] = snapshot[field][:-1]
            mark_compact("requirements_snapshot")

    # 5) 休息/餐饮的地点和时长是建议性细节；保留 activity_id/标题/时刻。
    if over():
        for day in payload["activity_facts"]["days"]:
            for item in day["items"]:
                if item.get("kind") == "rest":
                    item.pop("place", None)
                    item.pop("duration_minutes", None)
        mark_compact("rest_detail")

    # 6) 仍超界时把活动事实压成带字段表的定长行：值全部保留，只去掉
    #    重复键名的 JSON 开销（7 天 × 8 活动约节省 3–4KB）。
    if over():
        fields = ("activity_id", "kind", "title", "start_time", "duration_minutes",
                  "place", "origin", "destination", "mode")
        payload["activity_facts"]["item_fields"] = list(fields)
        for day in payload["activity_facts"]["days"]:
            day["items"] = [[item.get(field) for field in fields]
                            for item in day["items"]]
        mark_compact("activity_fact_tuple")

    # 7) 核心表达（非遗/POI 解释）在活动事实压缩后仍超界才删。
    while over() and payload["report_expression"]["activity_notes"]:
        payload["report_expression"]["activity_notes"].pop()
        mark("activity_notes")

    # 8) 只有全部压缩后仍超界，才逐日减活动/丢天。
    while over():
        trimmed = False
        for day in reversed(payload["activity_facts"]["days"]):
            if len(day["items"]) > 6:
                day["items"].pop()
                coverage["dropped"]["day_%s_items" % day["day_index"]] = (
                    coverage["dropped"].get("day_%s_items" % day["day_index"], 0) + 1)
                mark("day_items")
                trimmed = True
                break
        if not trimmed:
            break
    while over() and len(payload["cited_observations"]) > 3:
        dropped = payload["cited_observations"].pop()
        coverage["dropped"].setdefault("observations", []).append(dropped.get("record_id"))
        mark("observations")
    while over() and len(payload["activity_facts"]["days"]) > 12:
        dropped = payload["activity_facts"]["days"].pop()
        coverage["dropped"].setdefault("day_indexes", []).append(dropped.get("day_index"))
        coverage["dropped"]["days"] = coverage["dropped"].get("days", 0) + 1
        mark("days")
    baseline = payload.get("baseline") or {}
    if over() and baseline.get("diff"):
        baseline["diff"] = {key: [] for key in ("removed", "added", "changed", "days")}
        baseline["diff_truncated"] = True
        mark("baseline_diff")
    while over() and payload["activity_facts"]["days"]:
        dropped = payload["activity_facts"]["days"].pop()
        coverage["dropped"].setdefault("day_indexes", []).append(dropped.get("day_index"))
        coverage["dropped"]["days"] = coverage["dropped"].get("days", 0) + 1
        mark("days")
    while over() and payload["cited_observations"]:
        dropped = payload["cited_observations"].pop()
        coverage["dropped"].setdefault("observations", []).append(dropped.get("record_id"))
        mark("observations")


def apply_review_outcome(assessment, outcome, core_count=None, *, coverage_complete=True):
    """C71 §7：审阅缺失或输出不合法不能 complete；证据不足保留 partial/needs_decision。

    冲突不在此降级——冲突阻断发布，由调用方在发布前显式拒绝。确定性防线：

    - 超出目标范围的 core_index 不参与判定（审阅不得引入不存在的核心要求）；
    - 同一 core_index 重复表态视为非法输出（保守降级，不猜哪条为真）；
    - 可执行目标（有核心要求）要求 core_support **完整覆盖**每个 index——
      漏表态即未覆盖，未覆盖不能视为通过；
    - ``coverage_complete=False``（审阅输入被截断或用户原文缺失）时，"ok"
      同样不能支撑 complete：审阅只看到了一部分内容。
    """
    status = (outcome or {}).get("status")
    if status not in {"ok", "conflict", "insufficient"}:
        status = "unavailable"
    if status == "unavailable":
        return "partial" if assessment == "complete" else assessment
    entries = []
    seen_indexes = set()
    for item in outcome.get("core_support", ()):
        try:
            index = int(item.get("core_index"))
        except (TypeError, ValueError):
            index = -1
        if core_count is not None and 0 <= index < core_count:
            if index in seen_indexes:
                # 同一核心要求被重复表态（哪怕一致）＝审阅输出结构非法：
                # 保守降级，不猜哪次为真。
                return "partial" if _ASSESSMENT_SEVERITY[assessment] < _ASSESSMENT_SEVERITY["partial"] else assessment
            seen_indexes.add(index)
    unsupported = any(
        not bool(item.get("supported"))
        and (core_count is None or 0 <= int(item.get("core_index", -1)) < core_count)
        for item in outcome.get("core_support", ()))
    # 可执行目标要求逐项表态：漏表态＝覆盖不完整，未覆盖不能视为通过。
    incomplete_support = (core_count is not None and core_count > 0
                          and seen_indexes != set(range(core_count)))
    if (status == "insufficient" or unsupported or incomplete_support
            or (status == "ok" and not coverage_complete)):
        return "partial" if _ASSESSMENT_SEVERITY[assessment] < _ASSESSMENT_SEVERITY["partial"] else assessment
    return assessment


#: 报告表达结构版本。v2（2026-11-01）：证据增加结构化通道（proof=record）。
#: 读回时必须先看版本：高于本版本或无法解析时给出显式 reason，不再靠
#: pydantic 异常静默降级成 preservation=unavailable（对抗审核 P0-1）。
EXPRESSION_VERSION = 2


def _read_expression(metadata, *, unavailable_status):
    """按版本读旧表达；返回 ``(notes, reason)``，reason 为空表示可读。"""
    stored = (metadata or {}).get("expression")
    if not stored:
        return None, "expression_missing"
    version = (metadata or {}).get("expression_version")
    if isinstance(version, int) and version > EXPRESSION_VERSION:
        return None, "expression_version_unsupported"
    try:
        return (ReportNotes.model_validate_json(
            json.dumps(unfreeze_json(stored), ensure_ascii=False)), "")
    except Exception:  # noqa: BLE001 — 解析失败如实标注，不猜内容
        return None, unavailable_status


class ReportDeliveryService:
    def __init__(self, persistence, *, today=date.today, renderer=render_activity_report,
                 place_resolver=None):
        self.persistence = persistence
        self.operations = persistence.report_store
        self.today = today
        self.renderer = renderer
        # provider geocoding capability; None = 不补核实（地点归属保持未知）。
        self.place_resolver = place_resolver

    def source_plan(self, operation_id, *, actor, thread_id):
        """报告操作当前来源的计划；供报告工具在 compose 前补核实地点。"""
        operation = self.operations.get(operation_id, actor)
        if operation["thread_id"] != thread_id:
            raise _error(ErrorCode.THREAD_FORBIDDEN, "报告操作不属于当前会话")
        revision = self.persistence.plan_store.get_revision(operation["source_revision_id"], actor)
        return ActivityPlan.from_payload(revision.payload)

    async def verify_places(self, plan, *, actor, thread_id, run_id):
        """用注入的 geocoding 能力补核实计划地点并写回研究 owner。

        地点归属 owner 留在 orchestration；tools 只触发，不导入编排层。
        """
        from Agent.orchestration.place_scope import verify_plan_places
        return await verify_plan_places(self.persistence.research_store,
            self.place_resolver, thread_id=thread_id, actor_user_id=actor,
            run_id=run_id, plan=plan)

    def _previous_report(self, operation, actor):
        """上一版被审阅的表达；只对更新（有 expected_latest_report_id）返回。"""
        artifact_id = (operation or {}).get("expected_latest_report_id")
        if not artifact_id:
            return None
        try:
            artifact = self.persistence.artifact_store.get(artifact_id, actor)
        except Exception:  # noqa: BLE001 — 读不到就如实说没有上一版表达
            artifact = None
        if (artifact is None or artifact.owner_user_id != actor
                or artifact.thread_id != (operation or {}).get("thread_id")):
            return {"artifact_id": artifact_id, "available": False,
                    "reason": "baseline_artifact_not_owned"}
        metadata = artifact.metadata or {}
        notes, reason = _read_expression(metadata, unavailable_status="expression_unreadable")
        projection = previous_report_projection(artifact_id, metadata, notes)
        if reason and not notes:
            projection["available"] = False
            projection["reason"] = reason
        return projection

    def _operation_view(self, operation, actor):
        view = public_operation(operation)
        previous = self._previous_report(operation, actor)
        if previous is not None:
            view["previous_report"] = previous
        return view

    def activate(self, *, actor, thread_id, run_id, execution_token, expected_revision_id,
                 expected_requirements_version, purpose, core_requirements=(), request_key=None,
                 supersedes_operation_id=None, goal_pending=False):
        source_message_id = f"msg-{run_id}-u"
        parent = None
        if supersedes_operation_id:
            parent = self.operations.get(supersedes_operation_id, actor)
            if parent["thread_id"] != thread_id or parent["run_id"] != run_id:
                raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "来源重绑定须保持同一请求与核心目标")
            # 已形成的目标是冻结的：重绑定只更换来源，不要求模型重新抄写
            # core_requirements。省略时沿用父操作；显式改写仍会被拒绝。
            if (not core_requirements and parent.get("goal_state") == "formed"
                    and purpose == (parent.get("goal") or {}).get("purpose")):
                core_requirements = list((parent.get("goal") or {}).get("core_requirements") or ())
        goal = ReportGoal.model_validate_json(json.dumps(dict(purpose=purpose,
            source_message_id=source_message_id, core_requirements=list(core_requirements)), ensure_ascii=False))
        goal_dump = goal.model_dump(mode="json", exclude_none=True)
        request_key = request_key or f"message:{source_message_id}:report"
        if supersedes_operation_id:
            if parent["goal_state"] == "pending":
                # D2：pending 父操作尚未形成目标；rebase 同时完成首次形成，
                # 但用户选定的用途不能改，且终态 pending 不能被补形成。
                if parent["status"] != "open" or parent["goal"].get("purpose") != purpose:
                    fixed = (parent.get("goal") or {}).get("purpose")
                    raise _error(ErrorCode.PLAN_REVISION_CONFLICT,
                        f"来源重绑定须保持同一请求与用途（用户已固定 {fixed}）；"
                        "已结束的操作不能形成目标")
            elif parent["goal"] != goal_dump:
                raise _error(ErrorCode.PLAN_REVISION_CONFLICT,
                    "来源重绑定须保持同一请求、用途与核心目标；"
                    "只改 expected_revision_id/expected_draft_version，不要改写用户要求")
            request_key = "rebase:" + hashlib.sha256(json.dumps([request_key, expected_revision_id,
                expected_requirements_version], separators=(",", ":")).encode()).hexdigest()
        existing = self.operations.find_request(thread_id, actor, request_key)
        if existing:
            source_changed = (
                (expected_revision_id is not None and existing["source_revision_id"] != expected_revision_id)
                or existing["requirements_version"] != expected_requirements_version)
            if source_changed:
                if existing["goal_state"] == "pending":
                    raise _error(ErrorCode.PLAN_REVISION_CONFLICT,
                        "目标尚未形成且激活后工作稿已变化；不能静默替换来源。请用当前 "
                        "expected_revision_id/expected_draft_version 并传 "
                        f"supersedes_operation_id={existing['operation_id']} 重新声明目标。")
                raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "同一报告请求不能改换输入或核心目标")
            if existing["goal"].get("purpose") != purpose:
                fixed = (existing.get("goal") or {}).get("purpose")
                raise _error(ErrorCode.PLAN_REVISION_CONFLICT,
                    f"报告用途已由用户请求固定为 {fixed}，不能改换；"
                    f"请保持 purpose=\"{fixed}\" 并重试")
            if existing["goal_state"] == "formed":
                if existing["goal"] != goal_dump:
                    raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "同一报告请求不能改换输入或核心目标")
                return self._operation_view(existing, actor)
            if existing["status"] != "open" or goal_pending:
                # 终态不补形成；服务端重复激活也不替模型声明空目标。
                return self._operation_view(existing, actor)
            draft, plan, revision, _ = working_snapshot(self.persistence.planning_store,
                self.persistence.plan_store, thread_id, actor)
            if (draft.version != existing["requirements_version"]
                    or (revision.revision_id if revision else None) != existing["source_revision_id"]
                    or plan is None or plan.plan_id != existing["plan_id"]):
                raise _error(ErrorCode.PLAN_REVISION_CONFLICT,
                    "激活后工作稿已变化，不能静默替换来源；请用当前 expected_revision_id="
                    f"{revision.revision_id if revision else None}、expected_draft_version="
                    f"{draft.version} 并传 supersedes_operation_id={existing['operation_id']} 形成目标。",
                    details={"field": "expected_revision_id",
                             "current_revision_id": revision.revision_id if revision else None,
                             "current_draft_version": draft.version,
                             "supersedes_operation_id": existing["operation_id"],
                             "next_step": "用错误中的当前 revision/版本原样重试，并传 supersedes_operation_id。"})
            formed = self.operations.form_goal(existing["operation_id"], actor=actor,
                run_id=run_id, execution_token=execution_token, purpose=purpose,
                core_requirements=core_requirements)
            return self._operation_view(formed, actor)
        draft, plan, revision, itinerary = working_snapshot(self.persistence.planning_store,
            self.persistence.plan_store, thread_id, actor)
        current_revision_id = revision.revision_id if revision else None
        if expected_requirements_version != draft.version:
            raise _error(ErrorCode.PLANNING_DRAFT_CONFLICT,
                f"需求版本已变化：当前 expected_draft_version={draft.version}；请原样使用该值重试。",
                details={"field": "expected_draft_version",
                         "expected": expected_requirements_version,
                         "current_draft_version": draft.version,
                         "next_step": "用当前 expected_draft_version 重试，不要手打或截断数字。"})
        if expected_revision_id != current_revision_id:
            raise _error(ErrorCode.PLAN_REVISION_CONFLICT,
                f"工作稿来源已变化：当前 expected_revision_id={current_revision_id}，"
                f"expected_draft_version={draft.version}；请原样使用这两个值重试，"
                "不要手打、截断或改写 UUID。",
                details={"field": "expected_revision_id",
                         "expected": expected_revision_id,
                         "current_revision_id": current_revision_id,
                         "current_draft_version": draft.version,
                         "next_step": "用 current_revision_id 与 current_draft_version 原样重试。"})
        delivery = delivery_status(draft, revision, itinerary)
        if not delivery["can_generate_report"]:
            blocker = delivery["blockers"][0]
            raise _error(
                ErrorCode.VALIDATION_ERROR, blocker["message"],
                details={
                    "reason": "report_source_empty",
                    "blockers": delivery["blockers"],
                    "current_revision_id": current_revision_id,
                    "current_draft_version": draft.version,
                    "next_step": blocker["next_step"],
                })
        operation = self.operations.begin(actor=actor, thread_id=thread_id, plan_id=plan.plan_id,
            request_key=request_key, source_revision_id=revision.revision_id,
            requirements_version=draft.version, expected_latest_report_id=plan.latest_report_id,
            goal=goal, run_id=run_id, execution_token=execution_token,
            supersedes_operation_id=supersedes_operation_id,
            goal_state="pending" if goal_pending else "formed")
        return self._operation_view(operation, actor)

    def compose(self, *, operation_id, actor, thread_id, run_id, execution_token, notes, is_cancelled):
        """构建待审阅的交付包：确定性校验 + 评估 + 审阅输入，不发布。"""
        operation = self.operations.get(operation_id, actor)
        if operation["thread_id"] != thread_id:
            raise _error(ErrorCode.THREAD_FORBIDDEN, "报告操作不属于当前会话")
        if operation["status"] == "saved":
            return {"operation": operation, "saved": True}
        if operation["goal_state"] != "formed":
            raise _error(ErrorCode.VALIDATION_ERROR,
                "报告目标尚未形成，不能生成报告；先调用 begin_report_task 按用户消息与需求快照声明核心目标")
        if (operation.get("review_state") or {}).get("conflicts", 0) >= MAX_REVIEW_CONFLICTS:
            raise _error(ErrorCode.PLAN_REVISION_CONFLICT,
                "报告一致性审阅的修正机会已用尽。请如实结束本次任务并向用户说明未落实项；操作保持未完成。",
                details={"kind": "report_review_conflict", "repair": review_repair_feedback(operation)})
        self.operations.bind_attempt(operation_id, actor=actor, run_id=run_id, execution_token=execution_token)
        if is_cancelled():
            raise _error(ErrorCode.RUN_CANCELLED, "报告生成已取消")
        revision = self.persistence.plan_store.get_revision(operation["source_revision_id"], actor)
        plan = ActivityPlan.from_payload(revision.payload)
        if not isinstance(notes, ReportNotes):
            notes = ReportNotes.model_validate_json(json.dumps(notes, ensure_ascii=False))
        expression_sha256 = _expression_sha256(notes)
        diagnosis = latest_review_diagnosis(operation.get("review_state") or {})
        if (diagnosis is not None
                and diagnosis.get("source_revision_id") == operation["source_revision_id"]
                and diagnosis.get("expression_sha256") == expression_sha256):
            raise _error(ErrorCode.VALIDATION_ERROR, "该来源的同一报告表达已被审阅拒绝；请先修正具体冲突，再提交。",
                details={"kind": "report_review_conflict", "unchanged_expression": True,
                         "repair": review_repair_feedback(operation,
                             expression_sha256=expression_sha256)})
        keys = {key for day in plan.days for item in day.items for key in item.observation_ids}
        # baseline/activity_fact 证据没有外部记录；空字符串不是记录 ID。
        keys.update(claim.record_id for claim in notes.core_evidence if claim.record_id)
        observations = {}
        for key in keys:
            row = self.persistence.research_store.get_owned_record(thread_id=thread_id, actor_user_id=actor, record_id=key)
            if not row:
                raise _error(ErrorCode.VALIDATION_ERROR, "报告观察不属于当前会话或已失效")
            observations[key] = row
        goal = ReportGoal.model_validate_json(json.dumps(operation["goal"]))
        baseline, baseline_notes = self._baseline_context(operation, plan, actor)
        # 所有消费者共享同一次返程推导：校验、评估、文档、审阅输入。
        scope = build_place_scope(self.persistence.research_store, thread_id=thread_id,
            actor_user_id=actor, plan=plan, fallback="unknown")
        return_fact = derive_return_fact(plan, scope)
        claim_audit = audit_claims(plan, notes, observations, baseline=baseline,
                                   core_count=len(goal.core_requirements),
                                   return_fact=return_fact)
        # 更新保留：未受本次改动影响的说明与引用默认继承；删除必须说明理由。
        preservation = audit_update_preservation(
            baseline_notes, notes, plan, (baseline or {}).get("diff"),
            is_update=baseline is not None)
        try:
            document = build_report_document(revision, notes, observations=observations,
                today=self.today(), return_fact=return_fact, claim_audit=claim_audit,
                core_count=len(goal.core_requirements), preservation=preservation,
                baseline=baseline, baseline_notes=baseline_notes)
            assessment = assess_delivery(plan, goal, notes, observations,
                return_fact=return_fact, claim_audit=claim_audit, baseline=baseline)
            manual = {pref["heritage_id"] for pref in (operation["requirements_snapshot"] or {}).get("manual_preferences", ())}
            present = {item.heritage_id for day in plan.days for item in day.items if item.kind == "heritage"}
            if manual - present:
                assessment = "needs_decision"
        except ReportContentConflict as exc:
            raise _error(ErrorCode.VALIDATION_ERROR, str(exc), details=exc.details) from None
        except ValueError:
            raise _error(ErrorCode.VALIDATION_ERROR, "报告与工作稿或证据存在冲突，请修订明确条目") from None
        user_request_text = ""
        try:
            messages = self.persistence.transcript_store.get_messages_by_ids(
                thread_id, [goal.source_message_id])
            user_request_text = messages[0].content if messages else ""
        except Exception as exc:  # noqa: BLE001 — 审阅输入缺正文不阻断交付
            _LOG.warning("review input missing user message (%s)", type(exc).__name__)
        return {"operation": operation, "saved": False, "plan": plan, "goal": goal,
                "notes": notes, "observations": observations, "document": document,
                "assessment": assessment, "return_fact": return_fact,
                "claim_audit": claim_audit, "preservation": preservation,
                "review_input": build_review_input(plan, goal, notes, observations,
                    operation["requirements_snapshot"], user_request_text, baseline=baseline,
                    return_fact=return_fact, claim_audit=claim_audit,
                    preservation=preservation, baseline_notes=baseline_notes)}

    def _baseline_context(self, operation, plan, actor):
        """Update baseline from the server-recorded previous Artifact.

        ``expected_latest_report_id`` is captured at begin and CAS-checked by
        publish; it is never re-read from the post-edit latest pointer. The
        previous **reviewed expression** lives with that Artifact, so content
        continuity is judged against what was actually saved and reviewed, not
        against parsed HTML.

        Returns ``(baseline, baseline_notes)``: the first is the serializable
        projection for the review input, the second is the same owner's
        expression used for the preservation rule (never sent as raw text).
        """
        artifact_id = operation.get("expected_latest_report_id")
        if not artifact_id:
            return None, None
        base = {"artifact_id": artifact_id, "available": False}
        try:
            artifact = self.persistence.artifact_store.get(artifact_id, actor)
        except Exception:  # noqa: BLE001 — 基线不可读是覆盖事实，不是交付异常
            artifact = None
        if artifact is None:
            return {**base, "reason": "baseline_artifact_missing"}, None
        metadata = artifact.metadata or {}
        if (artifact.thread_id != operation["thread_id"]
                or artifact.plan_id != operation["plan_id"]
                or artifact.owner_user_id != actor
                or artifact.status is not ArtifactStatus.READY):
            return {**base, "reason": "baseline_artifact_not_owned"}, None
        source_revision_id = metadata.get("source_revision_id")
        try:
            revision = self.persistence.plan_store.get_revision(source_revision_id, actor)
        except Exception:  # noqa: BLE001
            revision = None
        if revision is None:
            return {**base, "reason": "baseline_revision_missing"}, None
        baseline_plan = ActivityPlan.from_payload(revision.payload)
        difference = derive_plan_diff(baseline_plan, plan)
        baseline_notes, expression_reason = _read_expression(
            metadata, unavailable_status="expression_unreadable")
        return ({**base, "available": True,
                 "report_version": metadata.get("report_version"),
                 "expression_reason": expression_reason or None,
                 "source_revision_id": source_revision_id,
                 "derived_from": "server_artifact_and_working_revision",
                 "expression_available": baseline_notes is not None,
                 "diff": difference["diff"], "counts": difference["counts"],
                 "diff_truncated": difference["diff_truncated"]}, baseline_notes)

    def publish_prepared(self, package, *, review_outcome, actor, thread_id, run_id,
                         execution_token, is_cancelled):
        """应用独立审阅结论并原子发布；冲突在发布前阻断。"""
        if package.get("saved"):
            return self.result(package["operation"])
        raw = review_outcome if isinstance(review_outcome, dict) else {"status": "unavailable"}
        # 纵深防线：任一来源（真实网关、合成调用、旧形状）都走同一封闭分类；
        # 缺 kind 的条目按 contradiction 处理，明确矛盾不能以 insufficient 放行。
        decision = classify_review_outcome(raw)
        conflicts = decision["contradictions"]
        if decision["blocks_publish"]:
            expression_sha256 = _expression_sha256(package["notes"])
            baseline = (package.get("review_input") or {}).get("baseline") or {}
            seen = self.operations.record_review_conflict(package["operation"]["operation_id"],
                actor=actor, run_id=run_id, execution_token=execution_token,
                conflicts=conflicts, expression_sha256=expression_sha256,
                review_id=raw.get("review_id"),
                baseline_artifact_id=baseline.get("artifact_id"))
            detail = "；".join(f"[{item.get('aspect')}] {item.get('detail', '')}".strip()
                              for item in conflicts[:5])
            suffix = ("本次为第 %d 次冲突，剩余 %d 次修正机会" % (seen, MAX_REVIEW_CONFLICTS-seen)
                      if seen < MAX_REVIEW_CONFLICTS else
                      "一致性修正机会已用尽，请如实结束任务并说明未落实项")
            raise _error(ErrorCode.VALIDATION_ERROR,
                f"独立审阅发现报告与目标或事实冲突，已阻断发布：{detail}。{suffix}。",
                details={"kind": "report_review_conflict", "repair": review_repair_feedback(
                    self.operations.get(package["operation"]["operation_id"], actor),
                    expression_sha256=expression_sha256)})
        if is_cancelled():
            raise _error(ErrorCode.RUN_CANCELLED, "报告生成已取消")
        # 覆盖完整性：审阅输入被截断（只看到部分事实/表达/证据、基线不可用）
        # 或用户原文缺失时，"ok" 不能支撑 complete——未覆盖不视为通过。
        review_input = package.get("review_input") or {}
        coverage = review_input.get("coverage") or {}
        coverage_complete = (not review_input.get("projection_truncated")
                             and coverage.get("complete", True)
                             and bool((review_input.get("user_request") or {}).get("text")))
        normalized_outcome = {"status": decision["status"],
                              "conflicts": decision["contradictions"] + decision["gaps"],
                              "core_support": raw.get("core_support", ())}
        assessment = apply_review_outcome(package["assessment"], normalized_outcome,
            core_count=len(package["goal"].core_requirements),
            coverage_complete=coverage_complete)
        try:
            content = self.renderer(package["document"], assessment=assessment)
        except ValueError:
            raise _error(ErrorCode.VALIDATION_ERROR, "报告与工作稿或证据存在冲突，请修订明确条目") from None
        operation = package["operation"]
        observations = package["observations"]
        evidence_binding = [{"record_id": key, "queried_at": row["queried_at"],
            "sha256": hashlib.sha256(json.dumps(row, ensure_ascii=False, sort_keys=True).encode()).hexdigest()}
            for key, row in sorted(observations.items())]
        core_count = len(package["goal"].core_requirements)
        support_items = list(raw.get("core_support") or ())
        supported = sorted({int(item.get("core_index", -1)) for item in support_items
                            if bool(item.get("supported")) and 0 <= int(item.get("core_index", -1)) < core_count})
        unsupported = sorted({int(item.get("core_index", -1)) for item in support_items
                              if not bool(item.get("supported")) and 0 <= int(item.get("core_index", -1)) < core_count})
        expression_sha256 = _expression_sha256(package["notes"])
        baseline = (review_input.get("baseline") or {})
        preservation = package.get("preservation") or {}
        accepted = {
            "review_id": raw.get("review_id") or uuid4().hex,
            "status": decision["status"],
            "coverage": "complete" if coverage_complete else "truncated",
            "coverage_details": list(coverage.get("truncated") or [])[:12],
            "coverage_compacted": list(coverage.get("compacted") or [])[:12],
            "gaps": [{key: item.get(key) for key in ("kind", "aspect", "detail", "activity_id")}
                     for item in decision["gaps"][:5]],
            "unsupported_core": unsupported[:20],
            "core_supported": supported[:20],
            "reviewed_source_revision_id": operation["source_revision_id"],
            "reviewed_expression_sha256": expression_sha256,
            "review_input_sha256": hashlib.sha256(
                compact_json(review_input).encode("utf-8")).hexdigest(),
            "baseline_artifact_id": baseline.get("artifact_id") if baseline.get("available") else None,
            "baseline_diff": baseline.get("counts") if baseline.get("available") else None,
            "reviewed_at": utc_now().isoformat(),
            "conflicts_blocked": int((operation.get("review_state") or {}).get("conflicts", 0)),
            "return": (package.get("return_fact").to_payload()
                       if package.get("return_fact") is not None else None),
            "evidence": (package.get("claim_audit") or {}).get("summary"),
            "update": {"preservation": preservation.get("preservation"),
                       "preserved_notes": len(preservation.get("preserved") or ()),
                       "preserved_evidence": list(preservation.get("preserved_evidence") or ())[:20],
                       "retired": [{key: row.get(key) for key in
                                    ("activity_id", "activity_title", "field", "reason")}
                                   for row in (preservation.get("retired") or ())[:10]]},
        }
        if accepted["status"] == "unavailable":
            # 可定位的失败原因（安全词表：provider 错误码 / 输出解析 / 调用失败），
            # 不只剩通用 unavailable——排障与真实模型验收都依赖它。
            accepted["reason"] = str(raw.get("reason") or "review_not_configured")[:64]
        review_summary = {**accepted, "conflicts_blocked": accepted["conflicts_blocked"]}
        result = self.operations.publish(operation_id=operation["operation_id"], actor=actor, run_id=run_id,
            execution_token=execution_token, content=content, metadata={"template_version": TEMPLATE_VERSION,
                "expression_version": EXPRESSION_VERSION, "title": package["notes"].title,
                "expression_sha256": expression_sha256,
                # 版本化更新边界：被审阅并通过的表达随 Artifact 保存，供下一次
                # 更新核对“未变内容是否保留”，不再从旧 HTML 反推。
                "expression": package["notes"].model_dump(mode="json"),
                "content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "evidence_binding": evidence_binding, "review": review_summary},
            assessment=assessment, review=accepted)
        if result["status"] == "saved":
            try:
                self._project_saved(result)
            except Exception as exc:
                _LOG.warning("report saved; event projection failed (%s)", type(exc).__name__)
        return self.result(result)

    def _project_saved(self, operation, *, reconciled=False):
        """Rebuild the event projection from its immutable business owner."""
        artifact_id = operation["result_artifact_id"]
        if any(event.type is EventType.REPORT_SAVED
               and event.payload.get("operation_id") == operation["operation_id"]
               and event.payload.get("artifact_id") == artifact_id
               for event in self.persistence.event_store.list_events(operation["run_id"])):
            return
        payload = {key: value for key, value in self.result(operation).items()
            if key in {"operation_id", "plan_id", "source_revision_id", "artifact_id", "report_version", "assessment", "content_url"}}
        if reconciled:
            payload["reconciled"] = True
        RuntimeEventProjector(self.persistence.event_store).emit(run_id=operation["run_id"],
            thread_id=operation["thread_id"], type=EventType.REPORT_SAVED,
            payload=payload, correlation_id=operation["operation_id"])

    def reconcile_saved(self, *, operation_id, actor, thread_id, run_id, execution_token, notes, is_cancelled):
        """Prove a previously committed result; no compose, review or publish."""
        if is_cancelled():
            raise _error(ErrorCode.RUN_CANCELLED, "报告结果核对已取消")
        run = self.persistence.run_store.get(run_id)
        if (run is None or run.user_id != actor or run.thread_id != thread_id
                or run.status is not RunStatus.RUNNING or not execution_token or run.execution_token != execution_token):
            raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "报告结果核对的执行尝试已失效")
        operation = self.operations.get(operation_id, actor)
        if operation["thread_id"] != thread_id or operation["run_id"] != run_id:
            raise _error(ErrorCode.THREAD_FORBIDDEN, "报告结果不属于当前执行")
        if operation["status"] != "saved":
            return None
        artifact = self.persistence.artifact_store.get(operation["result_artifact_id"], actor)
        if (artifact is None or artifact.status is not ArtifactStatus.READY or artifact.format != "html"
                or (artifact.thread_id, artifact.plan_id, artifact.revision_id, artifact.owner_user_id)
                != (thread_id, operation["plan_id"], operation["source_revision_id"], actor)):
            return None
        if not isinstance(notes, ReportNotes):
            notes = ReportNotes.model_validate_json(json.dumps(notes, ensure_ascii=False))
        metadata = artifact.metadata
        if any(metadata.get(key) != value for key, value in {
                "operation_id": operation_id, "source_revision_id": operation["source_revision_id"],
                "requirements_version": operation["requirements_version"], "assessment": operation["assessment"],
                "expression_sha256": _expression_sha256(notes)}.items()):
            return None
        format_, content = self.persistence.artifact_store.get_content(artifact.artifact_id, actor)
        if format_ != "html" or metadata.get("content_sha256") != hashlib.sha256(content.encode("utf-8")).hexdigest():
            return None
        if is_cancelled():
            raise _error(ErrorCode.RUN_CANCELLED, "报告结果核对已取消")
        # A failed projection leaves the unknown receipt uninstalled so another
        # owner takeover may rebuild it; it must never trigger another publish.
        self._project_saved(operation, reconciled=True)
        return self.result(operation)

    def prepare(self, *, operation_id, actor, thread_id, run_id, execution_token, notes, is_cancelled,
                review_outcome=None):
        """单段便捷入口：不经独立审阅（按 C71 §7 封顶 assessment，不得 complete）。"""
        package = self.compose(operation_id=operation_id, actor=actor, thread_id=thread_id,
            run_id=run_id, execution_token=execution_token, notes=notes, is_cancelled=is_cancelled)
        return self.publish_prepared(package, review_outcome=review_outcome, actor=actor,
            thread_id=thread_id, run_id=run_id, execution_token=execution_token, is_cancelled=is_cancelled)

    @staticmethod
    def _public_review(metadata):
        return public_review(metadata)

    def result(self, operation):
        response = public_operation(operation)
        if operation["status"] == "saved":
            artifact = self.persistence.artifact_store.get(operation["result_artifact_id"], operation["owner_user_id"])
            response.update(artifact_id=artifact.artifact_id,
                report_version=artifact.metadata.get("report_version"),
                content_url=f"/api/v1/artifacts/{artifact.artifact_id}/content",
                report_ready=True, saved=True,
                review=self._public_review(artifact.metadata))
        else:
            response.update(report_ready=False, saved=False)
            feedback = review_repair_feedback(operation)
            if feedback["conflicts_seen"]:
                # 未保存时才暴露“当前仍适用”的诊断；历史解决状态单独列出，
                # 公开操作不返回诊断全文以外的授权或事实。
                accepted = feedback["accepted"] or {}
                response["diagnostics"] = {
                    "status": accepted.get("status") or "conflict",
                    "conflicts_seen": feedback["conflicts_seen"],
                    "remaining_repairs": feedback["remaining_repairs"],
                    "exhausted": feedback["exhausted"],
                    "apply_to_current_revision": feedback["diagnostics_apply_to_current_revision"],
                    "issues": feedback["issues"],
                    "history": [{key: entry.get(key) for key in
                                 ("review_id", "source_revision_id", "resolution",
                                  "resolved_by_artifact_id", "resolved_at")}
                                for entry in feedback["history"]],
                }
        return response
