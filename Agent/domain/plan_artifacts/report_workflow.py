"""攻略工作稿发布与保存校验；不访问网络或仓储。"""
from dataclasses import replace

from Agent.core.contracts import ErrorCode, RevisionStatus, new_revision_id, utc_now
from Agent.domain.plan_artifacts.plan import PlanRevision
from Agent.domain.planning_draft.planning import PlanningDraft, PlanningDraftStatus
from Agent.domain.itinerary.travel_planning import candidate_from_payload, candidate_to_payload
from Agent.domain.itinerary.itinerary_quality import require_transport_complete
from Agent.core.contracts import HarnessRuntimeError


def require_report_snapshot(draft, revision, *, expected_version, expected_revision_id):
    if type(expected_version) is not int or expected_version < 1:
        raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR,
            message="工作稿版本必须为正整数")
    if (draft.version != expected_version or revision.revision_id != expected_revision_id
            or draft.status not in (PlanningDraftStatus.CANDIDATE_READY, PlanningDraftStatus.APPROVED)
            or revision.status is not (RevisionStatus.CANDIDATE if
                draft.status is PlanningDraftStatus.CANDIDATE_READY else RevisionStatus.APPROVED)):
        raise HarnessRuntimeError.from_error(code=ErrorCode.PLANNING_DRAFT_CONFLICT,
            message="行程已变化，请查看最新工作稿后再操作")
    itinerary = candidate_from_payload(revision.payload)
    require_transport_complete(itinerary)
    return itinerary


def require_prepared_report(itinerary):
    if itinerary.narration is None or itinerary.narration.is_empty():
        raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR,
            message="请先制作并预览攻略，再最终保存")


def report_revision(revision, narration):
    itinerary = replace(candidate_from_payload(revision.payload), narration=narration)
    require_prepared_report(itinerary)
    return PlanRevision(revision_id=new_revision_id(), plan_id=revision.plan_id,
        thread_id=revision.thread_id, based_on_revision_id=revision.based_on_revision_id,
        payload=candidate_to_payload(itinerary), created_by_user_id=revision.created_by_user_id,
        status=RevisionStatus.CANDIDATE)


def bump_report_version(draft):
    return PlanningDraft(draft_id=draft.draft_id, thread_id=draft.thread_id,
        actor_user_id=draft.actor_user_id, status=draft.status, requirements=draft.requirements,
        manual_preferences=draft.manual_preferences, favorite_preferences=draft.favorite_preferences,
        version=draft.version + 1, created_at=draft.created_at, updated_at=utc_now().isoformat())
