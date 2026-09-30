"""当前聊天 Run 内制作攻略；研究在事务外，发布时重新校验版本。"""
from Agent.core.contracts import ErrorCode, ToolDescriptor
from Agent.domain.planning_draft.planning import PlanningDraftStatus
from Agent.domain.plan_artifacts.report_workflow import require_report_snapshot
from Agent.runtime import HarnessRuntimeError
from Agent.runtime.tools import AsyncTool

REPORT_TOOL = "prepare_travel_report"


def report_descriptor():
    return ToolDescriptor(name=REPORT_TOOL, description=(
        "用户明确要求制作/更新HTML攻略时，基于当前真实行程工作稿补查资料和完善说明，"
        "不重新排程、不暗改地点日期交通，不保存报告。返回预览入口或需继续讨论的问题。"
        "工作稿有交通阻断先修订；expected_version与revision_id取最新权威状态。"
        "普通聊天/查询/工作稿更新不调用本工具。"),
        input_schema={"type": "object", "properties": {
            "expected_version": {"type": "integer", "minimum": 1},
            "revision_id": {"type": "string"}},
            "required": ["expected_version", "revision_id"], "additionalProperties": False},
        timeout_seconds=120, idempotent=False)


def build_report_tool(composition_resolver):
    async def prepare(expected_version, revision_id, *, actor_user_id=None,
                      thread_id=None, run_id=None, is_cancelled=None):
        import asyncio
        composition = composition_resolver()
        runner = getattr(composition, "working_itinerary_runner", None)
        builder = getattr(runner, "guide_builder", None)
        if builder is None:
            raise HarnessRuntimeError.from_error(code=ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE,
                message="攻略制作能力未装配", retryable=True)
        if not actor_user_id or not thread_id or not run_id or not callable(is_cancelled):
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR,
                message="缺少可信的对话执行上下文")
        store, plans = composition.persistence.planning_store, composition.persistence.plan_store
        draft = store.get_by_thread(thread_id, actor_user_id)
        if draft is None:
            raise HarnessRuntimeError.from_error(code=ErrorCode.PLANNING_DRAFT_NOT_FOUND,
                message="当前会话尚无规划工作稿")
        plan = next((p for p in plans.list_plans_by_thread(thread_id, actor_user_id)
                     if p.candidate_revision_id == revision_id), None)
        if plan is None:
            raise HarnessRuntimeError.from_error(code=ErrorCode.PLANNING_DRAFT_CONFLICT,
                message="工作稿已变化，请读取最新行程后再制作攻略")
        revision = plans.get_revision(revision_id, actor_user_id)
        itinerary = require_report_snapshot(draft, revision, expected_version=expected_version,
                                            expected_revision_id=revision_id)
        if draft.status is not PlanningDraftStatus.CANDIDATE_READY:
            raise HarnessRuntimeError.from_error(code=ErrorCode.PLANNING_DRAFT_CONFLICT,
                message="已接受行程请先明确修改，再制作新攻略")
        if is_cancelled():
            raise asyncio.CancelledError()
        try:
            from Agent.tools.report_context import report_context, report_context_text
            reader, context_tools = report_context(composition_resolver,
                thread_id=thread_id, actor_user_id=actor_user_id)
            conversation = await report_context_text(reader)
            narration = await builder.build(itinerary, requirements=draft.requirements,
                run_id=run_id, thread_id=thread_id, actor_user_id=actor_user_id,
                emit=lambda *_args: None, is_cancelled=is_cancelled,
                conversation_context=conversation, context_tools=context_tools)
        except HarnessRuntimeError:
            raise
        except Exception:
            raise HarnessRuntimeError.from_error(code=ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE,
                message="攻略研究暂未完成，原工作稿已保留，可继续讨论或稍后重试",
                retryable=True) from None
        if is_cancelled():
            raise asyncio.CancelledError()
        if narration is None or narration.is_empty():
            return {"stage": "needs_enrichment", "report_ready": False,
                    "note": "本次攻略研究未完成，原工作稿未改变；可以继续补查或讨论后重试"}
        prepared = composition.deps.candidate_transitions.publish_report(draft_id=draft.draft_id,
            actor_user_id=actor_user_id, expected_version=expected_version,
            expected_revision_id=revision_id, narration=narration)
        current = store.get_by_thread(thread_id, actor_user_id)
        return {"stage": "report_preview", "report_ready": True,
                "draft_id": draft.draft_id, "revision_id": prepared.revision_id,
                "version": current.version, "note": "攻略已制作，尚未保存；请预览后由用户最终确认"}
    return AsyncTool(report_descriptor(), prepare)
