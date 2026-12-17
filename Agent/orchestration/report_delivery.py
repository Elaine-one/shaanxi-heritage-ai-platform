"""简化融合版报告交付命令；表达由主 Agent 写，保存仍走现有 ReportOperation。"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Mapping

from Agent.core.contracts import ErrorCode, EventType
from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.itinerary.working_plan import delivery_status, working_snapshot
from Agent.domain.plan_artifacts.report_operation import ReportGoal, public_operation
from Agent.orchestration.magazine_report import (
    MAGAZINE_TEMPLATE_VERSION,
    render_magazine_report_html,
)
from Agent.orchestration.professional_report import (
    PROFESSIONAL_TEMPLATE_VERSION,
    render_professional_report_html,
)
from Agent.orchestration.simplified_report import (
    assess_report as assess_simplified_report,
    build_report_days as build_simplified_days,
    build_report_meta as build_simplified_meta,
    build_trip_facts as build_simplified_trip_facts,
    parse_commentary as parse_simplified_commentary,
)
from Agent.runtime import HarnessRuntimeError
from Agent.runtime.events import RuntimeEventProjector
from Agent.runtime.planning_intent import edit_requested
from Agent.runtime.tool_names import EDIT_TOOL_NAMES, READ_WORKING_DRAFT

_LOG = logging.getLogger(__name__)


def _error(code, message, *, details=None):
    return HarnessRuntimeError.from_error(code=code, message=message, details=details)

class ReportDeliveryService:
    """报告操作激活 + 融合版保存 + 现有 Artifact 投影。"""

    def __init__(self, persistence):
        self.persistence = persistence
        self.operations = persistence.report_store

    def _run_tool_outcomes(self, run_id):
        """只读本 Run 已落库的工具结果，证明编辑/读取是否真实发生。"""
        event_store = getattr(self.persistence, "event_store", None)
        if event_store is None or not run_id:
            return {"edits": [], "read_draft": False, "has_edit_attempt": False,
                    "has_successful_edit": False, "last_edit_ok": False,
                    "last_edit_failed": False}
        reader = getattr(event_store, "list_tool_results", None)
        try:
            events = (reader(run_id) if callable(reader)
                      else event_store.list_events(run_id))
        except Exception:  # noqa: BLE001 — 证据读取失败按无证据（fail-closed）
            events = []
        edits = []
        read_draft = False
        for event in events or ():
            if getattr(event, "type", None) not in (EventType.TOOL_RESULT, "tool_result"):
                continue
            payload = getattr(event, "payload", None) or {}
            if not isinstance(payload, Mapping):
                continue
            name = str(payload.get("name") or "")
            ok = payload.get("ok") is True
            if name in EDIT_TOOL_NAMES:
                edits.append((name, ok))
            elif name == READ_WORKING_DRAFT and ok:
                read_draft = True
        return {
            "edits": edits,
            "read_draft": read_draft,
            "has_edit_attempt": bool(edits),
            # 已有成功编辑即满足“修改已落稿”；之后的失败尝试（例如报告阶段
            # 拒绝非法的同批编辑）不推翻已保存版本，否则用户会被卡死在只读阶段。
            "has_successful_edit": any(ok for _, ok in edits),
            "last_edit_ok": bool(edits and edits[-1][1]),
            "last_edit_failed": bool(edits and not edits[-1][1]),
        }

    def _resolve_request_edit_outcome(self, *, run_id, user_input, declared=None):
        """“修改后生成攻略”请求：激活前核对本 Run 编辑回执，不静默用旧版本。"""
        if not edit_requested(user_input):
            return None
        if declared not in (None, "applied", "already_satisfied"):
            raise _error(ErrorCode.VALIDATION_ERROR,
                         "edit_outcome 只能是 applied 或 already_satisfied",
                         details={"kind": "report_edit_outcome_invalid"})
        evidence = self._run_tool_outcomes(run_id)
        if declared == "already_satisfied" and not evidence["has_edit_attempt"]:
            if not evidence["read_draft"]:
                raise _error(
                    ErrorCode.VALIDATION_ERROR,
                    "当前请求要求先修改或确认行程；请先读取当前工作稿，"
                    "如已满足用户要求再以 edit_outcome=already_satisfied 激活报告。",
                    details={"kind": "report_requires_edit_first",
                             "next_step": "先 read_working_draft 核对当前安排；"
                                          "若确实已满足，再次调用 begin_report_task 并传 "
                                          "edit_outcome=\"already_satisfied\"。"})
            return "already_satisfied"
        if evidence["has_successful_edit"]:
            return "applied"
        if evidence["has_edit_attempt"]:
            raise _error(
                ErrorCode.VALIDATION_ERROR,
                "本轮行程修改尝试尚未保存成功，不能基于未完成修改生成报告；"
                "请先修正并成功保存，或如实向用户说明并等待确认。",
                details={"kind": "report_requires_work_draft_update",
                         "next_step": "修正失败的编辑并成功保存最新工作稿，再重新生成报告。"})
        raise _error(
            ErrorCode.VALIDATION_ERROR,
            "当前请求要求先修改行程再生成攻略，但本 Run 还没有成功保存的修改；"
            "请先完成修改并保存最新工作稿。若当前工作稿已满足用户要求，"
            "请读取核对后传 edit_outcome=\"already_satisfied\"。",
            details={"kind": "report_requires_edit_first",
                     "next_step": "先调用编辑工具完成并保存用户要求的修改；"
                                  "若确认已满足，读取工作稿后传 edit_outcome=\"already_satisfied\"。"})

    def _check_save_edit_outcome(self, *, operation, run_id, user_input):
        if not edit_requested(user_input):
            return
        goal = operation.get("goal") or {}
        outcome = goal.get("edit_outcome")
        evidence = self._run_tool_outcomes(run_id)
        if outcome == "already_satisfied" and not evidence["has_edit_attempt"]:
            if not evidence["read_draft"]:
                raise _error(
                    ErrorCode.VALIDATION_ERROR,
                    "报告请求包含行程修改，但本 Run 没有成功保存的修改证据；"
                    "不能用旧版本生成并声称已按要求完成。",
                    details={"kind": "report_requires_work_draft_update",
                             "next_step": "回到规划对话修改并保存最新工作稿后再生成报告。"})
            return
        if outcome == "applied":
            if not evidence["has_successful_edit"]:
                raise _error(
                    ErrorCode.VALIDATION_ERROR,
                    "报告请求包含行程修改，但本 Run 没有成功保存的修改回执；"
                    "不能用旧版本生成并声称已按要求完成。",
                    details={"kind": "report_requires_work_draft_update",
                             "next_step": "先完成并保存用户要求的修改，再重新生成报告。"})
            return
        if evidence["has_successful_edit"]:
            return
        raise _error(
            ErrorCode.VALIDATION_ERROR,
            "用户要求修改行程事实（价格/时间/地点/交通/活动等），但本 Run 没有成功保存的"
            "工作稿修改。报告阶段不能改工作稿，也不能用旧版本声称已改；请先完成修改并保存，"
            "再重新生成报告。",
            details={"kind": "report_requires_work_draft_update",
                     "next_step": "回到规划对话修改对应活动，确认工作稿更新后重新生成。"})

    @staticmethod
    def _operation_view(operation):
        return public_operation(operation)

    def activate(self, *, actor, thread_id, run_id, execution_token, expected_revision_id,
                 expected_requirements_version, purpose, core_requirements=(), request_key=None,
                 supersedes_operation_id=None, goal_pending=False, style=None,
                 user_input=None, edit_outcome=None):
        source_message_id = f"msg-{run_id}-u"

        def _goal(style_value, edit_outcome_value=None):
            payload = dict(
                purpose=purpose, source_message_id=source_message_id,
                core_requirements=list(core_requirements),
                style=style_value or "professional-handbook")
            if edit_outcome_value is not None:
                payload["edit_outcome"] = edit_outcome_value
            return ReportGoal.model_validate_json(json.dumps(payload, ensure_ascii=False))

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
        resolved_edit_outcome = None
        if user_input is not None:
            resolved_edit_outcome = self._resolve_request_edit_outcome(
                run_id=run_id, user_input=user_input, declared=edit_outcome)
        if resolved_edit_outcome is None and parent is not None:
            resolved_edit_outcome = (parent.get("goal") or {}).get("edit_outcome")
        goal = _goal(style or (parent.get("goal") or {}).get("style") if parent else style,
                     resolved_edit_outcome)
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
        if existing is None and not supersedes_operation_id:
            # 请求键只存在于首个 HTTP 请求的执行上下文,resume 后可能丢失:
            # 同 Run 已有 open 操作时复用它,而不是按兜底键再造第二个操作。
            # 显式 rebase(supersedes_operation_id 非空)的前提恰是父操作仍
            # open 且来源已变——不得走兜底,否则会被来源一致性校验拒绝、
            # 封死 rebase 路径。兜底命中也要求显式来源版本,防止绕过
            # revision 校验复用旧来源的操作。
            if expected_revision_id is not None:
                existing = self.operations.find_open_for_run(thread_id, actor, run_id)
        if existing and style is None:
            # 同一请求重试时允许省略风格：沿用已形成/预激活的风格，不当作改写。
            goal = _goal((existing.get("goal") or {}).get("style"),
                         resolved_edit_outcome or (existing.get("goal") or {}).get("edit_outcome"))
            goal_dump = goal.model_dump(mode="json", exclude_none=True)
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
            formed = self.operations.form_goal(existing["operation_id"], actor=actor,
                run_id=run_id, execution_token=execution_token, purpose=purpose,
                core_requirements=core_requirements,
                style=style or (existing.get("goal") or {}).get("style"),
                edit_outcome=(resolved_edit_outcome
                              or (existing.get("goal") or {}).get("edit_outcome")))
            return self._operation_view(formed)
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
        return self._operation_view(operation)

    def research_records(self, thread_id, actor):
        """公开只读入口：工作稿就绪预测与报告保存使用同一份已验证研究记录。"""
        return self._research_records(thread_id, actor)

    def _research_records(self, thread_id, actor):
        """读取本会话研究记录；与就绪预测共用同一读取与来源核验实现。"""
        from Agent.orchestration.report_readiness import (
            load_thread_research_records, verify_provider_records,
        )

        store = getattr(self.persistence, "research_store", None)
        if store is None:
            return []
        records = load_thread_research_records(store, thread_id, actor)
        return verify_provider_records(records, getattr(self.persistence, "event_store", None))

    def current_trip_facts(self, operation):
        """报告写作/渲染共用的只读聚合事实；失败返回 None，不伪造。"""
        if not operation or operation.get("status") != "open":
            return None
        try:
            revision = self.persistence.plan_store.get_revision(
                operation["source_revision_id"], operation["owner_user_id"])
            facts = build_simplified_trip_facts(
                revision.payload,
                self._research_records(operation["thread_id"], operation["owner_user_id"]))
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
            records = self._research_records(operation["thread_id"], operation["owner_user_id"])
            facts = build_simplified_trip_facts(revision.payload, records)
            days = build_simplified_days(revision.payload, records, facts=facts)
            return [{"day": day["day"], "activity_title": item["title"],
                     "message": item["opening_warning"], "optional": bool(item.get("optional"))}
                    for day in days
                    for item in (*day["items"], *day.get("inactive_items", ()))
                    if item.get("opening_warning")]
        except Exception as exc:  # noqa: BLE001 — 冲突提示失败不阻断任务
            _LOG.warning("report conflict digest skipped (%s)", type(exc).__name__)
            return []

    def save_simplified(self, *, operation_id, actor, thread_id, run_id, execution_token,
                        title, content, is_cancelled, user_input=""):
        """融合版报告核心：模型写完整解说，服务端渲染事实并走现有 publish。

        不生成 ReportNotes、不调用独立审阅；来源/版本/幂等仍由
        ``MySqlReportStore.publish`` 的 CAS 与执行租约保证。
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
        self._check_save_edit_outcome(
            operation=operation, run_id=run_id, user_input=user_input)
        text = str(content or "").strip()
        if not text:
            raise _error(ErrorCode.VALIDATION_ERROR, "报告正文为空")
        if len(text) > 60000:
            raise _error(ErrorCode.VALIDATION_ERROR, "报告正文过长，请压缩到 60000 字以内")
        clean_title = "".join(char for char in str(title or "").strip()
                              if char.isprintable())[:120] or "旅行攻略"
        revision = self.persistence.plan_store.get_revision(
            operation["source_revision_id"], actor)
        plan_payload = revision.payload
        plan = ActivityPlan.from_payload(plan_payload)
        goal = ReportGoal.model_validate_json(
            json.dumps(operation["goal"], ensure_ascii=False))
        try:
            sections = parse_simplified_commentary(text, required_days=len(plan.days))
        except ValueError as exc:
            raise _error(ErrorCode.VALIDATION_ERROR, str(exc), details={
                "kind": "report_content_structure",
                "next_step": "按 `## 总览`、`### 第 N 天`、`## 住宿`、`## 预算`、"
                             "`## 出发前清单`、`## 出发前确认` 的章节结构补齐后重试。"}) from None
        research = self._research_records(thread_id, actor)
        facts = build_simplified_trip_facts(plan_payload, research)
        days = build_simplified_days(plan_payload, research, facts=facts)
        assessment, assessment_details = assess_simplified_report(plan, days, goal, facts=facts)
        requirements = (operation.get("requirements_snapshot") or {}).get("requirements")
        style = goal.style or "professional-handbook"
        if style == "travel-magazine":
            html = render_magazine_report_html(
                days, sections, title=clean_title,
                meta=build_simplified_meta(plan_payload, requirements, facts=facts),
                assessment=assessment, facts=facts, requirements=requirements)
            template_version = MAGAZINE_TEMPLATE_VERSION
        else:
            html = render_professional_report_html(
                days, sections, title=clean_title,
                meta=build_simplified_meta(plan_payload, requirements, facts=facts),
                assessment=assessment, facts=facts, requirements=requirements)
            template_version = PROFESSIONAL_TEMPLATE_VERSION
        if callable(is_cancelled) and is_cancelled():
            raise _error(ErrorCode.RUN_CANCELLED, "报告生成已取消")
        result = self.operations.publish(
            operation_id=operation_id, actor=actor, run_id=run_id,
            execution_token=execution_token, content=html,
            metadata={"title": clean_title,
                      "style": style,
                      "template_version": template_version,
                      "generator": "simplified-hybrid",
                      "fact_provenance": {
                          "route_status": (facts.get("route") or {}).get("status"),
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
                        trip_facts=facts, generator="simplified-hybrid")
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
                content_url=f"/api/v1/artifacts/{artifact.artifact_id}/content",
                report_ready=True, saved=True)
        else:
            response.update(report_ready=False, saved=False)
        return response
