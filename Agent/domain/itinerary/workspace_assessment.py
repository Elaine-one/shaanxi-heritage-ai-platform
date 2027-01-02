# -*- coding: utf-8 -*-
"""工作台与报告共用的**单一**评估服务（报告与工作台同一判定口径）。

工作台与工作稿就绪、报告三态必须基于同一组合并事实判定，避免同一行程
出现"报告 needs_decision 而工作台 findings=[] / pending=0"的分叉。

    WorkspaceFacts（确定性事实投影）→ assess_workspace() → Assessment
        ├─ for_workspace()：工作稿读模型 delivery 投影
        └─ for_report()：报告三态 (assessment, details)

- 事实构建在两个消费者侧完成（工作台：结构 findings + 就绪预测；
  报告：build_trip_facts/build_report_days 产物），本模块只做确定性
  合并与判定，不读仓储、不做编排，也不反向依赖 orchestration。
- 合并后的严重度取所有触发规则中的最高档；同档内 reason 按固定线性
  优先级取第一个触发者；goal 规则按 requirements 顺序构成"首个未满足
  即停"的链，只允许加严。
- issue_counts 只有这一个计算（pending/route_unmeasured/verification），
  两个投影共用同一份合并 findings。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from Agent.domain.itinerary.activity_plan import (
    ActivityPlan,
    departure_findings,
    fixed_departure,
)
from Agent.domain.itinerary.return_facts import derive_return_fact
from Agent.domain.plan_artifacts.report_operation import ReportGoal

__all__ = [
    "FINDING_CATEGORIES", "finding_category", "classify_findings", "finding_counts",
    "WorkspaceFacts", "Assessment", "assess_workspace", "unified_findings",
    "working_workspace_facts", "report_workspace_facts", "prediction_report_view",
    "point_route_durations", "STATE_SEVERITY",
]

#: 发现项分类（读模型派生，不写入不可变工作稿 payload）：
#: - ``decision``：需要用户决定或动作的事项（含返程缺失）；是否让报告
#:   进入 needs_decision 仍由本服务按规则档位判定；
#: - ``verification``：待核实/待补事实（候选地点、未测量路线、返程归属等），
#:   不阻塞保存、继续完善或生成预览稿；
#: - ``info``：结构性提示。
FINDING_CATEGORIES = {
    "opening_hours_conflict": "decision",
    "route_time_conflict": "decision",
    "return_missing": "decision",
    "outside_visit_window": "decision",
    "self_arranged_conflict": "decision",
    "visit_time_unknown": "verification",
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

#: 三态 + blocked 的严重度全序；合并判定取最高档，不允许降级。
STATE_SEVERITY = {"complete": 0, "partial": 1, "needs_decision": 2, "blocked": 3}

#: 体验/演出场次状态 → 需要用户决定（进入 conflicts/needs_decision 档）。
_DECISION_SCHEDULE_STATES = frozenset({"closed_or_stopped", "booking_restricted"})
#: 体验/演出场次状态 → 待核实（partial 档，advisory 呈现）。
_VERIFICATION_SCHEDULE_STATES = frozenset({
    "reservation_required", "workshop_listed", "hands_on_unconfirmed", "performance_unconfirmed"})
_EXPERIENCE_ITEM_KINDS = frozenset({"heritage", "poi", "optional"})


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


def point_route_durations(rows):
    """只用来源可核实、两端均定位到点的估算倒推接驳上限。"""
    return {row["activity_id"]: row["duration_minutes"]
            for row in rows or ()
            if isinstance(row, Mapping) and row.get("activity_id")
            and row.get("duration_minutes") is not None
            and row.get("provenance") == "provider"
            and all((row.get("endpoint_precision") or {}).get(side) in {"exact", "approximate"}
                    for side in ("origin", "destination"))}


def _finding_key(row: Mapping) -> tuple[str, Any]:
    return (str(row.get("code") or ""), row.get("activity_id"))


def unified_findings(structural_rows, *, plan=None, report=None) -> list[dict]:
    """把结构 findings 与报告侧事实合并为一份带分类的发现行（幂等）。

    ``report`` 是报告侧事实投影（``prediction_report_view`` 的产物或等价
    映射），可包含：route_unverified/route_time_conflicts/schedule_issues/
    opening_conflicts/experience_states/supplementary_conflicts。合并规则：

    - 同 (code, activity_id) 只保留一行，后到的报告侧行覆盖结构行
      （记录侧冲突文案更具体）；重复调用得到同一结果。
    - 结构 route_unmeasured 在有报告路线事实时按其未测量行重建
      （"有记录但缺有效测量"也计入，与报告同一口径）。
    """
    rows: list[dict] = []

    def add(row) -> None:
        if not isinstance(row, Mapping):
            return
        row = dict(row)
        row["category"] = row.get("category") or finding_category(str(row.get("code") or ""))
        key = _finding_key(row)
        rows[:] = [existing for existing in rows if _finding_key(existing) != key]
        rows.append(row)

    for row in structural_rows or ():
        add(row)
    report = report if isinstance(report, Mapping) else None
    if report is None:
        rows[:] = list(classify_findings(plan, rows))
        return rows
    unverified = [row for row in (report.get("route_unverified") or ())
                  if isinstance(row, Mapping)]
    if unverified:
        # 与报告同一口径：结构 findings 只按"无 route_record_id"生成
        # route_unmeasured，这里改用报告侧的未测量活动重建，把"有记录但
        # 缺有效测量"的段也计入，同一活动不重复计数。
        rows[:] = [row for row in rows if row.get("code") != "route_unmeasured"]
        seen_ids: set = set()
        for row in unverified:
            activity_id = row.get("activity_id")
            if activity_id and activity_id in seen_ids:
                continue
            if activity_id:
                seen_ids.add(activity_id)
            day = row.get("day", row.get("day_index"))
            title = str(row.get("title") or "交通").strip()
            add({
                "code": "route_unmeasured",
                "day_index": day,
                "activity_id": activity_id,
                "message": (f"第 {day} 天「{title}」只定位到行政区域，需重查具体地点，不能据此推算到站时间"
                            if row.get("reason") == "route_endpoint_too_coarse"
                            else f"第 {day} 天「{title}」尚无有效路线测量依据"),
            })
    for issue in report.get("route_time_conflicts") or ():
        if not isinstance(issue, Mapping):
            continue
        add({
            "code": "route_time_conflict",
            "day_index": issue.get("day_index", issue.get("day")),
            "activity_id": issue.get("activity_id"),
            "message": str(issue.get("message") or "路线耗时与后续日程冲突"),
        })
    for issue in report.get("schedule_issues") or ():
        if not isinstance(issue, Mapping):
            continue
        add({
            "code": "schedule_evidence_invalid",
            "category": "decision",
            "day_index": issue.get("day_index", issue.get("day")),
            "activity_id": issue.get("activity_id"),
            "message": issue.get("message"),
        })
    for row in report.get("opening_conflicts") or ():
        if not isinstance(row, Mapping):
            continue
        if row.get("schedule_only"):
            # 闭馆/名额受限等纯场次状态冲突不产生 finding 行：decision 发
            # 现统一由 core_experience_unverified（experience_states）承载，
            # 避免同一活动两行 decision 重复计数；该行仍保留在
            # facts.opening_conflicts 供 needs_decision 规则与 details 使用。
            continue
        add({
            "code": "opening_hours_conflict",
            "day_index": row.get("day", row.get("day_index")),
            "activity_id": row.get("activity_id"),
            "message": row.get("message", row.get("warning")),
        })
    for row in report.get("experience_states") or ():
        if not isinstance(row, Mapping):
            continue
        note = str(row.get("note") or row.get("schedule_note") or "体验安排待核实").rstrip("。；")
        day = row.get("day", row.get("day_index"))
        title = str(row.get("title") or "").strip()
        add({
            "code": "core_experience_unverified",
            "day_index": day,
            "activity_id": row.get("activity_id"),
            "message": (f"第 {day} 天「{title}」{note}"
                        "；出发前请以场馆官方公告为准"),
            "category": ("decision" if row.get("state", row.get("schedule_state"))
                         in _DECISION_SCHEDULE_STATES else "verification"),
        })
    for row in report.get("supplementary_conflicts") or ():
        if isinstance(row, Mapping) and not row.get("optional"):
            add({
                "code": "supplementary_research_conflict",
                "category": "decision",
                "day_index": row.get("day", row.get("day_index")),
                "activity_id": row.get("activity_id"),
                "message": row.get("message"),
            })
    rows[:] = list(classify_findings(plan, rows))
    return rows


def prediction_report_view(report_prediction) -> dict:
    """从就绪预测 dict 提取评估所需的报告侧事实投影（缺键容忍）。"""
    if not isinstance(report_prediction, Mapping):
        return {}
    coverage = report_prediction.get("route_coverage")
    coverage_rows = (coverage.get("rows") if isinstance(coverage, Mapping) else None) or ()
    opening_conflicts = [row for row in report_prediction.get("opening_conflicts") or ()
                         if isinstance(row, Mapping)]
    experience_states = []
    for row in report_prediction.get("performance_unverified") or ():
        if not isinstance(row, Mapping):
            continue
        state = str(row.get("schedule_state") or "")
        if state in _DECISION_SCHEDULE_STATES:
            # 闭馆/名额受限与报告 conflicts 同档：以冲突行参与判定
            # （schedule_only：只进 needs_decision 规则/details，不产生
            # opening_hours_conflict finding 行，避免与体验行重复计数）。
            opening_conflicts.append({
                "day": row.get("day"), "activity_id": row.get("activity_id"),
                "title": row.get("title"),
                "warning": str(row.get("schedule_note") or "").rstrip("。；"),
                "optional": False, "schedule_state": state,
                "schedule_only": True,
            })
        experience_states.append(row)
    return {
        "route_unverified": list(coverage_rows),
        "route_time_conflicts": list(report_prediction.get("route_time_conflicts") or ()),
        "schedule_issues": list(report_prediction.get("schedule_issues") or ()),
        "opening_conflicts": opening_conflicts,
        "experience_states": experience_states,
        "supplementary_conflicts": [],
    }


@dataclass(frozen=True)
class WorkspaceFacts:
    """评估输入：两个消费点实际用到的确定性事实（一次构建、明确来源）。

    - 工作台侧由 :func:`working_workspace_facts` 从草稿/工作稿/就绪预测组装；
    - 报告侧由 :func:`report_workspace_facts` 从 plan/days/trip facts 组装。
    """

    plan: ActivityPlan | None = None
    #: 结构 findings 行（Finding.model_dump，可含已合并的报告侧行）
    findings: tuple = ()
    return_fact: Any = None
    item_kinds: Mapping = field(default_factory=dict)
    requested_day_indices: tuple = ()
    planned_day_indices: tuple = ()
    missing_day_indices: tuple = ()
    #: requested_day_indices 为空时是否属于"用户未定天数"（False=未知，需 partial）
    requested_days_known: bool = True
    #: 报告侧事实（route 判定子集与 days 冲突行）；工作台无预测时为空
    route_status: str | None = None
    route_provider_verified_count: int = 0
    route_unverified: tuple = ()
    route_time_conflicts: tuple = ()
    schedule_issues: tuple = ()
    #: None = 工作台侧：由合并 findings 推导（decision 级接驳/待核到达）
    departure_issues: tuple | None = None
    opening_conflicts: tuple = ()
    experience_states: tuple = ()
    supplementary_conflicts: tuple = ()
    # 结构聚合（两引擎口径一致的结构派生）
    delivery_gaps: tuple = ()
    optional_dependencies: tuple = ()
    lodging: Mapping = field(default_factory=dict)
    important_implicit_moves: tuple = ()
    meal_gap_days: tuple = ()
    # 工作台维度（报告侧保持默认）
    blockers: tuple = ()
    missing_requirement_labels: tuple = ()
    itinerary_state: str = "empty"
    activity_count: int = 0
    readiness_ready: bool = False
    revision_id: str | None = None
    requirements_version: int | None = None
    has_revision: bool = False
    #: 就绪预测的保守下限（等价原 _delivery_with_prediction：只加严不放宽）
    predicted_state: str | None = None
    predicted_reason: str | None = None
    goal: ReportGoal | None = None

    @property
    def optional_activity_ids(self) -> set:
        return {aid for aid, kind in self.item_kinds.items() if kind == "optional"}


@dataclass(frozen=True)
class Assessment:
    """单一判定结果；两个消费者各取只读投影。"""

    state: str
    reason: str
    findings: tuple
    issue_counts: dict
    details: dict
    facts: WorkspaceFacts
    #: 预测保守下限是否改写了 reason（工作台投影据此输出
    #: ``report_readiness_reason``，与原 _delivery_with_prediction 一致）
    prediction_reason_applied: bool = False

    def for_report(self) -> tuple[str, dict]:
        """报告三态投影：形状/语义与原 ``assess_report`` 返回一致。"""
        return self.state, dict(self.details)

    def for_workspace(self) -> dict:
        """工作台投影：形状/语义与原 ``delivery_status`` 返回一致。"""
        facts = self.facts
        findings = self.findings
        requested = list(facts.requested_day_indices)
        advisories = []
        if facts.missing_day_indices:
            planned = "、".join(str(index) for index in facts.planned_day_indices) or "无"
            missing_text = "、".join(str(index) for index in facts.missing_day_indices)
            advisories.append({
                "code": "requested_days_incomplete",
                "label": f"第 {missing_text} 天未安排",
                "message": f"用户要求 {len(requested)} 天，当前有安排的日期为第 {planned} 天；"
                           "可以生成预览，但不能视为完整规划。",
                "next_step": "补齐缺失日期并重新提交工作稿后再生成最终攻略。",
            })
        route_rows = [row for row in findings if row.get("code") == "route_unmeasured"]
        if route_rows:
            advisories.append({
                "code": "route_unmeasured",
                "label": f"{len(route_rows) or 1} 段交通路线未测量",
                "message": "部分交通活动尚无路线测量依据；报告会如实标注，不阻塞生成预览。",
                "next_step": "补齐路线查询后绑定 route_record_id，或保留待核实并在报告中标注。",
            })
        route_conflicts = [row for row in findings if row.get("code") == "route_time_conflict"]
        if route_conflicts:
            advisories.append({
                "code": "route_time_conflict",
                "label": f"{len(route_conflicts)} 处路线耗时与日程冲突",
                "message": "；".join(
                    str(row.get("message") or "").strip()
                    for row in route_conflicts[:4] if row.get("message")),
                "next_step": "按绑定路线耗时调整交通出发时间，或把后续活动开始时间改到预计到达"
                             "时刻及之后；不要用缩短活动时长掩盖路线冲突。",
            })
        experience_rows = [row for row in findings
                           if row.get("code") == "core_experience_unverified"]
        if experience_rows:
            advisories.append({
                "code": "core_experience_unverified",
                "label": f"{len(experience_rows)} 项体验或预约安排需确认",
                "message": "；".join(
                    str(row.get("message") or "").strip()
                    for row in experience_rows[:4] if row.get("message")),
                "next_step": "先查官方排期/可预约信息；无法核实时主动研究同城或同片区的可行替代"
                             "体验，说明替代方案的证据与不确定性；若影响成行或需改路线/日期，"
                             "用 ask_user 让用户选择，不要虚构演出场次。",
            })
        other_verification = [
            row for row in findings
            if finding_category(row.get("code")) == "verification"
            and row.get("code") not in {
                "route_unmeasured", "core_experience_unverified",
                "return_unverified", "return_place_unverified", *_CONTINUITY_CODES}
        ]
        if other_verification:
            advisories.append({
                "code": "verification_pending",
                "label": f"{len(other_verification)} 项待核实",
                "message": "部分活动地点或返程归属尚未核实；报告会如实标注，不阻塞保存或生成。",
            })
        if facts.delivery_gaps:
            missing = {field for gap in facts.delivery_gaps for field in gap["missing"]}
            target = "地点或时间"
            if missing == {"place"}:
                target = "地点"
            elif missing == {"start_time"}:
                target = "时间"
            steps = []
            if "place" in missing:
                steps.append("缺地点的活动核对后补 place，不用附近地标代替实际地点")
            if "start_time" in missing:
                steps.append("缺时间的活动补 start_time，时刻未定可用 time_note 写建议时段或待核原因")
            steps.append("无法确认的项目保留待核实，向用户说明")
            advisories.append({
                "code": "core_arrangements_incomplete",
                "label": f"{len(facts.delivery_gaps)} 项核心安排待补{target}",
                "message": f"部分核心活动缺{target}，可以先保存框架，报告按预览标注。",
                "next_step": "；".join(steps) + "。",
            })
        lodging = facts.lodging
        lodging_unresolved = int(lodging.get("unresolved_nights") or 0)
        lodging_expected = int(lodging.get("expected_nights") or 0)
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
        if facts.important_implicit_moves:
            rows = [f"第{row.get('day_index')}天「{row.get('title')}」"
                    f"{(row.get('from') or {}).get('name')} → {(row.get('to') or {}).get('name')}"
                    for row in facts.important_implicit_moves[:4]]
            advisories.append({
                "code": "cross_city_implicit_move",
                "label": f"{len(facts.important_implicit_moves)} 处跨城/跨行政区移动未安排显式交通",
                "message": "；".join(rows) + "；普通短距离换点可保留，但跨城移动缺少交通衔接需补齐或如实标注。",
                "next_step": "补一条显式交通活动，或在报告/对话中明确说明交通未安排、需自行衔接。",
            })
        if facts.meal_gap_days:
            days_text = "、".join(str(day) for day in facts.meal_gap_days[:10])
            advisories.append({
                "code": "meal_uncovered",
                "label": f"第 {days_text} 天未安排餐饮锚点",
                "message": "这些日期没有 dining 活动；可补充餐饮活动/区域候选或明确自由用餐，"
                           "不强制每餐绑定具体 POI，rest 不自动当作餐饮。",
                "next_step": "补餐饮活动或明确自由用餐/区域建议，不要把餐饮选择全部留给用户。",
            })
        continuity_rows = [row for row in findings if row.get("code") in _CONTINUITY_CODES]
        if continuity_rows:
            advisories.append({
                "code": "route_continuity",
                "label": f"{len(continuity_rows)} 处行程衔接需核对",
                "message": "；".join(
                    str(row.get("message") or "").strip()
                    for row in continuity_rows[:4] if row.get("message")),
                "next_step": "按提示补齐餐饮地点/片区、调整同日折返或住宿后外出、"
                             "预留高铁进站与换乘余量，并统一跨日交通起点后再落稿。",
            })
        if facts.optional_dependencies:
            advisories.append({
                "code": "optional_dependency",
                "label": f"{len(facts.optional_dependencies)} 处行程依赖备选活动",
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
        } for label in facts.missing_requirement_labels)
        return_advisory = _workspace_return_advisory(facts, findings)
        if return_advisory is not None:
            advisories.append(return_advisory)
        state_label = (
            "行程天数未确定" if facts.itinerary_state == "partial" and not requested else
            {"empty": "待形成行程", "needs_review": "行程待核对",
             "partial": "部分日期已安排", "ready": "全部日期已安排"}[facts.itinerary_state])
        delivery = {
            "itinerary_state": facts.itinerary_state,
            "state_label": state_label,
            "report_readiness": self.state,
            "can_generate_report": not facts.blockers,
            "revision_id": facts.revision_id,
            "requirements_version": facts.requirements_version,
            "planned_days": list(facts.planned_day_indices),
            "activity_count": facts.activity_count,
            "readiness_ready": facts.readiness_ready,
            "missing_labels": list(facts.missing_requirement_labels),
            "blockers": list(facts.blockers),
            "issue_counts": dict(self.issue_counts),
            "advisories": advisories,
            "arrangement_gaps": list(facts.delivery_gaps)[:20],
            "optional_dependencies": list(facts.optional_dependencies)[:20],
            "lodging_coverage": dict(facts.lodging),
            "important_implicit_moves": list(facts.important_implicit_moves)[:8],
            "meal_gap_days": list(facts.meal_gap_days),
        }
        if self.prediction_reason_applied and facts.predicted_reason:
            delivery["report_readiness_reason"] = facts.predicted_reason
        return delivery


def _workspace_return_advisory(facts: WorkspaceFacts, findings) -> dict | None:
    """返程未闭环/归属未核实：advisory 而非 blocker（不计 pending）。"""
    if not facts.has_revision or facts.plan is None:
        return None
    fact = facts.return_fact
    endpoint_unverified = any(
        row.get("code") == "return_unverified" for row in findings)
    if fact is not None and fact.status in {"unclosed", "ambiguous"}:
        if endpoint_unverified:
            # 有返程交通但终点城市归属未核实：如实标注，不催用户补返程，
            # 也不计入 pending_count（return_unverified 属 verification）。
            return {
                "code": "return_unclosed",
                "label": "返程地点归属待核实",
                "message": "返程交通已安排，但返程终点的城市归属尚未核实；"
                           "报告会如实标注，不阻塞生成预览。",
                "next_step": "在对话中明确返程终点城市，或补充该地点的核实记录；"
                             "若返程确有调整，请更新最后一天的返程交通。",
            }
        return {
            "code": "return_unclosed",
            "label": "返程尚未闭环",
            "message": "最后一天没有回到出发地，也没有明确的返程交通；"
                       "报告可能只保存为 partial，或因引用返程事实而保存失败。",
            "next_step": "在对话中补一条从最后一站返回出发地的交通活动，或明确最后一天休息。",
        }
    return None


def _strip_conflict_row(row: Mapping) -> dict:
    """报告 details 中 conflicts 行保持原四键形状（activity_id 仅供内部合并）。"""
    return {"day": row.get("day"), "title": row.get("title"),
            "warning": row.get("warning"), "optional": bool(row.get("optional"))}


def _goal_chain(facts: WorkspaceFacts) -> tuple[tuple[int, str] | None, list[str]]:
    """按 ReportGoal.core_requirements 顺序评估；首个未满足即停，只加严。"""
    plan = facts.plan
    if plan is None or facts.goal is None:
        return None, []
    fact = facts.return_fact
    items = [item for day in plan.days for item in day.items]
    advisories: list[str] = []
    for requirement in (getattr(facts.goal, "core_requirements", ()) or ()):
        if requirement.kind == "return":
            wrong_day = (requirement.day_index is not None and fact is not None
                         and fact.day_index != requirement.day_index)
            if fact is None or fact.status != "known" or wrong_day:
                return (2, "core_return_unmet"), advisories
        elif requirement.kind == "include_heritage":
            if not any(item.kind == "heritage" for item in items):
                return (2, "core_heritage_unmet"), advisories
        elif requirement.kind == "visit":
            if requirement.day_index is not None:
                day_items = [item for day in plan.days
                             if day.day_index == requirement.day_index
                             for item in day.items]
                if not any(item.kind in {"heritage", "poi"} for item in day_items):
                    return (2, "core_visit_unmet"), advisories
            else:
                # 无指定日：只能确认行程中有可参观安排，原文进 advisories
                if not any(item.kind in {"heritage", "poi"} for item in items):
                    return (2, "core_visit_unmet"), advisories
                advisories.append(requirement.statement)
        elif requirement.kind == "date":
            if requirement.day_index is not None:
                if requirement.day_index not in {day.day_index for day in plan.days}:
                    return (2, "core_date_unmet"), advisories
            else:
                advisories.append(requirement.statement)
        elif requirement.kind == "performance" and getattr(facts.goal, "purpose", None) == "executable":
            return (1, "core_performance_unverified"), advisories
        elif requirement.kind == "other":
            # 普通路线/人数/住宿等目标没有结构化校验器；作为内容覆盖提示，
            # 不把整份报告判成 needs_decision。真正无法执行的核心冲突由
            # return/include_heritage 与日程冲突处理。
            advisories.append(requirement.statement)
    return None, advisories


def assess_workspace(facts: WorkspaceFacts) -> Assessment:
    """单一三态判定：合并后取最高严重度，同档按原报告优先级取 reason。"""
    report_view = {
        "route_unverified": facts.route_unverified,
        "route_time_conflicts": facts.route_time_conflicts,
        "schedule_issues": facts.schedule_issues,
        "opening_conflicts": facts.opening_conflicts,
        "experience_states": facts.experience_states,
        "supplementary_conflicts": facts.supplementary_conflicts,
    }
    findings = unified_findings(facts.findings, plan=facts.plan, report=report_view)
    counts = finding_counts(findings, optional_activity_ids=facts.optional_activity_ids)

    schedule_issues = [row for row in facts.schedule_issues if isinstance(row, Mapping)]
    route_time_conflicts = [row for row in facts.route_time_conflicts if isinstance(row, Mapping)]
    opening_conflicts = [row for row in facts.opening_conflicts if isinstance(row, Mapping)]
    experience_states = [row for row in facts.experience_states if isinstance(row, Mapping)]
    if facts.departure_issues is not None:
        departure_rows = list(facts.departure_issues)
    else:
        # 工作台侧：与原 delivery_status 决策集一致（decision 级接驳 +
        # 待核实到达），来自合并后的 findings。
        departure_rows = [
            row for row in findings
            if row.get("code") == "departure_access_unverified"
            or (row.get("code") == "transfer_buffer_short"
                and row.get("category") == "decision")]

    core_conflicts = [row for row in opening_conflicts if not row.get("optional")]
    optional_conflict_rows = [row for row in opening_conflicts if row.get("optional")]
    # 工作台侧结构性 decision 冲突（place.opening_hours 或结构路线时间）
    # 与报告侧冲突同档：报告事实已覆盖的活动不重复计入。
    covered_ids = ({row.get("activity_id") for row in opening_conflicts}
                   | {row.get("activity_id") for row in route_time_conflicts})
    titles = {}
    if facts.plan is not None:
        titles = {item.activity_id: item.title
                  for day in facts.plan.days for item in day.items}
    for row in findings:
        if row.get("code") not in {"opening_hours_conflict", "route_time_conflict"}:
            continue
        activity_id = row.get("activity_id")
        if activity_id in facts.optional_activity_ids or activity_id in covered_ids:
            continue
        core_conflicts.append({
            "day": row.get("day_index"), "activity_id": activity_id,
            "title": titles.get(activity_id), "warning": row.get("message"),
            "optional": False,
        })
    optional_conflicts = [_strip_conflict_row(row) for row in optional_conflict_rows]
    goal_hit, goal_advisories = _goal_chain(facts)

    # 候选规则：(order, severity, reason, payload)。order 沿用原
    # assess_report 的线性优先级；最终取 severity 最高者，同档取最小 order。
    rules: list[tuple[float, int, str, dict]] = []

    def add(order: float, severity: int, reason: str, payload: dict | None = None) -> None:
        rules.append((order, severity, reason, payload or {}))

    if facts.blockers:
        add(-1, 3, "workspace_blocked")
    for code, severity in (("outside_visit_window", 2), ("self_arranged_conflict", 2),
                           ("visit_time_unknown", 1)):
        issues = [row for row in findings if row.get("code") == code]
        if issues:
            add(-0.5, severity, code, {"issues": issues[:8]})
    if core_conflicts:
        add(0, 2, "frozen_itinerary_conflict", {
            "conflicts": [_strip_conflict_row(row) for row in core_conflicts],
            "optional_conflicts": optional_conflicts,
        })
    if schedule_issues:
        add(1, 2, "schedule_evidence_invalid", {
            "schedule_issues": schedule_issues[:8],
            "optional_conflicts": optional_conflicts,
        })
    if route_time_conflicts:
        add(2, 2, "route_time_conflict", {
            "conflicts": route_time_conflicts,
            "route_time_conflicts": route_time_conflicts,
            "optional_conflicts": optional_conflicts,
        })
    if any(row.get("code") == "transfer_buffer_short" for row in departure_rows):
        add(3, 2, "transfer_buffer_short", {"departure_issues": departure_rows[:8]})
    if goal_hit is not None and goal_hit[0] == 2:
        add(4, 2, goal_hit[1])
    if facts.route_status in {"partial", "unavailable"}:
        add(5, 1, "route_facts_incomplete", {
            "unverified": [row for row in facts.route_unverified
                           if isinstance(row, Mapping)][:8]})
    elif facts.route_status in {"unverified_source", "mixed_provenance"}:
        add(6, 1, "route_facts_unverified_source", {
            "provider_verified_count": facts.route_provider_verified_count})
    elif any(row.get("code") == "route_unmeasured" for row in findings):
        # 工作台侧无 route status 时的同档口径：结构/重建的未测量行
        add(6.5, 1, "route_facts_incomplete", {
            "unverified": [row for row in facts.route_unverified
                           if isinstance(row, Mapping)][:8]})
    if facts.missing_day_indices:
        add(7, 1, "requested_days_incomplete")
    if not facts.requested_day_indices and not facts.requested_days_known:
        add(7.5, 1, "requested_days_unknown")
    if goal_hit is not None and goal_hit[0] == 1:
        add(8, 1, goal_hit[1])
    if (facts.plan is not None and facts.plan.round_trip_required
            and facts.return_fact is not None and facts.return_fact.status != "known"):
        add(9, 1, "return_unverified")
    if facts.delivery_gaps:
        add(10, 1, "core_arrangements_incomplete", {
            "gap_count": len(facts.delivery_gaps),
            "gaps": list(facts.delivery_gaps)[:10],
            "optional_conflicts": optional_conflicts,
            "advisories": goal_advisories,
        })
    lodging = facts.lodging
    expected_nights = int(lodging.get("expected_nights") or 0)
    unresolved_nights = int(lodging.get("unresolved_nights") or 0)
    if expected_nights > 0 and unresolved_nights > 0:
        add(11, 1, "lodging_coverage_incomplete", {
            "expected_nights": expected_nights,
            "unresolved_nights": unresolved_nights,
            "unplaced_nights": int(lodging.get("unplaced_nights") or 0),
            "missing_nights": int(lodging.get("missing_nights") or 0),
            "night_slots": lodging.get("night_slots") or [],
            "optional_conflicts": optional_conflicts,
            "advisories": goal_advisories,
        })
    if facts.important_implicit_moves:
        add(12, 1, "cross_city_implicit_move", {
            "moves": list(facts.important_implicit_moves)[:8],
            "optional_conflicts": optional_conflicts,
            "advisories": goal_advisories,
        })
    if facts.optional_dependencies:
        add(13, 1, "optional_activity_dependency", {
            "dependencies": list(facts.optional_dependencies)[:8],
            "optional_conflicts": optional_conflicts,
            "advisories": goal_advisories,
        })
    if any(row.get("state", row.get("schedule_state")) in _VERIFICATION_SCHEDULE_STATES
           and not row.get("optional") for row in experience_states):
        add(14, 1, "core_experience_unverified")
    if departure_rows:
        add(15, 1, "departure_access_unverified", {"departure_issues": departure_rows[:8]})

    prediction_reason_applied = False
    if rules:
        severity = max(rule[1] for rule in rules)
        _order, _sev, reason, payload = min(
            (rule for rule in rules if rule[1] == severity), key=lambda rule: rule[0])
        state = {3: "blocked", 2: "needs_decision", 1: "partial", 0: "complete"}[severity]
    else:
        reason = "core_requirements_satisfied"
        payload = {"optional_conflicts": optional_conflicts,
                   "advisories": goal_advisories}
        state = "complete"
    # 保守下限（原 _delivery_with_prediction 语义）：预测只加严不放宽；
    # 预测档位不低于当前档位时以其 reason 校准（含同档替换，与原行为
    # 一致：同档也会写 report_readiness_reason）。
    predicted = facts.predicted_state
    if predicted in STATE_SEVERITY and STATE_SEVERITY[predicted] >= STATE_SEVERITY[state]:
        if STATE_SEVERITY[predicted] > STATE_SEVERITY[state]:
            state = predicted
        if facts.predicted_reason:
            reason = facts.predicted_reason
            prediction_reason_applied = True
    details = {"reason": reason, **payload}
    return Assessment(state=state, reason=reason, findings=tuple(findings),
                      issue_counts=counts, details=details, facts=facts,
                      prediction_reason_applied=prediction_reason_applied)


def working_workspace_facts(
    plan, findings, *, return_fact=None, requested_days=(), planned_days=(),
    missing_days=(), requested_days_known=True, item_kinds=None, blockers=(),
    missing_requirement_labels=(), itinerary_state="empty", activity_count=0,
    readiness_ready=False, revision_id=None, requirements_version=None,
    has_revision=False, delivery_gaps=(), optional_dependencies=(), lodging=None,
    important_implicit_moves=(), meal_gap_days=(), report_prediction=None,
) -> WorkspaceFacts:
    """工作台侧事实组装：结构数据 + 可选的就绪预测投影。"""
    report_view = prediction_report_view(report_prediction)
    prediction = report_prediction if isinstance(report_prediction, Mapping) else None
    return WorkspaceFacts(
        plan=plan,
        findings=tuple(findings or ()),
        return_fact=return_fact,
        item_kinds=item_kinds or {},
        requested_day_indices=tuple(requested_days),
        planned_day_indices=tuple(planned_days),
        missing_day_indices=tuple(missing_days),
        requested_days_known=requested_days_known,
        route_status=(prediction or {}).get("route_status"),
        route_unverified=tuple(report_view.get("route_unverified") or ()),
        route_time_conflicts=tuple(report_view.get("route_time_conflicts") or ()),
        schedule_issues=tuple(report_view.get("schedule_issues") or ()),
        departure_issues=None,
        opening_conflicts=tuple(report_view.get("opening_conflicts") or ()),
        experience_states=tuple(report_view.get("experience_states") or ()),
        supplementary_conflicts=(),
        delivery_gaps=tuple(delivery_gaps or ()),
        optional_dependencies=tuple(optional_dependencies or ()),
        lodging=lodging or {},
        important_implicit_moves=tuple(important_implicit_moves or ()),
        meal_gap_days=tuple(meal_gap_days or ()),
        blockers=tuple(blockers or ()),
        missing_requirement_labels=tuple(missing_requirement_labels or ()),
        itinerary_state=itinerary_state,
        activity_count=activity_count,
        readiness_ready=readiness_ready,
        revision_id=revision_id,
        requirements_version=requirements_version,
        has_revision=has_revision,
        predicted_state=(prediction or {}).get("readiness"),
        predicted_reason=(prediction or {}).get("reason"),
    )


def report_workspace_facts(plan: ActivityPlan, days, *, goal: ReportGoal | None = None,
                           facts: Mapping | None = None,
                           supplementary_conflicts=()) -> WorkspaceFacts:
    """报告侧事实组装：build_trip_facts/build_report_days 产物 → 评估输入。"""
    facts = facts or {}
    route = facts.get("route") or {}
    structure = facts.get("structure") or {}
    lodging = facts.get("lodging") or {}
    requested = list(range(1, plan.requested_days + 1)) if plan.requested_days else []
    # 与工作台 itinerary_coverage 同口径：空白天（items 为空）不计入已安排。
    planned = [day.day_index for day in plan.days if day.items]
    missing = sorted(set(requested) - set(planned))
    item_kinds = {item.activity_id: item.kind for day in plan.days for item in day.items}
    opening_conflicts = []
    experience_states = []
    for day in days or ():
        day_no = day.get("day")
        for item in (*day.get("items", ()), *day.get("inactive_items", ())):
            if not isinstance(item, Mapping):
                continue
            state = str(item.get("schedule_state") or "")
            if (item.get("opening_warning", item.get("warning"))
                    or state in _DECISION_SCHEDULE_STATES):
                opening_conflicts.append({
                    "day": day_no, "activity_id": item.get("activity_id"),
                    "title": item.get("title"),
                    "warning": item.get("warning") or item.get("schedule_note"),
                    "optional": bool(item.get("optional")),
                    "schedule_state": state,
                    # 仅由闭馆/名额受限状态触发（无真实开放时段冲突）的行
                    # 不生成 finding 行：decision 发现由
                    # core_experience_unverified 承载，避免重复计数。
                    "schedule_only": not item.get("opening_warning"),
                })
            if (item.get("schedule_note")
                    and state != "exhibition_only"
                    and item.get("kind") in _EXPERIENCE_ITEM_KINDS):
                experience_states.append({
                    "day": day_no, "activity_id": item.get("activity_id"),
                    "title": item.get("title"), "state": state,
                    "note": item.get("schedule_note"),
                    "optional": bool(item.get("optional")),
                })
    fact = derive_return_fact(plan, facts.get("_place_scope"))
    structural_rows = [item.model_dump() for item in plan.findings(
        return_fact=fact, route_durations=point_route_durations(route.get("rows")))]
    route_departures = route.get("departure_issues")
    return WorkspaceFacts(
        plan=plan,
        findings=tuple(structural_rows),
        return_fact=fact,
        item_kinds=item_kinds,
        requested_day_indices=tuple(requested),
        planned_day_indices=tuple(planned),
        missing_day_indices=tuple(missing),
        requested_days_known=plan.requested_days is not None,
        route_status=route.get("status"),
        route_provider_verified_count=int(route.get("provider_verified_count") or 0),
        route_unverified=tuple(row for row in route.get("unverified") or ()
                               if isinstance(row, Mapping)),
        route_time_conflicts=tuple(row for row in route.get("route_time_conflicts") or ()
                                   if isinstance(row, Mapping)),
        schedule_issues=tuple(row for row in route.get("schedule_issues") or ()
                              if isinstance(row, Mapping)),
        departure_issues=(tuple(route_departures)
                          if route_departures is not None
                          else tuple(row.model_dump()
                                     for row in departure_findings(plan))),
        opening_conflicts=tuple(opening_conflicts),
        experience_states=tuple(experience_states),
        supplementary_conflicts=tuple(row for row in supplementary_conflicts or ()
                                      if isinstance(row, Mapping)),
        delivery_gaps=tuple(plan.delivery_gaps()),
        optional_dependencies=tuple(plan.optional_dependencies()),
        lodging=lodging,
        important_implicit_moves=tuple(structure.get("important_implicit_moves") or ()),
        meal_gap_days=(),
        blockers=(),
        missing_requirement_labels=(),
        itinerary_state="ready",
        activity_count=len([item for day in plan.days for item in day.items]),
        readiness_ready=True,
        revision_id=None,
        requirements_version=None,
        has_revision=False,
        predicted_state=None,
        predicted_reason=None,
        goal=goal,
    )
