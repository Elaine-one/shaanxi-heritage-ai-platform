"""对话 Run 内重算行程工作稿；不创建 Run、不提交报告。"""
from collections.abc import Callable
from dataclasses import replace
from uuid import uuid4

from Agent.core.contracts import ErrorCode, RevisionStatus, ToolDescriptor
from Agent.domain.planning_draft.planning import compute_readiness, planning_missing_labels
from Agent.domain.itinerary.travel_planning import (
    ItineraryActivity, InformationStatus, candidate_from_payload,
    candidate_to_payload,
)
from Agent.domain.plan_artifacts.plan import PlanRevision
from Agent.domain.itinerary.itinerary_quality import transport_quality_blockers
from Agent.runtime.errors import HarnessRuntimeError
from Agent.runtime.tools import AsyncTool

WORKING_ITINERARY_TOOL = "refresh_working_itinerary"
EDIT_ACTIVITY_TOOL = "edit_working_activity"


def build_working_itinerary_descriptor() -> ToolDescriptor:
    return ToolDescriptor(
        name=WORKING_ITINERARY_TOOL,
        description=(
            "在旅行规划对话中，关键条件已记录后计算或修订右侧行程工作稿。"
            "先用 update_draft 记录用户变更，再调用本工具；不必要求用户点击开始路线。"
            "返回行程摘要与可修复路线事实提示；缺少测量不等同于行程不可用。继续按需查询、修订或 ask_user。"
            "focus_ids 可选：仅在未手选时建议当前收藏的主线子集，手选不得删替。"
            "本工具不生成长篇攻略、不接受候选、不保存报告；普通天气/知识咨询不调用。"
            "expected_version 使用最新草稿版本；相同条件没有变化且无查询重试理由时不重复计算。"
        ),
        input_schema={"type": "object", "properties": {
            "expected_version": {"type": "integer", "minimum": 1},
            "focus_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1},
        }, "required": ["expected_version"], "additionalProperties": False},
        timeout_seconds=120, idempotent=False,
    )


def build_working_itinerary_tool(composition_resolver: Callable) -> AsyncTool:
    async def refresh(expected_version, focus_ids=None, *, actor_user_id=None,
                      thread_id=None, run_id=None, is_cancelled=None):
        composition = composition_resolver()
        runner = getattr(composition, "working_itinerary_runner", None)
        if runner is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE,
                message="行程工作稿计算能力未装配", retryable=True,
            )
        if not actor_user_id or not thread_id or not run_id or not callable(is_cancelled):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="缺少可信的对话执行上下文",
            )
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 1:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="草稿版本必须是正整数",
            )
        store = composition.persistence.planning_store
        draft = store.get_by_thread(thread_id, actor_user_id)
        if draft is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.PLANNING_DRAFT_NOT_FOUND, message="当前会话尚无规划草稿",
            )
        readiness = compute_readiness(draft)
        if not readiness.ready:
            return {"stage": "collecting", "missing": list(planning_missing_labels(readiness)),
                    "version": draft.version, "report_ready": False}
        await runner(
            run_id=run_id, thread_id=thread_id, actor_user_id=actor_user_id,
            emit=lambda *_args: None, is_cancelled=is_cancelled,
            expected_entry_status=draft.status.value,
            expected_draft_version=expected_version,
            enrich_guide=False, focus_ids=focus_ids,
        )
        plan_store = composition.persistence.plan_store
        plans = plan_store.list_plans_by_thread(thread_id, actor_user_id)
        revision = plan_store.get_revision(plans[0].candidate_revision_id, actor_user_id)
        itinerary = candidate_from_payload(revision.payload)
        findings = transport_quality_blockers(itinerary)
        current = store.get_by_thread(thread_id, actor_user_id)
        return {
            # Missing route measurements are actionable facts for the model
            # and user, not a reason to make an existing itinerary unusable.
            "stage": "working_itinerary",
            "draft_id": draft.draft_id, "version": current.version,
            "revision_id": revision.revision_id,
            "itinerary_ready": True, "report_ready": False,
            "findings": list(findings),
            "days": [{"day": day.day_index, "date": day.plan_date,
                      "stops": [stop.location.name for stop in day.stops],
                      "summary": day.theme,
                      "schedule": [{"kind": block.kind, "start": block.start_time,
                                    "end": block.end_time, "label": block.label}
                                   for block in day.blocks]} for day in itinerary.days],
            "transport": [{"from": leg.from_location.name, "to": leg.to_location.name,
                           "mode": leg.transport_mode, "distance_km": leg.distance_km,
                           "minutes": leg.duration_minutes,
                           "status": leg.information_status.value}
                          for leg in itinerary.all_legs],
            "weather": [{"from": window.date_start, "to": window.date_end,
                         "location": window.location_name, "summary": window.summary,
                         "status": window.information_status.value}
                        for window in itinerary.weather],
            "pending": [item.reason for item in itinerary.pending_items],
            "tradeoffs": [item.reason for item in itinerary.tradeoffs],
            "note": "这是可继续讨论的行程工作稿，尚未保存报告；建议不等于预约事实。",
        }
    return AsyncTool(build_working_itinerary_descriptor(), refresh)


def build_edit_activity_descriptor() -> ToolDescriptor:
    return ToolDescriptor(
        name=EDIT_ACTIVITY_TOOL,
        description=(
            "在当前未保存的行程工作稿中仅编辑指定日期的通用活动；支持 add/update/remove。"
            "先读取最新 revision_id；局部改动不重排其它日或已有 heritage stops。"
            "新增的普通 POI、餐饮、交通、住宿、休息和可选活动不要求 heritage_id。"
            "不保存行程；研究记录引用由服务端校验。"
        ),
        input_schema={"type": "object", "properties": {
            "expected_revision_id": {"type": "string", "minLength": 1},
            "day_index": {"type": "integer", "minimum": 1},
            "operation": {"type": "string", "enum": ["add", "update", "remove"]},
            "activity_id": {"type": "string"},
            "kind": {"type": "string", "enum": ["heritage", "dining", "poi", "transport", "lodging", "rest", "optional"]},
            "title": {"type": "string", "minLength": 1, "maxLength": 200},
            "description": {"type": "string", "maxLength": 1000},
            "location": {"type": "string", "maxLength": 300},
            "heritage_id": {"type": ["string", "null"]},
            "research_record_ids": {"type": "array", "items": {"type": "string"}},
        }, "required": ["expected_revision_id", "day_index", "operation"],
            "additionalProperties": False},
        timeout_seconds=15, idempotent=False,
    )


def build_edit_activity_tool(composition_resolver: Callable) -> AsyncTool:
    async def edit(expected_revision_id, day_index, operation, activity_id=None,
                   kind=None, title=None, description=None, location=None,
                   heritage_id=None, research_record_ids=None, *,
                   actor_user_id=None, thread_id=None, is_cancelled=None):
        if not actor_user_id or not thread_id or not callable(is_cancelled):
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR,
                                                  message="缺少可信的会话执行上下文")
        composition = composition_resolver()
        store = composition.persistence.planning_store
        draft = store.get_by_thread(thread_id, actor_user_id)
        if draft is None:
            raise HarnessRuntimeError.from_error(code=ErrorCode.PLANNING_DRAFT_NOT_FOUND,
                                                  message="当前会话尚无行程工作稿")
        if draft.status.value in {"confirmed", "approved"}:
            raise HarnessRuntimeError.from_error(code=ErrorCode.PLAN_REVISION_CONFLICT,
                                                  message="已确认行程不能由辅助活动工具覆盖")
        plans = composition.persistence.plan_store.list_plans_by_thread(thread_id, actor_user_id)
        plan = next((item for item in plans if item.candidate_revision_id), None)
        if plan is None or plan.candidate_revision_id != expected_revision_id:
            raise HarnessRuntimeError.from_error(code=ErrorCode.PLAN_REVISION_CONFLICT,
                                                  message="工作稿版本已变化，请读取最新候选后再编辑")
        current = composition.persistence.plan_store.get_revision(expected_revision_id, actor_user_id)
        itinerary = candidate_from_payload(current.payload)
        day_pos = next((i for i, day in enumerate(itinerary.days) if day.day_index == day_index), None)
        if day_pos is None:
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR,
                                                  message="目标日期不在当前工作稿中")
        day = itinerary.days[day_pos]
        activities = list(day.items)
        if operation == "add":
            if not kind or not title:
                raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR,
                                                      message="新增活动需要类型和名称")
            record_ids = tuple(research_record_ids or ())
            research = composition.persistence.research_store
            if record_ids:
                research.validate_ids(thread_id=thread_id, actor_user_id=actor_user_id,
                                      record_ids=record_ids)
            new_activity = ItineraryActivity(
                activity_id=str(uuid4()), kind=kind, title=title,
                description=description or "", location=location or "",
                information_status=InformationStatus.NEEDS_CONFIRMATION,
                heritage_id=heritage_id, research_record_ids=record_ids,
            )
            activities.append(new_activity)
            activity_id = new_activity.activity_id
        elif operation in {"update", "remove"}:
            index = next((i for i, activity in enumerate(activities)
                          if activity.activity_id == activity_id), None)
            if index is None:
                raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR,
                                                      message="目标活动不存在")
            if operation == "remove":
                activities.pop(index)
            else:
                old = activities[index]
                record_ids = tuple(research_record_ids) if research_record_ids is not None else old.research_record_ids
                if research_record_ids is not None:
                    composition.persistence.research_store.validate_ids(
                        thread_id=thread_id, actor_user_id=actor_user_id,
                        record_ids=record_ids,
                    )
                activities[index] = replace(
                    old, kind=kind or old.kind, title=title or old.title,
                    description=description if description is not None else old.description,
                    location=location if location is not None else old.location,
                    heritage_id=heritage_id if heritage_id is not None else old.heritage_id,
                    research_record_ids=record_ids,
                )
        else:
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR,
                                                  message="活动操作不合法")
        days = list(itinerary.days)
        days[day_pos] = replace(day, items=tuple(activities))
        # Narration is a revision-bound derivative; never carry a prepared report
        # onto an edited itinerary and let it be saved as if freshly reviewed.
        updated = replace(itinerary, days=tuple(days), narration=None)
        if is_cancelled():
            raise HarnessRuntimeError.from_error(code=ErrorCode.RUN_CANCELLED,
                                                  message="行程编辑已取消")
        revision = PlanRevision(
            revision_id=str(uuid4()), plan_id=current.plan_id,
            thread_id=current.thread_id,
            based_on_revision_id=current.based_on_revision_id,
            payload=candidate_to_payload(updated), status=RevisionStatus.CANDIDATE,
            created_by_user_id=actor_user_id,
        )
        stored = composition.persistence.plan_store.replace_candidate_revision(
            expected_revision_id, revision, actor_user_id,
        )
        return {"stage": "working_itinerary", "revision_id": stored.revision_id,
                "edited_day": day_index, "operation": operation,
                "activity_id": activity_id,
                "activities": [{"activity_id": a.activity_id, "kind": a.kind,
                                "title": a.title, "location": a.location,
                                "information_status": a.information_status.value}
                               for a in days[day_pos].items],
                "note": "只修改了目标日活动；尚未保存。"}
    return AsyncTool(build_edit_activity_descriptor(), edit)
