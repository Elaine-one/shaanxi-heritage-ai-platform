"""Activate a report operation and save the model-written guide inside the Run."""
import logging
import re
from typing import Any, Mapping

from Agent.core.contracts import ErrorCode, ToolDescriptor
from Agent.core.contracts.immutable import unfreeze_json
from Agent.domain.plan_artifacts.report_operation import ReportGoal
from Agent.runtime import HarnessRuntimeError
from Agent.runtime.tools import AsyncTool, ProvenToolOutcome

REPORT_SAVE_TOOL = "save_travel_report"
REPORT_TASK_TOOL = "begin_report_task"
_LOG = logging.getLogger(__name__)

#: 报告只允许由**报告卡**或**明确的生成请求**触发。
#: 这是工具授权边界，不是提示词纪律：规划轮里的"帮我安排一下/规划/看看"
#: 不能满足它，模型即使调用 begin_report_task 也会被拒绝（E1）。
_REPORT_NOUN = r"(攻略|报告|行程单|路书)"
_REPORT_VERB = r"(生成|制作|做|出|更新|重新生成|整理成|导成|来一份|给我一份|要一份)"
_REPORT_NEGATIVE = re.compile(r"(不要|不用|别|先不|暂时不|不需要).{0,6}(生成|制作|做|出|更新)")
_REPORT_QUESTION = re.compile(r"(怎么|如何|为什么|能不能|可不可以|可以吗|是否|要不要|吗|呢)")
_REPORT_REQUEST = re.compile(
    rf"(?:{_REPORT_VERB}.{{0,24}}{_REPORT_NOUN}"
    rf"|{_REPORT_NOUN}.{{0,24}}{_REPORT_VERB}"
    rf"|(?:帮我|给我|我要|我想要).{{0,24}}{_REPORT_NOUN})")


def explicit_report_request(text: str) -> bool:
    """用户原话是否是明确的报告生成请求（保守判定，宁漏不误）。

    允许："帮我生成攻略" / "给我出一份行程单" / "更新一下攻略"。
    不允许："帮我安排一下" / "怎么生成攻略" / "不要生成攻略" / "继续"。
    问句只有在带"帮我/给我/我要/我想要"时才当作请求（"能帮我生成攻略吗"）。
    """
    text = str(text or "").strip()
    if not text or _REPORT_NEGATIVE.search(text):
        return False
    if not _REPORT_REQUEST.search(text):
        return False
    if _REPORT_QUESTION.search(text) and not re.search(
            r"(帮我|给我|我要|我想要)", text):
        return False
    return True


def _report_intent_allowed(execution_context: Mapping[str, Any] | None) -> bool:
    context = execution_context or {}
    return bool(context.get("report_action")) or explicit_report_request(
        str(context.get("_user_input") or ""))


def _report_intent_required() -> HarnessRuntimeError:
    return HarnessRuntimeError.from_error(
        code=ErrorCode.VALIDATION_ERROR,
        message="报告任务只能由报告卡或明确的生成请求发起；当前请求是规划/讨论，请先完成行程。",
        details={"kind": "report_intent_required",
                 "next_step": "需要生成攻略时，请点击报告卡上的「生成攻略」，"
                              "或明确说“生成攻略/更新报告”。"})


def report_task_descriptor():
    goal = ReportGoal.model_json_schema()
    return ToolDescriptor(name=REPORT_TASK_TOOL, description=(
        "用户明确要求生成或更新攻略时，先读取当前工作稿、真实用户消息与需求快照；"
        "工作稿至少有一个行程日与活动后才能激活报告操作；没有活动时先按规划技能形成工作稿"
        "（报告任务内不能改稿），再激活本次报告。"
        "若当前任务投影已有 UI 预建操作（operation_id/goal.purpose），必须复用该 purpose，"
        "不得按自己的判断改换；只有没有预建操作时，才按用户原话声明意向稿 draft 或可执行安排 executable。"
        "声明不可偷换的核心要求；core_requirements 只写用户明确的行程目标，不要把“不要写车辆数量/文风/格式”等写作要求写进核心要求。用户明确给出第 N 天返回或第 N 天某安排时，"
        "kind=return/date 的核心要求同时填 day_index=N；用户没有明确天数时留空，不得猜测。"
        "style 只在用户明确指定报告版式时填写：说“旅行杂志风/杂志感”传 travel-magazine；默认 professional-handbook，不要把文风、口吻或排版偏好塞进 core_requirements。"
        "同一请求重试时如用户没有重新指定风格，保持原 style，不要改写。"
        "没有额外核心要求时必须显式传 core_requirements=[]，不能靠省略制造空目标。"
        "UI 已预建操作但目标尚未形成时，第一次调用会一次性形成并冻结目标；之后不能删改用户要求。"
        "有工作稿时必须传当前 expected_revision_id；空工作稿不能激活，也不能把报告任务当排程阶段。"
        "工作稿变更后显式传 supersedes_operation_id 与当前 expected_revision_id/expected_draft_version"
        " 重新绑定来源；已形成的目标可省略 core_requirements（服务端沿用冻结值），显式改写仍被拒绝；purpose 不能改。"
        "身份、请求键、用户消息来源和执行租约由服务端绑定。此动作不保存正文；普通咨询不调用。"
        "成功后直接使用返回的 operation_id 调用 save_travel_report，不要重复 begin 或改写已形成目标。"),
        input_schema={"type": "object", "$defs": goal.get("$defs", {}), "properties": {
            "expected_revision_id": {"type": ["string", "null"]},
            "supersedes_operation_id": {"type": "string"},
            "expected_draft_version": {"type": "integer", "minimum": 1},
            "purpose": goal["properties"]["purpose"],
            "core_requirements": goal["properties"]["core_requirements"],
            "style": goal["properties"]["style"],
        }, "required": ["expected_revision_id", "expected_draft_version", "purpose"],
            "additionalProperties": False},
        timeout_seconds=15, idempotent=True, task_activation=True,
        mutation_scope="report", finalization=True)


def simplified_report_descriptor():
    return ToolDescriptor(name=REPORT_SAVE_TOOL, description=(
        "保存本次攻略。先调用 begin_report_task 形成目标，再读取当前工作稿和本会话研究记录；"
        "资料足够时可以直接保存，不强制额外工具调用。"
        "content 必须是模型写好的完整 Markdown 攻略，包含：`## 总览`、"
        "`### 第 1 天` 到 `### 第 N 天`、`## 住宿`、`## 预算`、`## 出发前清单`、"
        "`## 出发前确认`。"
        "逐日的具体时间、地点、交通和开放时间由服务端按工作稿事实渲染；"
        "正文只写解说、看点、建议、理由和取舍，**不要另写一份逐日时间表**，"
        "不要新增、删除、调换活动或改写时间。"
        "只使用工作稿和本会话研究记录中的事实；价格、开放时间、预约、演出场次、"
        "年代、工序数等资料没有明确覆盖时写“待核实”，不要编造店名或数字。"
        "报告阶段不能修改工作稿。用户要求改价格、时间、地点、交通、活动或顺序时，"
        "不要保存，先用一句话告知用户需要回到规划对话修改工作稿；不得在正文里声称"
        "已经改好，也不得把用户要求的新事实写成既定安排。"
        "只写用户明确给出的数量；不要推断车辆数、座位数、门票张数等未明确条件，"
        "需要时省略或写“待定”。"
        "研究读取以复用为主：begin 成功后先用 read_thread_research(view=index, limit=20) "
        "取目录；next_offset 非空时按该值继续，再用 record_ids 取需要的 summary/fields，不要用重叠 offset。需要具体主题时用 "
        "targets/query_text/tool_name 精确查。报告阶段允许使用地图、互联网、RAG、图谱等"
        "只读研究工具补查；先把能查到的地址、开放时间、酒店候选和路线写进正文，"
        "只有确实需要预约、实时价格或场次确认的信息才放进“出发前确认”。"
        "服务端发现冻结行程与资料冲突时会在页面标红；核心项目的冲突要如实说明并请用户"
        "决定，可选项目只需提示可跳过或按开放时段自行调整，不要写成阻断主行程。"
        "不能把调整后的时间写成既定安排，也不能自行改动工作稿。"
        "不输出证据 JSON、内部编号、工具名或英文枚举值。"
        "失败时旧报告保留；只有返回 saved=true 才能说已保存。saved=true 只表示版本已保存：assessment=partial/needs_decision 时是预览，不是最终攻略，不能称已完成或最终可执行。"),
        input_schema={"type": "object", "properties": {
            "operation_id": {"type": "string"},
            "title": {"type": "string", "minLength": 1, "maxLength": 120},
            "content": {"type": "string", "minLength": 1, "maxLength": 60000},
        }, "required": ["operation_id", "title", "content"], "additionalProperties": False},
        timeout_seconds=60, idempotent=True, mutation_scope="report", finalization=True)


def _trusted(resolver, actor, thread, run, context, cancelled):
    if not actor or not thread or not run or not callable(cancelled) or not context or not context.get("_run_execution_token"):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message="缺少可信的报告执行上下文")
    if cancelled():
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.RUN_CANCELLED, message="报告任务已取消")
    service = getattr(resolver().deps, "report_service", None)
    if service is None:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE,
            message="报告交付能力未装配", retryable=True)
    return service, context["_run_execution_token"]


def build_report_task_tool(resolver):
    async def begin(expected_revision_id, expected_draft_version, purpose, core_requirements=(), supersedes_operation_id=None, style=None, *,
                    actor_user_id=None, thread_id=None, run_id=None, execution_context=None, is_cancelled=None):
        service, token = _trusted(resolver, actor_user_id, thread_id, run_id, execution_context, is_cancelled)
        if not _report_intent_allowed(execution_context):
            raise _report_intent_required()
        try:
            return service.activate(actor=actor_user_id, thread_id=thread_id, run_id=run_id, execution_token=token,
                expected_revision_id=expected_revision_id, expected_requirements_version=expected_draft_version,
                purpose=purpose, core_requirements=unfreeze_json(core_requirements),
                request_key=execution_context.get("report_request_key"), supersedes_operation_id=supersedes_operation_id,
                style=style)
        except ValueError as exc:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="报告目标契约不合法",
                details={"reason": type(exc).__name__}) from None
    return AsyncTool(report_task_descriptor(), begin)


def build_simplified_report_tool(resolver):
    """融合版保存入口：模型给完整 Markdown，服务端渲染事实并 publish。"""
    async def save(operation_id, title, content, *, actor_user_id=None, thread_id=None,
                   run_id=None, execution_context=None, is_cancelled=None):
        service, token = _trusted(resolver, actor_user_id, thread_id, run_id,
                                  execution_context, is_cancelled)
        if not _report_intent_allowed(execution_context):
            raise _report_intent_required()
        return service.save_simplified(
            operation_id=operation_id, actor=actor_user_id, thread_id=thread_id,
            run_id=run_id, execution_token=token, title=title, content=content,
            is_cancelled=is_cancelled,
            user_input=str((execution_context or {}).get("_user_input") or ""))

    async def reconcile(operation_id, title, content, *, actor_user_id=None, thread_id=None,
                        run_id=None, execution_context=None, is_cancelled=None):
        result = await save(operation_id, title, content,
                            actor_user_id=actor_user_id, thread_id=thread_id,
                            run_id=run_id, execution_context=execution_context,
                            is_cancelled=is_cancelled)
        return ProvenToolOutcome(result) if result is not None else None

    return AsyncTool(simplified_report_descriptor(), save, reconcile=reconcile)
