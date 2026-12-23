"""RG-01..RG-05: closed report settlement and budget accounting.

The live execution loop settles a report operation with status="incomplete"
when the next model reservation cannot fit. That is an execution-side stop, not
a Run terminal status; passing it to the Run-status mapper was the production
contract bug (ValueError -> stage wrapper -> CHECKPOINT_FAILURE).
"""
import pytest

from Agent.core.contracts import ErrorCode
from Agent.core.contracts.errors import HarnessRuntimeError
from Agent.domain.plan_artifacts.report_operation import (
    settlement_operation_outcome, terminal_operation_outcome)
from Agent.orchestration.report.report_task_policy import ReportTaskPolicy
from Agent.runtime.models.model_accounting import AttemptAccounting


def test_budget_incomplete_settlement_maps_to_budget_exhausted():
    assert settlement_operation_outcome("incomplete", "RUN_LIMIT_EXCEEDED") == (
        "incomplete", "budget_exhausted")


def test_draft_invalid_settlement_maps_to_invalid_report():
    """工作稿事实缺口不是预算耗尽：终止码必须落到 invalid_report。"""
    assert terminal_operation_outcome("failed", "REPORT_DRAFT_INVALID") == (
        "incomplete", "invalid_report")


def test_incomplete_without_budget_reason_is_rejected():
    with pytest.raises(HarnessRuntimeError) as error:
        settlement_operation_outcome("incomplete", None)
    assert error.value.error.code is ErrorCode.VALIDATION_ERROR
    assert (error.value.error.details or {}).get("reason") == "report_settlement_invalid"


def test_non_terminal_run_status_is_validation_not_checkpoint_failure():
    with pytest.raises(HarnessRuntimeError) as error:
        terminal_operation_outcome("incomplete")
    assert error.value.error.code is ErrorCode.VALIDATION_ERROR
    assert error.value.error.code is not ErrorCode.CHECKPOINT_FAILURE


@pytest.mark.parametrize("status,error_code,expected", [
    ("completed", None, ("incomplete", "needs_user_decision")),
    ("failed", "CHECKPOINT_FAILURE", ("failed", "execution_recovery_required")),
    ("failed", None, ("failed", "provider_failed")),
    ("cancelled", "RUN_LIMIT_EXCEEDED", ("cancelled", "cancelled")),
])
def test_terminal_mapping_remains_strict(status, error_code, expected):
    assert terminal_operation_outcome(status, error_code) == expected


class _Budget:
    def __init__(self, remaining):
        self.remaining_tokens = remaining
        self.max_output_tokens = 8192
        self.receipts = []

    def record(self, value):
        self.receipts.append(value)


@pytest.mark.parametrize("remaining,input_estimate", [
    (19_875, 31_595),   # first production sample
    (37_875, 31_206),   # second production sample
])
def test_field_budget_numbers_refuse_before_any_provider_call(remaining, input_estimate):
    budget = _Budget(remaining)
    accounting = AttemptAccounting(budget, input_estimate)
    with pytest.raises(HarnessRuntimeError) as error:
        accounting.reserve()
    assert error.value.error.code is ErrorCode.RUN_LIMIT_EXCEEDED
    assert budget.receipts == []          # no reservation, no provider attempt
    assert accounting.charged == 0


def test_exactly_enough_reservation_is_allowed_and_one_token_short_is_not():
    exact = 31_595 + 8192
    budget = _Budget(exact)
    AttemptAccounting(budget, 31_595).reserve()
    assert budget.receipts and budget.receipts[0]["phase"] == "reserved"

    short = _Budget(exact - 1)
    with pytest.raises(HarnessRuntimeError):
        AttemptAccounting(short, 31_595).reserve()
    assert short.receipts == []


def test_missing_usage_is_rejected_and_not_counted_as_zero():
    class Usage:
        prompt_tokens = 10
        completion_tokens = 5
        total_tokens = 15

    budget = _Budget(10_000)
    accounting = AttemptAccounting(budget, 10)
    accounting.reserve()
    with pytest.raises(HarnessRuntimeError) as error:
        accounting.settle(None)
    assert error.value.error.code is ErrorCode.MODEL_PROVIDER_REJECTED
    # The reservation remains recorded; unknown usage is never converted to 0.
    assert budget.receipts[0]["phase"] == "reserved"
    accounting.settle(Usage())
    assert [item["phase"] for item in budget.receipts][-1] == "settled"


class _Operations:
    def __init__(self, operation=None):
        self.operation = operation
        self.bound = []
        self.finished = []
        self.reconciled = []

    def latest_for_run(self, run_id, actor_user_id):
        return self.operation

    def settle_orphaned(self, **kwargs):
        self.reconciled.append(kwargs)

    def bind_attempt(self, operation_id, **kwargs):
        self.bound.append((operation_id, kwargs))

    def finish(self, operation_id, **kwargs):
        self.finished.append((operation_id, kwargs))
        return kwargs


class _Service:
    def __init__(self, operations=None):
        self.operations = operations if operations is not None else _Operations()


def _operation(**changes):
    value = {"operation_id": "op-1", "thread_id": "t-1", "run_id": "r-1",
             "status": "open", "assessment": None, "goal_state": "formed",
             "goal": {"purpose": "draft", "source_message_id": "m-1",
                      "core_requirements": []},
             "source_revision_id": "rev-1", "requirements_version": 1,
             "expected_latest_report_id": None, "review_state": None}
    value.update(changes)
    return value


def test_real_policy_settles_live_budget_incomplete_through_the_mapping():
    operations = _Operations(_operation())
    policy = ReportTaskPolicy(_Service(operations))
    policy.settle(run_id="r-1", actor_user_id="u-1", execution_token="token",
                  status="incomplete", error_code="RUN_LIMIT_EXCEEDED")
    assert operations.bound and operations.finished
    kwargs = operations.finished[-1][1]
    assert (kwargs["status"], kwargs["reason_code"]) == ("incomplete", "budget_exhausted")


def test_cancelled_parked_report_uses_owner_reconciliation_without_a_fake_token():
    operations = _Operations(_operation())
    policy = ReportTaskPolicy(_Service(operations))
    policy.settle(run_id="r-1", actor_user_id="u-1", execution_token=None,
                  status="cancelled", error_code="RUN_CANCELLED")
    assert operations.reconciled == [{"run_id": "r-1"}]
    assert operations.bound == [] and operations.finished == []
    operations.operation = None
    policy.settle(run_id="r-1", actor_user_id="other", execution_token=None,
                  status="cancelled", error_code="RUN_CANCELLED")
    assert operations.reconciled == [{"run_id": "r-1"}]


def test_real_policy_rejects_an_unknown_incomplete_settlement():
    operations = _Operations(_operation())
    policy = ReportTaskPolicy(_Service(operations))
    with pytest.raises(HarnessRuntimeError) as error:
        policy.settle(run_id="r-1", actor_user_id="u-1", execution_token="token",
                      status="incomplete", error_code=None)
    assert error.value.error.code is ErrorCode.VALIDATION_ERROR
    assert operations.finished == []


def _summary(operation):
    policy = ReportTaskPolicy(_Service(_Operations(operation)))
    contract = policy.current(run_id="r-1", thread_id="t-1", actor_user_id="u-1")
    return contract.summary


@pytest.mark.parametrize("status", ["open", "failed", "cancelled", "incomplete"])
def test_summary_does_not_invent_an_old_report_without_a_pointer(status):
    summary = _summary(_operation(status=status))
    # 2026-11-08 措辞：报告→攻略。负向守卫锁"无指针不得宣称旧报告可看"。
    assert "上一份攻略仍可查看" not in summary
    assert "上一份报告仍可查看" not in summary


def test_summary_mentions_old_report_only_when_the_pointer_exists():
    summary = _summary(_operation(expected_latest_report_id="artifact-old"))
    assert "上一份攻略仍可查看" in summary


def test_no_report_operation_yields_no_report_summary():
    assert ReportTaskPolicy(_Service(_Operations(None))).current(
        run_id="r-1", thread_id="t-1", actor_user_id="u-1") is None


def test_saved_operation_exposes_artifact_and_source_to_failure_guard():
    contract = ReportTaskPolicy(_Service(_Operations(_operation(
        status="saved", assessment="complete",
        result_artifact_id="artifact-1")))).current(
            run_id="r-1", thread_id="t-1", actor_user_id="u-1")
    assert contract.status == "complete"
    assert contract.input_state["source_revision_id"] == "rev-1"
    assert contract.input_state["result_artifact_id"] == "artifact-1"

def test_task_projection_states_the_user_fixed_purpose():
    contract = ReportTaskPolicy(_Service(_Operations(_operation(
        goal={"purpose": "draft", "source_message_id": "m-1", "core_requirements": []},
        goal_state="pending")))).current(
            run_id="r-1", thread_id="t-1", actor_user_id="u-1")
    assert 'purpose="draft"' in contract.pending_instruction
    assert "不得改换用途" in contract.pending_instruction


def test_formed_task_projection_keeps_the_fixed_purpose_on_rebind():
    contract = ReportTaskPolicy(_Service(_Operations(_operation(
        goal={"purpose": "draft", "source_message_id": "m-1", "core_requirements": []},
        goal_state="formed")))).current(
            run_id="r-1", thread_id="t-1", actor_user_id="u-1")
    assert "用途已固定为 draft" in contract.pending_instruction
    assert "保持 purpose/核心目标一致" in contract.pending_instruction



def test_complete_draft_report_does_not_claim_final_guide():
    draft = _summary(_operation(status="saved", assessment="complete",
                                result_artifact_id="artifact-1"))
    executable = _summary(_operation(
        status="saved", assessment="complete", result_artifact_id="artifact-1",
        goal={"purpose": "executable", "source_message_id": "m-1",
              "core_requirements": []}))
    assert "内容已完整" in draft and "最终攻略" not in draft
    assert "可作为最终攻略使用" in executable
