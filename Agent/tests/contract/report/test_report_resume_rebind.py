# -*- coding: utf-8 -*-
"""resume/恢复后的报告操作连续性：令牌重绑与请求键丢失时复用同一操作。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from Agent.core.contracts import ErrorCode
from Agent.domain.plan_artifacts.report_operation import ReportGoal
from Agent.orchestration.report.report_delivery import ReportDeliveryService
from Agent.orchestration.report.report_task_policy import ReportTaskPolicy
from Agent.runtime.execution.errors import HarnessRuntimeError


def test_rebind_open_operations_binds_each_open_op():
    calls = []

    class _Ops:
        def list_open_for_run(self, run_id, actor):
            assert (run_id, actor) == ("r1", "u1")
            return [{"operation_id": "op1"}, {"operation_id": "op2"}]

        def bind_attempt(self, operation_id, *, actor, run_id, execution_token):
            calls.append((operation_id, actor, run_id, execution_token))

    policy = ReportTaskPolicy(SimpleNamespace(operations=_Ops()))
    policy.rebind_open_operations(
        run_id="r1", thread_id="t1", actor_user_id="u1", execution_token="T2")
    assert calls == [("op1", "u1", "r1", "T2"), ("op2", "u1", "r1", "T2")]


def test_activate_reuses_open_op_when_request_key_misses():
    """请求键只在首个 HTTP 请求上下文时,resume 后丢失不得造第二个操作。"""
    goal = ReportGoal.model_validate_json(json.dumps(dict(
        purpose="executable", source_message_id="msg-r1-u",
        core_requirements=[], style="professional-handbook")))
    existing = {
        "operation_id": "op1", "thread_id": "t1", "plan_id": "p1",
        "source_revision_id": "rev1", "requirements_version": 3,
        "status": "open", "assessment": None, "result_artifact_id": None,
        "reason_code": None, "run_id": "r1",
        "created_at": "2026-12-14T00:00:00+00:00",
        "updated_at": "2026-12-14T00:00:00+00:00",
        "goal": goal.model_dump(mode="json", exclude_none=True),
        "goal_state": "formed", "request_key": "ui:original",
    }

    class _Ops:
        def find_request(self, thread_id, actor, request_key):
            assert request_key == "ui:lost-after-resume"
            return None

        def find_open_for_run(self, thread_id, actor, run_id):
            assert (thread_id, actor, run_id) == ("t1", "u1", "r1")
            return existing

        def begin(self, **kwargs):  # pragma: no cover - 不应被调用
            raise AssertionError("不得为同一 Run 再建第二个 open 操作")

    persistence = SimpleNamespace(
        report_store=_Ops(), planning_store=None, plan_store=None)
    service = ReportDeliveryService(persistence)
    view = service.activate(
        actor="u1", thread_id="t1", run_id="r1", execution_token="T2",
        expected_revision_id="rev1", expected_requirements_version=3,
        purpose="executable", core_requirements=(),
        request_key="ui:lost-after-resume")
    assert view["operation_id"] == "op1"


def test_finished_report_operation_cannot_be_rebased():
    """saved 等终态操作不能被同 Run 的 supersedes 重新绑成第二个 open 操作。"""
    goal = ReportGoal.model_validate_json(json.dumps(dict(
        purpose="draft", source_message_id="msg-r1-u",
        core_requirements=[], style="professional-handbook")))
    parent = {
        "operation_id": "op-saved", "thread_id": "t1", "plan_id": "p1",
        "source_revision_id": "rev1", "requirements_version": 1,
        "status": "saved", "assessment": "partial", "result_artifact_id": "a1",
        "reason_code": None, "run_id": "r1", "goal_state": "formed",
        "goal": goal.model_dump(mode="json", exclude_none=True),
        "created_at": "2026-12-14T00:00:00+00:00",
        "updated_at": "2026-12-14T00:00:00+00:00",
    }

    class _Ops:
        def get(self, operation_id, actor):
            assert operation_id == "op-saved"
            return parent

    service = ReportDeliveryService(SimpleNamespace(
        report_store=_Ops(), planning_store=None, plan_store=None))
    with pytest.raises(HarnessRuntimeError) as exc:
        service.activate(
            actor="u1", thread_id="t1", run_id="r1", execution_token="T1",
            expected_revision_id="rev1", expected_requirements_version=1,
            purpose="draft", core_requirements=(),
            request_key="ui:rebind", supersedes_operation_id="op-saved")
    assert exc.value.code is ErrorCode.PLAN_REVISION_CONFLICT


def test_explicit_rebase_not_blocked_by_open_op_fallback():
    """显式 rebase(supersedes)必须跳过 find_open_for_run 兜底。

    兜底若命中旧 parent,来源已变必触发 source_changed 拒绝——rebase 的
    前提恰是 parent 仍 open 且来源已变,兜底会封死整条 rebase 路径。
    """
    existing = {
        "operation_id": "op1", "thread_id": "t1", "plan_id": "p1",
        "source_revision_id": "rev-old", "requirements_version": 2,
        "status": "open", "goal_state": "formed", "run_id": "r1",
        "goal": {"purpose": "executable", "style": "professional-handbook",
                 "source_message_id": "msg-r1-u", "core_requirements": []},
        "assessment": None, "result_artifact_id": None, "reason_code": None,
        "created_at": "2026-12-14T00:00:00+00:00",
        "updated_at": "2026-12-14T00:00:00+00:00",
    }
    calls = {"find_request": 0, "find_open": 0}

    class _Ops:
        def get(self, operation_id, actor):
            return existing

        def find_request(self, thread_id, actor, request_key):
            calls["find_request"] += 1
            return None

        def find_open_for_run(self, thread_id, actor, run_id):  # pragma: no cover
            calls["find_open"] += 1
            return existing

        def begin(self, **kwargs):  # pragma: no cover - 由 rebase 路径走到
            raise AssertionError("本测试只验证兜底未被触发(无 DB,不执行 begin)")

    persistence = SimpleNamespace(
        report_store=_Ops(), planning_store=None, plan_store=None)
    from Agent.orchestration.report import report_delivery as rd

    service = ReportDeliveryService(persistence)
    # 不提供 working_snapshot 依赖路径:仅断言兜底未被调用即提前返回错误
    try:
        service.activate(
            actor="u1", thread_id="t1", run_id="r1", execution_token="T2",
            expected_revision_id="rev-new", expected_requirements_version=3,
            purpose="executable", core_requirements=(),
            supersedes_operation_id="op1", request_key="ui:lost-after-resume")
    except Exception:  # noqa: BLE001 - 依赖未装配(working_snapshot)属预期
        pass
    assert calls["find_open"] == 0, "supersedes 非空不得走同 Run 兜底复用"
