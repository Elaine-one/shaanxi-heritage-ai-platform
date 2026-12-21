"""Owner-scoped read model for immutable working revisions."""
from typing import Mapping

from Agent.core.contracts import ErrorCode
from Agent.domain.itinerary.activity_plan import (
    DELIVERY_GAP_LABELS,
    REQUIRED_ROUTE_MEASUREMENT_MODES,
    ActivityPlan,
    Place,
    analyze_position_chain,
    day_display_title,
    departure_windows,
    expected_trip_nights,
    fixed_departure,
    implicit_moves_with_scope,
    lodging_coverage,
)
from Agent.domain.planning_draft.planning import compute_readiness, planning_missing_labels
from Agent.runtime import HarnessRuntimeError


def _error(code, message):
    return HarnessRuntimeError.from_error(code=code, message=message)


#: 发现项分类（读模型派生，不写入不可变工作稿 payload）：
#: - ``decision``：需要用户决定或动作的事项（含返程缺失）；是否让报告
#:   进入 needs_decision 仍由 report_readiness/报告评估独立判定；
#: - ``verification``：待核实/待补事实（候选地点、未测量路线、返程归属等），
#:   不阻塞保存、继续完善或生成预览稿；
#: - ``info``：结构性提示。
FINDING_CATEGORIES = {
    "opening_hours_conflict": "decision",
    "route_time_conflict": "decision",
    "return_missing": "decision",
    "place_unknown": "verification",
    "route_unmeasured": "verification",
    "optional_dependency": "verification",
    "return_unverified": "verification",
    "return_place_unverified": "verification",
    "meal_place_unconfirmed": "verification",
    "route_backtracking": "verification",
    "lodging_return_trip": "verification",
    "transfer_buffer_short": "verification",
    "departure_access_unverified": "verification",
    "day_boundary_gap": "verification",
    "route_continuity_mismatch": "verification",
    "core_experience_unverified": "verification",
    "empty_itinerary": "info",
}

#: 行程连续性与换乘余量提示：进入 advisories 供模型在编辑回执中直接看到。
_CONTINUITY_CODES = frozenset({
    "meal_place_unconfirmed", "route_backtracking", "lodging_return_trip",
    "transfer_buffer_short", "departure_access_unverified", "day_boundary_gap", "route_continuity_mismatch",
})


def finding_category(code: str) -> str:
    return FINDING_CATEGORIES.get(str(code), "verification")


def classify_findings(plan, rows):
    """定时出发的已知时间冲突需处理，普通短换乘保留为提示。"""
    departures = {item.activity_id for day in (plan.days if plan else ())
                  for item in day.items if fixed_departure(item)}
    for row in rows:
        if row.get("code") == "transfer_buffer_short" and row.get("activity_id") in departures:
            yield {**row, "category": "decision"}
        else:
            yield row


def finding_counts(findings, *, optional_activity_ids=()) -> dict[str, int]:
    """统一工作台/报告卡的数量口径，避免把待确认、未测量交通混成一个数。

    - ``pending_count``：需要用户确认/动作的 decision 项（可选项目冲突不计）；
    - ``route_unmeasured_count``：尚未绑定路线测量的必需交通段；
    - ``verification_count``：其他待核实事项（地点/返程归属/核心体验场次等）。
    """
    optional_ids = set(optional_activity_ids or ())
    pending = route_unmeasured = verification = 0
    for row in findings or ():
        if not isinstance(row, Mapping):
            continue
        code = str(row.get("code") or "")
        category = row.get("category") or finding_category(code)
        if category == "decision":
            if row.get("activity_id") in optional_ids:
                continue
            pending += 1
        elif category == "verification":
            if code == "route_unmeasured":
                route_unmeasured += 1
            else:
                verification += 1
    return {
        "pending_count": pending,
        "route_unmeasured_count": route_unmeasured,
        "verification_count": verification,
    }


def plan_issue_counts(plan, *, return_fact=None, extra_findings=()) -> dict[str, int]:
    """由工作稿自身 findings 汇总统一数量（可附加报告层冲突/核心体验提示）。"""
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
                    place_scope=None) -> dict:
    """工作稿状态与报告就绪的**唯一**服务端判定。

    分清几个维度：
    - 保存成功/日期覆盖：由 revision 存在、``itinerary_state`` 与缺失日期表达；
    - 安排确定性/事实核实：由 findings 分类（decision / verification）表达；
    - 报告就绪：``report_readiness`` 镜像报告三态预测（blocked / needs_decision /
      partial / complete），``can_generate_report`` 仍表示“可开始报告任务（含预览）”；
    - 预算/偏好等建议项缺失只是 advisory，不阻塞规划推进或预览。

    前端只显示本结果，不再各自推导完整性。
    """
    readiness = compute_readiness(draft)
    missing = list(planning_missing_labels(readiness))
    requested, day_indices, missing_days = itinerary_coverage(draft, itinerary)
    item_count = sum(len(day.items) for day in itinerary.days) if itinerary else 0
    blockers = []
    state = itinerary_state(draft, itinerary) if revision is not None else "empty"
    if findings is None and itinerary is not None:
        findings = [item.model_dump() for item in itinerary.findings(return_fact=return_fact)]
    finding_rows = list(classify_findings(itinerary, findings or ()))
    item_kinds = {
        item.activity_id: item.kind
        for day in (itinerary.days if itinerary else ())
        for item in day.items
    }
    decision_conflicts = [
        item for item in finding_rows
        if (item.get("code") in {"opening_hours_conflict", "route_time_conflict"}
            or (item.get("code") == "transfer_buffer_short" and item.get("category") == "decision"))
        and item_kinds.get(item.get("activity_id")) != "optional"
    ]
    route_gap = bool(any(item.get("code") == "route_unmeasured"
                         for item in finding_rows)) or bool(itinerary is not None and any(
        item.kind == "transport"
        and item.mode in REQUIRED_ROUTE_MEASUREMENT_MODES
        and not item.route_record_id
        and item.schedule is None
        for day in itinerary.days for item in day.items))
    if itinerary is not None and return_fact is None:
        return_fact = itinerary.return_fact()
    return_gap = bool(
        itinerary is not None and itinerary.round_trip_required
        and return_fact is not None and return_fact.status != "known")
    delivery_gaps = list(itinerary.delivery_gaps()) if itinerary is not None else []
    optional_dependencies = (list(itinerary.optional_dependencies())
                             if itinerary is not None else [])
    lodging = (lodging_coverage(
        itinerary, expected_trip_nights(itinerary, return_fact))
        if itinerary is not None else {})
    lodging_unresolved = int(lodging.get("unresolved_nights") or 0)
    lodging_expected = int(lodging.get("expected_nights") or 0)
    important_implicit = []
    if itinerary is not None:
        important_implicit = [row for row in implicit_moves_with_scope(itinerary, place_scope)
                              if row.get("cross_city")]
    meal_gap_days = []
    if itinerary is not None:
        meal_gap_days = [day.day_index for day in itinerary.days
                         if day.items and not any(item.kind == "dining" for item in day.items)]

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
    if blockers:
        report_readiness = "blocked"
    elif decision_conflicts:
        report_readiness = "needs_decision"
    elif (missing_days or route_gap or return_gap or delivery_gaps
          or optional_dependencies or (lodging_expected and lodging_unresolved)
          or important_implicit or not requested
          or any(row.get("code") == "departure_access_unverified" for row in finding_rows)):
        report_readiness = "partial"
    else:
        report_readiness = "complete"

    # 返程未闭环/归属未核实：**advisory 而非 blocker**。此类行程可以
    # partial 保存；但当用户核心主张引用返程事实时，plan_fact_missing 会
    # 终止。提示在前，失败时由 _guard_draft_issue 给出同一句缺口（两层
    # 配合，都不静默）。
    return_advisory = None
    if itinerary is not None and revision is not None:
        fact = return_fact if return_fact is not None else itinerary.return_fact()
        endpoint_unverified = any(
            item.get("code") == "return_unverified" for item in finding_rows)
        if fact is not None and fact.status in {"unclosed", "ambiguous"}:
            if endpoint_unverified:
                # 有返程交通但终点城市归属未核实：如实标注，不催用户补返程，
                # 也不计入 pending_count（return_unverified 属 verification）。
                return_advisory = {
                    "code": "return_unclosed",
                    "label": "返程地点归属待核实",
                    "message": "返程交通已安排，但返程终点的城市归属尚未核实；"
                               "报告会如实标注，不阻塞生成预览。",
                    "next_step": "在对话中明确返程终点城市，或补充该地点的核实记录；"
                                 "若返程确有调整，请更新最后一天的返程交通。",
                }
            else:
                return_advisory = {
                    "code": "return_unclosed",
                    "label": "返程尚未闭环",
                    "message": "最后一天没有回到出发地，也没有明确的返程交通；"
                               "报告可能只保存为 partial，或因引用返程事实而保存失败。",
                    "next_step": "在对话中补一条从最后一站返回出发地的交通活动，或明确最后一天休息。",
                }
    advisories = []
    if itinerary is not None and missing_days:
        planned = "、".join(str(index) for index in day_indices) or "无"
        missing_text = "、".join(str(index) for index in missing_days)
        advisories.append({
            "code": "requested_days_incomplete",
            "label": f"第 {missing_text} 天未安排",
            "message": f"用户要求 {len(requested)} 天，当前有安排的日期为第 {planned} 天；"
                       "可以生成预览，但不能视为完整规划。",
            "next_step": "补齐缺失日期并重新提交工作稿后再生成最终攻略。",
        })
    route_rows = [item for item in finding_rows
                  if item.get("code") == "route_unmeasured"]
    if route_gap:
        advisories.append({
            "code": "route_unmeasured",
            "label": f"{len(route_rows) or 1} 段交通路线未测量",
            "message": "部分交通活动尚无路线测量依据；报告会如实标注，不阻塞生成预览。",
            "next_step": "补齐路线查询后绑定 route_record_id，或保留待核实并在报告中标注。",
        })
    route_conflicts = [item for item in finding_rows
                       if item.get("code") == "route_time_conflict"]
    if route_conflicts:
        advisories.append({
            "code": "route_time_conflict",
            "label": f"{len(route_conflicts)} 处路线耗时与日程冲突",
            "message": "；".join(
                str(item.get("message") or "").strip()
                for item in route_conflicts[:4] if item.get("message")),
            "next_step": "按绑定路线耗时调整交通出发时间，或把后续活动开始时间改到预计到达"
                         "时刻及之后；不要用缩短活动时长掩盖路线冲突。",
        })
    experience_rows = [item for item in finding_rows
                       if item.get("code") == "core_experience_unverified"]
    if experience_rows:
        advisories.append({
            "code": "core_experience_unverified",
            "label": f"{len(experience_rows)} 项体验或预约安排需确认",
            "message": "；".join(
                str(item.get("message") or "").strip()
                for item in experience_rows[:4] if item.get("message")),
            "next_step": "先查官方排期/可预约信息；无法核实时主动研究同城或同片区的可行替代"
                         "体验，说明替代方案的证据与不确定性；若影响成行或需改路线/日期，"
                         "用 ask_user 让用户选择，不要虚构演出场次。",
        })
    other_verification = [
        item for item in finding_rows
        if finding_category(item.get("code")) == "verification"
        and item.get("code") not in {
            "route_unmeasured", "core_experience_unverified",
            "return_unverified", "return_place_unverified", *_CONTINUITY_CODES}
    ]
    if other_verification:
        advisories.append({
            "code": "verification_pending",
            "label": f"{len(other_verification)} 项待核实",
            "message": "部分活动地点或返程归属尚未核实；报告会如实标注，不阻塞保存或生成。",
        })
    if delivery_gaps:
        advisories.append({
            "code": "core_arrangements_incomplete",
            "label": f"{len(delivery_gaps)} 项核心安排待补地点或时间",
            "message": "部分核心活动还没有具体地点或时间说明；可以先保存框架，"
                       "但收尾前应继续补齐能确认的内容；报告会按预览标注，"
                       "不会把粗糙框架当作完整攻略。",
            "next_step": "补齐核心活动的地点与建议时间（无法确定具体时刻时用 time_note "
                         "写明建议时段或待核实原因），再生成最终攻略。",
        })
    if lodging_expected and lodging_unresolved:
        advisories.append({
            "code": "lodging_coverage_incomplete",
            "label": (f"住宿覆盖不足：{lodging_unresolved}/{lodging_expected} 晚未落实"),
            "message": (f"预计 {lodging_expected} 晚中，"
                        f"{int(lodging.get('unplaced_nights') or 0)} 晚尚未确定地点、"
                        f"{int(lodging.get('missing_nights') or 0)} 晚未安排住宿；"
                        "可补充住宿活动或标记自行安排/无需住宿。"),
            "next_step": "补齐未落实夜次，或把自行安排/夜间交通明确写入住宿安排。",
        })
    if important_implicit:
        rows = [f"第{row.get('day_index')}天「{row.get('title')}」"
                f"{(row.get('from') or {}).get('name')} → {(row.get('to') or {}).get('name')}"
                for row in important_implicit[:4]]
        advisories.append({
            "code": "cross_city_implicit_move",
            "label": f"{len(important_implicit)} 处跨城/跨行政区移动未安排显式交通",
            "message": "；".join(rows) + "；普通短距离换点可保留，但跨城移动缺少交通衔接需补齐或如实标注。",
            "next_step": "补一条显式交通活动，或在报告/对话中明确说明交通未安排、需自行衔接。",
        })
    if meal_gap_days:
        days_text = "、".join(str(day) for day in meal_gap_days[:10])
        advisories.append({
            "code": "meal_uncovered",
            "label": f"第 {days_text} 天未安排餐饮锚点",
            "message": "这些日期没有 dining 活动；可补充餐饮活动/区域候选或明确自由用餐，"
                       "不强制每餐绑定具体 POI，rest 不自动当作餐饮。",
            "next_step": "补餐饮活动或明确自由用餐/区域建议，不要把餐饮选择全部留给用户。",
        })
    continuity_rows = [
        item for item in finding_rows
        if item.get("code") in _CONTINUITY_CODES
    ]
    if continuity_rows:
        advisories.append({
            "code": "route_continuity",
            "label": f"{len(continuity_rows)} 处行程衔接需核对",
            "message": "；".join(
                str(item.get("message") or "").strip()
                for item in continuity_rows[:4] if item.get("message")),
            "next_step": "按提示补齐餐饮地点/片区、调整同日折返或住宿后外出、"
                         "预留高铁进站与换乘余量，并统一跨日交通起点后再落稿。",
        })
    if optional_dependencies:
        advisories.append({
            "code": "optional_dependency",
            "label": f"{len(optional_dependencies)} 处行程依赖备选活动",
            "message": "后续部分交通以未确定的备选活动地点为起点；备选未成行时该段路线不成立。",
            "next_step": "把相关交通改为从上一条确定安排出发，或不要把备选活动当作必经站点。",
        })
    advisories.extend({
        "code": "requirement_missing",
        "label": label,
        "message": f"{label}未确定；报告会如实标注，不阻塞生成。",
        **({"next_step": "若行程已按某种方式安排，这只是可调整的假设：回复里说明当前假设，"
                         "用户确认后再写入需求；用户改口时重排受影响的路线、时间、住宿与预算。"}
           if label == "出行方式" else {}),
    } for label in missing)
    if return_advisory is not None:
        advisories.append(return_advisory)
    issue_counts = finding_counts(
        finding_rows,
        optional_activity_ids={aid for aid, kind in item_kinds.items() if kind == "optional"})
    return {
        "itinerary_state": state,
        "state_label": (
            "行程天数未确定" if state == "partial" and not requested else
            {"empty": "待形成行程", "needs_review": "行程待核对",
             "partial": "部分日期已安排", "ready": "全部日期已安排"}[state]),
        "report_readiness": report_readiness,
        "can_generate_report": not blockers,
        "phase": "candidate" if not blockers else "collecting",
        "revision_id": revision.revision_id if revision else None,
        "requirements_version": draft.version,
        "planned_days": day_indices,
        "activity_count": item_count,
        "readiness_ready": readiness.ready,
        "missing_labels": missing,
        "blockers": blockers,
        "issue_counts": issue_counts,
        "advisories": advisories,
        "arrangement_gaps": delivery_gaps[:20],
        "optional_dependencies": optional_dependencies[:20],
        "lodging_coverage": lodging,
        "important_implicit_moves": important_implicit[:8],
        "meal_gap_days": meal_gap_days,
    }


_READINESS_RANK = {"complete": 0, "partial": 1, "needs_decision": 2}


def _delivery_with_prediction(delivery, report_prediction):
    """用报告层的同一三态预测校准报告就绪，取两者中更保守的结论。

    预测覆盖工作稿来源本身（路线/开放时间/日期/返程/核心计划缺口）；
    报告用户核心要求由报告目标形成与报告评估判定。预测不得把本地已判
    partial/needs_decision 的工作稿覆盖回 complete。
    """
    if not isinstance(report_prediction, dict) or delivery.get("blockers"):
        return delivery
    readiness = report_prediction.get("readiness")
    if readiness not in _READINESS_RANK:
        return delivery
    current = delivery.get("report_readiness")
    if _READINESS_RANK[readiness] < _READINESS_RANK.get(current, 0):
        return delivery
    delivery["report_readiness"] = readiness
    reason = report_prediction.get("reason")
    if reason:
        delivery["report_readiness_reason"] = reason
    return delivery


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
    if itinerary is not None:
        return_fact = itinerary.return_fact(place_scope)
        findings = []
        route_durations = (report_prediction.get("route_durations")
                           if isinstance(report_prediction, dict) else None)
        for item in itinerary.findings(return_fact=return_fact,
                                       route_durations=route_durations):
            row = item.model_dump()
            row["category"] = finding_category(item.code)
            findings.append(row)
        findings = list(classify_findings(itinerary, findings))
        if isinstance(report_prediction, dict):
            coverage = report_prediction.get("route_coverage")
            if isinstance(coverage, Mapping) and coverage.get("rows") is not None:
                # 与报告同一口径：itinerary.findings() 只按“无 route_record_id”
                # 生成 route_unmeasured，这里改用报告侧的未测量活动重建，把
                # “有记录但缺有效测量”的段也计入，同一活动不重复计数。
                findings = [item for item in findings
                            if item.get("code") != "route_unmeasured"]
                seen_ids = set()
                for row in coverage.get("rows") or ():
                    if not isinstance(row, Mapping):
                        continue
                    activity_id = row.get("activity_id")
                    if activity_id and activity_id in seen_ids:
                        continue
                    if activity_id:
                        seen_ids.add(activity_id)
                    day = row.get("day", row.get("day_index"))
                    title = str(row.get("title") or "交通").strip()
                    findings.append({
                        "code": "route_unmeasured",
                        "day_index": day,
                        "activity_id": activity_id,
                        "message": (f"第 {day} 天「{title}」只定位到行政区域，需重查具体地点，不能据此推算到站时间"
                                    if row.get("reason") == "route_endpoint_too_coarse"
                                    else f"第 {day} 天「{title}」尚无有效路线测量依据"),
                        "category": finding_category("route_unmeasured"),
                    })
            for issue in report_prediction.get("route_time_conflicts") or ():
                if not isinstance(issue, dict):
                    continue
                findings.append({
                    "code": "route_time_conflict",
                    "day_index": issue.get("day_index", issue.get("day")),
                    "activity_id": issue.get("activity_id"),
                    "message": str(issue.get("message") or "路线耗时与后续日程冲突"),
                    "category": finding_category("route_time_conflict"),
                })
            for row in report_prediction.get("performance_unverified") or ():
                if not isinstance(row, dict):
                    continue
                title = str(row.get("title") or "").strip()
                note = str(row.get("schedule_note") or "体验安排待核实").rstrip("。；")
                findings.append({
                    "code": "core_experience_unverified",
                    "day_index": row.get("day"),
                    "activity_id": row.get("activity_id"),
                    "message": (f"第 {row.get('day')} 天「{title}」"
                                f"{note}"
                                "；出发前请以场馆官方公告为准"),
                    "category": ("decision" if row.get("schedule_state") in
                                 {"closed_or_stopped", "booking_restricted"} else "verification"),
                })
        return_day = return_fact.day_index
        _, _, implicit_moves, omitted_implicit = analyze_position_chain(
            itinerary.days, itinerary.departure)
    else:
        findings, return_day = [], None
        implicit_moves, omitted_implicit = [], 0
    delivery = _delivery_with_prediction(
        delivery_status(draft, revision, itinerary, findings=findings,
                        return_fact=return_fact, place_scope=place_scope),
        report_prediction)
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


