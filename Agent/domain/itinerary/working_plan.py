"""按 owner 隔离的只读模型：不可变工作稿修订的读取视图。

交付/报告就绪判定与计数统一委托 ``workspace_assessment``（单一评估
服务）；本模块只做工作稿读模型的确定性事实提取与薄组装。
"""
from typing import Mapping

from Agent.core.contracts import ErrorCode
from Agent.domain.itinerary.activity_plan import (
    DELIVERY_GAP_LABELS,
    ActivityPlan,
    Place,
    analyze_position_chain,
    day_display_title,
    departure_windows,
    expected_trip_nights,
    implicit_moves_with_scope,
    lodging_coverage,
)
from Agent.domain.itinerary.workspace_assessment import (
    assess_workspace,
    classify_findings,
    finding_counts,
    prediction_report_view,
    unified_findings,
    working_workspace_facts,
)
from Agent.domain.planning_draft.planning import compute_readiness, planning_missing_labels
from Agent.core.contracts import HarnessRuntimeError


def _error(code, message):
    return HarnessRuntimeError.from_error(code=code, message=message)


__all__ = [
    "classify_findings", "finding_counts", "plan_issue_counts", "working_snapshot",
    "itinerary_coverage", "itinerary_state", "planning_completion_gap",
    "delivery_status", "working_view",
]


def plan_issue_counts(plan, *, return_fact=None, extra_findings=()) -> dict[str, int]:
    """由工作稿自身 findings 汇总统一数量（可附加报告层冲突/核心体验提示）。

    计数口径唯一来源是评估服务的 ``finding_counts``；与报告卡/工作台
    delivery 共用同一实现（历史 artifact 无元数据时的回退路径同口径）。
    """
    rows = [item.model_dump() for item in plan.findings(return_fact=return_fact)]
    rows.extend(extra_findings or ())
    optional_ids = {
        item.activity_id for day in plan.days for item in day.items
        if item.kind == "optional"
    }
    return finding_counts(classify_findings(plan, rows), optional_activity_ids=optional_ids)


def _active_plan(store, thread_id, actor):
    plans = store.list_plans_by_thread(thread_id, actor)
    working = [p for p in plans if p.working_revision_id]
    if len(working) > 1:
        raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "当前会话存在多个工作计划，请先明确目标")
    if working:
        return working[0]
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
        item_kinds = {
            item.activity_id: item.kind
            for day in itinerary.days for item in day.items
        }
        conflicts = [finding.message for finding in itinerary.findings()
                     if finding.code == "opening_hours_conflict"
                     and item_kinds.get(finding.activity_id) != "optional"]
        if conflicts:
            return "；".join(conflicts[:3])
        dependencies = list(itinerary.optional_dependencies())
        if dependencies:
            first = dependencies[0]
            return (f"已保存目前的安排，但第 {first['day']} 天「{first['title']}」从备选活动"
                    f"「{first['optional_title']}」出发；备选未确定时该段不成立，"
                    "请改为从上一条确定安排出发。")
        gaps = list(itinerary.delivery_gaps())
        if gaps:
            first = gaps[0]
            missing = "、".join(
                DELIVERY_GAP_LABELS.get(field, field)
                for field in first.get("missing") or ())
            return (f"已保存目前的安排，还有 {len(gaps)} 项核心安排缺具体地点或建议时间"
                    f"（如第 {first['day']} 天「{first['title']}」缺{missing}）。")
        lodging = lodging_coverage(
            itinerary, expected_trip_nights(itinerary, itinerary.return_fact()))
        if int(lodging.get("expected_nights") or 0) > 0 and int(lodging.get("unresolved_nights") or 0) > 0:
            return (f"已保存目前的安排，住宿预计 {int(lodging.get('expected_nights') or 0)} 晚中"
                    f"还有 {int(lodging.get('unresolved_nights') or 0)} 晚未落实"
                    f"（{int(lodging.get('unplaced_nights') or 0)} 晚未定地点、"
                    f"{int(lodging.get('missing_nights') or 0)} 晚未安排）；可补住宿活动，"
                    "或在确有安排时标明自行安排/无需住宿。")
    return None


def delivery_status(draft, revision, itinerary, *, findings=None, return_fact=None,
                    place_scope=None, report_prediction=None) -> dict:
    """工作稿状态与报告就绪的**唯一**服务端判定（委托单一评估服务）。

    分清几个维度：
    - 保存成功/日期覆盖：由 revision 存在、``itinerary_state`` 与缺失日期表达；
    - 安排确定性/事实核实：由 findings 分类（decision / verification）表达；
    - 报告就绪：``report_readiness``（blocked / needs_decision / partial /
      complete），``can_generate_report`` 表示“可开始报告任务（含预览）”；
    - 预算/偏好等建议项缺失只是 advisory，不阻塞规划推进或预览。

    ``report_prediction``（就绪预测）提供的报告侧事实（开放时间冲突、
    班次证据、路线覆盖/状态、体验场次）参与同一评估，保证报告判为
    needs_decision 时工作台 findings/pending 同步反映同一问题；
    预测的三态值作为保守下限（只加严，不放宽）。
    """
    readiness = compute_readiness(draft)
    missing = list(planning_missing_labels(readiness))
    requested, day_indices, missing_days = itinerary_coverage(draft, itinerary)
    item_count = sum(len(day.items) for day in itinerary.days) if itinerary else 0
    blockers = []
    state = itinerary_state(draft, itinerary) if revision is not None else "empty"
    if findings is None and itinerary is not None:
        findings = [item.model_dump() for item in itinerary.findings(return_fact=return_fact)]
    if itinerary is not None and return_fact is None:
        return_fact = itinerary.return_fact()
    delivery_gaps = list(itinerary.delivery_gaps()) if itinerary is not None else []
    optional_dependencies = (list(itinerary.optional_dependencies())
                             if itinerary is not None else [])
    lodging = (lodging_coverage(
        itinerary, expected_trip_nights(itinerary, return_fact))
        if itinerary is not None else {})
    important_implicit = []
    if itinerary is not None:
        important_implicit = [row for row in implicit_moves_with_scope(itinerary, place_scope)
                              if row.get("cross_city")]
    meal_gap_days = []
    if itinerary is not None:
        meal_gap_days = [day.day_index for day in itinerary.days
                         if day.items and not any(item.kind == "dining" for item in day.items)]
    item_kinds = {
        item.activity_id: item.kind
        for day in (itinerary.days if itinerary else ())
        for item in day.items
    }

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
    facts = working_workspace_facts(
        itinerary, findings or (),
        return_fact=return_fact,
        requested_days=requested, planned_days=day_indices, missing_days=missing_days,
        requested_days_known=bool(requested),
        item_kinds=item_kinds, blockers=blockers,
        missing_requirement_labels=missing,
        itinerary_state=state, activity_count=item_count,
        readiness_ready=readiness.ready,
        revision_id=revision.revision_id if revision else None,
        requirements_version=draft.version,
        has_revision=revision is not None,
        delivery_gaps=delivery_gaps, optional_dependencies=optional_dependencies,
        lodging=lodging, important_implicit_moves=important_implicit,
        meal_gap_days=meal_gap_days, report_prediction=report_prediction)
    return assess_workspace(facts).for_workspace()


def working_view(draft, plan, revision, itinerary, place_scope=None,
                 report_prediction=None):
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
    return_fact = None
    route_durations = (report_prediction.get("route_durations")
                       if isinstance(report_prediction, dict) else None)
    if itinerary is not None:
        return_fact = itinerary.return_fact(place_scope)
        structural_rows = [item.model_dump() for item in itinerary.findings(
            return_fact=return_fact, route_durations=route_durations)]
        # 结构 findings 与报告侧事实（路线覆盖/时间冲突/开放时间冲突/
        # 班次证据/体验场次）合并为一份发现行（单一口径，见评估服务）。
        findings = unified_findings(structural_rows, plan=itinerary,
                                    report=prediction_report_view(report_prediction))
        return_day = return_fact.day_index
        _, _, implicit_moves, omitted_implicit = analyze_position_chain(
            itinerary.days, itinerary.departure)
    else:
        findings, return_day = [], None
        implicit_moves, omitted_implicit = [], 0
    delivery = delivery_status(draft, revision, itinerary, findings=list(findings),
                               return_fact=return_fact, place_scope=place_scope,
                               report_prediction=report_prediction)
    if itinerary is not None and (windows := departure_windows(itinerary, route_durations)):
        delivery["departure_windows"] = list(windows)
    view_days = []
    for raw_day in (itinerary.to_payload()["days"] if itinerary else []):
        projected = dict(raw_day)
        # 读模型把可能陈旧的编辑性 theme 统一投影为当前 items 派生的展示标题，
        # 防止模型/前端把旧主题当作当前安排。持久化 payload 不改写。
        projected["display_title"] = day_display_title(raw_day)
        projected["theme"] = projected["display_title"]
        view_days.append(projected)
    return {
        "stage": "working_draft" if revision else "empty_working_draft",
        "draft_id": draft.draft_id, "requirements_version": draft.version,
        "plan_id": plan.plan_id if plan else None,
        "working_revision_id": revision.revision_id if revision else None,
        "schema_version": 10, "days": view_days,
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
        "delivery": delivery,
        "user_selected_heritage_ids": [p.heritage_id for p in draft.manual_preferences],
        "favorite_preferences": [{key: getattr(p, key) for key in (
            "heritage_id", "name", "category", "region")} for p in draft.favorite_preferences],
        "note": "工作稿已持久保留；生成攻略后自动保存独立报告版本。时间和驻留为计划建议。",
    }


