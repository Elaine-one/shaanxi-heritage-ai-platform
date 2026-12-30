# -*- coding: utf-8 -*-
"""需求增量更新后的行程影响判定与增量核对。

职责：在草稿需求版本已推进后，判断既有工作稿是否仍可作为最新条件的
基线：
- 仅来源/依据、等值表达或空字段暂置状态变化 → 同步需求版本，不改行程内容；
- 任意实质条件值变化（含预算、节奏、同行人数等软条件）→ 保持
  ``needs_itinerary_review``，由 Agent 读取工作稿核对后局部调整并保存，
  或确认无需修改（``confirm=True``）后再生成攻略。
"""
from __future__ import annotations

import uuid
from datetime import date, timedelta

from Agent.core.contracts import ErrorCode, RevisionStatus
from Agent.core.contracts.errors import HarnessRuntimeError
from Agent.core.contracts.immutable import unfreeze_json
from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.itinerary.working_plan import working_view
from Agent.domain.itinerary.visit_scope import VisitScope
from Agent.domain.plan_artifacts.plan import PlanRevision
from Agent.domain.planning_draft.requirements_impact import requirement_changes

__all__ = ["reconcile_working_plan"]


def _summary(impact: dict) -> dict:
    return {
        "changed_fields": list(impact["changed_fields"]),
        "source_only_fields": list(impact["source_only_fields"]),
        "lifecycle_only_fields": list(impact["lifecycle_only_fields"]),
        "auto_synced_fields": list(impact["auto_synced_fields"]),
        "review_fields": list(impact["review_fields"]),
        "soft_review_fields": list(impact.get("soft_review_fields") or ()),
        "structural_review_fields": list(impact.get("structural_review_fields") or ()),
        "requires_itinerary_review": bool(impact["requires_itinerary_review"]),
    }


def _empty_impact() -> dict:
    return {
        "changed_fields": [], "source_only_fields": [], "lifecycle_only_fields": [],
        "auto_synced_fields": [], "review_fields": [],
        "soft_review_fields": [], "structural_review_fields": [],
        "requires_itinerary_review": False,
    }


def _delivery_for(draft, plan_store, plan_id: str, revision, itinerary) -> dict | None:
    try:
        plan_after = plan_store.get_plan(plan_id, draft.actor_user_id)
        view = working_view(draft, plan_after, revision, itinerary)
        delivery = dict(view.get("delivery") or {})
    except Exception:  # noqa: BLE001 — 回执摘要缺失不回滚已完成的同步
        return None
    blockers = [
        str(item.get("code") or "") for item in (delivery.get("blockers") or [])
        if isinstance(item, dict)
    ]
    return {
        "can_generate_report": bool(delivery.get("can_generate_report")),
        "report_readiness": delivery.get("report_readiness"),
        "itinerary_state": delivery.get("itinerary_state"),
        "state_label": delivery.get("state_label"),
        "missing_day_indices": list(view.get("missing_day_indices") or ()),
        "blockers": blockers,
    }


def _confirmation_date_mismatch(draft, itinerary) -> tuple[str, list[str]] | None:
    """用户明确给出出发日期时，工作稿日期必须已对齐才允许确认。"""
    if draft is None or itinerary is None or not getattr(itinerary, "days", ()):
        return None
    required = draft.requirements.value_of("plan_date")
    source = draft.requirements.source_of("plan_date")
    if (not required or source not in {"user_input", "choice_card"}):
        return None
    try:
        start = date.fromisoformat(str(required))
    except ValueError:
        return None
    issues: list[str] = []
    if itinerary.departure_date is not None and itinerary.departure_date != str(required):
        issues.append(f"出发日记录为 {itinerary.departure_date}（应为 {required}）")
    dated_days = [day for day in itinerary.days if day.plan_date]
    if not dated_days and itinerary.departure_date is None:
        issues.append("逐日日期尚未按出发日期标注")
    for day in dated_days:
        expected = (start + timedelta(days=day.day_index - 1)).isoformat()
        if day.plan_date != expected:
            issues.append(
                f"第 {day.day_index} 天记录为 {day.plan_date}（应为 {expected}）")
    return (str(required), issues) if issues else None


def _confirmation_blocker(delivery: dict | None, base: dict, *,
                          draft=None, itinerary=None) -> dict | None:
    """确认现有行程前的确定性一致性核对：日期未覆盖等事实不得说成已核对。"""
    requested = draft.requirements.value_of("travel_days") if draft else None
    if itinerary is not None and requested is not None:
        extra = [day.day_index for day in itinerary.days
                 if day.day_index > requested and day.items]
        if extra:
            days = "、".join(map(str, extra))
            return {
                "status": "needs_itinerary_review", **base,
                "reason": "itinerary_exceeds_requested_days",
                "message": f"最新行程为 {requested} 天，第 {days} 天仍有超出范围的活动。",
                "next_step": "读取工作稿，核对需要保留的活动并按最新天数调整保存，再生成攻略。",
            }
    if itinerary is not None:
        outside = [row for row in itinerary.scope_findings()
                   if row.code in {"outside_visit_window", "self_arranged_conflict"}]
        if outside:
            return {"status": "needs_itinerary_review", **base,
                    "reason": outside[0].code, "message": "；".join(row.message for row in outside[:4]),
                    "next_step": "请按最新时段和自理范围调整活动，再保存行程。"}
    date_mismatch = _confirmation_date_mismatch(draft, itinerary)
    if date_mismatch is not None:
        required, issues = date_mismatch
        return {
            "status": "needs_itinerary_review", **base,
            "reason": "itinerary_date_mismatch",
            "message": (
                f"最新出发日期为 {required}，但当前行程日期尚未对齐："
                + "；".join(issues) + "。不能确认已按最新条件核对。"),
            "next_step": (
                f"读取当前工作稿，把每日日期按出发日期 {required} 对齐并保存"
                "（如整日替换时带上计划日期），再生成攻略；不要直接确认或"
                "声称日期已更新。"),
        }
    if not delivery:
        return None
    missing = list(delivery.get("missing_day_indices") or ())
    state = delivery.get("itinerary_state")
    if not missing and state not in {"empty", "needs_review"}:
        return None
    if missing:
        days = "、".join(str(day) for day in missing)
        message = f"当前行程尚未覆盖最新条件要求的全部日期（缺第 {days} 天），不能确认已核对。"
        next_step = (f"读取当前工作稿，补齐第 {days} 天的安排或按最新条件调整后保存，"
                     "再生成攻略；不要直接确认或生成报告。")
    else:
        message = "当前行程还没有可确认的安排，不能确认已按最新条件核对。"
        next_step = "读取当前工作稿，先保存可用的行程安排，再生成攻略。"
    return {
        "status": "needs_itinerary_review", **base,
        "reason": "itinerary_incomplete",
        "message": message,
        "next_step": next_step,
    }


def _reconciled_result(*, base: dict, revision, delivery: dict | None,
                       draft, message: str, next_step: str) -> dict:
    can_generate = delivery.get("can_generate_report") if delivery else None
    if delivery and not can_generate:
        message = ("已同步需求版本；当前行程仍有报告阻塞项，尚不能直接生成攻略。")
        next_step = ("查看规划快照中的阻塞原因，先按提示完善后再生成攻略；"
                     "无需因本次条件变化重排行程。")
    elif not delivery:
        message = "已同步现有行程版本。"
        next_step = "以最新规划状态为准，继续完善或生成攻略。"
    return {
        "status": "reconciled", **base,
        "working_revision_id": revision.revision_id,
        "requirements_version": draft.version,
        "delivery": delivery,
        "message": message,
        "next_step": next_step,
    }


def _load_working_plan(plan_store, draft, actor_user_id):
    """返回 (plan, None) 或 (None, 失败结论)。"""
    try:
        plans = list(plan_store.list_plans_by_thread(draft.thread_id, actor_user_id))
    except Exception:  # noqa: BLE001 — 不阻断草稿保存，转为显式待核对
        return None, {
            "status": "needs_itinerary_review",
            "reason": "plan_store_unavailable",
            "message": "条件已保存，但当前行程核对状态暂无法读取。",
            "next_step": "先读取当前工作稿核对行程状态，再生成攻略。",
        }
    working = [plan for plan in plans
               if getattr(plan, "working_revision_id", None)]
    if len(working) > 1:
        return None, {
            "status": "needs_itinerary_review",
            "reason": "multiple_plans",
            "message": "当前会话存在多个工作计划，无法确定要同步的行程。",
            "next_step": "先读取当前工作稿确认目标行程，必要时向用户确认后再调整保存。",
        }
    if not working:
        return None, {
            "status": "not_applicable",
            "message": "当前会话还没有已保存行程，无需同步旧行程。",
        }
    return working[0], None


def _confirm_working_plan(*, plan_store, draft, actor_user_id: str) -> dict:
    """Agent 读取并核对现有行程后显式确认“无需按最新条件改动”。"""
    base = {**_summary(_empty_impact()), "requirements_version": draft.version}
    if plan_store is None:
        return {"status": "not_checked", **base,
                "message": "工作稿存储未装配，暂不能确认现有行程。"}
    plan, error = _load_working_plan(plan_store, draft, actor_user_id)
    if error is not None:
        return {**error, **base}
    try:
        revision = plan_store.get_revision(plan.working_revision_id, actor_user_id)
        payload = unfreeze_json(revision.payload)
        existing_version = payload.get("requirements_version")
        if existing_version == draft.version:
            itinerary = ActivityPlan.from_payload(payload)
            delivery = _delivery_for(draft, plan_store, plan.plan_id, revision, itinerary)
            blocked = _confirmation_blocker(
                delivery, base, draft=draft, itinerary=itinerary)
            if blocked is not None:
                return blocked
            return _reconciled_result(
                base=base, revision=revision, delivery=delivery, draft=draft,
                message="已确认按最新条件保留现有行程，无需调整。",
                next_step="可以直接生成或更新攻略；仍存在的待核实项会如实标注。")
        payload["requirements_version"] = draft.version
        VisitScope.from_requirements(draft.requirements).apply(payload)
        itinerary = ActivityPlan.from_payload(payload)
        new_revision = PlanRevision(
            revision_id=str(uuid.uuid4()), plan_id=plan.plan_id,
            thread_id=draft.thread_id, based_on_revision_id=revision.revision_id,
            status=RevisionStatus.WORKING, payload=payload,
            created_by_user_id=actor_user_id,
        )
        delivery = _delivery_for(draft, plan_store, plan.plan_id, new_revision, itinerary)
        blocked = _confirmation_blocker(
            delivery, base, draft=draft, itinerary=itinerary)
        if blocked is not None:
            return blocked
        plan_store.append_working_revision(
            new_revision, actor_user_id,
            expected_revision_id=revision.revision_id,
            expected_requirements_version=draft.version,
        )
    except HarnessRuntimeError as exc:
        return {"status": "needs_itinerary_review", **base,
                "reason": exc.code.value,
                "message": "现有行程未能按最新条件确认，请先核对后再保存。",
                "next_step": "读取当前工作稿，确认或局部调整受影响的内容并保存，再生成攻略。"}
    except Exception as exc:  # noqa: BLE001 — 校验/存储失败不得伪装已确认
        return {"status": "needs_itinerary_review", **base,
                "reason": type(exc).__name__,
                "message": "现有行程校验未通过，请先核对后再保存。",
                "next_step": "读取当前工作稿，确认或局部调整受影响的内容并保存，再生成攻略。"}
    return _reconciled_result(
        base=base, revision=new_revision, delivery=delivery, draft=draft,
        message="已确认按最新条件保留现有行程，无需调整。",
        next_step="可以直接生成或更新攻略；仍存在的待核实项会如实标注。")


def reconcile_working_plan(*, plan_store, draft, previous_draft=None,
                           actor_user_id: str, thread_id: str | None = None,
                           confirm: bool = False) -> dict:
    """在需求更新后核对/同步既有工作稿，返回可供工具回执与界面消费的结论。"""
    previous_draft = previous_draft if previous_draft is not None else draft
    if confirm:
        return _confirm_working_plan(
            plan_store=plan_store, draft=draft, actor_user_id=actor_user_id)
    impact = requirement_changes(previous_draft, draft)
    base = {**_summary(impact), "requirements_version": draft.version}
    if not impact["changed_fields"] and not impact["auto_synced_fields"]:
        return {"status": "no_change", **base,
                "message": "需求条件未发生变化。"}
    if plan_store is None:
        return {"status": "not_checked", **base,
                "message": "工作稿存储未装配，暂不能核对既有行程。"}
    plan, error = _load_working_plan(plan_store, draft, actor_user_id)
    if error is not None:
        return {**error, **base}
    if impact["requires_itinerary_review"]:
        fields = impact["review_fields"]
        structural = impact["structural_review_fields"]
        if structural:
            return {
                "status": "needs_itinerary_review", "review_kind": "structural",
                **base,
                "message": (
                    "最新条件影响了行程结构（" + "、".join(fields)
                    + "），当前行程需要按最新条件重新核对/局部调整后再生成攻略。"),
                "next_step": (
                    "读取当前工作稿，只调整受影响的日期/活动并保存，再提示用户生成攻略；"
                    "不要直接生成报告，也不要声称行程已按最新条件核对。"),
            }
        return {
            "status": "needs_itinerary_review", "review_kind": "soft",
            **base,
            "message": (
                "最新条件变化（" + "、".join(fields)
                + "）可能影响现有行程（预算、节奏、同行安排等均可能改变取舍），"
                "需要先核对当前行程是否仍然符合。"),
            "next_step": (
                "读取当前工作稿核对现有安排是否仍符合最新条件：若无需修改，"
                "调用 update_draft(confirm_itinerary=true, fields={}) 确认现有行程；"
                "若需要调整，只修改受影响的活动或日期并保存，再提示用户生成攻略；"
                "不要直接生成报告或声称行程已核对。"),
        }
    try:
        revision = plan_store.get_revision(plan.working_revision_id, actor_user_id)
        payload = unfreeze_json(revision.payload)
        existing_version = payload.get("requirements_version")
        if existing_version != previous_draft.version:
            # 既有工作稿本身还停留在更早的需求版本（例如上一次条件变更
            # 尚未核对保存）：空字段暂置、来源或表达变化也不能跳过核对。
            return {"status": "needs_itinerary_review", **base,
                    "reason": "existing_requirements_unsynced",
                    "stale_requirements_version": existing_version,
                    "message": (
                        "此前的需求更新尚未按最新条件核对当前行程，"
                        "本次更新不能代替核对。"),
                    "next_step": (
                        "读取当前工作稿，按最新条件核对或局部调整受影响的内容并保存，"
                        "再生成攻略；不要直接生成报告或声称行程已核对。")}
        payload["requirements_version"] = draft.version
        VisitScope.from_requirements(draft.requirements).apply(payload)
        itinerary = ActivityPlan.from_payload(payload)
        new_revision = PlanRevision(
            revision_id=str(uuid.uuid4()), plan_id=plan.plan_id,
            thread_id=draft.thread_id, based_on_revision_id=revision.revision_id,
            status=RevisionStatus.WORKING, payload=payload,
            created_by_user_id=actor_user_id,
        )
        plan_store.append_working_revision(
            new_revision, actor_user_id,
            expected_revision_id=revision.revision_id,
            expected_requirements_version=draft.version,
        )
    except HarnessRuntimeError as exc:
        return {"status": "needs_itinerary_review", **base,
                "reason": exc.code.value,
                "message": "条件已保存，但当前行程未能自动同步到最新条件。",
                "next_step": "先读取当前工作稿核对/保存行程，再生成攻略。"}
    except Exception as exc:  # noqa: BLE001 — 校验/存储失败不得伪装已同步
        return {"status": "needs_itinerary_review", **base,
                "reason": type(exc).__name__,
                "message": "条件已保存，但当前行程校验未通过自动核对。",
                "next_step": "先读取当前工作稿检查并调整行程，再生成攻略。"}
    delivery = _delivery_for(draft, plan_store, plan.plan_id, new_revision, itinerary)
    return _reconciled_result(
        base=base, revision=new_revision, delivery=delivery, draft=draft,
        message="本次更新未改变行程约束，已同步现有行程的需求版本。",
        next_step="可以直接生成或更新攻略，无需重排行程。")
