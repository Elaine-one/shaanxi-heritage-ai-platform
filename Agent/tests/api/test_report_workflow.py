"""C50 报告工具/事务/HTTP 工作流；合成数据，无网络。"""
import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from Agent.tools.report_preparation import build_report_tool
from Agent.orchestration.travel_candidate_actions import InMemoryCandidateTransitions
from Agent.core.contracts import RevisionStatus, new_draft_id, new_thread_id, new_plan_id, new_revision_id, utc_now
from Agent.domain.plan_artifacts.plan import InMemoryPlanRepository, PlanRevision
from Agent.domain.planning_draft.planning import PlanningDraft, PlanningDraftStatus, PlanningRequirements
from Agent.domain.plan_artifacts.report_workflow import require_report_snapshot
from Agent.domain.itinerary.travel_planning import ItineraryNarration, ItineraryRevision, candidate_to_payload, candidate_from_payload
from Agent.infrastructure.rendering.html_report_renderer import HtmlReportRenderer
from Agent.runtime import HarnessRuntimeError
from Agent.tests.api.test_planning_api import InMemoryPlanningDraftStore
from Agent.tests.contract.test_return_planning import base


def setup_work(itinerary=None):
    stores, plans = InMemoryPlanningDraftStore(), InMemoryPlanRepository()
    draft = PlanningDraft(draft_id=new_draft_id(), thread_id=new_thread_id(), actor_user_id="u1",
        status=PlanningDraftStatus.CANDIDATE_READY, requirements=PlanningRequirements({}),
        manual_preferences=(), favorite_preferences=(), version=1,
        created_at=utc_now().isoformat(), updated_at=utc_now().isoformat())
    stores.create_or_get(draft, "u1")
    plan = plans.create_plan(new_plan_id(), draft.thread_id, "u1")
    revision = PlanRevision(revision_id=new_revision_id(), plan_id=plan.plan_id,
        thread_id=draft.thread_id, based_on_revision_id=None, created_by_user_id="u1",
        payload=candidate_to_payload(replace(itinerary or base(), draft_id=draft.draft_id)))
    plans.add_revision(revision, "u1")
    coordinator = InMemoryCandidateTransitions(plans, stores)
    return draft, revision, stores, plans, coordinator


def publish(draft, revision, coordinator):
    return coordinator.publish_report(draft_id=draft.draft_id, actor_user_id="u1",
        expected_version=draft.version, expected_revision_id=revision.revision_id,
        narration=ItineraryNarration(overview="简明攻略 <script>alert(1)</script>"))


def save(draft, revision, coordinator, version):
    return coordinator.save_report(draft_id=draft.draft_id, actor_user_id="u1",
        expected_version=version, expected_revision_id=revision.revision_id,
        acknowledge_open_items=True)


def test_publication_preserves_itinerary_facts_and_does_not_save():
    draft, revision, stores, plans, coordinator = setup_work()
    prepared = publish(draft, revision, coordinator)
    before, after = candidate_from_payload(revision.payload), candidate_from_payload(prepared.payload)
    assert replace(after, narration=before.narration) == before
    assert prepared.revision_id != revision.revision_id
    assert stores.get(draft.draft_id, "u1").version == draft.version + 1
    assert plans.get_plan(revision.plan_id, "u1").committed_revision_id is None
    assert plans.get_revision(revision.revision_id, "u1").status is RevisionStatus.DISCARDED


def test_preview_is_read_only_escaped_and_not_committed():
    draft, revision, stores, plans, coordinator = setup_work()
    prepared = publish(draft, revision, coordinator)
    content = HtmlReportRenderer().render_preview(ItineraryRevision(
        revision_id=prepared.revision_id, itinerary_id="itin",
        itinerary=candidate_from_payload(prepared.payload), status=prepared.status)).content
    assert "尚未保存" in content and "&lt;script&gt;" in content
    assert "<script>alert(1)</script>" not in content
    import re
    assert not re.search(r'<button[^>]+data-act="(?:download|print)"', content)
    assert plans.get_revision(prepared.revision_id, "u1").status is RevisionStatus.CANDIDATE
    assert stores.get(draft.draft_id, "u1").status is PlanningDraftStatus.CANDIDATE_READY


def test_save_is_one_final_action_and_cannot_repeat():
    draft, revision, stores, plans, coordinator = setup_work()
    prepared = publish(draft, revision, coordinator)
    committed = save(draft, prepared, coordinator, draft.version + 1)
    assert committed.status is RevisionStatus.COMMITTED
    assert stores.get(draft.draft_id, "u1").status is PlanningDraftStatus.CONFIRMED
    assert plans.get_plan(revision.plan_id, "u1").committed_revision_id == prepared.revision_id
    with pytest.raises(HarnessRuntimeError):
        save(draft, prepared, coordinator, draft.version + 1)


@pytest.mark.parametrize("failure", ["publish", "save"])
def test_second_store_failure_rolls_back_every_plan_change(monkeypatch, failure):
    draft, revision, stores, plans, coordinator = setup_work()
    if failure == "save":
        revision = publish(draft, revision, coordinator)
    current = stores.get(draft.draft_id, "u1")
    original_plan = plans.get_plan(revision.plan_id, "u1")
    def fail(*args, **kwargs):
        raise RuntimeError("injected storage failure")
    monkeypatch.setattr(stores, "update" if failure == "publish" else "transition_status", fail)
    with pytest.raises(RuntimeError):
        if failure == "publish":
            publish(current, revision, coordinator)
        else:
            save(current, revision, coordinator, current.version)
    assert plans.get_plan(revision.plan_id, "u1") == original_plan
    assert plans.get_revision(revision.revision_id, "u1") == revision
    assert stores.get(draft.draft_id, "u1") == current


@pytest.mark.parametrize("version", [True, 0, -1, "1", 99])
def test_invalid_or_stale_version_has_zero_writes(version):
    draft, revision, stores, plans, coordinator = setup_work()
    with pytest.raises(HarnessRuntimeError):
        coordinator.publish_report(draft_id=draft.draft_id, actor_user_id="u1",
            expected_version=version, expected_revision_id=revision.revision_id,
            narration=ItineraryNarration(overview="攻略"))
    assert plans.get_revision(revision.revision_id, "u1") == revision
    assert stores.get(draft.draft_id, "u1") == draft


@pytest.mark.parametrize("behavior", ["success", "empty", "cancel", "stale", "failure"])
def test_report_tool_research_uses_chat_run_and_publishes_only_on_success(behavior):
    draft, revision, stores, plans, coordinator = setup_work()
    cancelled = [False]
    class Builder:
        async def build(self, itinerary, **kwargs):
            assert kwargs["run_id"] == "current-chat" and kwargs["actor_user_id"] == "u1"
            if behavior == "cancel":
                cancelled[0] = True
            if behavior == "stale":
                from Agent.domain.plan_artifacts.report_workflow import bump_report_version
                stores.update(bump_report_version(draft), expected_version=draft.version)
            if behavior == "failure":
                raise RuntimeError("research failed")
            return None if behavior == "empty" else ItineraryNarration(overview="攻略")
    composition = SimpleNamespace(persistence=SimpleNamespace(planning_store=stores, plan_store=plans),
        deps=SimpleNamespace(candidate_transitions=coordinator),
        working_itinerary_runner=SimpleNamespace(guide_builder=Builder()))
    tool = build_report_tool(lambda: composition)
    async def execute():
        return await tool.func(expected_version=draft.version, revision_id=revision.revision_id,
            actor_user_id="u1", thread_id=draft.thread_id, run_id="current-chat",
            is_cancelled=lambda: cancelled[0])
    if behavior in ("cancel", "stale", "failure"):
        with pytest.raises((asyncio.CancelledError, HarnessRuntimeError, RuntimeError)):
            asyncio.run(execute())
    else:
        result = asyncio.run(execute())
        assert result["report_ready"] is (behavior == "success")
    plan = plans.get_plan(revision.plan_id, "u1")
    assert plan.committed_revision_id is None
    assert (plan.candidate_revision_id != revision.revision_id) is (behavior == "success")


def test_unprepared_work_cannot_be_saved():
    draft, revision, stores, plans, coordinator = setup_work()
    with pytest.raises(HarnessRuntimeError):
        save(draft, revision, coordinator, draft.version)
    assert stores.get(draft.draft_id, "u1") == draft


@pytest.mark.parametrize("action", ["publish", "save"])
def test_missing_transport_is_advisory_for_report_publish_and_save(action):
    from Agent.domain.itinerary.travel_planning import InformationStatus
    itinerary = base()
    itinerary = replace(itinerary, narration=ItineraryNarration(overview="已经写好的说明"),
        legs=(replace(itinerary.legs[0], distance_km=None, duration_minutes=None,
            information_status=InformationStatus.UNAVAILABLE),))
    draft, revision, stores, plans, coordinator = setup_work(itinerary)
    if action == "publish":
        prepared = publish(draft, revision, coordinator)
        assert prepared.status is RevisionStatus.CANDIDATE
    else:
        saved = save(draft, revision, coordinator, draft.version)
        assert saved.status is RevisionStatus.COMMITTED


def test_http_preview_then_one_save_exposes_download_without_cross_owner_access():
    from fastapi.testclient import TestClient
    from Agent.tests.api.test_planning_api import _build_app, SessionIdentityProviderStub
    draft, revision, stores, plans, coordinator = setup_work()
    prepared = publish(draft, revision, coordinator)
    app, _, _ = _build_app(planning_repo=stores, plan_repo=plans)
    headers = SessionIdentityProviderStub.headers("u1")
    with TestClient(app) as client:
        path = f"/api/v1/planning/drafts/{draft.draft_id}"
        params = {"expected_version": 2, "revision_id": prepared.revision_id}
        preview = client.get(path + "/candidate/report-preview", params=params, headers=headers)
        assert preview.status_code == 200, preview.text
        assert "尚未保存" in preview.text
        assert "no-store" in preview.headers["cache-control"]
        assert "script-src" in preview.headers["content-security-policy"]
        other = SessionIdentityProviderStub.headers("u2")
        assert client.get(path + "/candidate/report-preview", params=params, headers=other).status_code == 403
        assert client.post(path + "/report/save", json=params, headers=other).status_code == 403
        assert client.post(path + "/report/save", json={**params, "expected_version": True}, headers=headers).status_code == 422
        assert client.post(path + "/report/save", json={**params, "expected_version": 1}, headers=headers).status_code == 409
        saved = client.post(path + "/report/save", json={**params, "acknowledge_open_items": True}, headers=headers)
        assert saved.status_code == 200, saved.text
        data = saved.json()
        artifact_id = data["artifact"]["artifact_id"]
        download = client.get(f"/api/v1/artifacts/{artifact_id}/content", headers=headers)
        assert download.status_code == 200 and "简明攻略" in download.text
        assert client.post(path + "/report/save", json=params, headers=headers).status_code == 409
        assert client.get(path + "/candidate/report-preview", params=params, headers=headers).status_code == 409
