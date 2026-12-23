"""Report request and delivery contracts; saving and fulfilling a goal are separate."""
from typing import Literal

from pydantic import Field

from Agent.core.contracts import ErrorCode
from Agent.core.contracts.errors import HarnessRuntimeError
from Agent.domain.itinerary.activity_plan import Value

REPORT_TERMINATION_REASONS = frozenset({
    "budget_exhausted", "needs_user_decision", "cancelled",
    "provider_failed", "source_changed", "invalid_report",
    "execution_recovery_required",
})


def terminal_operation_outcome(run_status, error_code=None):
    """One business mapping for live finalization and orphan reconciliation."""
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
        return "incomplete", "invalid_report"
    if error_code == "CHECKPOINT_FAILURE":
        return "failed", "execution_recovery_required"
    if run_status == "failed":
        return "failed", "provider_failed"
    return "incomplete", "needs_user_decision"


def settlement_operation_outcome(settlement_status, error_code=None):
    """Closed mapping for live settlement requests from the execution loop."""
    if settlement_status == "incomplete":
        if error_code != "RUN_LIMIT_EXCEEDED":
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="报告结算状态不合法：incomplete 仅用于预算结束",
                details={"reason": "report_settlement_invalid",
                         "status": "incomplete",
                         "error_code": str(error_code)[:64]})
        return "incomplete", "budget_exhausted"
    return terminal_operation_outcome(settlement_status, error_code)


class CoreRequirement(Value):
    statement: str = Field(min_length=1, max_length=500)
    kind: Literal["performance", "visit", "return", "include_heritage", "date", "other"]
    day_index: int | None = Field(default=None, ge=1, le=366)


class ReportGoal(Value):
    purpose: Literal["draft", "executable"]
    source_message_id: str = Field(min_length=1, max_length=128)
    core_requirements: tuple[CoreRequirement, ...] = ()
    style: Literal["professional-handbook", "travel-magazine"] = "professional-handbook"
    edit_sections: tuple[str, ...] | None = Field(default=None, min_length=1, max_length=12)
    # 请求同时包含“先修改行程再生成攻略”时，激活前由服务端核对本 Run 的编辑
    # 回执；already_satisfied 表示当前工作稿已满足要求且无需重复修改。
    edit_outcome: Literal["applied", "already_satisfied"] | None = None


_ASSESSMENT_LABELS = {
    "complete": "行程攻略 · 内容已保存",
    "partial": "预览 · 部分安排待补齐",
    "needs_decision": "预览 · 需要先确认",
}


def assessment_label(assessment: str, purpose: str | None = None) -> str:
    """状态标签同时表达用途（意向/出行）与保存完整性，避免互相矛盾。

    draft 永远是“意向预览”（完整也不叫最终攻略）；executable 仅在
    complete 时叫“最终攻略”，partial/needs_decision 仍是待补齐/待确认。
    """
    assessment = str(assessment or "")
    if assessment not in {"complete", "partial", "needs_decision"}:
        return _ASSESSMENT_LABELS.get(assessment, assessment)
    if purpose == "draft":
        prefix = "意向预览"
    elif purpose == "executable":
        prefix = "最终攻略" if assessment == "complete" else "出行攻略"
    else:
        prefix = "行程攻略" if assessment == "complete" else "预览"
    suffix = {"complete": "内容已保存",
              "partial": "部分安排待补齐",
              "needs_decision": "需要先确认"}[assessment]
    return f"{prefix} · {suffix}"


def _public_assessment_label(assessment, purpose) -> str | None:
    if not assessment:
        return None
    return assessment_label(str(assessment), purpose)


def public_operation(record: dict) -> dict:
    """An allowlist projection; execution tokens and goal provenance stay private."""
    result = {key: record[key] for key in (
        "operation_id", "thread_id", "plan_id", "source_revision_id", "requirements_version",
        "status", "assessment", "result_artifact_id", "reason_code", "run_id", "created_at",
        "updated_at")}
    goal = record.get("goal") or {}
    result["style"] = goal.get("style") or "professional-handbook"
    result["purpose"] = goal.get("purpose")
    result["assessment_label"] = _public_assessment_label(
        result.get("assessment"), result.get("purpose"))
    return result
