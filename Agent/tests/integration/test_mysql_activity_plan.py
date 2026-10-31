"""C71 controlled model -> real Run/tools -> isolated MySQL -> HTTP readback."""
import asyncio
from datetime import date
import os
import time
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from Agent.api_v1 import create_app
from Agent.bootstrap.composition import build_canonical_persistent_composition
from Agent.core.contracts import RevisionStatus
from Agent.domain.plan_artifacts.report_document import ReportNotes, build_report_document
from Agent.domain.planning_draft.planning import PlanningDraft, PlanningDraftStatus, PlanningRequirements
from Agent.infrastructure.rendering.activity_report_renderer import render_activity_report
from Agent.runtime import ModelResponse, StaticToolCatalog, ToolExecutor
from Agent.runtime.model import ToolCallRequest
from Agent.tests.api._identity_stub import SessionIdentityProviderStub
from test_canonical_persistent_e2e import _E2ESession
from conftest import requires_mysql

pytestmark = [pytest.mark.integration, requires_mysql]


def place(name):
    return dict(place_id=name, name=name)


class ProposalModel:
    def __init__(self):
        self.calls = 0

    async def step(self, request):
        self.calls += 1
        if self.calls == 1:
            move = lambda origin, destination: dict(kind="transport", title="跨城交通",
                origin=place(origin), destination=place(destination), mode="driving")
            return ModelResponse(tool_calls=[ToolCallRequest(tool_call_id="activity-proposal",
                name="edit_working_draft", arguments=dict(operation="replace_days", expected_draft_version=1, days=[
                    dict(day_index=1, items=[move("西安", "华阴"), dict(kind="lodging", title="计划驻留", place=place("华阴"))]),
                    dict(day_index=6, items=[move("华阴", "西安")]),
                    dict(day_index=7, items=[dict(kind="rest", title="机动休息")]),
                ]))], token_usage=100)
        assert request.pending_tool_results and request.pending_tool_results[-1].ok
        return ModelResponse(content="工作稿已保留。", done=True, token_usage=20)


def build(model, actor):
    from Agent.tools.working_draft import build_edit_working_draft_tool, build_read_working_draft_tool
    from Agent.tools.report_preparation import build_report_task_tool, build_report_tool
    holder = []
    tools = [build_edit_working_draft_tool(lambda: holder[0]), build_read_working_draft_tool(lambda: holder[0])]
    tools.extend([build_report_task_tool(lambda: holder[0]), build_report_tool(lambda: holder[0])])
    identity = SessionIdentityProviderStub()
    identity.add_user(actor)
    identity.add_user("c71-intruder")
    composition = build_canonical_persistent_composition(
        env={**os.environ, **_E2ESession._RT_LIMITS}, model=model,
        executor=ToolExecutor(tools, default_timeout_seconds=10),
        tool_catalog=StaticToolCatalog([tool.descriptor for tool in tools]),
        identity_provider=identity)
    holder.append(composition)
    return composition


def test_model_proposal_is_saved_and_http_rebuild_reads_same_fact_blocks(monkeypatch):
    from Agent.orchestration.guide_builder import GuideBuilder
    from Agent.domain.itinerary import return_planning

    def forbidden(*args, **kwargs):
        raise AssertionError("C71 production called a retired private planning/report path")
    # C71 退役的生成链路模块已物理删除（model_day_planner/route_focus_selector）
    # ——源码级守卫：生产代码不得再 import 它们（比 monkeypatch 更强：删文件
    # 后若有人误接回，import 会直接失败）。
    import pathlib

    agent_root = pathlib.Path(__file__).resolve().parents[2]
    for retired in ("orchestration/model_day_planner.py",
                    "orchestration/route_focus_selector.py"):
        assert not (agent_root / retired).exists(), (
            f"退役模块被重新引入：{retired}")

    monkeypatch.setattr(GuideBuilder, "build", forbidden)
    monkeypatch.setattr(return_planning, "attach_return", forbidden)
    actor = "c71-test-" + uuid4().hex
    model = ProposalModel()
    first = build(model, actor)
    thread_id = None
    try:
        with TestClient(create_app(first.deps)) as client:
            headers = SessionIdentityProviderStub.headers(actor)
            response = client.post("/api/v1/threads", headers=headers)
            assert response.status_code == 201
            thread_id = response.json()["thread_id"]
            requirements = (PlanningRequirements().with_update("departure_location", "西安", "user_input")
                            .with_update("travel_days", 7, "user_input"))
            first.persistence.planning_store.create_or_get(PlanningDraft(
                draft_id=str(uuid4()), thread_id=thread_id, actor_user_id=actor,
                status=PlanningDraftStatus.COLLECTING, requirements=requirements,
                manual_preferences=(), favorite_preferences=(), version=1,
                created_at="2026-10-24T00:00:00+00:00", updated_at="2026-10-24T00:00:00+00:00"), actor)
            response = client.post(f"/api/v1/threads/{thread_id}/runs", headers=headers,
                                   json={"user_input": "首日出发、第六天返程、第七天休息，先规划工作稿"})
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
            assert model.calls == 2
            before = client.get(f"/api/v1/threads/{thread_id}/working-plan", headers=headers)
            assert before.status_code == 200, before.text
            view = before.json()
            assert [day["day_index"] for day in view["days"]] == [1, 6, 7]
            assert view["return_day"] == 6
            assert view["positions"][-1]["end"] == place("西安")
            revision = first.persistence.plan_store.get_revision(view["working_revision_id"], actor)
            assert revision.status is RevisionStatus.WORKING
            document = build_report_document(revision, ReportNotes(title="七日工作稿"), observations={}, today=date(2026, 10, 24))
            html = render_activity_report(document, assessment="partial")
            assert "第 6 天" in html and "第 7 天" in html
            assert "华阴 → 西安" in html
            assert document["source_revision_id"] == revision.revision_id
            forbidden = client.get(f"/api/v1/threads/{thread_id}/working-plan", headers=SessionIdentityProviderStub.headers("c71-intruder"))
            assert forbidden.status_code == 403
        asyncio.run(first.aclose())
        second = build(ProposalModel(), actor)
        try:
            with TestClient(create_app(second.deps)) as client:
                after = client.get(f"/api/v1/threads/{thread_id}/working-plan", headers=headers)
                assert after.status_code == 200
                assert after.json() == view
                with second.persistence.pool.transaction() as cursor:
                    cursor.execute("SELECT status, version FROM planning_drafts WHERE thread_id=%s", (thread_id,))
                    assert cursor.fetchone() == ("collecting", 1)  # no approval/report state writes
        finally:
            asyncio.run(second.aclose())
    finally:
        # Fresh pool after either failure/rebuild; registered actor only.
        cleanup = build(ProposalModel(), actor)
        try:
            if thread_id:
                with cleanup.persistence.pool.transaction() as cursor:
                    from Agent.tests.fixtures.archive_cleanup import clear_fixture_archives
                    clear_fixture_archives(cursor, thread_id=thread_id)
                    for table in ("artifacts", "plan_revisions", "plans", "planning_drafts", "thread_research_records",
                                  "runtime_events", "transcript_messages", "recovery_checkpoints", "runs", "threads"):
                        cursor.execute(f"DELETE FROM {table} WHERE thread_id=%s", (thread_id,))
        finally:
            asyncio.run(cleanup.aclose())
            asyncio.run(first.aclose())
