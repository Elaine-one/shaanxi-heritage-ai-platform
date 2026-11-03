"""Activate and publish a report inside the existing autonomous Run."""
import logging
import re
from typing import Any, Mapping

from pydantic import ValidationError

from Agent.core.contracts import ErrorCode, ToolDescriptor
from Agent.core.contracts.immutable import unfreeze_json
from Agent.domain.plan_artifacts.report_document import ReportNotes
from Agent.domain.plan_artifacts.report_operation import ReportGoal
from Agent.domain.plan_artifacts.report_document import ReportContentConflict
from Agent.runtime import HarnessRuntimeError
from Agent.runtime.tools import AsyncTool, ProvenToolOutcome
from Agent.runtime.auxiliary_model import AUXILIARY_MAX_SECONDS, AUXILIARY_PUBLISH_GRACE_SECONDS

REPORT_TOOL = "prepare_travel_report"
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
    rf"(?:{_REPORT_VERB}.{{0,8}}{_REPORT_NOUN}"
    rf"|{_REPORT_NOUN}.{{0,8}}{_REPORT_VERB}"
    rf"|(?:帮我|给我|我要|我想要).{{0,10}}{_REPORT_NOUN})")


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


def _schema_rejection(exc, message):
    # 不回显 input/ctx，尤其不能把完整 notes、用户资料或原文写进错误信封。
    errors = exc.errors(include_input=False, include_context=False, include_url=False)
    violations = [{"path": [part if isinstance(part, int) else str(part)[:80]
                            for part in error["loc"][:8]],
                   "constraint": error["type"], "reason": error["msg"][:200]}
                  for error in errors[:5]]
    return HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR, message=message,
        details={"violations": violations, "more_violations": len(errors) > 5,
                 "next_step": "按字段路径修正；表达只解释统一活动，具体时刻写入活动字段。"})


def report_task_descriptor():
    goal = ReportGoal.model_json_schema()
    return ToolDescriptor(name=REPORT_TASK_TOOL, description=(
        "用户明确要求生成或更新攻略时，先读取当前工作稿、真实用户消息与需求快照；"
        "工作稿至少有一个行程日与活动后才能激活报告操作；没有活动时先按规划技能形成工作稿"
        "（报告任务内不能改稿），再激活本次报告。"
        "若当前任务投影已有 UI 预建操作（operation_id/goal.purpose），必须复用该 purpose，"
        "不得按自己的判断改换；只有没有预建操作时，才按用户原话声明意向稿 draft 或可执行安排 executable。"
        "声明不可偷换的核心要求；用户明确给出第 N 天返回或第 N 天某安排时，"
        "kind=return/date 的核心要求同时填 day_index=N（此前各天必须在外地/该安排前）；"
        "用户没有明确天数时留空，不得猜测。"
        "没有额外核心要求时必须显式传 core_requirements=[]，不能靠省略制造空目标。"
        "UI 已预建操作但目标尚未形成时，第一次调用会一次性形成并冻结目标；之后不能删改用户要求。"
        "有工作稿时必须传当前 expected_revision_id；空工作稿不能激活，也不能把报告任务当排程阶段。工作稿变更后显式传 supersedes_operation_id"
        " 与当前 expected_revision_id/expected_draft_version 重新绑定来源；已形成的目标可省略 core_requirements"
        "（服务端沿用冻结值），显式改写仍被拒绝；purpose 不能改。"
        "更新已保存报告时，结果里的 previous_report 是上一版被审阅的表达与引用，用于保留未变内容。"
        "不能用重绑定重置预算或审阅修正次数。"
        "身份、请求键、用户消息来源和执行租约由服务端绑定。此动作不保存正文；普通咨询不调用。"),
        input_schema={"type": "object", "$defs": goal.get("$defs", {}), "properties": {
            "expected_revision_id": {"type": ["string", "null"]},
            "supersedes_operation_id": {"type": "string"},
            "expected_draft_version": {"type": "integer", "minimum": 1},
            "purpose": goal["properties"]["purpose"],
            "core_requirements": goal["properties"]["core_requirements"],
        }, "required": ["expected_revision_id", "expected_draft_version", "purpose"], "additionalProperties": False},
        timeout_seconds=15, idempotent=True, task_activation=True, mutation_scope="report", finalization=True)


def report_descriptor():
    notes = ReportNotes.model_json_schema()
    return ToolDescriptor(name=REPORT_TOOL, description=(
        "将当前报告操作绑定的统一活动渲染并自动保存为新攻略版本，返回稳定查看入口。"
        "工作稿至少有一个行程日与活动后，先 begin_report_task，再按缺口研究；"
        "报告只渲染工作稿，不重新排行程；notes 只写解释/建议/完整渠道清单，不重写另一份时间表。"
        "所有日期时刻交通由工作稿事实渲染；引用活动和实际研究记录。"
        "core_evidence 每条写 claim（支持的结论）、proof、basis、activity_id、record_id、quote："
        "天气用 proof=record + basis=weather，非遗身份用 proof=record + basis=heritage_identity——"
        "这类结构化事实只给 record_id，**不要写 quote**，服务端会按记录窗口/身份字段核验并渲染值；"
        "proof=quote 只用于自由文本事实（知识性描述/演出场次/场馆开放/票价），quote 必须逐字"
        "来自 record_id 的真实返回且属于同一项目；模型摘要截断时用 "
        "read_thread_research(record_ids=['单条记录'], view=\"fields\") 一次取字段全文，不得改写、拼接或跨项目引用。"
        "proof=activity_fact 只证明工作稿的计划事实，basis 只能是 plan_date/plan_time/"
        "plan_schedule/plan_transport/plan_return；它不能证明“场馆已开放/演出已确认”这类外部现实。"
        "proof=baseline 用于本次版本变更，同时声明 change=removed|added|modified|moved|replaced；"
        "change=replaced 还要写 related_activity_id（替换后的活动）。被删除的活动不需要出现在当前"
        "工作稿；服务端按上一版基线核对，不要为通过校验编造活动或把删除改成休息。"
        "非遗活动的 insight 若包含项目知识，必须各有一条 proof=quote 的证据；没有原文时删除"
        "无依据细节或只把建议写在 tips。不要用外部网页证明上一版存在某活动，也不要用版本"
        "差异证明演出真实存在。"
        "requirement_bindings 说明每条核心要求由什么事实成立：安排/保留用 activity_ids "
        "指向当前活动；删除用 change=removed + baseline_activity_id=<上一版活动>（activity_ids 留空，"
        "被删除活动不需要出现在当前稿）；替换用 change=replaced + baseline_activity_id + "
        "related_activity_id；新增用 change=added + activity_ids=<新增活动>；修改/移动用 "
        "change=modified|moved + baseline_activity_id 且 activity_ids=[同一活动]。变更类绑定必须有一条"
        "同 core_index、同对象、同 change 的 proof=baseline 证据；不能用仍存在的其他活动代表删除。"
        "更新报告时，previous_report 是上一版被审阅的表达：未受本次改动影响的活动必须沿用其"
        "insight/tips 与 quote 证据——quote 逐字复制 previous_report 里同一 activity 的原文，"
        "不要用同一次查询里其他项目的原文顶替；确实要删除时在 retired 里写 "
        "activity_id/field/reason（本次真正删除的活动也可以这样声明）。"
        "审阅拒绝后按当前任务 repair_feedback 修正具体冲突，再提交；相同被拒绝表达不会重复审阅。"
        "失败保留旧报告，不用用户再点保存。"),
        input_schema={"type": "object", "$defs": notes.get("$defs", {}), "properties": {
            "operation_id": {"type": "string"}, "notes": {key: value for key, value in notes.items() if key != "$defs"},
        }, "required": ["operation_id", "notes"], "additionalProperties": False},
        timeout_seconds=AUXILIARY_MAX_SECONDS + AUXILIARY_PUBLISH_GRACE_SECONDS,
        idempotent=True, mutation_scope="report", finalization=True)


def _error(code, message, *, details=None):
    return HarnessRuntimeError.from_error(code=code, message=message, details=details)


def _trusted(resolver, actor, thread, run, context, cancelled):
    if not actor or not thread or not run or not callable(cancelled) or not context or not context.get("_run_execution_token"):
        raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR, message="缺少可信的报告执行上下文")
    if cancelled():
        raise HarnessRuntimeError.from_error(code=ErrorCode.RUN_CANCELLED, message="报告任务已取消")
    service = getattr(resolver().deps, "report_service", None)
    if service is None:
        raise HarnessRuntimeError.from_error(code=ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE, message="报告交付能力未装配", retryable=True)
    return service, context["_run_execution_token"]


def build_report_task_tool(resolver):
    async def begin(expected_revision_id, expected_draft_version, purpose, core_requirements=(), supersedes_operation_id=None, *,
                    actor_user_id=None, thread_id=None, run_id=None, execution_context=None, is_cancelled=None):
        service, token = _trusted(resolver, actor_user_id, thread_id, run_id, execution_context, is_cancelled)
        if not _report_intent_allowed(execution_context):
            raise _report_intent_required()
        try:
            return service.activate(actor=actor_user_id, thread_id=thread_id, run_id=run_id, execution_token=token,
                expected_revision_id=expected_revision_id, expected_requirements_version=expected_draft_version,
                purpose=purpose, core_requirements=unfreeze_json(core_requirements),
                request_key=execution_context.get("report_request_key"), supersedes_operation_id=supersedes_operation_id)
        except ValidationError as exc:
            raise _schema_rejection(exc, "报告目标契约不合法") from None
    return AsyncTool(report_task_descriptor(), begin)


#: 工作稿缺陷类错误的识别：以**结构化 details** 为准，不再匹配中文文案。
#: 旧实现靠 `str(error)` 子串（"返程未闭环"/"plan_fact_missing"…），文案一改
#: guard 就静默失效（契约审计 2026-11-03 P2；历史上已因文案变更多次修补）。
_DRAFT_ISSUE_STATUSES = frozenset({
    "plan_fact_missing", "plan_fact_mismatch",
    "return_unclosed", "return_ambiguous", "return_absent",
})

#: 报告阶段唯一可行的下一步：本阶段不能改稿，缺口只能交还用户。
_REPORT_STAGE_NEXT_STEP = (
    "报告阶段不能修改工作稿：如实标注该缺口并结束本次报告；"
    "需要补事实时，告知用户回到对话中修改工作稿后再重新生成。")


def _error_details(error) -> dict:
    """同时接受 HarnessRuntimeError（.error.details）与领域冲突（.details）。"""
    details = getattr(error, "details", None)
    if isinstance(details, Mapping):
        return dict(details)
    inner = getattr(error, "error", None)
    details = getattr(inner, "details", None)
    return dict(details) if isinstance(details, Mapping) else {}


def _is_draft_issue(error) -> bool:
    details = _error_details(error)
    if details.get("kind") == "report_draft_issue" or details.get("draft_issue") is True:
        return True
    if details.get("evidence_status") in _DRAFT_ISSUE_STATUSES:
        return True
    # 目标级返程门（verify_goal_against_plan）：任何返程状态不符都是工作稿事实问题，
    # 报告阶段改不了（known 但日期不符、not_required 等也在此列）。
    return details.get("field") == "activity_facts.return_day"


def _guard_draft_issue(error, *, service, operation_id,
                       actor, run_id, execution_token) -> None:
    """工作稿缺陷类失败在同一 Run 内出现 2 次即终止（P0-1：计数持久化到台账）。

    旧实现把计数写进 execution_context——生产内核每工具轮两次 dict 拷贝，
    计数随调用结束丢弃（对抗审核 2026-11-03 P0-1 可执行复现 guard_fired=False）。
    现走 operations.record_draft_issue 入操作台账 review_state，跨工具轮存活。
    记账失败时透传原错误（不因 DB 抖动终止报告）。
    """
    details = _error_details(error)
    if not _is_draft_issue(error):
        return
    operations = getattr(service, "operations", None)
    record = getattr(operations, "record_draft_issue", None)
    if not callable(record):
        return
    count = int(record(operation_id, actor=actor, run_id=run_id,
                       execution_token=execution_token))
    if count < 2:
        return
    message = str(error)
    raise HarnessRuntimeError.from_error(
        code=ErrorCode.REPORT_DRAFT_INVALID,
        message=("工作稿存在报告无法绕过的缺口（"
                 + message.split("：", 1)[-1][:200] +
                 "）。本次报告已终止：请修正工作稿中的日期/时刻/交通/返程等事实"
                 "后重新生成攻略。"),
        details={"kind": "report_draft_issue", "fatal": True,
                 "next_step": "修正工作稿中的对应事实后，重新点「生成攻略」。",
                 # 结构化缺口：文案变了也不影响识别；UI/诊断可直接定位。
                 "evidence_status": details.get("evidence_status"),
                 "return_status": details.get("return_status"),
                 "activity_id": details.get("activity_id"),
                 "ambiguous_days": (details.get("ambiguous_days") or [])[:8]})


def build_report_tool(resolver):
    async def prepare(operation_id, notes, *, actor_user_id=None, thread_id=None, run_id=None,
                      execution_context=None, is_cancelled=None):
        service, token = _trusted(resolver, actor_user_id, thread_id, run_id, execution_context, is_cancelled)
        if not _report_intent_allowed(execution_context):
            raise _report_intent_required()
        # 报告生成前用既有 geocoding 补核实计划地点；失败只留下未知，不阻断
        # 审阅/保存，也不让模型自报 city 字段成为归属依据。
        if getattr(service, "place_resolver", None) is not None:
            try:
                plan = service.source_plan(operation_id, actor=actor_user_id, thread_id=thread_id)
                await service.verify_places(plan, actor=actor_user_id,
                                            thread_id=thread_id, run_id=run_id)
            except Exception as exc:  # noqa: BLE001 — 地点核实失败不伪装成报告结论
                _LOG.warning("place verification skipped (%s)", type(exc).__name__)
        try:
            package = service.compose(operation_id=operation_id, actor=actor_user_id, thread_id=thread_id,
                run_id=run_id, execution_token=token, notes=unfreeze_json(notes), is_cancelled=is_cancelled)
        except ValidationError as exc:
            rejection = _schema_rejection(exc, "报告解释结构或引用不合法")
            _guard_draft_issue(rejection, service=service, operation_id=operation_id,
                               actor=actor_user_id, run_id=run_id,
                               execution_token=token)
            raise rejection from None
        except ReportContentConflict as exc:
            # 内容冲突本体（ValueError 子类）：真机 2026-11-02 第 3 次验证
            # 4 次 plan_fact_missing(absent) 全部经此路径冒出——之前的
            # except HarnessRuntimeError 根本接不到它，guard 是死代码。
            # 细节（evidence_status/activity_id/可用记录）必须透传：旧实现
            # 只抛 str(exc)，模型拿不到可执行的定位信息（契约审计 P1）。
            details = {**exc.details, "stage": "report"}
            if _is_draft_issue(exc):
                details["next_step"] = _REPORT_STAGE_NEXT_STEP
            _guard_draft_issue(exc, service=service, operation_id=operation_id,
                               actor=actor_user_id, run_id=run_id,
                               execution_token=token)
            raise _error(ErrorCode.VALIDATION_ERROR, str(exc),
                         details=details) from None
        except HarnessRuntimeError as exc:
            _guard_draft_issue(exc, service=service, operation_id=operation_id,
                               actor=actor_user_id, run_id=run_id,
                               execution_token=token)
            if _is_draft_issue(exc):
                # 报告阶段不能改稿：领域层通用的"先修工作稿"在这里不可执行。
                raise HarnessRuntimeError.from_error(
                    code=exc.error.code, message=exc.error.message,
                    retryable=exc.error.retryable,
                    run_id=exc.error.run_id,
                    correlation_id=exc.error.correlation_id,
                    details={**(exc.error.details or {}),
                             "next_step": _REPORT_STAGE_NEXT_STEP,
                             "stage": "report"}) from None
            raise
        # C71 §7：发布前一次有界独立审阅。网关由运行时注入（同一 Model、
        # 同一账本）；缺失时服务按"审阅不可用"封顶 assessment，不得 complete。
        gateway = execution_context.get("_bounded_review_gateway")
        outcome = None
        if gateway is not None and not package.get("saved"):
            outcome = await gateway.review(package["review_input"])
        return service.publish_prepared(package, review_outcome=outcome, actor=actor_user_id,
            thread_id=thread_id, run_id=run_id, execution_token=token, is_cancelled=is_cancelled)
    async def reconcile(operation_id, notes, *, actor_user_id=None, thread_id=None, run_id=None,
                        execution_context=None, is_cancelled=None):
        service, token = _trusted(resolver, actor_user_id, thread_id, run_id, execution_context, is_cancelled)
        result = service.reconcile_saved(operation_id=operation_id, actor=actor_user_id, thread_id=thread_id,
            run_id=run_id, execution_token=token, notes=unfreeze_json(notes), is_cancelled=is_cancelled)
        return ProvenToolOutcome(result) if result is not None else None
    return AsyncTool(report_descriptor(), prepare, reconcile=reconcile)
