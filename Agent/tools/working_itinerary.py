"""对话 Run 内重算行程工作稿；不创建 Run、不提交报告。

本模块只保留"重算工作稿"这一个模型面工具。C53 引入的
``edit_working_activity`` 已被 C54 的 ``edit_working_draft`` 取代并删除
（它在两个装配点都未注册，属被取代的死代码）。
"""
from collections.abc import Callable

from Agent.core.contracts import ErrorCode, ToolDescriptor
from Agent.domain.planning_draft.planning import compute_readiness, planning_missing_labels
from Agent.domain.itinerary.travel_planning import candidate_from_payload
from Agent.domain.itinerary.itinerary_quality import (
    transport_gate_clear,
    transport_quality_blockers,
)
from Agent.runtime.errors import HarnessRuntimeError
from Agent.runtime.tools import AsyncTool

WORKING_ITINERARY_TOOL = "refresh_working_itinerary"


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
            # 可修复的距离/时长缺口是交给模型与用户的行动项，不使已算出的
            # 工作稿不可用（C69）；itinerary_ready 只表示交通质量门通过
            # （B07-C49），因此空行程或结构性矛盾必须如实回 False，不得恒 True。
            "stage": "working_itinerary",
            "draft_id": draft.draft_id, "version": current.version,
            "revision_id": revision.revision_id,
            "itinerary_ready": transport_gate_clear(itinerary),
            "report_ready": False,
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


