"""C71 real persistence: activate before scheduling and close business state honestly."""
import asyncio
import json
import time
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from Agent.api_v1 import create_app
from Agent.core.contracts import ErrorCode, RevisionStatus, RunStatus
from Agent.domain.plan_artifacts.plan import PlanRevision
from Agent.domain.plan_artifacts.report_operation import review_repair_feedback
from Agent.orchestration.report_delivery import ReportDeliveryService
from Agent.orchestration.report_task_policy import ReportTaskPolicy
from Agent.runtime import ModelResponse, HarnessRuntimeError
from Agent.runtime.model import ToolCallRequest
from Agent.tests.api._identity_stub import SessionIdentityProviderStub
from test_mysql_activity_plan import build
from test_mysql_report_operations import state
from test_mysql_report_delivery import run_report
from conftest import requires_mysql

pytestmark = [pytest.mark.integration, requires_mysql]


def activate(service, state, revision_id, **changes):
    return service.activate(actor=state.actor, thread_id=state.thread_id, run_id=state.run_id,
        execution_token=state.token, expected_revision_id=revision_id,
        expected_requirements_version=1, purpose="draft", **changes)


def test_empty_work_cannot_activate_and_must_bind_a_non_empty_revision(state):
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("UPDATE plans SET working_revision_id=NULL WHERE plan_id=%s", (state.plan.plan_id,))
    service = ReportDeliveryService(state.persistence)
    with pytest.raises(HarnessRuntimeError) as error:
        activate(service, state, None)
    assert error.value.code is ErrorCode.VALIDATION_ERROR
    assert error.value.error.details["reason"] == "report_source_empty"
    assert state.persistence.plan_store.list_plans_by_thread(
        state.thread_id, state.actor)[0].working_revision_id is None

    first_revision = PlanRevision(revision_id=str(uuid4()), plan_id=state.plan.plan_id,
        thread_id=state.thread_id, based_on_revision_id=None, status=RevisionStatus.WORKING,
        payload=state.revision.payload, created_by_user_id=state.actor)
    state.persistence.plan_store.append_working_revision(first_revision, state.actor,
        expected_revision_id=None, expected_requirements_version=1)
    first = activate(service, state, first_revision.revision_id)
    assert first["source_revision_id"] == first_revision.revision_id

    second_revision = PlanRevision(revision_id=str(uuid4()), plan_id=state.plan.plan_id,
        thread_id=state.thread_id, based_on_revision_id=first_revision.revision_id,
        status=RevisionStatus.WORKING, payload=state.revision.payload,
        created_by_user_id=state.actor)
    state.persistence.plan_store.append_working_revision(second_revision, state.actor,
        expected_revision_id=first_revision.revision_id, expected_requirements_version=1)
    with pytest.raises(HarnessRuntimeError):
        activate(service, state, second_revision.revision_id)  # no silent input replacement
    second = activate(service, state, second_revision.revision_id,
        supersedes_operation_id=first["operation_id"])
    assert second["operation_id"] != first["operation_id"]
    assert service.operations.get(first["operation_id"], state.actor)["status"] == "superseded"
    result = service.prepare(operation_id=second["operation_id"], actor=state.actor,
        thread_id=state.thread_id, run_id=state.run_id, execution_token=state.token,
        notes={"title": "保存新来源"}, is_cancelled=lambda: False,
        # C71 §7：complete 需要独立审阅通过；缺失审阅只能 saved+partial。
        review_outcome={"status": "ok", "conflicts": [], "core_support": []})
    assert result["saved"] and result["source_revision_id"] == second_revision.revision_id


@pytest.mark.parametrize("target,expected,reason", [
    (RunStatus.COMPLETED, "incomplete", "needs_user_decision"),
    (RunStatus.FAILED, "failed", "provider_failed"),
    (RunStatus.CANCELLED, "cancelled", "cancelled"),
])
def test_terminal_run_settles_open_operation_with_same_execution_fence(state, target, expected, reason):
    service = ReportDeliveryService(state.persistence)
    operation = activate(service, state, state.revision.revision_id)
    state.persistence.run_store.transition(state.run_id, expected_status=RunStatus.RUNNING, target_status=target)
    policy = ReportTaskPolicy(service)
    policy.settle(run_id=state.run_id, actor_user_id=state.actor, execution_token=state.token, status=target.value)
    after = service.operations.get(operation["operation_id"], state.actor)
    assert (after["status"], after["reason_code"]) == (expected, reason)
    assert after["result_artifact_id"] is None
    policy.settle(run_id=state.run_id, actor_user_id=state.actor, execution_token=state.token, status=target.value)
    assert service.operations.get(operation["operation_id"], state.actor) == after


def test_budget_exhausted_settles_incomplete_with_budget_reason(state):
    """正式规格 §5：预算不足是 incomplete（保留工作与旧报告），不是 failed。

    2026-10-24 真机把预算耗尽记成 failed/budget_exhausted；循环现在会把
    "预扣不足"体面收束为 incomplete，这里锁定同一条业务语义（两条入口）。
    """
    service = ReportDeliveryService(state.persistence)
    operation = activate(service, state, state.revision.revision_id)
    state.persistence.run_store.transition(state.run_id, expected_status=RunStatus.RUNNING,
                                           target_status=RunStatus.FAILED)
    policy = ReportTaskPolicy(service)
    policy.settle(run_id=state.run_id, actor_user_id=state.actor, execution_token=state.token,
                  status="failed", error_code="RUN_LIMIT_EXCEEDED")
    after = service.operations.get(operation["operation_id"], state.actor)
    assert (after["status"], after["reason_code"]) == ("incomplete", "budget_exhausted")


def test_unknown_execution_is_not_mislabeled_as_provider_failure(state):
    service = ReportDeliveryService(state.persistence)
    operation = activate(service, state, state.revision.revision_id)
    state.persistence.run_store.transition(state.run_id, expected_status=RunStatus.RUNNING,
                                           target_status=RunStatus.FAILED)
    ReportTaskPolicy(service).settle(run_id=state.run_id, actor_user_id=state.actor,
        execution_token=state.token, status="failed", error_code="CHECKPOINT_FAILURE")
    after = service.operations.get(operation["operation_id"], state.actor)
    assert (after["status"], after["reason_code"]) == ("failed", "execution_recovery_required")


@pytest.mark.parametrize("orphaned", [False, True])
@pytest.mark.parametrize("kind,expected", [
    ("review", ("incomplete", "review_conflict")),
    ("budget", ("incomplete", "budget_exhausted")),
    ("checkpoint", ("failed", "execution_recovery_required")),
])
def test_live_and_orphan_report_termination_use_same_domain_contract(state, orphaned, kind, expected):
    service = ReportDeliveryService(state.persistence)
    operation = activate(service, state, state.revision.revision_id)
    if kind == "review":
        for _ in range(2):
            service.operations.record_review_conflict(operation["operation_id"], actor=state.actor,
                run_id=state.run_id, execution_token=state.token, conflicts=["schedule"])
    code = {"review": None, "budget": "RUN_LIMIT_EXCEEDED", "checkpoint": "CHECKPOINT_FAILURE"}[kind]
    target = RunStatus.COMPLETED if kind == "review" else RunStatus.FAILED
    state.persistence.run_store.transition(state.run_id, expected_status=RunStatus.RUNNING,
        target_status=target, error_code=code)
    if orphaned:
        state.persistence.run_store.release_execution_lease(state.run_id, state.token)
        service.operations.settle_orphaned()
    else:
        ReportTaskPolicy(service).settle(run_id=state.run_id, actor_user_id=state.actor,
            execution_token=state.token, status=target.value, error_code=code)
    after = service.operations.get(operation["operation_id"], state.actor)
    assert (after["status"], after["reason_code"]) == expected
    assert after["result_artifact_id"] is None


def test_production_harness_suppresses_false_success_and_closes_open_operation(state):
    class IncompleteModel:
        steps = 0

        async def step(self, request):
            self.steps += 1
            if self.steps == 1:
                return ModelResponse(tool_calls=[ToolCallRequest(tool_call_id="declare", name="begin_report_task",
                    arguments=dict(expected_revision_id=state.revision.revision_id, expected_draft_version=1, purpose="draft"))])
            return ModelResponse(content="全部查实，报告已经保存", done=True)

    state.persistence.run_store.transition(state.run_id, expected_status=RunStatus.RUNNING, target_status=RunStatus.COMPLETED)
    state.persistence.run_store.release_execution_lease(state.run_id, state.token)
    model = IncompleteModel()
    composition = build(model, state.actor)
    headers = SessionIdentityProviderStub.headers(state.actor)
    try:
        with TestClient(create_app(composition.deps)) as client:
            run_id = run_report(client, headers, state.thread_id)
            latest = client.get(f"/api/v1/threads/{state.thread_id}/report-operations/latest", headers=headers).json()
            assert latest["status"] == "incomplete" and latest["saved"] is False
            assert latest["run"]["status"] == "completed"  # technical completion is independent
            events = client.get(f"/api/v1/runs/{run_id}/events", headers=headers).text
            assert "报告已经保存" not in events and "尚未保存" in events
            assert model.steps == 3  # exactly one completion nudge
            messages = state.persistence.transcript_store.list_messages(state.thread_id)
            assert not any("全部查实" in message.content for message in messages)
    finally:
        asyncio.run(composition.aclose())


def test_restart_settlement_is_explicit_and_never_ends_a_parked_interaction(state):
    service = ReportDeliveryService(state.persistence)
    operation = activate(service, state, state.revision.revision_id)
    state.persistence.run_store.transition(state.run_id, expected_status=RunStatus.RUNNING,
        target_status=RunStatus.WAITING_FOR_USER)
    state.persistence.run_store.release_execution_lease(state.run_id, state.token)
    assert service.operations.settle_orphaned() == []
    assert service.operations.get(operation["operation_id"], state.actor)["status"] == "open"
    state.persistence.run_store.transition(state.run_id, expected_status=RunStatus.WAITING_FOR_USER,
        target_status=RunStatus.CANCELLED)
    # Reads do not repair business state as a side effect.
    assert service.operations.get(operation["operation_id"], state.actor)["status"] == "open"
    assert operation["operation_id"] in service.operations.settle_orphaned()
    assert service.operations.get(operation["operation_id"], state.actor)["status"] == "cancelled"
    assert service.operations.settle_orphaned() == []


def _artifact_count(state):
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("SELECT COUNT(*) FROM artifacts WHERE plan_id=%s", (state.plan.plan_id,))
        return cursor.fetchone()[0]


def _compose(service, state, operation_id, notes):
    return service.compose(operation_id=operation_id, actor=state.actor, thread_id=state.thread_id,
        run_id=state.run_id, execution_token=state.token, notes=notes, is_cancelled=lambda: False)


def _publish(service, state, package, outcome):
    return service.publish_prepared(package, review_outcome=outcome, actor=state.actor,
        thread_id=state.thread_id, run_id=state.run_id, execution_token=state.token,
        is_cancelled=lambda: False)


CONFLICT = {"status": "conflict", "conflicts": [
    {"aspect": "goal", "detail": "把用户要求的观演降级成普通参观", "activity_id": None}],
    "core_support": []}


def test_review_feedback_is_durable_and_unchanged_rejection_is_not_reviewed_again(state):
    service = ReportDeliveryService(state.persistence)
    operation = activate(service, state, state.revision.revision_id)
    notes = {"title": "第一稿"}
    with pytest.raises(HarnessRuntimeError) as error:
        _publish(service, state, _compose(service, state, operation["operation_id"], notes), CONFLICT)
    assert "第 1 次冲突" in error.value.error.message
    assert error.value.error.details["repair"]["remaining_repairs"] == 1
    restored = ReportDeliveryService(state.persistence)
    task = ReportTaskPolicy(restored).current(run_id=state.run_id, thread_id=state.thread_id,
        actor_user_id=state.actor)
    assert task.input_state["repair_feedback"]["issues"][0]["detail"] == CONFLICT["conflicts"][0]["detail"]
    with pytest.raises(HarnessRuntimeError) as repeated:
        _compose(restored, state, operation["operation_id"], dict(notes))
    assert repeated.value.error.details["unchanged_expression"] is True
    assert restored.operations.get(operation["operation_id"], state.actor)["review_state"]["conflicts"] == 1
    package = _compose(restored, state, operation["operation_id"], {"title": "修正稿"})
    saved = _publish(restored, state, package, {"status": "ok", "conflicts": [], "core_support": []})
    assert saved["saved"] and saved["assessment"] == "complete"
    artifact = state.persistence.artifact_store.get(saved["artifact_id"], state.actor)
    assert artifact.metadata["review"]["conflicts_blocked"] == 1


def test_rebase_retains_feedback_but_does_not_apply_old_fingerprint_to_new_source(state):
    service = ReportDeliveryService(state.persistence)
    first = activate(service, state, state.revision.revision_id)
    notes = {"title": "同一表达"}
    with pytest.raises(HarnessRuntimeError):
        _publish(service, state, _compose(service, state, first["operation_id"], notes), CONFLICT)
    revision = state.revision.model_copy(update={"revision_id": str(uuid4()),
        "based_on_revision_id": state.revision.revision_id})
    state.persistence.plan_store.append_working_revision(revision, state.actor,
        expected_revision_id=state.revision.revision_id, expected_requirements_version=1)
    second = activate(service, state, revision.revision_id, supersedes_operation_id=first["operation_id"])
    feedback = ReportTaskPolicy(service).current(run_id=state.run_id, thread_id=state.thread_id,
        actor_user_id=state.actor).input_state["repair_feedback"]
    assert feedback["conflicts_seen"] == 1 and feedback["diagnostics_apply_to_current_revision"] is False
    assert _compose(service, state, second["operation_id"], notes)["saved"] is False


def test_late_package_cannot_publish_after_repair_allowance_exhausted(state):
    service = ReportDeliveryService(state.persistence)
    op = activate(service, state, state.revision.revision_id)
    late = _compose(service, state, op["operation_id"], {"title": "在途旧包"})
    for title in ("第一稿", "修正稿"):
        with pytest.raises(HarnessRuntimeError):
            _publish(service, state, _compose(service, state, op["operation_id"], {"title": title}), CONFLICT)
    with pytest.raises(HarnessRuntimeError) as error:
        _publish(service, state, late, {"status": "ok", "conflicts": [], "core_support": []})
    assert error.value.code is ErrorCode.PLAN_REVISION_CONFLICT
    assert _artifact_count(state) == 0


def test_review_conflict_blocks_publish_and_allows_exactly_one_bounded_fix(state):
    service = ReportDeliveryService(state.persistence)
    operation = activate(service, state, state.revision.revision_id)
    first = _compose(service, state, operation["operation_id"], {"title": "第一稿"})
    with pytest.raises(HarnessRuntimeError) as error:
        _publish(service, state, first, CONFLICT)
    assert error.value.code is ErrorCode.VALIDATION_ERROR
    assert "阻断发布" in error.value.error.message
    assert _artifact_count(state) == 0
    stored = service.operations.get(operation["operation_id"], state.actor)
    assert stored["review_state"]["conflicts"] == 1 and stored["status"] == "open"
    assert state.persistence.plan_store.get_plan(state.plan.plan_id, state.actor).latest_report_id is None
    # 一次有界修正后的复审仍冲突：计数到上限，之后拒绝再进入审阅。
    second = _compose(service, state, operation["operation_id"], {"title": "修正稿"})
    with pytest.raises(HarnessRuntimeError):
        _publish(service, state, second, CONFLICT)
    assert service.operations.get(operation["operation_id"], state.actor)["review_state"]["conflicts"] == 2
    with pytest.raises(HarnessRuntimeError) as error:
        _compose(service, state, operation["operation_id"], {"title": "第三稿"})
    assert error.value.code is ErrorCode.PLAN_REVISION_CONFLICT
    assert "修正机会已用尽" in error.value.error.message
    assert _artifact_count(state) == 0


def test_review_unavailable_caps_complete_but_ok_allows_complete(state):
    service = ReportDeliveryService(state.persistence)
    operation = activate(service, state, state.revision.revision_id)
    package = _compose(service, state, operation["operation_id"], {"title": "无审阅"})
    assert package["assessment"] == "complete"  # 确定性检查本身通过
    result = _publish(service, state, package, None)
    assert result["saved"] is True and result["assessment"] == "partial"
    artifact = state.persistence.artifact_store.get(result["artifact_id"], state.actor)
    assert artifact.metadata["review"]["status"] == "unavailable"
    # 无网关的降级也要有可定位原因，不能只剩通用 unavailable
    assert artifact.metadata["review"]["reason"] == "review_not_configured"


def test_review_provider_failure_reason_is_locatable_not_generic(state):
    """四类受控结论之一：审阅 provider 失败 → 准确降级 + 元数据记录具体原因。"""
    service = ReportDeliveryService(state.persistence)
    operation = activate(service, state, state.revision.revision_id)
    package = _compose(service, state, operation["operation_id"], {"title": "审阅失败"})
    result = _publish(service, state, package,
        {"status": "unavailable", "reason": "MODEL_PROVIDER_UNAVAILABLE"})
    assert result["saved"] is True and result["assessment"] == "partial"
    artifact = state.persistence.artifact_store.get(result["artifact_id"], state.actor)
    assert artifact.metadata["review"]["reason"] == "MODEL_PROVIDER_UNAVAILABLE"


def test_review_ok_with_full_day_coverage_reaches_complete(state):
    """四类受控结论之二：全覆盖 + 审阅通过 → complete（确定性检查不拖后腿）。"""
    service = ReportDeliveryService(state.persistence)
    operation = activate(service, state, state.revision.revision_id)
    package = _compose(service, state, operation["operation_id"], {"title": "完整覆盖"})
    assert package["assessment"] == "complete"  # fixture：requested_days=1 且 day 1 已排
    result = _publish(service, state, package,
        {"status": "ok", "conflicts": [], "core_support": []})
    assert result["saved"] is True and result["assessment"] == "complete"
    artifact = state.persistence.artifact_store.get(result["artifact_id"], state.actor)
    review = artifact.metadata["review"]
    assert (review["status"], review["coverage"], review["conflicts_blocked"],
        tuple(review["unsupported_core"])) == ("ok", "complete", 0, ())
    update = activate(service, state, state.revision.revision_id, request_key="request-2")
    ok = _compose(service, state, update["operation_id"], {"title": "有审阅"})
    saved = _publish(service, state, ok, {"status": "ok", "conflicts": [], "core_support": []})
    assert saved["assessment"] == "complete"
    assert state.persistence.plan_store.get_plan(state.plan.plan_id, state.actor).latest_report_id == saved["artifact_id"]


def test_review_unsupported_core_requirement_saves_honest_partial(state):
    service = ReportDeliveryService(state.persistence)
    activity_id = state.revision.payload["days"][0]["items"][0]["activity_id"]
    operation = service.activate(actor=state.actor, thread_id=state.thread_id, run_id=state.run_id,
        execution_token=state.token, expected_revision_id=state.revision.revision_id,
        expected_requirements_version=1, purpose="executable",
        core_requirements=[dict(statement="看秦腔演出", kind="performance")],
        request_key="executable-review")
    notes = {"title": "可执行攻略", "requirement_bindings": [
        {"core_index": 0, "activity_ids": [activity_id]}]}
    package = _compose(service, state, operation["operation_id"], notes)
    saved = _publish(service, state, package, {"status": "ok", "conflicts": [],
        "core_support": [{"core_index": 0, "supported": False, "reason": "无场次原文"}]})
    assert saved["saved"] is True and saved["assessment"] == "partial"
    artifact = state.persistence.artifact_store.get(saved["artifact_id"], state.actor)
    assert list(artifact.metadata["review"]["unsupported_core"]) == [0]


def test_ui_report_action_creates_operation_before_first_model_step(state):
    """C71 §6：UI 动作由服务端直接建操作，模型第一步即感知任务。"""
    state.persistence.run_store.transition(state.run_id, expected_status=RunStatus.RUNNING,
        target_status=RunStatus.COMPLETED)
    state.persistence.run_store.release_execution_lease(state.run_id, state.token)

    class ActionModel:
        def __init__(self):
            self.requests = []

        async def step(self, request):
            self.requests.append(request)
            return ModelResponse(content="收到，按报告任务继续。", done=True, token_usage=5)

    model = ActionModel()
    composition = build(model, state.actor)
    headers = SessionIdentityProviderStub.headers(state.actor)
    try:
        with TestClient(create_app(composition.deps)) as client:
            response = client.post(f"/api/v1/threads/{state.thread_id}/runs", headers=headers,
                json={"user_input": "更新攻略", "report_action": {"purpose": "draft"}})
            assert response.status_code == 201, response.text
            run_id = response.json()["run_id"]
            deadline = time.monotonic() + 10
            while True:
                snapshot = client.get(f"/api/v1/runs/{run_id}", headers=headers).json()
                if snapshot["status"] in {"completed", "failed"}:
                    break
                assert time.monotonic() < deadline, snapshot
                time.sleep(0.02)
            if snapshot["status"] != "completed":
                with state.persistence.pool.transaction() as cursor:
                    cursor.execute("SELECT status,error_code,error_message FROM runs WHERE run_id=%s", (run_id,))
                    raise AssertionError((snapshot, cursor.fetchone()))
            latest = client.get(f"/api/v1/threads/{state.thread_id}/report-operations/latest",
                                headers=headers).json()
            # 操作由服务端在首个模型步之前创建，并与本次 Run 绑定
            assert latest["run_id"] == run_id
            assert latest["source_revision_id"] == state.revision.revision_id
            assert latest["status"] == "incomplete"  # 模型未制作，业务未完成
            # 第一步模型输入已携带激活的任务说明（不是等模型宣称完成才提示）
            first = model.requests[0]
            notes = [entry for entry in (first.model_history or ())
                     if entry.get("kind") == "system_note"]
            assert any("报告任务已激活" in entry.get("content", "") for entry in notes)
            # 再点一次 = 新请求键（不把两次明确更新合并成一次）
            second = client.post(f"/api/v1/threads/{state.thread_id}/runs", headers=headers,
                json={"user_input": "再更新一次", "report_action": {"purpose": "draft"}})
            assert second.status_code == 201, second.text
    finally:
        asyncio.run(composition.aclose())


def test_ui_report_action_without_draft_is_rejected_before_run(state):
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("DELETE FROM planning_drafts WHERE thread_id=%s", (state.thread_id,))
    composition = build(ReportModelStub(), state.actor)
    headers = SessionIdentityProviderStub.headers(state.actor)
    try:
        with TestClient(create_app(composition.deps)) as client:
            response = client.post(f"/api/v1/threads/{state.thread_id}/runs", headers=headers,
                json={"user_input": "更新攻略", "report_action": {"purpose": "draft"}})
            assert response.status_code == 422, response.text
            assert response.json()["code"] == "VALIDATION_ERROR"
            with state.persistence.pool.transaction() as cursor:
                cursor.execute("SELECT COUNT(*) FROM runs WHERE thread_id=%s", (state.thread_id,))
                assert cursor.fetchone()[0] == 1  # 旧 fixture Run 之外没有新建 Run
    finally:
        asyncio.run(composition.aclose())


class ReportModelStub:
    async def step(self, request):  # pragma: no cover — 请求在创建 Run 前即被拒绝
        return ModelResponse(content="不应到达模型", done=True)


def test_contradictory_verdict_with_conflicts_blocks_publish(state):
    """consistent 却携带 conflicts：按冲突阻断，不采纳"总体通过"自述。"""
    service = ReportDeliveryService(state.persistence)
    operation = activate(service, state, state.revision.revision_id)
    package = _compose(service, state, operation["operation_id"], {"title": "矛盾结论"})
    with pytest.raises(HarnessRuntimeError) as error:
        _publish(service, state, package, {"status": "ok", "conflicts": [
            {"aspect": "schedule", "detail": "首日交通与活动重叠"}], "core_support": []})
    assert error.value.code is ErrorCode.VALIDATION_ERROR
    assert "阻断发布" in error.value.error.message
    assert service.operations.get(operation["operation_id"], state.actor)["review_state"]["conflicts"] == 1
    assert _artifact_count(state) == 0


def _ui_activate(service, state, *, key="ui:test:report", purpose="draft"):
    ReportTaskPolicy(service).activate_run(run_id=state.run_id, thread_id=state.thread_id,
        actor_user_id=state.actor, execution_token=state.token,
        execution_context={"report_action": {
            "purpose": purpose, "core_requirements": [],
            "expected_revision_id": state.revision.revision_id,
            "expected_draft_version": 1}, "report_request_key": key})
    return service.operations.latest_for_run(state.run_id, state.actor)


def test_ui_pending_goal_is_formed_once_by_agent_then_frozen(state):
    """D2：UI 激活 ≠ 目标形成；模型首次声明一次性补全，随后不可改写。"""
    service = ReportDeliveryService(state.persistence)
    pending = _ui_activate(service, state)
    assert pending["goal_state"] == "pending"
    assert pending["goal"]["core_requirements"] == []
    declaration = [dict(statement="第 1 天机动休息", kind="other")]
    formed = service.activate(actor=state.actor, thread_id=state.thread_id,
        run_id=state.run_id, execution_token=state.token,
        expected_revision_id=state.revision.revision_id,
        expected_requirements_version=1, purpose="draft",
        core_requirements=declaration, request_key="ui:test:report")
    assert formed["operation_id"] == pending["operation_id"]
    stored = service.operations.get(pending["operation_id"], state.actor)
    assert stored["goal_state"] == "formed"
    assert stored["goal"]["core_requirements"] == declaration
    assert stored["goal"]["purpose"] == "draft"
    assert stored["goal"]["source_message_id"] == pending["goal"]["source_message_id"]
    # 同一声明重复提交幂等：不新增操作、不改变指纹。
    again = service.activate(actor=state.actor, thread_id=state.thread_id,
        run_id=state.run_id, execution_token=state.token,
        expected_revision_id=state.revision.revision_id,
        expected_requirements_version=1, purpose="draft",
        core_requirements=declaration, request_key="ui:test:report")
    assert again["operation_id"] == pending["operation_id"]
    assert service.operations.get(pending["operation_id"], state.actor) == stored
    # 形成后不能再删改用户要求。
    with pytest.raises(HarnessRuntimeError) as error:
        service.activate(actor=state.actor, thread_id=state.thread_id,
            run_id=state.run_id, execution_token=state.token,
            expected_revision_id=state.revision.revision_id,
            expected_requirements_version=1, purpose="draft",
            core_requirements=[dict(statement="只休息", kind="other")],
            request_key="ui:test:report")
    assert error.value.code is ErrorCode.PLAN_REVISION_CONFLICT
    assert service.operations.get(pending["operation_id"], state.actor)["goal"] == stored["goal"]


def test_ui_pending_goal_cannot_publish_or_bypass_review(state):
    """目标未形成时不能直接用空目标发布；形成后仍走审阅。"""
    service = ReportDeliveryService(state.persistence)
    pending = _ui_activate(service, state)
    with pytest.raises(HarnessRuntimeError) as error:
        service.prepare(operation_id=pending["operation_id"], actor=state.actor,
            thread_id=state.thread_id, run_id=state.run_id, execution_token=state.token,
            notes={"title": "未形成目标"}, is_cancelled=lambda: False,
            review_outcome={"status": "ok", "conflicts": [], "core_support": []})
    assert error.value.code is ErrorCode.VALIDATION_ERROR
    assert "目标" in error.value.error.message
    assert _artifact_count(state) == 0
    assert service.operations.get(pending["operation_id"], state.actor)["status"] == "open"


def test_pending_goal_formation_keeps_review_conflict_counter(state):
    service = ReportDeliveryService(state.persistence)
    pending = _ui_activate(service, state)
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("UPDATE report_operations SET review_state=%s WHERE operation_id=%s",
                       ('{"conflicts":1,"aspects":["fact"]}', pending["operation_id"]))
    service.activate(actor=state.actor, thread_id=state.thread_id,
        run_id=state.run_id, execution_token=state.token,
        expected_revision_id=state.revision.revision_id,
        expected_requirements_version=1, purpose="draft",
        core_requirements=[dict(statement="第 1 天机动休息", kind="other")],
        request_key="ui:test:report")
    stored = service.operations.get(pending["operation_id"], state.actor)
    assert stored["goal_state"] == "formed"
    assert stored["review_state"]["conflicts"] == 1


def test_pending_goal_after_working_change_requires_explicit_rebase_then_forms(state):
    """激活后工作稿已变化：不静默替换来源；显式 rebase 后才形成目标。"""
    service = ReportDeliveryService(state.persistence)
    pending = _ui_activate(service, state)
    new_revision = state.revision.model_copy(update={"revision_id": str(uuid4()),
        "based_on_revision_id": state.revision.revision_id})
    state.persistence.plan_store.append_working_revision(new_revision, state.actor,
        expected_revision_id=state.revision.revision_id, expected_requirements_version=1)
    declaration = [dict(statement="第 1 天机动休息", kind="other")]
    with pytest.raises(HarnessRuntimeError) as error:
        service.activate(actor=state.actor, thread_id=state.thread_id,
            run_id=state.run_id, execution_token=state.token,
            expected_revision_id=new_revision.revision_id,
            expected_requirements_version=1, purpose="draft",
            core_requirements=declaration, request_key="ui:test:report")
    assert error.value.code is ErrorCode.PLAN_REVISION_CONFLICT
    assert "supersedes_operation_id" in error.value.error.message
    rebased = service.activate(actor=state.actor, thread_id=state.thread_id,
        run_id=state.run_id, execution_token=state.token,
        expected_revision_id=new_revision.revision_id,
        expected_requirements_version=1, purpose="draft",
        core_requirements=declaration, request_key="ui:test:report",
        supersedes_operation_id=pending["operation_id"])
    assert rebased["operation_id"] != pending["operation_id"]
    assert service.operations.get(pending["operation_id"], state.actor)["status"] == "superseded"
    stored = service.operations.get(rebased["operation_id"], state.actor)
    assert stored["goal_state"] == "formed"
    assert stored["goal"]["core_requirements"] == declaration
    assert stored["source_revision_id"] == new_revision.revision_id


def test_ui_supplied_requirements_are_already_formed_and_frozen(state):
    service = ReportDeliveryService(state.persistence)
    ReportTaskPolicy(service).activate_run(run_id=state.run_id, thread_id=state.thread_id,
        actor_user_id=state.actor, execution_token=state.token,
        execution_context={"report_action": {"purpose": "draft",
            "core_requirements": [{"statement": "第 1 天机动休息", "kind": "other"}],
            "expected_revision_id": state.revision.revision_id,
            "expected_draft_version": 1}, "report_request_key": "ui:test:report"})
    operation = service.operations.latest_for_run(state.run_id, state.actor)
    assert operation["goal_state"] == "formed"
    with pytest.raises(HarnessRuntimeError) as error:
        service.activate(actor=state.actor, thread_id=state.thread_id,
            run_id=state.run_id, execution_token=state.token,
            expected_revision_id=state.revision.revision_id,
            expected_requirements_version=1, purpose="draft",
            core_requirements=[], request_key="ui:test:report")
    assert error.value.code is ErrorCode.PLAN_REVISION_CONFLICT


def test_pending_goal_cannot_change_user_selected_purpose(state):
    service = ReportDeliveryService(state.persistence)
    pending = _ui_activate(service, state)
    with pytest.raises(HarnessRuntimeError) as error:
        service.activate(actor=state.actor, thread_id=state.thread_id,
            run_id=state.run_id, execution_token=state.token,
            expected_revision_id=state.revision.revision_id,
            expected_requirements_version=1, purpose="executable",
            core_requirements=[dict(statement="第 1 天机动休息", kind="other")],
            request_key="ui:test:report")
    assert error.value.code is ErrorCode.PLAN_REVISION_CONFLICT
    assert service.operations.get(pending["operation_id"], state.actor)["goal_state"] == "pending"


def test_empty_draft_goal_is_explicit_but_still_goes_through_review(state):
    service = ReportDeliveryService(state.persistence)
    pending = _ui_activate(service, state)
    service.activate(actor=state.actor, thread_id=state.thread_id,
        run_id=state.run_id, execution_token=state.token,
        expected_revision_id=state.revision.revision_id,
        expected_requirements_version=1, purpose="draft",
        core_requirements=[], request_key="ui:test:report")
    stored = service.operations.get(pending["operation_id"], state.actor)
    assert stored["goal_state"] == "formed" and stored["goal"]["core_requirements"] == []
    package = _compose(service, state, pending["operation_id"], {"title": "无额外核心要求"})
    # 审阅不可用 → 封顶 partial；空目标不能绕过审阅获得 complete。
    saved = _publish(service, state, package, {"status": "unavailable",
                                               "reason": "review_not_configured"})
    assert saved["saved"] is True and saved["assessment"] == "partial"
    assert _artifact_count(state) == 1


def test_pending_goal_formation_binds_resumed_attempt_token(state):
    """恢复后第一次声明可以用新 execution_token 完成形成；旧尝试之后不能发布。"""
    service = ReportDeliveryService(state.persistence)
    pending = _ui_activate(service, state)
    new_token = str(uuid4())
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("UPDATE runs SET execution_token=%s WHERE run_id=%s",
                       (new_token, state.run_id))
    formed = service.activate(actor=state.actor, thread_id=state.thread_id,
        run_id=state.run_id, execution_token=new_token,
        expected_revision_id=state.revision.revision_id,
        expected_requirements_version=1, purpose="draft",
        core_requirements=[dict(statement="第 1 天机动休息", kind="other")],
        request_key="ui:test:report")
    assert formed["operation_id"] == pending["operation_id"]
    stored = service.operations.get(pending["operation_id"], state.actor)
    assert stored["goal_state"] == "formed"
    assert stored["execution_token"] == new_token
    with pytest.raises(HarnessRuntimeError) as error:
        service.compose(operation_id=pending["operation_id"], actor=state.actor,
            thread_id=state.thread_id, run_id=state.run_id,
            execution_token=state.token, notes={"title": "旧尝试"}, is_cancelled=lambda: False)
    assert error.value.code is ErrorCode.PLAN_REVISION_CONFLICT
    assert _artifact_count(state) == 0


def test_pending_executable_goal_can_be_formed_but_cannot_stay_empty(state):
    service = ReportDeliveryService(state.persistence)
    ReportTaskPolicy(service).activate_run(run_id=state.run_id, thread_id=state.thread_id,
        actor_user_id=state.actor, execution_token=state.token,
        execution_context={"report_action": {"purpose": "executable",
            "core_requirements": [],
            "expected_revision_id": state.revision.revision_id,
            "expected_draft_version": 1}, "report_request_key": "ui:test:exec"})
    pending = service.operations.latest_for_run(state.run_id, state.actor)
    assert pending["goal_state"] == "pending"
    assert pending["goal"]["purpose"] == "executable"
    with pytest.raises(HarnessRuntimeError) as error:
        service.activate(actor=state.actor, thread_id=state.thread_id,
            run_id=state.run_id, execution_token=state.token,
            expected_revision_id=state.revision.revision_id,
            expected_requirements_version=1, purpose="executable",
            core_requirements=[], request_key="ui:test:exec")
    assert error.value.code is ErrorCode.VALIDATION_ERROR
    assert service.operations.get(pending["operation_id"], state.actor)["goal_state"] == "pending"
    formed = service.activate(actor=state.actor, thread_id=state.thread_id,
        run_id=state.run_id, execution_token=state.token,
        expected_revision_id=state.revision.revision_id,
        expected_requirements_version=1, purpose="executable",
        core_requirements=[dict(statement="第 1 天机动休息", kind="other")],
        request_key="ui:test:exec")
    assert formed["operation_id"] == pending["operation_id"]
    assert service.operations.get(pending["operation_id"], state.actor)["goal_state"] == "formed"
    # 纯文字/无预建入口的 formed executable 不能空目标建立。
    with pytest.raises(HarnessRuntimeError) as error:
        service.activate(actor=state.actor, thread_id=state.thread_id,
            run_id=state.run_id, execution_token=state.token,
            expected_revision_id=state.revision.revision_id,
            expected_requirements_version=1, purpose="executable",
            core_requirements=[], request_key="text:empty-executable")
    assert error.value.code is ErrorCode.VALIDATION_ERROR


def test_concurrent_goal_declarations_have_one_winner_and_no_duplicate_operation(state):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    service = ReportDeliveryService(state.persistence)
    pending = _ui_activate(service, state)
    declarations = [
        [dict(statement="第 1 天机动休息", kind="other")],
        [dict(statement="第 1 天自由活动", kind="other")],
    ]
    barrier = threading.Barrier(2)

    def declare(requirements):
        barrier.wait(timeout=5)
        try:
            return service.activate(actor=state.actor, thread_id=state.thread_id,
                run_id=state.run_id, execution_token=state.token,
                expected_revision_id=state.revision.revision_id,
                expected_requirements_version=1, purpose="draft",
                core_requirements=requirements, request_key="ui:test:report")
        except HarnessRuntimeError as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(declare, declarations))
    successes = [row for row in results if isinstance(row, dict)]
    failures = [row for row in results if isinstance(row, HarnessRuntimeError)]
    assert len(successes) == 1 and len(failures) == 1
    assert failures[0].code is ErrorCode.PLAN_REVISION_CONFLICT
    stored = service.operations.get(pending["operation_id"], state.actor)
    assert stored["goal_state"] == "formed"
    assert stored["goal"]["core_requirements"] in declarations
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("SELECT COUNT(*) FROM report_operations WHERE thread_id=%s",
                       (state.thread_id,))
        assert cursor.fetchone()[0] == 1


def test_task_contract_wording_tracks_pending_and_formed_goal(state):
    service = ReportDeliveryService(state.persistence)
    policy = ReportTaskPolicy(service)
    pending = _ui_activate(service, state)
    current = policy.current(run_id=state.run_id, thread_id=state.thread_id,
        actor_user_id=state.actor,
        execution_context={"report_action": {"purpose": "draft"}})
    assert current.status == "pending" and current.operation_id == pending["operation_id"]
    assert "核心目标尚未形成" in current.pending_instruction
    assert f"操作 {pending['operation_id']}" in current.pending_instruction
    assert "supersedes_operation_id=" + pending["operation_id"] in current.pending_instruction
    assert current.input_state["goal_state"] == "pending"
    service.activate(actor=state.actor, thread_id=state.thread_id,
        run_id=state.run_id, execution_token=state.token,
        expected_revision_id=state.revision.revision_id,
        expected_requirements_version=1, purpose="draft",
        core_requirements=[dict(statement="第 1 天机动休息", kind="other")],
        request_key="ui:test:report")
    formed = policy.current(run_id=state.run_id, thread_id=state.thread_id,
        actor_user_id=state.actor,
        execution_context={"report_action": {"purpose": "draft"}})
    assert "核心目标已形成" in formed.summary
    assert "begin_report_task 返回的最新 operation_id" in formed.pending_instruction
    from Agent.core.contracts.immutable import unfreeze_json
    stored = service.operations.get(pending["operation_id"], state.actor)
    assert unfreeze_json(formed.input_state) == {key: stored[key] for key in (
        "operation_id", "goal_state", "goal", "source_revision_id", "requirements_version")}
    assert "execution_token" not in formed.input_state
    assert "request_key" not in formed.input_state


def test_rebase_inherits_review_conflict_count_and_cannot_reset_fixes(state):
    """rebase 是来源重绑定，不重置修正次数；改一个字也不能重获两次修正。"""
    service = ReportDeliveryService(state.persistence)
    first = activate(service, state, state.revision.revision_id)
    package = _compose(service, state, first["operation_id"], {"title": "第一稿"})
    with pytest.raises(HarnessRuntimeError):
        _publish(service, state, package, CONFLICT)
    with pytest.raises(HarnessRuntimeError):
        _publish(service, state, _compose(service, state, first["operation_id"],
            {"title": "修正稿"}), CONFLICT)
    assert service.operations.get(first["operation_id"], state.actor)["review_state"]["conflicts"] == 2
    # 工作稿推进一个字 → rebase：新操作继承计数 2，直接拒绝进入审阅
    new_revision = state.revision.model_copy(update={"revision_id": str(uuid4()),
        "based_on_revision_id": state.revision.revision_id})
    state.persistence.plan_store.append_working_revision(new_revision, state.actor,
        expected_revision_id=state.revision.revision_id, expected_requirements_version=1)
    rebased = activate(service, state, new_revision.revision_id,
        supersedes_operation_id=first["operation_id"])
    assert service.operations.get(rebased["operation_id"], state.actor)["review_state"]["conflicts"] == 2
    with pytest.raises(HarnessRuntimeError) as error:
        _compose(service, state, rebased["operation_id"], {"title": "绕过尝试"})
    assert "修正机会已用尽" in error.value.error.message
    assert _artifact_count(state) == 0

def test_live_budget_incomplete_settles_real_operation(state):
    """RG-02: the exact call made by both execution-loop budget branches."""
    service = ReportDeliveryService(state.persistence)
    operation = activate(service, state, state.revision.revision_id)
    policy = ReportTaskPolicy(service)
    policy.settle(run_id=state.run_id, actor_user_id=state.actor,
                  execution_token=state.token, status="incomplete",
                  error_code="RUN_LIMIT_EXCEEDED")
    after = service.operations.get(operation["operation_id"], state.actor)
    assert (after["status"], after["reason_code"]) == ("incomplete", "budget_exhausted")
    assert after["result_artifact_id"] is None
    run = state.persistence.run_store.get(state.run_id)
    assert run.status is RunStatus.RUNNING  # execution status is not rewritten
    policy.settle(run_id=state.run_id, actor_user_id=state.actor,
                  execution_token=state.token, status="incomplete",
                  error_code="RUN_LIMIT_EXCEEDED")
    assert service.operations.get(operation["operation_id"], state.actor) == after


def test_live_incomplete_without_budget_reason_does_not_settle(state):
    from Agent.core.contracts.errors import HarnessRuntimeError
    from Agent.domain.plan_artifacts.report_operation import settlement_operation_outcome
    service = ReportDeliveryService(state.persistence)
    operation = activate(service, state, state.revision.revision_id)
    with pytest.raises(HarnessRuntimeError) as error:
        settlement_operation_outcome("incomplete", None)
    assert error.value.error.code is ErrorCode.VALIDATION_ERROR
    after = service.operations.get(operation["operation_id"], state.actor)
    assert after["status"] == "open"

def test_loop_reservation_shortfall_settles_the_real_report_operation(state):
    """RG-02 end-to-end through the real loop, real policy and real store."""
    from Agent.core.contracts import ContextOutput, InMemoryRuntimeEventStore, for_testing
    from Agent.runtime import ControlledLoop, RuntimeEventProjector, ToolExecutor
    from Agent.runtime.model_accounting import AttemptAccounting

    service = ReportDeliveryService(state.persistence)
    operation = activate(service, state, state.revision.revision_id)
    policy = ReportTaskPolicy(service)

    class ShortfallModel:
        calls = 0

        async def step(self, request):
            type(self).calls += 1
            # The real provider boundary compares input + output with the
            # remaining budget before calling the supplier.
            AttemptAccounting(request.budget,
                              request.budget.remaining_tokens + 1).reserve()
            raise AssertionError("provider must not be called")

    loop = ControlledLoop(
        model=ShortfallModel(), executor=ToolExecutor([], 10),
        projector=RuntimeEventProjector(InMemoryRuntimeEventStore()),
        limits=for_testing(), is_cancelled=lambda: False,
        actor_user_id=state.actor, task_policy=policy,
        execution_context={"_run_execution_token": state.token})
    result = asyncio.run(loop.run(
        run_id=state.run_id, thread_id=state.thread_id, user_input="生成攻略",
        context=ContextOutput(thread_id=state.thread_id, sections=[], total_tokens=0)))
    assert ShortfallModel.calls == 1
    assert result.status is RunStatus.COMPLETED
    assert "预算" in result.content or "额度" in result.content
    after = service.operations.get(operation["operation_id"], state.actor)
    assert (after["status"], after["reason_code"]) == ("incomplete", "budget_exhausted")
    assert after["result_artifact_id"] is None


def test_loop_over_budget_settles_the_same_way_without_a_second_model_call(state):
    from Agent.core.contracts import ContextOutput, InMemoryRuntimeEventStore, for_testing
    from Agent.runtime import ControlledLoop, RuntimeEventProjector, ToolExecutor

    service = ReportDeliveryService(state.persistence)
    operation = activate(service, state, state.revision.revision_id)
    policy = ReportTaskPolicy(service)

    class OverBudgetModel:
        calls = 0

        async def step(self, request):
            type(self).calls += 1
            return ModelResponse(content="", done=True, token_usage=400_001)

    loop = ControlledLoop(
        model=OverBudgetModel(), executor=ToolExecutor([], 10),
        projector=RuntimeEventProjector(InMemoryRuntimeEventStore()),
        limits=for_testing(), is_cancelled=lambda: False,
        actor_user_id=state.actor, task_policy=policy,
        execution_context={"_run_execution_token": state.token})
    result = asyncio.run(loop.run(
        run_id=state.run_id, thread_id=state.thread_id, user_input="生成攻略",
        context=ContextOutput(thread_id=state.thread_id, sections=[], total_tokens=0)))
    assert OverBudgetModel.calls == 1
    assert result.status is RunStatus.COMPLETED
    after = service.operations.get(operation["operation_id"], state.actor)
    assert (after["status"], after["reason_code"]) == ("incomplete", "budget_exhausted")

def test_purpose_change_reports_the_user_fixed_value(state):
    service = ReportDeliveryService(state.persistence)
    common = dict(actor=state.actor, thread_id=state.thread_id, run_id=state.run_id,
                  execution_token=state.token, expected_revision_id=state.revision.revision_id,
                  expected_requirements_version=1, request_key="ui:fixed-purpose:report")
    service.activate(purpose="draft", **common)
    with pytest.raises(HarnessRuntimeError) as error:
        service.activate(purpose="executable", **common)
    assert "draft" in error.value.error.message
    assert "不能改换" in error.value.error.message



# ── D-41：矛盾优先发布、审阅绑定、更新基线（真实 MySQL） ──────────────────

def _append_revision(state, *, rest_title=None):
    from Agent.core.contracts.immutable import unfreeze_json
    payload = unfreeze_json(state.revision.payload)
    if rest_title is not None:
        day = payload["days"][0]
        removed = day["items"][0]["activity_id"]
        day["items"] = [dict(activity_id=str(uuid4()), kind="rest", title=rest_title,
                             start_time="14:00", duration_minutes=120,
                             provenance={"source": "model"})]
    else:
        removed = None
    revision = PlanRevision(revision_id=str(uuid4()), plan_id=state.plan.plan_id,
        thread_id=state.thread_id, based_on_revision_id=state.revision.revision_id,
        status=RevisionStatus.WORKING, payload=payload, created_by_user_id=state.actor)
    state.persistence.plan_store.append_working_revision(revision, state.actor,
        expected_revision_id=state.revision.revision_id, expected_requirements_version=1)
    return revision, removed


def test_structured_only_claims_do_not_require_research_records(state):
    """activity_fact/baseline 证据没有 record_id，不能把空串当失效观察。"""
    service = ReportDeliveryService(state.persistence)
    activity_id = state.revision.payload["days"][0]["items"][0]["activity_id"]
    operation = service.activate(actor=state.actor, thread_id=state.thread_id,
        run_id=state.run_id, execution_token=state.token,
        expected_revision_id=state.revision.revision_id, expected_requirements_version=1,
        purpose="draft", core_requirements=[dict(statement="第 1 天机动休息", kind="other")],
        request_key="structured-claim")
    package = _compose(service, state, operation["operation_id"], {
        "title": "结构化证据", "requirement_bindings": [
            {"core_index": 0, "activity_ids": [activity_id]}],
        "core_evidence": [{"core_index": 0, "activity_id": activity_id,
                           "proof": "activity_fact", "basis": "plan_schedule",
                           "claim": "第 1 天机动休息"}]})
    assert package["claim_audit"]["summary"]["ok_structured"] == 1
    saved = _publish(service, state, package, {"status": "ok", "conflicts": [], "core_support": [
        {"core_index": 0, "supported": True}]})
    assert saved["saved"] is True


def test_insufficient_with_contradiction_blocks_like_conflict(state):
    """真实 v1 的形状：总体证据不足但明确返程矛盾，不得只降级后发布。"""
    service = ReportDeliveryService(state.persistence)
    operation = activate(service, state, state.revision.revision_id)
    package = _compose(service, state, operation["operation_id"], {"title": "矛盾未阻断"})
    outcome = {"status": "insufficient", "core_support": [], "conflicts": [
        {"kind": "contradiction", "aspect": "return", "detail": "第 1 天已返程，与目标冲突",
         "activity_id": None}]}
    with pytest.raises(HarnessRuntimeError) as error:
        _publish(service, state, package, outcome)
    assert error.value.code is ErrorCode.VALIDATION_ERROR
    assert "阻断发布" in error.value.error.message
    assert _artifact_count(state) == 0
    stored = service.operations.get(operation["operation_id"], state.actor)
    assert stored["status"] == "open"
    assert stored["review_state"]["conflicts"] == 1
    assert stored["review_state"]["history"][0]["issues"][0]["kind"] == "contradiction"


def test_gap_only_insufficient_saves_partial_and_never_complete(state):
    service = ReportDeliveryService(state.persistence)
    operation = activate(service, state, state.revision.revision_id)
    package = _compose(service, state, operation["operation_id"], {"title": "覆盖不足"})
    outcome = {"status": "insufficient", "core_support": [], "conflicts": [
        {"kind": "gap", "aspect": "coverage", "detail": "引用原文未命中项目字段"}]}
    saved = _publish(service, state, package, outcome)
    assert saved["saved"] is True and saved["assessment"] == "partial"
    artifact = state.persistence.artifact_store.get(saved["artifact_id"], state.actor)
    review = artifact.metadata["review"]
    assert review["status"] == "insufficient"
    assert review["coverage"] == "complete"
    assert [item["kind"] for item in review["gaps"]] == ["gap"]
    assert review["review_id"] and review["reviewed_source_revision_id"] == state.revision.revision_id
    stored = service.operations.get(operation["operation_id"], state.actor)
    assert stored["review_state"]["accepted"]["review_id"] == review["review_id"]
    assert stored["review_state"]["accepted"]["status"] == "insufficient"


def test_saved_artifact_binds_review_and_history_is_marked_resolved(state):
    service = ReportDeliveryService(state.persistence)
    first = activate(service, state, state.revision.revision_id)
    conflict = {"status": "conflict", "core_support": [], "conflicts": [
        {"kind": "contradiction", "aspect": "schedule", "detail": "首日下午还有交通",
         "activity_id": None}]}
    with pytest.raises(HarnessRuntimeError):
        _publish(service, state, _compose(service, state, first["operation_id"], {"title": "第一稿"}), conflict)
    revision, _ = _append_revision(state)
    second = activate(service, state, revision.revision_id, supersedes_operation_id=first["operation_id"])
    package = _compose(service, state, second["operation_id"], {"title": "修正稿"})
    saved = _publish(service, state, package,
        {"status": "ok", "conflicts": [], "core_support": [], "review_id": "rv-fix"})
    assert saved["saved"] is True
    artifact = state.persistence.artifact_store.get(saved["artifact_id"], state.actor)
    review = artifact.metadata["review"]
    assert review["review_id"] == "rv-fix"
    assert review["reviewed_source_revision_id"] == revision.revision_id
    assert review["review_input_sha256"]
    assert review["conflicts_blocked"] == 1
    stored = service.operations.get(second["operation_id"], state.actor)
    history = stored["review_state"]["history"]
    assert len(history) == 1 and history[0]["review_id"]
    assert history[0]["review_id"] != review["review_id"]
    assert history[0]["source_revision_id"] == state.revision.revision_id
    assert history[0]["resolution"] == "reviewed_consistent"
    assert history[0]["resolved_by_artifact_id"] == saved["artifact_id"]
    feedback = service.result(stored)
    assert feedback["review"]["review_id"] == "rv-fix"
    assert "diagnostics" not in feedback or not feedback["diagnostics"]["issues"]
    # 旧成功版本不会被本次更新改写。
    assert state.persistence.plan_store.get_plan(state.plan.plan_id, state.actor).latest_report_id == saved["artifact_id"]


def test_insufficient_review_does_not_mark_history_resolved(state):
    service = ReportDeliveryService(state.persistence)
    first = activate(service, state, state.revision.revision_id)
    with pytest.raises(HarnessRuntimeError):
        _publish(service, state, _compose(service, state, first["operation_id"], {"title": "第一稿"}),
            {"status": "conflict", "core_support": [], "conflicts": [
                {"kind": "contradiction", "aspect": "goal", "detail": "目标被替换"}]})
    revision, _ = _append_revision(state)
    second = activate(service, state, revision.revision_id, supersedes_operation_id=first["operation_id"])
    saved = _publish(service, state, _compose(service, state, second["operation_id"], {"title": "修正稿"}),
        {"status": "insufficient", "core_support": [], "conflicts": [
            {"kind": "gap", "aspect": "evidence", "detail": "仍缺原文"}]})
    assert saved["saved"] is True
    stored = service.operations.get(second["operation_id"], state.actor)
    assert stored["review_state"]["history"][0]["resolution"] == "reviewed_insufficient"
    # 历史保留，但不再是当前问题。
    assert review_repair_feedback(stored)["issues"] == []


def test_update_review_input_carries_server_side_baseline_diff(state):
    service = ReportDeliveryService(state.persistence)
    first = activate(service, state, state.revision.revision_id)
    v1 = _publish(service, state, _compose(service, state, first["operation_id"], {"title": "v1"}),
        {"status": "ok", "conflicts": [], "core_support": []})
    revision, removed = _append_revision(state, rest_title="午后自由休息")
    update = activate(service, state, revision.revision_id, supersedes_operation_id=first["operation_id"])
    package = _compose(service, state, update["operation_id"], {"title": "v2"})
    baseline = package["review_input"]["baseline"]
    assert baseline["available"] is True
    assert baseline["artifact_id"] == v1["artifact_id"]
    assert baseline["report_version"] == 1
    assert baseline["source_revision_id"] == state.revision.revision_id
    assert removed in {item["activity_id"] for item in baseline["diff"]["removed"]}
    assert baseline["diff_truncated"] is False


def test_missing_baseline_artifact_cannot_publish_complete(state):
    service = ReportDeliveryService(state.persistence)
    first = activate(service, state, state.revision.revision_id)
    v1 = _publish(service, state, _compose(service, state, first["operation_id"], {"title": "v1"}),
        {"status": "ok", "conflicts": [], "core_support": []})
    revision, _ = _append_revision(state)
    update = activate(service, state, revision.revision_id, supersedes_operation_id=first["operation_id"])
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("DELETE FROM artifacts WHERE artifact_id=%s", (v1["artifact_id"],))
    package = _compose(service, state, update["operation_id"], {"title": "v2"})
    assert package["review_input"]["baseline"]["available"] is False
    assert package["review_input"]["coverage"]["complete"] is False
    saved = _publish(service, state, package, {"status": "ok", "conflicts": [], "core_support": []})
    assert saved["saved"] is True and saved["assessment"] == "partial"
    artifact = state.persistence.artifact_store.get(saved["artifact_id"], state.actor)
    assert artifact.metadata["review"]["coverage"] == "truncated"
    assert "baseline_unavailable" in artifact.metadata["review"]["coverage_details"]


def test_stale_expected_revision_reports_current_values(state):
    """模型手打/截断 UUID 时，错误必须给出当前 revision 和版本，而不是只说“来源已变化”。"""
    service = ReportDeliveryService(state.persistence)
    with pytest.raises(HarnessRuntimeError) as error:
        service.activate(actor=state.actor, thread_id=state.thread_id,
            run_id=state.run_id, execution_token=state.token,
            expected_revision_id=str(uuid4()), expected_requirements_version=1,
            purpose="draft", request_key="stale-source")
    details = error.value.error.details
    assert details["current_revision_id"] == state.revision.revision_id
    assert details["current_draft_version"] == 1
    assert state.revision.revision_id in error.value.error.message


def test_declared_return_day_mismatch_blocks_before_review(state):
    """明确的“第 N 天返回”由服务端先校验：不消耗审阅冲突次数。"""
    service = ReportDeliveryService(state.persistence)
    operation = service.activate(actor=state.actor, thread_id=state.thread_id,
        run_id=state.run_id, execution_token=state.token,
        expected_revision_id=state.revision.revision_id, expected_requirements_version=1,
        purpose="executable",
        core_requirements=[dict(statement="第 1 天返回西安", kind="return", day_index=1)],
        request_key="return-day-check")
    with pytest.raises(HarnessRuntimeError) as error:
        _compose(service, state, operation["operation_id"], {"title": "返程日不符"})
    assert error.value.code is ErrorCode.VALIDATION_ERROR
    details = error.value.error.details
    assert details["field"] == "activity_facts.return_day"
    assert "第 1 天返回" in error.value.error.message
    stored = service.operations.get(operation["operation_id"], state.actor)
    assert stored["review_state"] is None  # 没有进入审阅，也没有扣修正次数
    assert _artifact_count(state) == 0


def test_rebase_inherits_frozen_goal_without_restating_it(state):
    """重绑定只换来源；已形成目标省略时必须沿用，显式改写仍被拒绝。"""
    service = ReportDeliveryService(state.persistence)
    declaration = [dict(statement="第 1 天到宝鸡", kind="visit", day_index=1)]
    first = service.activate(actor=state.actor, thread_id=state.thread_id,
        run_id=state.run_id, execution_token=state.token,
        expected_revision_id=state.revision.revision_id, expected_requirements_version=1,
        purpose="executable", core_requirements=declaration, request_key="rebase-goal")
    revision, _ = _append_revision(state)
    second = service.activate(actor=state.actor, thread_id=state.thread_id,
        run_id=state.run_id, execution_token=state.token,
        expected_revision_id=revision.revision_id, expected_requirements_version=1,
        purpose="executable", core_requirements=[],
        supersedes_operation_id=first["operation_id"])
    assert second["operation_id"] != first["operation_id"]
    stored = service.operations.get(second["operation_id"], state.actor)
    assert stored["goal"]["core_requirements"] == declaration
    with pytest.raises(HarnessRuntimeError) as error:
        service.activate(actor=state.actor, thread_id=state.thread_id,
            run_id=state.run_id, execution_token=state.token,
            expected_revision_id=revision.revision_id, expected_requirements_version=1,
            purpose="executable",
            core_requirements=[dict(statement="第 2 天到西安", kind="visit", day_index=2)],
            supersedes_operation_id=second["operation_id"])
    assert error.value.code is ErrorCode.PLAN_REVISION_CONFLICT


# ── D-43：证明来源的对象域与更新内容保留（真实 MySQL） ────────────────────

def _two_activity_revision(state, *, items=None):
    """真实追加一版工作稿：默认两个可保留的休息活动。"""
    from Agent.core.contracts.immutable import unfreeze_json
    current = state.persistence.plan_store.get_plan(state.plan.plan_id, state.actor).working_revision_id
    base = state.persistence.plan_store.get_revision(current, state.actor)
    payload = unfreeze_json(base.payload)
    payload["days"][0]["items"] = items if items is not None else [
        dict(activity_id="stay-1", kind="rest", title="上午机动",
             start_time="09:00", duration_minutes=60, provenance={"source": "model"}),
        dict(activity_id="stay-2", kind="rest", title="下午机动",
             start_time="14:00", duration_minutes=60, provenance={"source": "model"}),
    ]
    revision = PlanRevision(revision_id=str(uuid4()), plan_id=state.plan.plan_id,
        thread_id=state.thread_id, based_on_revision_id=current,
        status=RevisionStatus.WORKING, payload=payload, created_by_user_id=state.actor)
    state.persistence.plan_store.append_working_revision(revision, state.actor,
        expected_revision_id=current, expected_requirements_version=1)
    return revision


def _current_revision(state):
    return state.persistence.plan_store.get_plan(
        state.plan.plan_id, state.actor).working_revision_id


def _activate_and_save(service, state, revision_id, notes, *, request_key,
                       supersedes=None, core_requirements=()):
    operation = service.activate(actor=state.actor, thread_id=state.thread_id,
        run_id=state.run_id, execution_token=state.token, expected_revision_id=revision_id,
        expected_requirements_version=1, purpose="draft", request_key=request_key,
        core_requirements=list(core_requirements), supersedes_operation_id=supersedes)
    package = _compose(service, state, operation["operation_id"], notes)
    saved = _publish(service, state, package, {"status": "ok", "conflicts": [],
                                               "core_support": []})
    return operation, saved


def test_update_exposes_the_previous_reviewed_expression(state):
    """上一版被审阅的表达随 Artifact 保存，更新时作为可核对的延续依据。"""
    service = ReportDeliveryService(state.persistence)
    first, saved = _activate_and_save(service, state, state.revision.revision_id, {
        "title": "第一版",
        "activity_notes": [dict(activity_id=state.revision.payload["days"][0]["items"][0]["activity_id"],
                                insight="上午留白，方便临时调整。", tips="带水。")]},
        request_key="continuity-v1")
    assert saved["saved"] is True
    artifact = state.persistence.artifact_store.get(saved["artifact_id"], state.actor)
    assert artifact.metadata["expression"]["title"] == "第一版"

    second = activate(service, state, state.revision.revision_id, request_key="continuity-v2")
    previous = second["previous_report"]
    assert previous["available"] is True, previous.get("reason")
    assert previous["artifact_id"] == saved["artifact_id"]
    note = previous["expression"]["activity_notes"][0]
    assert note["insight"] == "上午留白，方便临时调整。"


def test_true_deletion_is_proven_by_the_baseline_object_domain(state):
    """真正删除的活动只能由基线差异证明；它不在当前稿不算 activity_missing。"""
    service = ReportDeliveryService(state.persistence)
    _activate_and_save(service, state, _two_activity_revision(state).revision_id, {
        "title": "两段机动",
        "activity_notes": [dict(activity_id="stay-1", insight="上午可自由安排。", tips=""),
                            dict(activity_id="stay-2", insight="下午可自由安排。", tips="")]},
        request_key="delete-v1",
        core_requirements=[dict(statement="第 1 天机动", kind="other")])
    revision = _two_activity_revision(state, items=[
        dict(activity_id="stay-1", kind="rest", title="上午机动",
             start_time="09:00", duration_minutes=60, provenance={"source": "model"})])
    operation, saved = _activate_and_save(service, state, revision.revision_id, {
        "title": "取消下午机动",
        "activity_notes": [dict(activity_id="stay-1", insight="上午可自由安排。", tips="")],
        "core_evidence": [dict(core_index=0, activity_id="stay-2", proof="baseline",
                               basis="activity_change", change="removed",
                               claim="已取消上一版的下午机动")],
        "requirement_bindings": [dict(core_index=0, change="removed",
                                      baseline_activity_id="stay-2")]},
        request_key="delete-v2",
        core_requirements=[dict(statement="第 1 天机动", kind="other")])
    assert saved["saved"] is True
    artifact = state.persistence.artifact_store.get(saved["artifact_id"], state.actor)
    assert artifact.metadata["review"]["update"]["preservation"] == "enforced"
    # 证据随 metadata 持久化（preservation/evidence_binding），正文不再渲染内部证据区。
    assert artifact.metadata.get("evidence_binding") is not None
    content = state.persistence.artifact_store.get_content(saved["artifact_id"], state.actor)[1]
    assert "资料依据" not in content and "已移除" not in content


def test_forged_deletion_of_a_present_activity_is_rejected(state):
    service = ReportDeliveryService(state.persistence)
    _activate_and_save(service, state, _two_activity_revision(state).revision_id, {
        "title": "两段机动"}, request_key="forged-v1")
    operation = service.activate(actor=state.actor, thread_id=state.thread_id,
        run_id=state.run_id, execution_token=state.token,
        expected_revision_id=_current_revision(state), expected_requirements_version=1,
        purpose="draft", request_key="forged-v2",
        core_requirements=[dict(statement="第 1 天机动", kind="other")])
    with pytest.raises(HarnessRuntimeError) as error:
        _compose(service, state, operation["operation_id"], {
            "title": "伪造删除",
            "core_evidence": [dict(core_index=0, activity_id="stay-2", proof="baseline",
                                   basis="activity_change", change="removed",
                                   claim="已取消该活动")]})
    assert error.value.error.details["evidence_status"] == "baseline_unproven"


def test_unchanged_note_must_be_kept_or_retired_with_a_reason(state):
    service = ReportDeliveryService(state.persistence)
    _activate_and_save(service, state, _two_activity_revision(state).revision_id, {
        "title": "两段机动",
        "activity_notes": [dict(activity_id="stay-1", insight="上午可自由安排。", tips="带水。")]},
        request_key="keep-v1")
    operation = activate(service, state, _current_revision(state), request_key="keep-v2")
    with pytest.raises(HarnessRuntimeError) as error:
        _compose(service, state, operation["operation_id"], {"title": "清空说明"})
    details = error.value.error.details
    assert details["evidence_status"] == "unchanged_content_dropped"
    assert details["lost"][0]["activity_id"] == "stay-1"
    assert "上午可自由安排" in details["lost"][0]["before"]
    assert _artifact_count(state) == 1

    notes = {"title": "停用说明",
             "retired": [dict(activity_id="stay-1", field="insight",
                              reason="原文已说明该项体验暂停"),
                         dict(activity_id="stay-1", field="tips",
                              reason="同日不再需要携带物品")]}
    package = _compose(service, state, operation["operation_id"], notes)
    assert package["preservation"]["preservation"] == "enforced"
    saved = _publish(service, state, package, {"status": "ok", "conflicts": [],
                                               "core_support": []})
    artifact = state.persistence.artifact_store.get(saved["artifact_id"], state.actor)
    update = artifact.metadata["review"]["update"]
    assert {row["field"] for row in update["retired"]} == {"insight", "tips"}
    assert update["retired"][0]["reason"]


def test_changed_activity_identity_cannot_inherit_the_old_note(state):
    service = ReportDeliveryService(state.persistence)
    _activate_and_save(service, state, _two_activity_revision(state).revision_id, {
        "title": "两段机动",
        "activity_notes": [dict(activity_id="stay-1", insight="上午可自由安排。", tips="")]},
        request_key="identity-v1")
    revision = _two_activity_revision(state, items=[
        dict(activity_id="stay-1", kind="poi", title="上午参观",
             place=dict(place_id="p1", name="宝鸡青铜器博物院"), provenance={"source": "model"})])
    operation = activate(service, state, revision.revision_id, request_key="identity-v2")
    with pytest.raises(HarnessRuntimeError) as error:
        _compose(service, state, operation["operation_id"], {
            "title": "身份变化",
            "activity_notes": [dict(activity_id="stay-1", insight="上午可自由安排。", tips="")]})
    assert error.value.error.details["evidence_status"] == "stale_content_inherited"


# ── D-44：核心要求绑定与删除证据同源（真实 MySQL） ─────────────────────────

def _removal_notes(notes_activity="stay-1", *, binding, claim_activity, change="removed"):
    return {
        "title": "取消下午机动",
        "activity_notes": [dict(activity_id=notes_activity, insight="上午可自由安排。", tips="")],
        "core_evidence": [dict(core_index=0, activity_id=claim_activity, proof="baseline",
                               basis="activity_change", change=change,
                               claim="已取消上一版的下午机动")],
        "requirement_bindings": [binding],
    }


def test_deletion_requirement_binds_the_previous_version_object(state):
    """真正删除：核心要求绑定上一版对象，文档/评估/审阅/成品指向同一事实。"""
    service = ReportDeliveryService(state.persistence)
    _activate_and_save(service, state, _two_activity_revision(state).revision_id, {
        "title": "两段机动",
        "activity_notes": [dict(activity_id="stay-1", insight="上午可自由安排。", tips=""),
                            dict(activity_id="stay-2", insight="下午可自由安排。", tips="")]},
        request_key="bind-v1", core_requirements=[dict(statement="删除下午机动", kind="other")])
    revision = _two_activity_revision(state, items=[
        dict(activity_id="stay-1", kind="rest", title="上午机动",
             start_time="09:00", duration_minutes=60, provenance={"source": "model"})])
    operation, saved = _activate_and_save(
        service, state, revision.revision_id,
        _removal_notes(binding=dict(core_index=0, change="removed",
                                    baseline_activity_id="stay-2"),
                       claim_activity="stay-2"),
        request_key="bind-v2",
        core_requirements=[dict(statement="删除下午机动", kind="other")])
    assert saved["saved"] is True
    artifact = state.persistence.artifact_store.get(saved["artifact_id"], state.actor)
    binding = artifact.metadata["expression"]["requirement_bindings"][0]
    assert (binding["change"], binding["baseline_activity_id"],
            list(binding["activity_ids"])) == ("removed", "stay-2", [])
    assert artifact.metadata["review"]["update"]["preservation"] == "enforced"
    assert artifact.metadata["review"]["update"]["preserved_notes"] >= 1

    # 幂等重读：同一操作与产物给出同一绑定与审阅对象，不改写结论。
    first = service.result(service.operations.get(operation["operation_id"], state.actor))
    second = service.result(service.operations.get(operation["operation_id"], state.actor))
    assert first == second
    assert first["artifact_id"] == saved["artifact_id"]
    stored = state.persistence.artifact_store.get(saved["artifact_id"], state.actor)
    assert stored.metadata["expression_sha256"] == artifact.metadata["expression_sha256"]


def test_deletion_requirement_bound_to_a_surviving_activity_is_rejected(state):
    """真实 v2 的缺陷形状：证据指向被删除对象，绑定却指向存续活动。"""
    service = ReportDeliveryService(state.persistence)
    _activate_and_save(service, state, _two_activity_revision(state).revision_id, {
        "title": "两段机动"}, request_key="bind-wrong-v1",
        core_requirements=[dict(statement="删除下午机动", kind="other")])
    revision = _two_activity_revision(state, items=[
        dict(activity_id="stay-1", kind="rest", title="上午机动",
             start_time="09:00", duration_minutes=60, provenance={"source": "model"})])
    operation = service.activate(actor=state.actor, thread_id=state.thread_id,
        run_id=state.run_id, execution_token=state.token,
        expected_revision_id=revision.revision_id, expected_requirements_version=1,
        purpose="draft", request_key="bind-wrong-v2",
        core_requirements=[dict(statement="删除下午机动", kind="other")])
    with pytest.raises(HarnessRuntimeError) as error:
        _compose(service, state, operation["operation_id"],
                 _removal_notes(binding=dict(core_index=0, activity_ids=["stay-1"]),
                                claim_activity="stay-2"))
    assert error.value.error.details["evidence_status"] == "binding_evidence_mismatch"
    assert error.value.error.details["activity_id"] == "stay-2"
    assert _artifact_count(state) == 1


def test_deletion_without_a_matching_baseline_claim_is_rejected(state):
    service = ReportDeliveryService(state.persistence)
    _activate_and_save(service, state, _two_activity_revision(state).revision_id,
                       {"title": "两段机动"}, request_key="bind-noclaim-v1",
                       core_requirements=[dict(statement="删除下午机动", kind="other")])
    revision = _two_activity_revision(state, items=[
        dict(activity_id="stay-1", kind="rest", title="上午机动",
             start_time="09:00", duration_minutes=60, provenance={"source": "model"})])
    operation = service.activate(actor=state.actor, thread_id=state.thread_id,
        run_id=state.run_id, execution_token=state.token,
        expected_revision_id=revision.revision_id, expected_requirements_version=1,
        purpose="draft", request_key="bind-noclaim-v2",
        core_requirements=[dict(statement="删除下午机动", kind="other")])
    notes = _removal_notes(binding=dict(core_index=0, change="removed",
                                        baseline_activity_id="stay-2"),
                           claim_activity="stay-2")
    notes["core_evidence"] = []
    with pytest.raises(HarnessRuntimeError) as error:
        _compose(service, state, operation["operation_id"], notes)
    assert error.value.error.details["evidence_status"] == "requirement_evidence_missing"
