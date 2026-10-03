"""Single-path, owner-scoped editing for the model-led itinerary work draft."""
from collections.abc import Callable, Mapping
from dataclasses import replace
from uuid import uuid4

from Agent.core.contracts import ErrorCode, RevisionStatus, ToolDescriptor, utc_now
from Agent.domain.plan_artifacts.plan import PlanRevision
from Agent.domain.planning_draft.planning import PlanningDraft, PlanningDraftStatus
from Agent.domain.itinerary.working_draft import (
    adjacent_route_pairs, day_position, ensure_day,
    filter_stale_route_facts, insertion_position, route_name, text_location,
)
from Agent.domain.itinerary.travel_planning import (
    CandidateItinerary, CapabilityState, InformationStatus, ItineraryActivity,
    ItineraryDay, ItineraryLeg, LocationPrecision, LocationRef, LocationSource,
    candidate_from_payload, candidate_to_payload, validate_transport_mode,
)
from Agent.runtime import HarnessRuntimeError
from Agent.runtime.tools import AsyncTool


READ_WORKING_DRAFT = "read_working_draft"
EDIT_WORKING_DRAFT = "edit_working_draft"
_EDITABLE_STATUS = {RevisionStatus.CANDIDATE, RevisionStatus.PREVIEW,
                    RevisionStatus.EDIT_REQUESTED, RevisionStatus.APPROVED}


def _error(code, message):
    return HarnessRuntimeError.from_error(code=code, message=message)


def read_working_draft_descriptor() -> ToolDescriptor:
    return ToolDescriptor(
        name=READ_WORKING_DRAFT,
        description=(
            "读取当前 Thread 的行程工作稿。可从空白开始；结果只反映最新不可变 revision，"
            "路线距离/交通时长只显示服务端查询结果，不把模型建议当成已核实事实。"
        ),
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        timeout_seconds=10, idempotent=True,
    )


def _owned_draft(composition, thread_id, actor_user_id):
    draft = composition.persistence.planning_store.get_by_thread(thread_id, actor_user_id)
    if draft is None:
        raise _error(ErrorCode.PLANNING_DRAFT_NOT_FOUND, "当前会话尚无规划草稿")
    return draft


def _active_plan(plan_store, thread_id, actor_user_id):
    plans = plan_store.list_plans_by_thread(thread_id, actor_user_id)
    plan = next((p for p in plans if p.candidate_revision_id), None)
    if plan is None:
        plan = next((p for p in plans if p.committed_revision_id), None)
    if plan is None and plans:
        plan = plans[0]
    return plan


def _current_revision(plan_store, plan, actor_user_id):
    if plan is None:
        return None
    revision_id = plan.candidate_revision_id or plan.committed_revision_id
    if revision_id is None:
        return None
    return plan_store.get_revision(revision_id, actor_user_id)


def _activity_view(item):
    return {
        "activity_id": item.activity_id, "kind": item.kind,
        "title": item.title, "description": item.description,
        "location": item.location,
        "information_status": item.information_status.value,
        "heritage_id": item.heritage_id,
        "research_record_ids": list(item.research_record_ids),
        "start_time": item.start_time, "end_time": item.end_time,
        "duration_minutes": item.duration_minutes,
        "source": item.source,
    }


def _day_coverage(draft, itinerary):
    raw_days = draft.requirements.value_of("travel_days")
    requested = list(range(1, raw_days + 1)) if isinstance(raw_days, int) and not isinstance(raw_days, bool) else []
    planned = sorted({day.day_index for day in (itinerary.days if itinerary else ()) if day.items})
    return {
        "requested_days": requested,
        "planned_day_indices": planned,
        "missing_day_indices": sorted(set(requested) - set(planned)),
    }


def _working_view(draft, plan, revision, itinerary):
    return {
        "stage": "working_draft" if revision else "empty_working_draft",
        "draft_id": draft.draft_id,
        "version": draft.version,
        "plan_id": plan.plan_id if plan else None,
        "revision_id": revision.revision_id if revision else None,
        "revision_status": revision.status.value if revision else None,
        "days": [{"day_index": day.day_index, "plan_date": day.plan_date,
                  "theme": day.theme,
                  "items": [_activity_view(item) for item in day.items]}
                 for day in itinerary.days] if itinerary else [],
        **_day_coverage(draft, itinerary),
        "route_facts": [{"from_activity_id": leg.from_activity_id,
                         "to_activity_id": leg.to_activity_id,
                         "from": leg.from_location.name,
                         "to": leg.to_location.name,
                         "transport_mode": leg.transport_mode,
                         "distance_km": leg.distance_km,
                         "duration_minutes": leg.duration_minutes,
                         "information_status": leg.information_status.value,
                         "research_record_id": leg.research_record_id}
                        for leg in (itinerary.legs if itinerary else ())],
        "user_selected_heritage_ids": [p.heritage_id for p in draft.manual_preferences],
        "note": "工作稿尚未保存；活动顺序与时间是可修改的计划建议，路线数字仅来自实际查询。",
    }


def build_read_working_draft_tool(composition_resolver: Callable) -> AsyncTool:
    async def read(*, actor_user_id=None, thread_id=None):
        if not actor_user_id or not thread_id:
            raise _error(ErrorCode.VALIDATION_ERROR, "缺少可信的会话执行上下文")
        composition = composition_resolver()
        draft = _owned_draft(composition, thread_id, actor_user_id)
        plan_store = composition.persistence.plan_store
        plan = _active_plan(plan_store, thread_id, actor_user_id)
        revision = _current_revision(plan_store, plan, actor_user_id)
        itinerary = candidate_from_payload(revision.payload) if revision else None
        return _working_view(draft, plan, revision, itinerary)
    return AsyncTool(read_working_draft_descriptor(), read)


def edit_working_draft_descriptor() -> ToolDescriptor:
    text = {"type": "string", "maxLength": 1000}
    return ToolDescriptor(
        name=EDIT_WORKING_DRAFT,
        description=(
            "在同一个有序活动真相中创建或修改行程工作稿，可从空白开始；支持活动增改删、"
            "目标日内排序、跨日移动和把实际路线查询结果关联到相邻活动。只修改明确目标项/日期；"
            "不设每日活动数量或负荷门，不提交坐标、距离或已核实交通时长。先 read_working_draft，"
            "并始终传最新 revision_id；手选非遗必须先经 update_draft 的可信偏好更新才能取消。"
            "同一轮若需修改多个日期，请用 add_many 合并成一次原子工作稿写入。"
            "各 operation 所需参数（day_index **始终必填**，指向目标日；用 add_many 时"
            "它被忽略、实际日期取自 activities 每条的 day_index）："
            "add 需 activities；update 需 activity_id 与要改的字段；"
            "remove 需 activity_id；reorder 需 activity_ids（须完整覆盖该日全部活动）；"
            "move 需 activity_id 与 target_day_index；attach_route_fact 需 to_activity_id "
            "（可带 from_activity_id）与 research_record_id。"
        ),
        input_schema={"type": "object", "properties": {
            "expected_revision_id": {"type": ["string", "null"]},
            "expected_draft_version": {"type": "integer", "minimum": 1},
            "day_index": {"type": "integer", "minimum": 1},
            "operation": {"type": "string", "enum": [
                "add", "add_many", "update", "remove", "reorder", "move", "attach_route_fact",
            ]},
            "activities": {"type": "array", "minItems": 1, "maxItems": 100,
                "items": {"type": "object", "properties": {
                    "day_index": {"type": "integer", "minimum": 1},
                    "position": {"type": "integer", "minimum": 0},
                    "kind": {"type": "string", "enum": [
                        "heritage", "dining", "poi", "transport", "lodging", "rest", "optional",
                    ]},
                    "title": {"type": "string", "minLength": 1, "maxLength": 200},
                    "description": text,
                    "location": {"type": "string", "maxLength": 300},
                    "heritage_id": {"type": ["string", "null"]},
                    "research_record_ids": {"type": "array", "items": {"type": "string"}},
                    "start_time": {"type": ["string", "null"], "pattern": "^[0-2][0-9]:[0-5][0-9]$"},
                    "duration_minutes": {"type": ["integer", "null"], "minimum": 0},
                    "visit_note": {"type": "string", "maxLength": 1000},
                }, "required": ["day_index", "kind", "title"], "additionalProperties": False}},
            "activity_id": {"type": "string", "minLength": 1},
            "activity_ids": {"type": "array", "items": {"type": "string"}},
            "target_day_index": {"type": "integer", "minimum": 1},
            "position": {"type": "integer", "minimum": 0},
            "kind": {"type": "string", "enum": [
                "heritage", "dining", "poi", "transport", "lodging", "rest", "optional",
            ]},
            "title": {"type": "string", "minLength": 1, "maxLength": 200},
            "description": text,
            "location": {"type": "string", "maxLength": 300},
            "heritage_id": {"type": ["string", "null"]},
            "research_record_ids": {"type": "array", "items": {"type": "string"}},
            "start_time": {"type": ["string", "null"], "pattern": "^[0-2][0-9]:[0-5][0-9]$"},
            "duration_minutes": {"type": ["integer", "null"], "minimum": 0},
            "visit_note": {"type": "string", "maxLength": 1000},
            "from_activity_id": {"type": ["string", "null"]},
            "to_activity_id": {"type": "string", "minLength": 1},
            "research_record_id": {"type": "string", "minLength": 1},
        }, "required": [
            "operation", "expected_draft_version", "day_index",
        ], "additionalProperties": False},
        timeout_seconds=15, idempotent=False,
    )


def _is_selected(draft, heritage_id):
    return heritage_id is not None and any(
        pref.heritage_id == heritage_id for pref in draft.manual_preferences
    )


def _contains_heritage_id(value, heritage_id):
    if isinstance(value, dict):
        return value.get("heritage_id") == heritage_id or any(
            _contains_heritage_id(child, heritage_id) for child in value.values()
        )
    if isinstance(value, (list, tuple)):
        return any(_contains_heritage_id(child, heritage_id) for child in value)
    return False


def _validate_research(composition, thread_id, actor, ids):
    ids = tuple(ids or ())
    if ids:
        composition.persistence.research_store.validate_ids(
            thread_id=thread_id, actor_user_id=actor, record_ids=ids,
        )
    return ids


def _position(items, position):
    try:
        return insertion_position(items, position)
    except ValueError:
        raise _error(ErrorCode.VALIDATION_ERROR, "活动顺序位置不合法")


def _build_item(composition, draft, thread_id, actor, *, kind, title,
                description="", location="", heritage_id=None,
                research_record_ids=(), start_time=None,
                duration_minutes=None, visit_note=""):
    if not kind or not title:
        raise _error(ErrorCode.VALIDATION_ERROR, "新增活动需要类型和名称")
    refs = _validate_research(composition, thread_id, actor, research_record_ids)
    selected = _is_selected(draft, heritage_id)
    favorite = heritage_id is not None and any(
        pref.heritage_id == heritage_id for pref in draft.favorite_preferences
    )
    if kind == "heritage" and heritage_id and not selected:
        verified = favorite or any(
            (record := composition.persistence.research_store.get_owned_record(
                thread_id=thread_id, actor_user_id=actor, record_id=record_id,
            )) is not None
            and record["tool_name"] == "query_heritage"
            and _contains_heritage_id(record["result"], heritage_id)
            for record_id in refs
        )
        if not verified:
            raise _error(ErrorCode.VALIDATION_ERROR,
                         "非遗活动必须来自当前用户手选或当前会话真实查询结果")
    pref = next((p for p in draft.manual_preferences if p.heritage_id == heritage_id), None)
    if pref is None:
        pref = next((p for p in draft.favorite_preferences if p.heritage_id == heritage_id), None)
    location_ref = text_location(location)
    if pref is not None and kind == "heritage":
        location_ref = LocationRef(raw_text=pref.region or pref.name,
                                   name=pref.name, admin_region=pref.region,
                                   precision=LocationPrecision.REGION,
                                   source=LocationSource.DRAFT)
    return ItineraryActivity(
        activity_id=str(uuid4()), kind=kind, title=title,
        description=description or "", location=location or title,
        information_status=InformationStatus.NEEDS_CONFIRMATION,
        heritage_id=heritage_id, research_record_ids=refs,
        location_ref=location_ref,
        preference_priority=("manual" if selected else "favorites" if pref else None),
        visit_note=visit_note or "", start_time=start_time,
        duration_minutes=duration_minutes,
        source="user_selected" if selected else "model",
    )


def _parse_route_record(composition, thread_id, actor, record_id,
                        from_activity, to_activity, itinerary):
    store = composition.persistence.research_store
    record = store.get_owned_record(thread_id=thread_id, actor_user_id=actor,
                                    record_id=record_id)
    if record is None or record["tool_name"] != "lookup_travel_route":
        raise _error(ErrorCode.VALIDATION_ERROR, "路线引用必须来自当前会话实际路线查询")
    query = record["query"]
    expected_origin = itinerary.origin.name if from_activity is None else route_name(from_activity)
    if (query.get("origin", "").strip() != expected_origin
            or query.get("destination", "").strip() != route_name(to_activity)):
        raise _error(ErrorCode.VALIDATION_ERROR, "路线查询起终点与当前相邻活动不一致")
    result = record["result"]
    data = result.get("result") if isinstance(result, dict) else None
    capability = data.get("capability") if isinstance(data, dict) else None
    if not isinstance(capability, dict) or capability.get("state") not in {
        CapabilityState.AVAILABLE.value, CapabilityState.DEGRADED.value,
    }:
        raise _error(ErrorCode.VALIDATION_ERROR, "路线查询没有可关联的有效事实")
    try:
        mode = validate_transport_mode(query.get("transport_mode", "self_driving"))
        status = InformationStatus(data.get("information_status", "estimated"))
        distance = data.get("distance_km")
        duration = data.get("duration_minutes")
    except Exception:
        raise _error(ErrorCode.VALIDATION_ERROR, "路线查询事实结构不合法") from None
    from_ref = itinerary.origin if from_activity is None else (
        from_activity.location_ref or text_location(route_name(from_activity))
    )
    to_ref = to_activity.location_ref or text_location(route_name(to_activity))
    if from_ref is None or to_ref is None:
        raise _error(ErrorCode.VALIDATION_ERROR, "路线活动缺少可追溯地点")
    return ItineraryLeg(
        from_location=from_ref, to_location=to_ref, transport_mode=mode,
        distance_km=distance, duration_minutes=duration,
        information_status=status, source="lookup_travel_route",
        from_activity_id=from_activity.activity_id if from_activity else None,
        to_activity_id=to_activity.activity_id,
        research_record_id=record_id,
    )


def _check_day_limit(draft, day_index):
    value = draft.requirements.value_of("travel_days")
    if value is None:
        return
    try:
        count = int(value)
    except (TypeError, ValueError):
        return
    if day_index > count:
        raise _error(ErrorCode.VALIDATION_ERROR,
                     "日期超出用户当前确认的行程天数；先经 update_draft 更新天数")


def build_edit_working_draft_tool(composition_resolver: Callable) -> AsyncTool:
    async def edit(day_index=None, operation=None, activities=None, expected_revision_id=None,
                   expected_draft_version=None,
                   activity_id=None, activity_ids=None, target_day_index=None,
                   position=None, kind=None, title=None, description=None,
                   location=None, heritage_id=None, research_record_ids=None,
                   start_time=None, duration_minutes=None, visit_note=None,
                   from_activity_id=None, to_activity_id=None,
                   research_record_id=None, *, actor_user_id=None,
                   thread_id=None, run_id=None, is_cancelled=None):
        if not actor_user_id or not thread_id or not run_id or not callable(is_cancelled):
            raise _error(ErrorCode.VALIDATION_ERROR, "缺少可信的会话执行上下文")
        if operation != "add_many" and (isinstance(day_index, bool)
                or not isinstance(day_index, int) or day_index < 1):
            raise _error(ErrorCode.VALIDATION_ERROR, "目标日期不合法")
        _check_cancelled(is_cancelled)
        composition = composition_resolver()
        draft = _owned_draft(composition, thread_id, actor_user_id)
        if expected_draft_version != draft.version:
            raise _error(ErrorCode.PLANNING_DRAFT_CONFLICT,
                         "规划草稿版本已变化，请先 read_working_draft")
        plan_store = composition.persistence.plan_store
        plan = _active_plan(plan_store, thread_id, actor_user_id)
        current = _current_revision(plan_store, plan, actor_user_id)
        if plan is not None and plan.candidate_revision_id:
            if expected_revision_id != plan.candidate_revision_id:
                raise _error(ErrorCode.PLAN_REVISION_CONFLICT,
                             "工作稿版本已变化，请先 read_working_draft")
            if current.status not in _EDITABLE_STATUS:
                raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "当前候选状态不允许编辑")
            if current.status is RevisionStatus.APPROVED:
                current = plan_store.transition_status(
                    plan.plan_id, current.revision_id,
                    RevisionStatus.EDIT_REQUESTED, actor_user_id,
                )
            itinerary = candidate_from_payload(current.payload)
        else:
            if expected_revision_id is not None:
                raise _error(ErrorCode.PLAN_REVISION_CONFLICT,
                             "当前工作稿没有该 revision，请先 read_working_draft")
            if current is not None:
                base_revision = current
                itinerary = candidate_from_payload(current.payload)
            else:
                base_revision = None
                origin_text = draft.requirements.value_of("departure_location") or "尚未提供"
                origin = LocationRef(raw_text=origin_text, name=origin_text,
                                     source=LocationSource.DRAFT)
                itinerary = CandidateItinerary(
                    itinerary_id=str(uuid4()), draft_id=draft.draft_id,
                    origin=origin, days=(),
                )
            base_revision = current if plan and plan.committed_revision_id else None
        days = list(itinerary.days)
        requested_days = []
        added_activity_ids = []
        if operation == "add_many":
            # Tool arguments are frozen before dispatch, so JSON arrays arrive
            # as tuples. Accept the immutable sequence rather than rejecting a
            # valid model tool call.
            if not isinstance(activities, (list, tuple)) or not activities:
                raise _error(ErrorCode.VALIDATION_ERROR, "add_many 至少需要一条活动")
            for entry in activities:
                if not isinstance(entry, Mapping):
                    raise _error(ErrorCode.VALIDATION_ERROR, "批量活动结构不合法")
                target_day = entry.get("day_index")
                if isinstance(target_day, bool) or not isinstance(target_day, int) or target_day < 1:
                    raise _error(ErrorCode.VALIDATION_ERROR, "目标日期不合法")
                _check_day_limit(draft, target_day)
                requested_days.append(target_day)
            for entry in activities:
                target_day = entry["day_index"]
                target_pos_for_batch = day_position(days, target_day)
                if target_pos_for_batch is None:
                    days = ensure_day(days, target_day)
                    target_pos_for_batch = day_position(days, target_day)
                target_for_batch = days[target_pos_for_batch]
                batch_items = list(target_for_batch.items)
                item = _build_item(
                    composition, draft, thread_id, actor_user_id,
                    kind=entry.get("kind"), title=entry.get("title"),
                    description=entry.get("description", ""),
                    location=entry.get("location", ""),
                    heritage_id=entry.get("heritage_id"),
                    research_record_ids=entry.get("research_record_ids", ()),
                    start_time=entry.get("start_time"),
                    duration_minutes=entry.get("duration_minutes"),
                    visit_note=entry.get("visit_note", ""),
                )
                batch_items.insert(_position(batch_items, entry.get("position")), item)
                days[target_pos_for_batch] = replace(target_for_batch, items=tuple(batch_items))
                added_activity_ids.append(item.activity_id)
            itinerary = replace(itinerary, days=tuple(days))
            # Continue through the single shared revision/CAS commit path.
            day_index = requested_days[0]
        else:
            _check_day_limit(draft, day_index)
        target_pos = day_position(days, day_index)
        if operation in {"add", "attach_route_fact"} and target_pos is None:
            days = ensure_day(days, day_index)
            target_pos = day_position(days, day_index)
        if target_pos is None:
            raise _error(ErrorCode.VALIDATION_ERROR, "目标日期不存在；先创建该日活动")
        if target_day_index is not None:
            _check_day_limit(draft, target_day_index)
            if isinstance(target_day_index, bool) or not isinstance(target_day_index, int) or target_day_index < 1:
                raise _error(ErrorCode.VALIDATION_ERROR, "目标日期不合法")
        target = days[target_pos]
        items = list(target.items)
        selected_ids = {p.heritage_id for p in draft.manual_preferences}
        route_record_to_attach = None
        if operation == "add_many":
            # All entries were validated and applied to the local candidate above.
            pass
        elif operation == "add":
            item = _build_item(
                composition, draft, thread_id, actor_user_id,
                kind=kind, title=title, description=description,
                location=location or "", heritage_id=heritage_id,
                research_record_ids=research_record_ids,
                start_time=start_time, duration_minutes=duration_minutes,
                visit_note=visit_note or "",
            )
            items.insert(_position(items, position), item)
            activity_id = item.activity_id
        elif operation == "update":
            idx = next((i for i, item in enumerate(items)
                        if item.activity_id == activity_id), None)
            if idx is None:
                raise _error(ErrorCode.VALIDATION_ERROR, "目标活动不存在")
            old = items[idx]
            protected = old.source == "user_selected" and old.heritage_id in selected_ids
            if protected and ((kind is not None and kind != "heritage")
                              or (heritage_id is not None and heritage_id != old.heritage_id)):
                raise _error(ErrorCode.VALIDATION_ERROR,
                             "用户手选非遗实体 ID 受保护；请先经 update_draft 明确调整手选项")
            refs = (_validate_research(composition, thread_id, actor_user_id,
                                       research_record_ids)
                    if research_record_ids is not None else old.research_record_ids)
            new_heritage_id = old.heritage_id if heritage_id is None else heritage_id
            new_kind = kind or old.kind
            if new_kind == "heritage" and new_heritage_id and not protected:
                _build_item(composition, draft, thread_id, actor_user_id,
                            kind=new_kind, title=title or old.title,
                            heritage_id=new_heritage_id, research_record_ids=refs)
            items[idx] = replace(
                old, kind=new_kind, title=title or old.title,
                description=old.description if description is None else description,
                location=old.location if location is None else location,
                heritage_id=new_heritage_id,
                research_record_ids=refs,
                location_ref=(text_location(location) if location is not None else old.location_ref),
                visit_note=old.visit_note if visit_note is None else visit_note,
                start_time=old.start_time if start_time is None else start_time,
                duration_minutes=old.duration_minutes if duration_minutes is None else duration_minutes,
                source="model" if not protected and old.source == "user_selected" else old.source,
            )
        elif operation == "remove":
            idx = next((i for i, item in enumerate(items)
                        if item.activity_id == activity_id), None)
            if idx is None:
                raise _error(ErrorCode.VALIDATION_ERROR, "目标活动不存在")
            old = items[idx]
            if old.source == "user_selected" and old.heritage_id in selected_ids:
                raise _error(ErrorCode.VALIDATION_ERROR,
                             "用户手选非遗不可静默移除；请先经 update_draft 明确调整手选项")
            items.pop(idx)
        elif operation == "reorder":
            ids = list(activity_ids or ())
            existing = [item.activity_id for item in items]
            if len(ids) != len(set(ids)) or set(ids) != set(existing):
                raise _error(ErrorCode.VALIDATION_ERROR, "排序必须完整保留目标日全部活动且不得重复")
            by_id = {item.activity_id: item for item in items}
            items = [by_id[item_id] for item_id in ids]
        elif operation == "move":
            idx = next((i for i, item in enumerate(items)
                        if item.activity_id == activity_id), None)
            if idx is None or target_day_index is None:
                raise _error(ErrorCode.VALIDATION_ERROR, "移动需要已存在活动与目标日期")
            item = items.pop(idx)
            days[target_pos] = replace(target, items=tuple(items))
            dest_pos = day_position(days, target_day_index)
            if dest_pos is None:
                days = ensure_day(days, target_day_index)
                dest_pos = day_position(days, target_day_index)
            dest = days[dest_pos]
            dest_items = list(dest.items)
            dest_items.insert(_position(dest_items, position), item)
            days[dest_pos] = replace(dest, items=tuple(dest_items))
        elif operation == "attach_route_fact":
            all_items = [item for day in days for item in day.items]
            by_id = {item.activity_id: item for item in all_items}
            to_item = by_id.get(to_activity_id)
            from_item = by_id.get(from_activity_id) if from_activity_id else None
            if to_item is None or (from_activity_id is not None and from_item is None):
                raise _error(ErrorCode.VALIDATION_ERROR, "路线关联活动不存在")
            if (from_item is not None and from_item.activity_id == to_item.activity_id) \
                or (from_item is None and itinerary.origin.name == route_name(to_item)):
                raise _error(ErrorCode.VALIDATION_ERROR, "路线关联起终点不合法")
            if (from_activity_id, to_activity_id) not in adjacent_route_pairs(itinerary):
                raise _error(ErrorCode.VALIDATION_ERROR, "路线事实只能关联当前顺序中的相邻活动")
            if (from_item is not None and from_item.activity_id not in {
                    item.activity_id for item in all_items
                }):
                raise _error(ErrorCode.VALIDATION_ERROR, "路线起点不合法")
            route_record_to_attach = _parse_route_record(
                composition, thread_id, actor_user_id, research_record_id,
                from_item, to_item, itinerary,
            )
            legs = [leg for leg in itinerary.legs if not (
                leg.from_activity_id == route_record_to_attach.from_activity_id
                and leg.to_activity_id == route_record_to_attach.to_activity_id
            )]
            legs.append(route_record_to_attach)
        else:
            raise _error(ErrorCode.VALIDATION_ERROR, "工作稿操作不合法")
        if operation not in {"move", "attach_route_fact"}:
            days[target_pos] = replace(target, items=tuple(items))
        updated = replace(itinerary, days=tuple(days), narration=None)
        if operation != "attach_route_fact":
            updated_legs, invalidated = filter_stale_route_facts(itinerary, updated)
            updated = replace(
                updated, legs=updated_legs,
                return_journey=None if invalidated else updated.return_journey,
            )
        elif route_record_to_attach is not None:
            updated = replace(updated, legs=tuple(legs))
        if is_cancelled():
            raise _error(ErrorCode.RUN_CANCELLED, "行程工作稿修改已取消")
        if plan is None:
            try:
                plan = plan_store.create_plan(str(uuid4()), thread_id, actor_user_id)
            except HarnessRuntimeError:
                plan = _active_plan(plan_store, thread_id, actor_user_id)
                if plan is None:
                    raise
                if plan.candidate_revision_id:
                    raise _error(ErrorCode.PLAN_REVISION_CONFLICT,
                                 "并发创建了工作稿，请先读取最新版本")
            if plan is None:
                raise _error(ErrorCode.PLAN_REVISION_NOT_FOUND, "当前工作稿 Plan 不存在")
        # All candidate edits stay based on the last explicitly committed
        # revision; the prior candidate is audit history, not a save base.
        base_revision_id = plan.committed_revision_id
        revision = PlanRevision(
            revision_id=str(uuid4()), plan_id=plan.plan_id,
            thread_id=thread_id, based_on_revision_id=base_revision_id,
            payload=candidate_to_payload(updated), status=RevisionStatus.CANDIDATE,
            created_by_user_id=actor_user_id,
        )
        if current is not None and plan.candidate_revision_id:
            stored = composition.persistence.plan_store.replace_candidate_revision(
                plan.candidate_revision_id, revision, actor_user_id,
            )
        else:
            stored = composition.persistence.plan_store.add_revision(revision, actor_user_id)
        planning_store = composition.persistence.planning_store
        if draft.status is PlanningDraftStatus.CANDIDATE_READY:
            bumped = PlanningDraft(
                draft_id=draft.draft_id, thread_id=draft.thread_id,
                actor_user_id=draft.actor_user_id, status=draft.status,
                requirements=draft.requirements,
                manual_preferences=draft.manual_preferences,
                favorite_preferences=draft.favorite_preferences,
                version=draft.version + 1, created_at=draft.created_at,
                updated_at=utc_now().isoformat(),
            )
            planning_store.update(bumped, expected_version=draft.version)
        else:
            advanced = planning_store.transition_status(
                draft.draft_id, actor_user_id,
                expected_status=draft.status,
                target_status=PlanningDraftStatus.CANDIDATE_READY,
                expected_version=draft.version,
            )
            if advanced is None:
                raise _error(ErrorCode.PLANNING_DRAFT_CONFLICT,
                             "规划草稿版本已变化，候选已保留但尚未切换到工作稿状态")
        refreshed = candidate_from_payload(stored.payload)
        invalidated_count = max(0, len(itinerary.legs) - len(refreshed.legs))
        return {
            "stage": "working_draft", "revision_id": stored.revision_id,
            "edited_day": day_index, "operation": operation,
            "activity_id": activity_id,
            **({
                "activity_ids": added_activity_ids,
                **_day_coverage(draft, refreshed),
                "edited_day_indices": sorted(set(requested_days)),
            } if operation == "add_many" else {}),
            "days": [{"day_index": day.day_index,
                      "items": [_activity_view(item) for item in day.items]}
                     for day in refreshed.days],
            "route_fact_feedback": (
                [f"{invalidated_count} 段受影响路线事实已失效；可查询真实路线后用 attach_route_fact 重新关联。"]
                if invalidated_count else []
            ),
            "note": "工作稿已产生新 revision，尚未保存；时间是建议，交通事实仅来自实际查询。",
        }
    return AsyncTool(edit_working_draft_descriptor(), edit)


def _check_cancelled(is_cancelled):
    if is_cancelled():
        raise _error(ErrorCode.RUN_CANCELLED, "行程工作稿修改已取消")
