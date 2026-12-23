"""简化融合版报告交付命令；表达由主 Agent 写，保存仍走现有 ReportOperation。"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Mapping

from Agent.core.contracts import ErrorCode, EventType
from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.itinerary.return_facts import derive_return_fact
from Agent.domain.itinerary.working_plan import (
    classify_findings, delivery_status, finding_counts, working_snapshot,
)
from Agent.domain.plan_artifacts.report_operation import (
    ReportGoal, assessment_label, public_operation,
)
from Agent.orchestration.report.magazine_report import (
    MAGAZINE_TEMPLATE_VERSION,
    render_magazine_report_html,
)
from Agent.orchestration.report.professional_report import (
    PROFESSIONAL_TEMPLATE_VERSION,
    render_professional_report_html,
)
from Agent.orchestration.report.simplified_report import (
    point_route_durations,
    commentary_snapshot,
    edit_commentary,
    assess_report as assess_simplified_report,
    build_report_days as build_simplified_days,
    build_report_meta as build_simplified_meta,
    build_trip_facts as build_simplified_trip_facts,
    parse_commentary as parse_simplified_commentary,
    supplementary_conflicts as detect_supplementary_conflicts,
)
from Agent.core.contracts import HarnessRuntimeError
from Agent.runtime.execution.events import RuntimeEventProjector

_LOG = logging.getLogger(__name__)


def _error(code, message, *, details=None):
    return HarnessRuntimeError.from_error(code=code, message=message, details=details)


_TITLE_STATUS_MARKERS = r"(?:意向预览|最终攻略|完整攻略|行程攻略|预览版|预览|已保存)"


def _report_issue_counts(plan: ActivityPlan, facts, days,
                         supplementary_conflicts=()) -> dict:
    """报告卡/工作台统一的待确认、未测量交通、待核实数量。"""
    fact = derive_return_fact(plan, (facts or {}).get("_place_scope"))
    route_durations = point_route_durations(((facts or {}).get("route") or {}).get("rows"))
    rows = [item.model_dump() for item in plan.findings(
        return_fact=fact, route_durations=route_durations)]
    for row in ((facts or {}).get("route") or {}).get("route_time_conflicts") or ():
        if isinstance(row, Mapping):
            rows.append({
                "code": "route_time_conflict",
                "day_index": row.get("day_index", row.get("day")),
                "activity_id": row.get("activity_id"),
                "message": row.get("message"),
            })
    for row in ((facts or {}).get("route") or {}).get("schedule_issues") or ():
        if isinstance(row, Mapping):
            rows.append({
                "code": "schedule_evidence_invalid",
                "category": "decision",
                "day_index": row.get("day_index", row.get("day")),
                "activity_id": row.get("activity_id"),
                "message": row.get("message"),
            })
    for day in days or ():
        for item in (*day.get("items", ()), *day.get("inactive_items", ())):
            if item.get("opening_warning"):
                rows.append({
                    "code": "opening_hours_conflict",
                    "day_index": day.get("day"),
                    "activity_id": item.get("activity_id"),
                    "message": item.get("opening_warning"),
                })
            if (item.get("schedule_note")
                    and item.get("schedule_state") != "exhibition_only"
                    and item.get("kind") in {"heritage", "poi", "optional"}):
                rows.append({
                    "code": "core_experience_unverified",
                    "category": ("decision" if item.get("schedule_state") in
                                 {"closed_or_stopped", "booking_restricted"} else "verification"),
                    "day_index": day.get("day"),
                    "activity_id": item.get("activity_id"),
                    "message": item.get("schedule_note"),
                })
    # 报告侧的未测量口径包含“有路线记录但缺有效测量”的段；工作台读模型
    # 用同一份报告事实重建 findings，这里补进计数，避免 artifact metadata
    # 比工作台少算。同一活动只计一次。
    counted_route_ids = {row.get("activity_id") for row in rows
                         if row.get("code") == "route_unmeasured"}
    for row in ((facts or {}).get("route") or {}).get("unverified") or ():
        if not isinstance(row, Mapping):
            continue
        activity_id = row.get("activity_id")
        if not activity_id or activity_id in counted_route_ids:
            continue
        counted_route_ids.add(activity_id)
        rows.append({
            "code": "route_unmeasured",
            "day_index": row.get("day", row.get("day_index")),
            "activity_id": activity_id,
            "message": (f"第 {row.get('day')} 天「{row.get('title') or '交通'}」"
                        "尚无有效路线测量依据"),
        })
    for row in supplementary_conflicts or ():
        if isinstance(row, Mapping) and not row.get("optional"):
            rows.append({
                "code": "supplementary_research_conflict",
                "category": "decision",
                "day_index": row.get("day"),
                "activity_id": row.get("activity_id"),
                "message": row.get("message"),
            })
    optional_ids = {
        item.activity_id for day in plan.days for item in day.items
        if item.kind == "optional"
    }
    return finding_counts(classify_findings(plan, rows), optional_activity_ids=optional_ids)


def _clean_report_title(title) -> str:
    """标题只保留行程主题；保存状态/用途由状态标签统一表达。

    无论模型把状态词写在标题开头、结尾、括号里还是用分隔符连接，都清除，
    避免正文标题与状态标签再次冲突。
    """
    value = "".join(char for char in str(title or "").strip()
                    if char.isprintable())[:160]
    value = re.sub(rf"[（(]\s*{_TITLE_STATUS_MARKERS}\s*[）)]", "", value)
    value = re.sub(rf"^\s*{_TITLE_STATUS_MARKERS}\s*(?:[:：·\-—|]\s*|\s+)", "", value)
    value = re.sub(rf"\s*(?:[:：·\-—|]\s*|\s+){_TITLE_STATUS_MARKERS}\s*$", "", value)
    value = re.sub(r"\s+", " ", value).strip(" ·-—:：|")
    return value[:120].strip() or "旅行攻略"

def unresolved_edit_failures(working_receipts) -> list:
    """本 Run 尚未被成功编辑覆盖的失败修改（来自真实工具回执，非模型声明）。

    需求版本更新成功回执后标记 stale 的旧失败不计入当前阻断项。
    """
    from Agent.runtime.loop.support import active_unresolved_edit_failures
    return active_unresolved_edit_failures(working_receipts)


def ensure_no_unresolved_edits(working_receipts) -> None:
    """复合请求正确性：本轮还有未保存成功的修改时不得生成/保存报告。

    只看真实回执与目标覆盖（见 steps._edit_call_targets）：无关的成功
    编辑不能抹掉未完成的修改；Ask 恢复后的回执同样保留在 Run 状态里。
    """
    failures = unresolved_edit_failures(working_receipts)
    if not failures:
        return
    last = failures[-1]
    targets = [str(item) for item in (last.get("targets") or ())][:4]
    raise _error(
        ErrorCode.VALIDATION_ERROR,
        "本轮还有未成功保存的行程修改，不能基于未完成的修改生成或保存报告；"
        "请先修正并保存这些修改，或如实告知用户哪些修改未完成后再结束本轮。",
        details={"kind": "report_unresolved_edits",
                 "failed_count": len(failures),
                 "failed_targets": targets,
                 "next_step": "按失败回执逐项修正并成功保存，或向用户如实说明未完成的修改；"
                              "不要把未保存的改动写成已落实。"})


class ReportDeliveryService:
    """报告操作激活 + 融合版保存 + 现有 Artifact 投影。"""

    def __init__(self, persistence):
        self.persistence = persistence
        self.operations = persistence.report_store

    def _edit_base(self, operation, actor):
        # 只读操作激活时锁定的上一版。最终并发检查仍在 publish 的事务中完成。
        key = operation.get("expected_latest_report_id")
        if not key:
            raise _error(ErrorCode.VALIDATION_ERROR, "没有上一版攻略，无法局部修改")
        base = self.persistence.artifact_store.get(key, actor)
        if (base.artifact_id != key or base.owner_user_id != actor
                or base.thread_id != operation["thread_id"] or base.plan_id != operation["plan_id"]
                or base.revision_id != operation["source_revision_id"]
                or base.metadata.get("requirements_version") != operation["requirements_version"]):
            raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "攻略来源已变化，不能将旧解说直接套用到新行程")
        source = base.request_parameters.get("commentary")
        if not isinstance(source, Mapping) or not all(isinstance(v, str) for v in source.values()):
            raise _error(ErrorCode.VALIDATION_ERROR, "旧版没有可编辑章节，无法保证其余原文不变，请勿自动重写")
        scope = operation["goal"]["edit_sections"]
        if not set(scope) <= set(source) | {"title"} or len(set(scope)) != len(scope):
            raise _error(ErrorCode.VALIDATION_ERROR, "指定的编辑章节不存在或重复")
        return base

    def _edit_requirements(self, base, actor):
        """纯文案编辑沿用发布该版本的冻结目标，不能让模型重新概括。"""
        key = base.metadata.get("operation_id")
        previous = self.operations.get(key, actor) if key else None
        if (not previous or previous["status"] != "saved"
                or previous["operation_id"] != key or previous["result_artifact_id"] != base.artifact_id
                or previous["thread_id"] != base.thread_id or previous["plan_id"] != base.plan_id
                or previous["source_revision_id"] != base.revision_id
                or previous["requirements_version"] != base.metadata["requirements_version"]
                or "core_requirements" not in previous["goal"]):
            raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "无法核对上一版攻略的核心要求，请勿自动重写")
        return previous["goal"]["core_requirements"]

    def _operation_view(self, operation, *, base=None):
        view = public_operation(operation)
        scope = operation["goal"].get("edit_sections")
        if scope and operation["status"] == "open":
            base = base or self._edit_base(operation, operation["owner_user_id"])
            source = base.request_parameters["commentary"]
            limit = min(1600, 4000 // max(1, len(scope) - int("title" in scope)))
            view["edit_sections"] = {
                key: {"text": source[key][:limit], "truncated": len(source[key]) > limit}
                for key in scope if key != "title"}
            view["title"] = base.metadata.get("title")
        return view

    def activate(self, *, actor, thread_id, run_id, execution_token, expected_revision_id,
                 expected_requirements_version, purpose, core_requirements=(), request_key=None,
                 supersedes_operation_id=None, goal_pending=False, style=None,
                 working_receipts=None, edit_sections=None):
        source_message_id = f"msg-{run_id}-u"

        ensure_no_unresolved_edits(working_receipts)

        def _goal(style_value):
            payload = dict(
                purpose=purpose, source_message_id=source_message_id,
                core_requirements=list(core_requirements), edit_sections=edit_sections,
                style=style_value or "professional-handbook")
            return ReportGoal.model_validate_json(json.dumps(payload, ensure_ascii=False))

        def _comparable(goal_value):
            # 旧操作可能带有已退役的 edit_outcome 字段；比较目标时忽略它。
            data = dict(goal_value or {})
            data.pop("edit_outcome", None)
            return data

        parent = None
        if supersedes_operation_id:
            parent = self.operations.get(supersedes_operation_id, actor)
            if parent["thread_id"] != thread_id or parent["run_id"] != run_id:
                raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "来源重绑定须保持同一请求与核心目标")
            if parent["status"] != "open":
                raise _error(ErrorCode.PLAN_REVISION_CONFLICT,
                             "来源重绑定只适用于进行中的报告操作；"
                             "已保存或已结束的操作请直接发起新的生成或更新请求")
            # 已形成的目标是冻结的：重绑定只更换来源，不要求模型重新抄写
            # core_requirements。省略时沿用父操作；显式改写仍会被拒绝。
            if ((not core_requirements or edit_sections) and parent.get("goal_state") == "formed"
                    and purpose == (parent.get("goal") or {}).get("purpose")):
                core_requirements = list((parent.get("goal") or {}).get("core_requirements") or ())
        goal = _goal(style or (parent.get("goal") or {}).get("style") if parent else style)
        goal_dump = goal.model_dump(mode="json", exclude_none=True)
        request_key = request_key or f"message:{source_message_id}:report"
        if supersedes_operation_id:
            if parent["goal_state"] == "pending":
                # pending 父操作尚未形成目标；rebase 同时完成首次形成，
                # 但用户选定的用途不能改，且终态 pending 不能被补形成。
                if parent["status"] != "open" or parent["goal"].get("purpose") != purpose:
                    fixed = (parent.get("goal") or {}).get("purpose")
                    raise _error(ErrorCode.PLAN_REVISION_CONFLICT,
                        f"来源重绑定须保持同一请求与用途（用户已固定 {fixed}）；"
                        "已结束的操作不能形成目标")
            elif _comparable(parent["goal"]) != goal_dump:
                raise _error(ErrorCode.PLAN_REVISION_CONFLICT,
                    "来源重绑定须保持同一请求、用途与核心目标；"
                    "只改 expected_revision_id/expected_draft_version，不要改写用户要求")
            request_key = "rebase:" + hashlib.sha256(json.dumps([request_key, expected_revision_id,
                expected_requirements_version], separators=(",", ":")).encode()).hexdigest()
        existing = self.operations.find_request(thread_id, actor, request_key)
        if existing is None and not supersedes_operation_id:
            # 请求键只存在于首个 HTTP 请求的执行上下文,resume 后可能丢失:
            # 同 Run 已有 open 操作时复用它,而不是按兜底键再造第二个操作。
            # 显式 rebase(supersedes_operation_id 非空)的前提恰是父操作仍
            # open 且来源已变——不得走兜底,否则会被来源一致性校验拒绝、
            # 封死 rebase 路径。兜底命中也要求显式来源版本,防止绕过
            # revision 校验复用旧来源的操作。
            if expected_revision_id is not None:
                existing = self.operations.find_open_for_run(thread_id, actor, run_id)
        if existing:
            # 局部编辑重试沿用首次冻结的目标，不再读取可能变化的最新版本。
            if edit_sections and existing["goal_state"] == "formed":
                core_requirements = existing["goal"]["core_requirements"]
            goal = _goal(style or (existing.get("goal") or {}).get("style"))
            goal_dump = goal.model_dump(mode="json", exclude_none=True)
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
                if _comparable(existing["goal"]) != goal_dump:
                    raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "同一报告请求不能改换输入或核心目标")
                return self._operation_view(existing)
            if existing["status"] != "open" or goal_pending:
                # 终态不补形成；服务端重复激活也不替模型声明空目标。
                return self._operation_view(existing)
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
            base = self._edit_base({**existing, "goal": goal_dump}, actor) if edit_sections else None
            if base:
                core_requirements = self._edit_requirements(base, actor)
            formed = self.operations.form_goal(existing["operation_id"], actor=actor,
                run_id=run_id, execution_token=execution_token, purpose=purpose,
                core_requirements=core_requirements,
                style=(base.metadata.get("style") if base else style) or (existing.get("goal") or {}).get("style"),
                **({"edit_sections": edit_sections} if edit_sections else {}))
            return self._operation_view(formed, base=base)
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
        # 先校验可编辑基线，避免错误章节或历史报告留下无法履行的已冻结目标。
        base = None
        if edit_sections:
            base = self._edit_base(dict(thread_id=thread_id, plan_id=plan.plan_id,
                expected_latest_report_id=plan.latest_report_id, source_revision_id=revision.revision_id,
                requirements_version=draft.version, goal=goal_dump), actor)
            core_requirements = self._edit_requirements(base, actor)
            goal = _goal(base.metadata.get("style"))
        operation = self.operations.begin(actor=actor, thread_id=thread_id, plan_id=plan.plan_id,
            request_key=request_key, source_revision_id=revision.revision_id,
            requirements_version=draft.version, expected_latest_report_id=plan.latest_report_id,
            goal=goal, run_id=run_id, execution_token=execution_token,
            supersedes_operation_id=supersedes_operation_id,
            goal_state="pending" if goal_pending else "formed")
        return self._operation_view(operation, base=base)

    def research_records(self, thread_id, actor, *, plan_payload=None, cutoff=None):
        """公开只读入口：工作稿就绪预测与报告保存使用同一份已验证研究记录。"""
        return self._research_records(
            thread_id, actor, plan_payload=plan_payload, cutoff=cutoff)

    def _research_records(self, thread_id, actor, *, plan_payload=None, cutoff=None):
        """读取本会话研究记录；与就绪预测共用同一读取与来源核验实现。

        有冻结来源时按“引用证据优先、冻结时点补充”读取（长会话下引用证据
        不会因最新记录窗口而丢失，后续新增记录也不改变事实依据）。
        """
        from Agent.orchestration.report.report_readiness import (
            load_report_research_records, load_thread_research_records,
            verify_provider_records,
        )

        store = getattr(self.persistence, "research_store", None)
        if store is None:
            return []
        if plan_payload is not None:
            records = load_report_research_records(
                store, thread_id, actor, plan_payload, cutoff=cutoff)
        else:
            records = load_thread_research_records(store, thread_id, actor)
        return verify_provider_records(records, getattr(self.persistence, "event_store", None))

    def _supplementary_records(self, thread_id, actor, *, cutoff, limit=40):
        """冻结时点之后报告阶段补查的记录（只读、有界；不进入冻结事实）。

        与冻结记录同一来源核验口径：用同 Run 成功 TOOL_RESULT 事件配对，
        元数据显式记录是否完成 provider 核验。
        """
        from Agent.orchestration.report.report_readiness import (
            load_supplementary_research_records,
            verify_provider_records,
        )
        store = getattr(self.persistence, "research_store", None)
        if store is None:
            return []
        records = load_supplementary_research_records(
            store, thread_id, actor, cutoff=cutoff, limit=limit)
        return verify_provider_records(
            records, getattr(self.persistence, "event_store", None))

    def _supplementary_citations(self, records) -> list[dict]:
        from Agent.runtime.session.research_digest import record_citation
        citations, seen = [], set()
        for row in records or ():
            citation = record_citation(row)
            key = (citation.get("source"), citation.get("query"), citation.get("queried_at"))
            if not citation.get("query") or key in seen:
                continue
            seen.add(key)
            citations.append(citation)
        return citations[:8]

    def current_trip_facts(self, operation):
        """报告写作/渲染共用的只读聚合事实；失败返回 None，不伪造。"""
        if not operation or operation.get("status") != "open":
            return None
        try:
            revision = self.persistence.plan_store.get_revision(
                operation["source_revision_id"], operation["owner_user_id"])
            facts = build_simplified_trip_facts(
                revision.payload,
                self._research_records(operation["thread_id"], operation["owner_user_id"],
                                       plan_payload=revision.payload,
                                       cutoff=operation.get("created_at")))
            snapshot = operation.get("requirements_snapshot")
            requirements = snapshot.get("requirements") if isinstance(snapshot, Mapping) else None
            budget = requirements.get("budget_range") if isinstance(requirements, Mapping) else None
            if isinstance(budget, Mapping):
                budget = budget.get("value")
            if isinstance(facts, dict):
                facts["budget"] = {"value": budget}
            return facts
        except Exception as exc:  # noqa: BLE001 — 聚合失败不阻断任务
            _LOG.warning("trip facts skipped (%s)", type(exc).__name__)
            return None

    def current_report_conflicts(self, operation):
        """报告写作前可见的冻结行程冲突；失败只返回空，不阻断报告任务。"""
        if not operation or operation.get("status") != "open":
            return []
        try:
            revision = self.persistence.plan_store.get_revision(
                operation["source_revision_id"], operation["owner_user_id"])
            records = self._research_records(
                operation["thread_id"], operation["owner_user_id"],
                plan_payload=revision.payload, cutoff=operation.get("created_at"))
            facts = build_simplified_trip_facts(revision.payload, records)
            days = build_simplified_days(revision.payload, records, facts=facts)
            conflicts = [{"day": day["day"], "activity_title": item["title"],
                          "message": item["opening_warning"],
                          "optional": bool(item.get("optional")), "scope": "frozen"}
                         for day in days
                         for item in (*day["items"], *day.get("inactive_items", ()))
                         if item.get("opening_warning")]
            for row in ((facts.get("route") or {}).get("route_time_conflicts") or []):
                conflicts.append({
                    "day": row.get("day"),
                    "activity_title": row.get("title"),
                    "message": row.get("message"),
                    "optional": False,
                    "scope": "frozen",
                })
            supplementary = self._supplementary_records(
                operation["thread_id"], operation["owner_user_id"],
                cutoff=operation.get("created_at"))
            for row in detect_supplementary_conflicts(
                    revision.payload, records, supplementary, facts=facts):
                conflicts.append({**row, "scope": "supplementary"})
            return conflicts
        except Exception as exc:  # noqa: BLE001 — 冲突提示失败不阻断任务
            _LOG.warning("report conflict digest skipped (%s)", type(exc).__name__)
            return []

    def save_simplified(self, *, operation_id, actor, thread_id, run_id, execution_token,
                        title=None, content=None, edits=None, is_cancelled, working_receipts=None,
                        actor_display_name=None):
        """合并局部修改或解析完整解说，服务端渲染事实并走现有 publish。

        不生成 ReportNotes、不调用独立审阅；来源/版本/幂等仍由
        ``MySqlReportStore.publish`` 的 CAS 与执行租约保证。
        ``actor_display_name`` 仅用于归档键的用户名段（读失败/缺省时
        归档退化为仅用户ID，不影响业务链路）。
        """
        operation = self.operations.get(operation_id, actor)
        if operation["thread_id"] != thread_id:
            raise _error(ErrorCode.THREAD_FORBIDDEN, "报告操作不属于当前会话")
        if operation["status"] == "saved":
            return self.result(operation)
        if operation["goal_state"] != "formed":
            raise _error(ErrorCode.VALIDATION_ERROR,
                "报告目标尚未形成，不能生成报告；先调用 begin_report_task 声明核心目标")
        if (operation["run_id"] != run_id
                or operation["execution_token"] != execution_token):
            raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "报告执行尝试已失效")
        if callable(is_cancelled) and is_cancelled():
            raise _error(ErrorCode.RUN_CANCELLED, "报告生成已取消")
        ensure_no_unresolved_edits(working_receipts)
        text = str(content or "").strip()
        if not (operation.get("goal") or {}).get("edit_sections"):
            if edits is not None:
                raise _error(ErrorCode.VALIDATION_ERROR, "局部修改需要先在 begin_report_task 指定 edit_sections")
            if not text:
                raise _error(ErrorCode.VALIDATION_ERROR, "报告正文为空")
            if len(text) > 60000:
                raise _error(ErrorCode.VALIDATION_ERROR, "报告正文过长，请压缩到 60000 字以内")
        revision = self.persistence.plan_store.get_revision(
            operation["source_revision_id"], actor)
        plan_payload = revision.payload
        plan = ActivityPlan.from_payload(plan_payload)
        goal = ReportGoal.model_validate_json(
            json.dumps(operation["goal"], ensure_ascii=False))
        cutoff = operation.get("created_at")
        style = goal.style
        if goal.edit_sections:
            base = self._edit_base(operation, actor)
            if content is not None or ("title" in goal.edit_sections) != (title is not None):
                raise _error(ErrorCode.VALIDATION_ERROR, "局部修改不得传全文，只有指定 title 时才需传新标题")
            style = base.metadata.get("style") or style
            cutoff = base.metadata.get("frozen_research_cutoff") or cutoff
            try:
                sections = edit_commentary(base.request_parameters["commentary"], goal.edit_sections,
                                           edits or (), required_days=len(plan.days))
            except ValueError as exc:
                raise _error(ErrorCode.VALIDATION_ERROR, str(exc),
                             details={"kind": "report_edit_conflict"}) from None
            title = title if title is not None else base.metadata.get("title")
        else:
            try:
                sections = parse_simplified_commentary(text, required_days=len(plan.days))
            except ValueError as exc:
                raise _error(ErrorCode.VALIDATION_ERROR, str(exc), details={
                    "kind": "report_content_structure",
                    "next_step": "按 `## 总览`、`### 第 N 天`、`## 住宿`、`## 预算`、"
                                 "`## 出发前清单`、`## 出发前确认` 的章节结构补齐后重试。"}) from None
        if not isinstance(title, str) or not title.strip():
            raise _error(ErrorCode.VALIDATION_ERROR, "报告标题不能为空")
        clean_title = _clean_report_title(title)
        research = self._research_records(thread_id, actor, plan_payload=plan_payload,
                                          cutoff=cutoff)
        facts = build_simplified_trip_facts(plan_payload, research)
        days = build_simplified_days(plan_payload, research, facts=facts)
        supplementary = self._supplementary_records(thread_id, actor, cutoff=cutoff)
        supplementary_conflicts = detect_supplementary_conflicts(
            plan_payload, research, supplementary, facts=facts)
        assessment, assessment_details = assess_simplified_report(plan, days, goal, facts=facts)
        if supplementary_conflicts:
            core_supp = [row for row in supplementary_conflicts
                         if not row.get("optional")]
            optional_supp = [row for row in supplementary_conflicts
                             if row.get("optional")]
            details = dict(assessment_details or {})
            details["supplementary_conflicts"] = core_supp
            details["optional_supplementary_conflicts"] = optional_supp
            if core_supp:
                # 补查发现核心冲突：不能保持最终/完成口径；冻结行程事实不变。
                assessment = "needs_decision"
                details["reason"] = "supplementary_research_conflict"
            assessment_details = details
        supplementary_view = {
            "records": self._supplementary_citations(supplementary),
            "conflicts": supplementary_conflicts,
        }
        requirements = (operation.get("requirements_snapshot") or {}).get("requirements")
        if style == "travel-magazine":
            html = render_magazine_report_html(
                days, sections, title=clean_title,
                meta=build_simplified_meta(plan_payload, requirements, facts=facts),
                assessment=assessment, purpose=goal.purpose,
                facts=facts, requirements=requirements,
                supplementary=supplementary_view)
            template_version = MAGAZINE_TEMPLATE_VERSION
        else:
            html = render_professional_report_html(
                days, sections, title=clean_title,
                meta=build_simplified_meta(plan_payload, requirements, facts=facts),
                assessment=assessment, purpose=goal.purpose,
                facts=facts, requirements=requirements,
                supplementary=supplementary_view)
            template_version = PROFESSIONAL_TEMPLATE_VERSION
        if callable(is_cancelled) and is_cancelled():
            raise _error(ErrorCode.RUN_CANCELLED, "报告生成已取消")
        supplementary_metadata = [
            {"record_id": row.get("record_id"),
             "source": row.get("source") or row.get("tool_name"),
             "queried_at": row.get("queried_at"),
             "run_id": row.get("run_id"),
             "provider_verified": bool(row.get("provider_verified"))}
            for row in supplementary[:50] if isinstance(row, Mapping)]
        issue_counts = _report_issue_counts(
            plan, facts, days, supplementary_conflicts)
        result = self.operations.publish(
            operation_id=operation_id, actor=actor, run_id=run_id,
            execution_token=execution_token, content=html,
            request_parameters={"commentary": commentary_snapshot(sections)},
            actor_display_name=actor_display_name,
            metadata={"title": clean_title,
                      "style": style,
                      "template_version": template_version,
                      "generator": "simplified-hybrid",
                      "purpose": goal.purpose,
                      "assessment_label": assessment_label(assessment, goal.purpose),
                      "frozen_research_cutoff": cutoff,
                      "supplementary_research": supplementary_metadata,
                      "supplementary_conflict_count": len(supplementary_conflicts),
                      "issue_counts": issue_counts,
                      "fact_provenance": {
                          "route_status": (facts.get("route") or {}).get("status"),
                          "route_transport_count":
                              (facts.get("route") or {}).get("transport_count", 0),
                          "route_verified_count":
                              (facts.get("route") or {}).get("verified_count", 0),
                          "route_distance_count":
                              (facts.get("route") or {}).get("distance_count", 0),
                          "route_duration_count":
                              (facts.get("route") or {}).get("duration_count", 0),
                          "route_advisory_count":
                              (facts.get("route") or {}).get("advisory_count", 0),
                          "route_provider_verified_count":
                              (facts.get("route") or {}).get("provider_verified_count", 0),
                          "route_synthetic_count":
                              (facts.get("route") or {}).get("synthetic_count", 0),
                          "route_unknown_count":
                              (facts.get("route") or {}).get("unknown_count", 0),
                      },
                      "content_sha256": hashlib.sha256(html.encode("utf-8")).hexdigest()},
            assessment=assessment)
        if result["status"] != "saved":
            raise _error(ErrorCode.PLAN_REVISION_CONFLICT,
                "报告未保存：工作稿来源或执行尝试已失效，请读取最新工作稿后重新生成。",
                details={"reason": result.get("reason_code") or result["status"]})
        self._project_saved(result)
        response = self.result(result)
        response.update(assessment_details=assessment_details,
                        trip_facts=facts, generator="simplified-hybrid",
                        supplementary_research_count=len(supplementary))
        return response

    def _project_saved(self, operation, *, reconciled=False):
        """Rebuild the event projection from its immutable business owner."""
        artifact_id = operation["result_artifact_id"]
        if any(event.type is EventType.REPORT_SAVED
               and event.payload.get("operation_id") == operation["operation_id"]
               and event.payload.get("artifact_id") == artifact_id
               for event in self.persistence.event_store.list_events(operation["run_id"])):
            return
        payload = {key: value for key, value in self.result(operation).items()
            if key in {"operation_id", "plan_id", "source_revision_id", "artifact_id",
                       "report_version", "assessment", "content_url"}}
        if reconciled:
            payload["reconciled"] = True
        RuntimeEventProjector(self.persistence.event_store).emit(run_id=operation["run_id"],
            thread_id=operation["thread_id"], type=EventType.REPORT_SAVED,
            payload=payload, correlation_id=operation["operation_id"])

    def result(self, operation):
        response = public_operation(operation)
        if operation["status"] == "saved":
            artifact = self.persistence.artifact_store.get(
                operation["result_artifact_id"], operation["owner_user_id"])
            response.update(artifact_id=artifact.artifact_id,
                report_version=artifact.metadata.get("report_version"),
                assessment_label=(artifact.metadata.get("assessment_label")
                                  or response.get("assessment_label")),
                issue_counts=artifact.metadata.get("issue_counts"),
                content_url=f"/api/v1/artifacts/{artifact.artifact_id}/content",
                report_ready=True, saved=True)
        else:
            response.update(report_ready=False, saved=False)
        return response
