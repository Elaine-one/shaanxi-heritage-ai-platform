"""C71 complete delivery vertical with controlled model and actual storage/API."""
import asyncio
import json
import time

from fastapi.testclient import TestClient
import pytest

from Agent.api_v1 import create_app
from Agent.core.contracts import RunStatus
from Agent.runtime import ModelResponse
from Agent.runtime.model import ToolCallRequest
from Agent.tests.api._identity_stub import SessionIdentityProviderStub
from test_mysql_activity_plan import build
from test_mysql_report_operations import state
from conftest import requires_mysql

pytestmark = [pytest.mark.integration, requires_mysql]


class ReportModel:
    def __init__(self, revision_id):
        self.revision_id = revision_id
        self.steps = {}
        self.results = []

    REVIEW_VERDICT = json.dumps({"verdict": "consistent", "conflicts": [],
        "core_support": []})

    async def step(self, request):
        if request.allowed_tools == ():
            # C71 §7：同一 Model 承接有限审阅调用（无工具、无历史）。
            return ModelResponse(content=self.REVIEW_VERDICT, token_usage=25)
        step = self.steps.get(request.run_id, 0) + 1
        self.steps[request.run_id] = step
        if step == 1:
            return ModelResponse(tool_calls=[ToolCallRequest(tool_call_id="begin-report", name="begin_report_task",
                arguments=dict(expected_revision_id=self.revision_id, expected_draft_version=1, purpose="draft"))], token_usage=40)
        result = request.pending_tool_results[-1]
        assert result.ok, result.error_message
        if step == 2:
            return ModelResponse(tool_calls=[ToolCallRequest(tool_call_id="save-report", name="prepare_travel_report",
                arguments=dict(operation_id=result.content["operation_id"], notes=dict(title="机动休息攻略", overview="保留灵活休息时间。")))], token_usage=60)
        assert result.content["saved"] is True
        self.results.append(result.content)
        return ModelResponse(content="攻略已生成并保存，可以查看。", done=True, token_usage=20)


def run_report(client, headers, thread_id):
    response = client.post(f"/api/v1/threads/{thread_id}/runs", headers=headers, json={"user_input": "生成/更新意向攻略并保存"})
    assert response.status_code == 201, response.text
    run_id = response.json()["run_id"]
    deadline = time.monotonic() + 10
    while True:
        snapshot = client.get(f"/api/v1/runs/{run_id}", headers=headers).json()
        if snapshot["status"] in {"completed", "failed"}:
            break
        assert time.monotonic() < deadline, snapshot
        time.sleep(0.02)
    assert snapshot["status"] == "completed", snapshot
    return run_id


def test_report_rejection_keeps_actionable_details_on_the_next_model_wire(state):
    """真实工具/存储链：坏表达零发布，模型按定位修正后同操作保存。"""
    from Agent.domain.itinerary.activity_plan import ActivityPlan
    from Agent.runtime.model_provider import ProviderRuntimeModel, serialize_chat_payload

    state.persistence.run_store.transition(state.run_id, expected_status=RunStatus.RUNNING, target_status=RunStatus.COMPLETED)
    state.persistence.run_store.release_execution_lease(state.run_id, state.token)
    activity_id = ActivityPlan.from_payload(state.revision.payload).days[0].items[0].activity_id

    class RepairingModel(ReportModel):
        async def step(self, request):
            if request.allowed_tools == ():
                return await super().step(request)
            step = self.steps.get(request.run_id, 0)
            if step == 1:
                self.steps[request.run_id] = 2
                self.operation_id = request.pending_tool_results[-1].content["operation_id"]
                return ModelResponse(tool_calls=[ToolCallRequest(tool_call_id="invalid-notes",
                    name="prepare_travel_report", arguments={"operation_id": self.operation_id,
                    "notes": {"title": "攻略", "activity_notes": [
                        {"activity_id": activity_id, "tips": "09:30休息"}]}})], token_usage=20)
            if step == 2:
                self.steps[request.run_id] = 3
                failure = request.pending_tool_results[-1]
                assert not failure.ok and failure.error_code == "VALIDATION_ERROR"
                assert failure.details["field"] == "activity_notes.0.tips"
                assert failure.details["activity_id"] == activity_id
                wire = serialize_chat_payload(ProviderRuntimeModel(provider=None)._build_call_request(request))
                rendered = json.dumps(wire, ensure_ascii=False)
                assert "activity_notes.0.tips" in rendered and "edit_working_draft" in rendered
                assert composition.persistence.plan_store.get_plan(state.plan.plan_id, state.actor).latest_report_id is None
                return ModelResponse(tool_calls=[ToolCallRequest(tool_call_id="repaired-notes",
                    name="prepare_travel_report", arguments={"operation_id": self.operation_id,
                    "notes": {"title": "已修正的攻略"}})], token_usage=20)
            return await super().step(request)

    model = RepairingModel(state.revision.revision_id)
    composition = build(model, state.actor)
    try:
        with TestClient(create_app(composition.deps)) as client:
            run_report(client, SessionIdentityProviderStub.headers(state.actor), state.thread_id)
            assert model.results[-1]["report_version"] == 1
    finally:
        asyncio.run(composition.aclose())


def test_first_generation_update_download_and_refresh_use_saved_artifact_without_manual_confirmation(state):
    state.persistence.run_store.transition(state.run_id, expected_status=RunStatus.RUNNING, target_status=RunStatus.COMPLETED)
    state.persistence.run_store.release_execution_lease(state.run_id, state.token)
    model = ReportModel(state.revision.revision_id)
    composition = build(model, state.actor)
    headers = SessionIdentityProviderStub.headers(state.actor)
    try:
        with TestClient(create_app(composition.deps)) as client:
            run1 = run_report(client, headers, state.thread_id)
            first = model.results[-1]
            assert first["report_version"] == 1 and first["assessment"] == "complete"
            before = client.get(first["content_url"], headers=headers)
            assert before.status_code == 200 and "机动休息攻略" in before.text
            assert before.headers["x-content-type-options"] == "nosniff"
            assert "default-src 'none'" in before.headers["content-security-policy"]
            replay = client.get(f'/api/v1/report-operations/{first["operation_id"]}', headers=headers)
            assert replay.status_code == 200 and replay.json()["artifact_id"] == first["artifact_id"]
            assert "execution_token" not in replay.json()
            run_report(client, headers, state.thread_id)
            second = model.results[-1]
            assert second["report_version"] == 2 and second["artifact_id"] != first["artifact_id"]
            assert second["source_revision_id"] == first["source_revision_id"] == state.revision.revision_id
            assert client.get(first["content_url"], headers=headers).text == before.text
            latest = client.get(f"/api/v1/threads/{state.thread_id}/report-operations/latest", headers=headers)
            assert latest.json()["artifact_id"] == second["artifact_id"]
            assert latest.json()["run"]["status"] == "completed"
            events = client.get(f"/api/v1/runs/{run1}/events", headers=headers)
            assert events.status_code == 200 and "event: report_saved" in events.text
        asyncio.run(composition.aclose())
        rebuilt = build(ReportModel(state.revision.revision_id), state.actor)
        try:
            with TestClient(create_app(rebuilt.deps)) as client:
                restored = client.get(f"/api/v1/threads/{state.thread_id}/report-operations/latest", headers=headers)
                assert restored.json()["artifact_id"] == second["artifact_id"]
                assert client.get(first["content_url"], headers=headers).text == before.text
                assert state.persistence.planning_store.get_by_thread(state.thread_id, state.actor).status.value == "collecting"
                plan = state.persistence.plan_store.get_plan(state.plan.plan_id, state.actor)
                assert plan.working_revision_id == state.revision.revision_id
                assert plan.committed_revision_id is plan.candidate_revision_id is None
        finally:
            asyncio.run(rebuilt.aclose())
    finally:
        asyncio.run(composition.aclose())
