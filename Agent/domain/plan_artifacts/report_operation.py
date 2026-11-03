"""C71 request and delivery contracts; saving and fulfilling a goal are separate."""
from typing import Literal, Mapping

from pydantic import Field

from Agent.core.contracts import ErrorCode
from Agent.core.contracts.errors import HarnessRuntimeError
from Agent.domain.itinerary.activity_plan import Value

# First conflict plus one bounded correction, shared by persistence and policy.
MAX_REVIEW_CONFLICTS = 2
REPORT_TERMINATION_REASONS = frozenset({"budget_exhausted", "needs_user_decision", "cancelled",
    "provider_failed", "source_changed", "invalid_report", "review_conflict", "execution_recovery_required"})
_REVIEW_ASPECTS = frozenset({"goal", "schedule", "place", "transport", "return", "evidence", "coverage", "unknown"})
# D-41：审阅项必须显式分级，服务端不按中文关键词猜严重程度。
REVIEW_CONTRADICTION_ASPECTS = frozenset({"goal", "schedule", "place", "transport", "return",
                                          "evidence", "unknown"})
REVIEW_GAP_ASPECTS = frozenset({"coverage", "evidence"})
REVIEW_SEVERITIES = frozenset({"contradiction", "gap"})
REVIEW_DECISIONS = frozenset({"ok", "conflict", "insufficient", "unavailable"})
_REVIEW_RESOLUTIONS = frozenset({"open", "reviewed_consistent", "reviewed_insufficient",
                                 "review_unavailable"})


def terminal_operation_outcome(run_status, error_code=None, *, review_exhausted=False):
    """One business mapping for live finalization and orphan reconciliation.

    ``run_status`` is a **Run terminal status**, owned by the Run lifecycle.
    A budget stop before the provider call is not a Run status; see
    :func:`settlement_operation_outcome`. Non-terminal input is a contract
    violation, reported as VALIDATION_ERROR rather than CHECKPOINT_FAILURE so
    it cannot be mistaken for a damaged checkpoint.
    """
    if run_status == "cancelled":
        return "cancelled", "cancelled"
    if run_status not in {"completed", "failed"}:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR,
            message="报告只能按已终结的Run收束",
            details={"reason": "report_settlement_invalid",
                     "status": str(run_status)[:32]})
    if error_code == "RUN_LIMIT_EXCEEDED":
        return "incomplete", "budget_exhausted"
    if error_code == "REPORT_DRAFT_INVALID":
        # 工作稿事实缺口：不是预算问题，也不是 provider 故障；用户改稿后可重试。
        return "incomplete", "invalid_report"
    if error_code == "CHECKPOINT_FAILURE":
        return "failed", "execution_recovery_required"
    if run_status == "failed":
        return "failed", "provider_failed"
    return "incomplete", "review_conflict" if review_exhausted else "needs_user_decision"


def settlement_operation_outcome(settlement_status, error_code=None, *,
                                 review_exhausted=False):
    """Closed mapping for live settlement requests from the execution loop.

    Only two shapes are accepted: a Run terminal status (delegated to
    :func:`terminal_operation_outcome`), or the explicit execution-side budget
    stop ``status="incomplete"`` with ``RUN_LIMIT_EXCEEDED``. The latter is a
    normal, non-terminal execution ending that must settle the report as
    ``incomplete/budget_exhausted``; it must never be treated as a checkpoint
    failure or as a saved report.
    """
    if settlement_status == "incomplete":
        if error_code != "RUN_LIMIT_EXCEEDED":
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="报告结算状态不合法：incomplete 仅用于预算结束",
                details={"reason": "report_settlement_invalid",
                         "status": "incomplete",
                         "error_code": str(error_code)[:64]})
        return "incomplete", "budget_exhausted"
    return terminal_operation_outcome(settlement_status, error_code,
                                      review_exhausted=review_exhausted)


def _normalized_issue(item):
    if isinstance(item, str):
        item = {"aspect": item}
    if not isinstance(item, Mapping):
        return None
    aspect = item.get("aspect")
    severity = item.get("kind")
    issue = {"aspect": aspect if isinstance(aspect, str) and aspect in _REVIEW_ASPECTS else "unknown",
             "detail": str(item.get("detail") or "")[:500],
             "activity_id": str(item["activity_id"])[:128] if item.get("activity_id") else None}
    if severity in REVIEW_SEVERITIES:
        issue["kind"] = severity
    return issue


def bounded_review_issues(conflicts):
    issues = []
    for item in list(conflicts or ())[:5]:
        issue = _normalized_issue(item)
        if issue is not None:
            issues.append(issue)
    return issues


def classify_review_outcome(outcome):
    """D-41 封闭发布判定：显式矛盾优先于总体 verdict。

    ``kind`` 缺失/未知一律按 contradiction（保守），因此旧形状或合成调用
    不能把明确矛盾写成可保存的覆盖缺口。缺口只封顶 assessment，不阻断保存；
    contradiction 无论 verdict 写 ok/insufficient 都阻断发布。

    **证据类例外（2026-11-01 产品裁定）**：``aspect == "evidence"`` 一律按
    覆盖缺口处理，即使审阅方声明为 contradiction。理由：证据类意见多是
    "某句表述未被逐字引文覆盖"，属可保存的不完整而非事实矛盾；真机上一份
    正常攻略因两条此类意见耗尽修正机会，整份报告不保存。**硬校验不放松**：
    ``compose`` 阶段的 quote 必须逐字来自真实记录（quote_unmatched /
    wrong_project 仍拒绝），编造原文依然无法发布；保存后的评估会如实标注
    未逐条核实，报告卡据此提示。
    """
    data = outcome if isinstance(outcome, Mapping) else {}
    raw_status = data.get("status")
    contradictions, gaps = [], []
    for item in list(data.get("conflicts") or ()):
        normalized = _normalized_issue(item)
        if normalized is None:
            continue
        kind = normalized.pop("kind", None)
        if normalized["aspect"] == "evidence":
            # 证据类：不阻断发布（保留原声明严重度供台账追溯）。
            if kind == "contradiction":
                normalized["declared_kind"] = "contradiction"
            kind = "gap"
        if kind is None:
            # 未声明严重度时只按封闭 aspect 归类：coverage 明确是覆盖不足；
            # 其余（含 evidence 以外的）保守按确定矛盾，绝不让可能的冲突默认通过。
            kind = "gap" if normalized["aspect"] == "coverage" else "contradiction"
        if kind == "gap" and normalized["aspect"] in REVIEW_GAP_ASPECTS:
            normalized["kind"] = "gap"
            gaps.append(normalized)
        else:
            # gap 却声明了矛盾类别、或声明为矛盾：按确定矛盾处理。
            normalized["kind"] = "contradiction"
            if normalized["aspect"] not in REVIEW_CONTRADICTION_ASPECTS:
                normalized["aspect"] = "unknown"
            contradictions.append(normalized)
    if raw_status == "conflict" and not contradictions and not gaps:
        # 只写 conflict 却没有任何明细：保守补一条矛盾（防合成调用借空冲突放行）。
        # 已有证据缺口明细时不再补——证据类已按产品裁定降级为可保存缺口。
        contradictions = [{"kind": "contradiction", "aspect": "unknown",
                           "detail": "审阅发现冲突", "activity_id": None}]
    status = raw_status if raw_status in REVIEW_DECISIONS else "unavailable"
    if contradictions:
        status = "conflict"
    elif gaps and status in {"ok", "conflict"}:
        # 只有缺口（含按裁定降级的证据类意见）时封顶为 insufficient：
        # 可保存但不允许标记 complete。
        status = "insufficient"
    reason = str(data.get("reason") or "")[:64]
    return {"status": status, "contradictions": contradictions, "gaps": gaps,
            "blocks_publish": status == "conflict",
            "complete_allowed": status == "ok",
            "reason": reason or None}


def _review_history(state):
    """Normalize history; legacy single-diagnosis states read as one open entry."""
    entries = state.get("history")
    if not isinstance(entries, list):
        if not any(state.get(key) for key in ("issues", "source_revision_id", "expression_sha256")):
            return []
        entries = [{"review_id": None, "at": None,
                    "source_revision_id": state.get("source_revision_id"),
                    "expression_sha256": state.get("expression_sha256"),
                    "issues": state.get("issues"), "resolution": "open"}]
    normalized = []
    for entry in entries[-8:]:
        if not isinstance(entry, Mapping):
            continue
        resolution = entry.get("resolution")
        normalized.append({
            "review_id": entry.get("review_id"),
            "at": entry.get("at"),
            "source_revision_id": entry.get("source_revision_id"),
            "expression_sha256": entry.get("expression_sha256"),
            "baseline_artifact_id": entry.get("baseline_artifact_id"),
            "resolution": resolution if resolution in _REVIEW_RESOLUTIONS else "open",
            "resolved_by_artifact_id": entry.get("resolved_by_artifact_id"),
            "resolved_at": entry.get("resolved_at"),
            "issues": bounded_review_issues(entry.get("issues")),
        })
    return normalized


def latest_review_diagnosis(state):
    """Latest unresolved diagnosis, regardless of the revision it targets."""
    history = _review_history(state or {})
    pending = [entry for entry in history if entry["resolution"] == "open"]
    return pending[-1] if pending else None


def review_repair_feedback(operation, *, expression_sha256=None):
    """Derived diagnostics, never user authority or an alternative itinerary.

    Only diagnostics that still target the operation's current revision (and,
    when provided, the expression about to be submitted) are exposed as current
    issues. Historical rejections stay in ``history`` but cannot masquerade as
    current defects after a rebase or a successful publish.
    """
    state = operation.get("review_state") or {}
    count = max(0, int(state.get("conflicts") or 0))
    history = _review_history(state)
    accepted = state.get("accepted")
    applies = False
    issues = []
    if operation.get("status") == "open" and not accepted:
        pending = [entry for entry in history
                   if entry["resolution"] == "open"
                   and entry["source_revision_id"] == operation.get("source_revision_id")]
        latest = pending[-1] if pending else None
        if latest is not None:
            same_expression = (not expression_sha256 or not latest["expression_sha256"]
                               or latest["expression_sha256"] == expression_sha256)
            applies = same_expression
            if same_expression:
                issues = latest["issues"]
    return {"source": "independent_review", "conflicts_seen": count,
        "remaining_repairs": max(0, MAX_REVIEW_CONFLICTS-count),
        "exhausted": count >= MAX_REVIEW_CONFLICTS,
        "diagnostics_apply_to_current_revision": applies,
        "issues": issues,
        "history": history,
        "accepted": accepted if isinstance(accepted, Mapping) else None}

OperationStatus = Literal["open", "saved", "incomplete", "failed", "cancelled", "superseded"]
DeliveryAssessment = Literal["complete", "partial", "needs_decision"]


class CoreRequirement(Value):
    statement: str = Field(min_length=1, max_length=500)
    kind: Literal["performance", "visit", "return", "include_heritage", "date", "other"]
    # 用户明确给出“第 N 天返回/某安排”时由模型声明，服务端据此做确定性校验；
    # 没有明确天数时留空，不得猜测。它属于冻结目标的一部分，不是新的事实来源。
    day_index: int | None = Field(default=None, ge=1, le=366)


class ReportGoal(Value):
    purpose: Literal["draft", "executable"]
    source_message_id: str = Field(min_length=1, max_length=128)
    core_requirements: tuple[CoreRequirement, ...] = ()
    # C71 D2：UI 只选用途时，executable 目标允许以 pending 建立、由模型首次
    # 声明补全；"executable 必须有核心要求"在目标 formed 的持久化入口强制。


def public_operation(record: dict) -> dict:
    """An allowlist projection; execution tokens and goal provenance stay private."""
    return {key: record[key] for key in (
        "operation_id", "thread_id", "plan_id", "source_revision_id", "requirements_version",
        "status", "assessment", "result_artifact_id", "reason_code", "run_id", "created_at", "updated_at")}
