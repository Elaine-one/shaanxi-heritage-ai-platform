"""Owner-scoped read model for immutable working revisions."""
from Agent.core.contracts import ErrorCode
from Agent.domain.itinerary.activity_plan import (
    ActivityPlan,
    Place,
    analyze_position_chain,
)
from Agent.domain.planning_draft.planning import compute_readiness, planning_missing_labels
from Agent.runtime import HarnessRuntimeError


def _error(code, message):
    return HarnessRuntimeError.from_error(code=code, message=message)


def _active_plan(store, thread_id, actor):
    plans = store.list_plans_by_thread(thread_id, actor)
    working = [p for p in plans if p.working_revision_id]
    if len(working) > 1:
        raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "当前会话存在多个工作计划，请先明确目标")
    if working:
        return working[0]
    if any(p.candidate_revision_id or p.committed_revision_id for p in plans):
        raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "历史工作稿需要显式转换，原数据已保留")
    return plans[0] if plans else None


def working_snapshot(planning_store, plan_store, thread_id, actor):
    draft = planning_store.get_by_thread(thread_id, actor)
    if draft is None:
        raise _error(ErrorCode.PLANNING_DRAFT_NOT_FOUND, "当前会话尚无规划需求")
    plan = _active_plan(plan_store, thread_id, actor)
    revision = (plan_store.get_revision(plan.working_revision_id, actor)
                if plan and plan.working_revision_id else None)
    itinerary = ActivityPlan.from_payload(revision.payload) if revision else None
    return draft, plan, revision, itinerary


def itinerary_coverage(draft, itinerary) -> tuple[list[int], list[int], list[int]]:
    """Only saved arrangements count, including untimed rest and free time."""
    count = draft.requirements.value_of("travel_days")
    if type(count) is not int:
        count = itinerary.requested_days if itinerary is not None else None
    requested = list(range(1, count + 1)) if count is not None else []
    planned = [day.day_index for day in itinerary.days if day.items] if itinerary else []
    return requested, planned, sorted(set(requested) - set(planned))


def itinerary_state(draft, itinerary) -> str:
    """同一工作稿状态供完成核对、报告资格和界面投影消费。"""
    if draft is None or itinerary is None:
        return "empty"
    requested, planned, missing = itinerary_coverage(draft, itinerary)
    if not planned:
        return "empty"
    if itinerary.requirements_version is not None and itinerary.requirements_version != draft.version:
        return "needs_review"
    return "partial" if not requested or missing else "ready"


def planning_completion_gap(draft, itinerary) -> str | None:
    """Explain what is still outstanding for a request to arrange the trip."""
    state = itinerary_state(draft, itinerary)
    if state == "empty":
        return "这次还没有保存行程安排。"
    requested, planned, missing = itinerary_coverage(draft, itinerary)
    if state == "needs_review":
        return "之前的行程还在，按最新条件的调整还没有完成。"
    if not requested:
        return "已保存目前的安排，行程天数还没有确定。"
    if missing:
        groups = []
        for day in missing:
            if groups and day == groups[-1][-1] + 1:
                groups[-1].append(day)
            else:
                groups.append([day])
        days = "、".join(str(group[0]) if len(group) == 1 else
                        f"{group[0]}–{group[-1]}" for group in groups)
        return f"已保存目前的安排，第 {days} 天还没有排好。"
    if itinerary is not None:
        conflicts = [finding.message for finding in itinerary.findings()
                     if finding.code == "opening_hours_conflict"]
        if conflicts:
            return "；".join(conflicts[:3])
    return None


def delivery_status(draft, revision, itinerary) -> dict:
    """报告交付资格的**唯一**服务端判定。

    硬门槛：存在非空工作版本，且已按当前需求版本核对。
    需求字段缺失（预算、偏好等）是 advisory：允许生成，报告按 partial /
    needs_decision 如实标注。前端只显示本结果，不再各自判断。
    """
    readiness = compute_readiness(draft)
    missing = list(planning_missing_labels(readiness))
    requested, day_indices, missing_days = itinerary_coverage(draft, itinerary)
    item_count = sum(len(day.items) for day in itinerary.days) if itinerary else 0
    blockers = []
    state = itinerary_state(draft, itinerary) if revision is not None else "empty"
    # blocker 文案写给游客——用"当前行程"而非内部对象名；诊断定位由
    # code 承担。
    if revision is None or itinerary is None:
        blockers.append({
            "code": "working_revision_missing",
            "message": "还没有当前行程，不能生成攻略。",
            "next_step": "先在对话中排好行程（至少一天的安排），再生成攻略。",
        })
    elif not day_indices:
        blockers.append({
            "code": "itinerary_empty",
            "message": "当前行程还没有任何活动，不能生成攻略。",
            "next_step": "先在对话中补充至少一天的安排，再生成攻略。",
        })
    elif state == "needs_review":
        # 需求更新后工作稿还没按最新条件重新提交：报告 owner 会拒绝
        # （PLANNING_DRAFT_CONFLICT）。前端必须据此隐藏生成入口，否则点了必失败。
        blockers.append({
            "code": "requirements_changed",
            "message": "条件已更新，当前行程还没按最新条件重新核对。",
            "next_step": "先按最新条件重新核对行程，再生成攻略。",
        })
    # 返程未闭环/归属未核实：**advisory 而非 blocker**。此类行程可以
    # partial 保存；但当用户核心主张引用返程事实时，plan_fact_missing 会
    # 终止。提示在前，失败时由 _guard_draft_issue 给出同一句缺口（两层
    # 配合，都不静默）。
    return_advisory = None
    if itinerary is not None and revision is not None:
        fact = itinerary.return_fact()
        if fact is not None and fact.status in {"unclosed", "ambiguous"}:
            return_advisory = {
                "code": "return_unclosed",
                "message": "返程还没有闭环（部分日期的地点归属未核实，或最后一天没有回到出发地）；"
                           "报告可能只保存为 partial，或因引用返程事实而保存失败。",
                "next_step": "在对话中补一条从最后一站返回出发地的交通活动，或明确最后一天休息。",
            }
    advisories = [{
        "code": "requirement_missing",
        "label": label,
        "message": f"{label}未确定；报告会如实标注，不阻塞生成。",
    } for label in missing]
    if itinerary is not None and missing_days:
        planned = "、".join(str(index) for index in day_indices) or "无"
        advisories.append({
            "code": "requested_days_incomplete",
            "message": f"用户要求 {len(requested)} 天，当前有安排的日期为第 {planned} 天；"
                       "可以生成预览，但不能视为完整规划。",
            "next_step": "补齐缺失日期并重新提交工作稿后再生成最终攻略。",
        })
    if return_advisory is not None:
        advisories.append(return_advisory)
    return {
        "itinerary_state": state,
        "state_label": {"empty": "待形成行程", "needs_review": "行程待核对",
                        "partial": "部分行程已保存", "ready": "行程已保存"}[state],
        "can_generate_report": not blockers,
        "phase": "candidate" if not blockers else "collecting",
        "revision_id": revision.revision_id if revision else None,
        "requirements_version": draft.version,
        "planned_days": day_indices,
        "activity_count": item_count,
        "readiness_ready": readiness.ready,
        "missing_labels": missing,
        "blockers": blockers,
        "advisories": advisories,
    }


def working_view(draft, plan, revision, itinerary, place_scope=None):
    """工作稿权威视图。

    ``place_scope`` 由调用方从已核实的 provider 记录构建（地点归属是
    orchestration 的 owner，domain 不反向依赖）。传入后 ``return_day`` 与
    ``findings`` 使用与报告 compose 相同的返程事实；未传入时按结构性身份
    假设推导，并由 findings 显式标注未核实。
    """
    requested, planned, missing = itinerary_coverage(draft, itinerary)
    departure_name = draft.requirements.value_of("departure_location")
    departure = itinerary.departure if itinerary else (
        Place(place_id=departure_name, name=departure_name) if departure_name else None)
    if itinerary is not None:
        return_fact = itinerary.return_fact(place_scope)
        findings = [x.model_dump() for x in itinerary.findings(return_fact=return_fact)]
        return_day = return_fact.day_index
        _, _, implicit_moves, omitted_implicit = analyze_position_chain(
            itinerary.days, itinerary.departure)
    else:
        findings, return_day = [], None
        implicit_moves, omitted_implicit = [], 0
    return {
        "stage": "working_draft" if revision else "empty_working_draft",
        "draft_id": draft.draft_id, "requirements_version": draft.version,
        "plan_id": plan.plan_id if plan else None,
        "working_revision_id": revision.revision_id if revision else None,
        "schema_version": 10, "days": itinerary.to_payload()["days"] if itinerary else [],
        "departure": departure.model_dump() if departure else None,
        "findings": findings,
        # 隐式移动（非交通活动的地点变化，按顺序停留推进落点）：派生视图，
        # 不进 ActivityPlan payload；仅提示模型"这段移动没有显式交通"。
        "implicit_moves": implicit_moves,
        "omitted_implicit_moves": omitted_implicit,
        "positions": list(itinerary.position_chain()) if itinerary else [],
        "return_day": return_day,
        "latest_report_id": plan.latest_report_id if plan else None,
        "requested_days": requested, "planned_day_indices": planned,
        "missing_day_indices": missing,
        "delivery": delivery_status(draft, revision, itinerary),
        "user_selected_heritage_ids": [p.heritage_id for p in draft.manual_preferences],
        "favorite_preferences": [{key: getattr(p, key) for key in (
            "heritage_id", "name", "category", "region")} for p in draft.favorite_preferences],
        "note": "工作稿已持久保留；生成攻略后自动保存独立报告版本。时间和驻留为计划建议。",
    }


