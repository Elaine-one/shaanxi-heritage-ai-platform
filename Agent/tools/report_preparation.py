"""Activate a report operation and save the model-written guide inside the Run."""
import logging
from typing import Mapping

from Agent.core.contracts import ErrorCode, ToolDescriptor
from Agent.core.contracts.immutable import unfreeze_json
from Agent.domain.plan_artifacts.report_operation import ReportGoal
from Agent.core.contracts import HarnessRuntimeError
from Agent.runtime.tooling.tools import AsyncTool, ProvenToolOutcome

_LOG = logging.getLogger(__name__)

REPORT_TASK_TOOL = "begin_report_task"
REPORT_SAVE_TOOL = "save_travel_report"

#: 参数缺省哨兵：区分"模型没传"与"显式传 null"。
_UNSET = object()


def report_task_descriptor():
    goal = ReportGoal.model_json_schema()
    return ToolDescriptor(name=REPORT_TASK_TOOL, description=(
        "用户明确要求生成或更新攻略时，先读取当前工作稿与需求快照，再声明本次报告目标。"
        "只改标题或局部文案时传 edit_sections 列出要改的范围（如 title、overview、day:2），"
        "系统沿用上一版其余章节及核心要求，局部编辑无需重填 core_requirements。首次生成、行程已变或用户要求全文重写时省略。"
        "工作稿至少有一个行程日与活动才能激活；空工作稿先按规划技能形成，报告任务内不能改稿。"
        "若已有 UI 预建操作（任务注记给出 operation_id/goal.purpose），必须沿用其 purpose；"
        "否则按用户原话声明 purpose=draft（意向建议）或 executable（要落实核心安排）。"
        "core_requirements 只写用户明确的行程目标（如第 N 天返回/某安排，kind=return/date 时填 day_index），"
        "statement 用真实用户消息/需求快照中的原话，不要把文风/格式写进去。"
        "非局部编辑且 purpose=executable 时 core_requirements 不可为空：从用户已明确的目标中至少填一条"
        "（如出行日期/天数 kind=date、必看非遗或体验 kind=include_heritage、指定到访 kind=visit、"
        "返程 kind=return、其他明确安排 kind=other）；只有 purpose=draft 且没有额外核心要求时才传 []。"
        "若服务端提示核心目标缺失，按回执 next_step 补全后重试，不要反复原样提交空列表。"
        "style 仅在用户明确说“旅行杂志风/杂志感”时传 travel-magazine。"
        "版本参数可省略（服务端按本 Run 最近读取/保存的版本对齐）；显式传入时做 CAS 校验。"
        "工作稿来源变化后用 supersedes_operation_id + 当前版本重新绑定，purpose 与核心目标保持不变。"
        "成功回执含 run_facts（本轮用户请求原文、已保存的修改、来源版本）："
        "保存前逐项对照用户请求与已保存修改，未落实的要求先结束本任务回规划处理，或如实说明未完成；"
        "不得把一次无关编辑当成用户全部要求已完成。"
        "成功后直接使用返回的 operation_id 调用 save_travel_report，不要重复 begin 或改写已形成目标；此动作不保存正文。"),
        input_schema={"type": "object", "$defs": goal.get("$defs", {}), "properties": {
            "expected_revision_id": {"type": ["string", "null"],
                "description": "可选；省略时按本 Run 最近读取/保存的 working_revision_id 对齐。"},
            "supersedes_operation_id": {"type": "string"},
            "expected_draft_version": {"type": "integer", "minimum": 1,
                "description": "可选；省略时按本 Run 最近读取/保存的需求版本对齐。"},
            "purpose": goal["properties"]["purpose"],
            "core_requirements": goal["properties"]["core_requirements"],
            "style": goal["properties"]["style"],
            "edit_sections": {"type": "array", "minItems": 1, "maxItems": 12,
                "items": {"type": "string"},
                "description": "仅局部修改。可选 title、overview、day:N、lodging、budget、practical、checklist、uncertain。"},
        }, "required": ["purpose"],
            "additionalProperties": False},
        timeout_seconds=15, idempotent=True, task_activation=True,
        mutation_scope="report", finalization=True)


def simplified_report_descriptor():
    return ToolDescriptor(name=REPORT_SAVE_TOOL, description=(
        "保存本次攻略。先调用 begin_report_task 形成目标，再读取当前工作稿和本会话研究记录；"
        "资料足够时可直接保存，不强制额外工具调用。灵活活动不得自行补写未经安排的时间，出发衔接待核实时须保留不确定性。"
        "若 begin 指定 edit_sections，禁止传 content；仅指定 title 才传新标题，其余指定章节用 edits。"
        "每项含 section 和 text，追加一段省略 find，替换则传可唯一定位的 find 原文，勿复述未修改段落。"
        "没有指定局部修改时必须传 title 和 content。content 为完整 Markdown 攻略，包含 `## 总览`、`### 第 1 天` 到 `### 第 N 天`、"
        "`## 住宿`、`## 预算`、`## 出发前清单`、`## 出发前确认`。"
        "逐日的具体时间、地点、交通与开放时间由服务端按工作稿渲染；正文只写解说、看点、建议与取舍，"
        "不另写逐日时间表，不新增/删除/调换活动或改写时间。"
        "只使用工作稿和本会话研究记录中的事实；资料没有覆盖的价格、开放、预约、场次等写“待核实”，不编造店名或数字。"
        "不写项目简介、历史和名录资料。仅为影响出行的缺口用 internet_search/fetch_webpage "
        "查场馆或主办方公告，注明来源与查询日期。项目存在不能证明当天有演出或可预约。"
        "铁路车次与时长以 12306/官方为准，不得把综合公交估算写成高铁车程或硬编码最快时长；"
        "结构化班次时刻由服务端按工作稿班次证据渲染（参考班次/目标日期班次分级；"
        "confirmed 需服务端可核验的用户确认依据，模型不得把参考班次写成已确认班次），"
        "正文引用车次与时刻必须与其一致，不得把参考日期班次写成出行日已确认班次或另写一套冲突时刻；"
        "路线统计只表述已测量路段，不把部分里程/耗时写成全程合计。"
        "预算要区分用户预算口径与已可估算的支出，给出先订什么、预留多少与价格缺口，"
        "不要写成已核算的“全程总预算”。"
        "正文面向出行者，避免平台机制解释和重复免责声明；"
        "title 只写行程主题（目的地/天数/核心体验），不要附带“意向预览/最终攻略/已保存”等状态后缀。"
        "报告阶段不能修改工作稿；用户要求改行程时说明需回到规划对话修改，不保存新版。"
        "返回 saved=true 才表示已保存；assessment=complete 表示按本次 purpose 的核心要求完整交付"
        "（draft 是完整意向预览，executable 且 complete 才是可直接执行的最终攻略）；"
        "partial/needs_decision 为待补齐/待确认预览，不能称为已完成或最终可执行。"
        "面向用户只说已保存/已生成新版攻略或 assessment_label，不复述 report_version、"
        "版本序号、artifact/operation ID 等内部字段。"),
        input_schema={"type": "object", "properties": {
            "operation_id": {"type": "string"},
            "title": {"type": "string", "minLength": 1, "maxLength": 120},
            "content": {"type": "string", "minLength": 1, "maxLength": 60000},
            "edits": {"type": "array", "minItems": 1, "maxItems": 24, "items": {
                "type": "object", "properties": {
                    "section": {"type": "string", "minLength": 1},
                    "find": {"type": "string", "minLength": 1, "maxLength": 4000},
                    "text": {"type": "string", "maxLength": 6000}},
                "required": ["section", "text"], "additionalProperties": False}},
        }, "required": ["operation_id"], "additionalProperties": False},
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


def _run_facts(execution_context, source_revision_id, requirements_version) -> dict:
    """begin 回执附带的轻量事实（纯回执派生，帮助模型自查复合请求）。

    用户本轮请求原文 + 本 Run 已保存的修改 + 报告来源版本。模型据此对照
    "用户要求 vs 已落实"，不构成任何判定或义务。未消解的编辑失败不在这里：
    activate 的更硬门槛（ensure_no_unresolved_edits）会先拒绝，回执不会生成。
    """
    context = execution_context or {}
    receipts = context.get("_working_receipts")
    receipts = receipts if isinstance(receipts, Mapping) else {}
    write = receipts.get("write") if isinstance(receipts.get("write"), Mapping) else {}
    saved = (str(write.get("saved_statement") or "").strip()
             or "本 Run 尚无成功保存的工作稿修改")
    user_request = str(context.get("_original_user_input")
                       or context.get("_user_input") or "")[:300]
    return {"user_request": user_request, "saved_this_run": saved,
            "source_revision_id": source_revision_id,
            "requirements_version": requirements_version}


def build_report_task_tool(resolver):
    async def begin(expected_revision_id=_UNSET, expected_draft_version=_UNSET,
                    purpose=None, core_requirements=(), supersedes_operation_id=None, style=None, edit_sections=None, *,
                    actor_user_id=None, thread_id=None, run_id=None, execution_context=None, is_cancelled=None):
        service, token = _trusted(resolver, actor_user_id, thread_id, run_id, execution_context, is_cancelled)
        if purpose is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="缺少报告用途 purpose")
        # 版本对齐：省略 expected_* 时使用本 Run 最近读取/保存的工作稿快照。
        receipts = (execution_context or {}).get("_working_receipts")
        basis = None
        if isinstance(receipts, Mapping):
            candidate = receipts.get("basis")
            if isinstance(candidate, Mapping):
                basis = candidate
            else:
                for key in ("read", "write"):
                    candidate = receipts.get(key)
                    if isinstance(candidate, Mapping):
                        basis = candidate
                        break
        if (basis is None and (expected_revision_id is _UNSET
                               or expected_draft_version is _UNSET)):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="尚未在本 Run 读取或保存工作稿；先调用 read_working_draft 获取当前版本，"
                        "或显式传入 expected_revision_id 与 expected_draft_version。",
                details={"kind": "report_source_version_required",
                         "next_step": "先调用 read_working_draft 获取当前版本后重试；"
                                      "省略版本参数时服务端按本 Run 最近读取/保存的版本对齐。"})
        if expected_revision_id is _UNSET:
            expected_revision_id = basis.get("revision_id")
        if expected_draft_version is _UNSET:
            expected_draft_version = basis.get("requirements_version")
        try:
            receipt = service.activate(actor=actor_user_id, thread_id=thread_id, run_id=run_id, execution_token=token,
                expected_revision_id=expected_revision_id, expected_requirements_version=expected_draft_version,
                purpose=purpose, core_requirements=unfreeze_json(core_requirements),
                request_key=execution_context.get("report_request_key"), supersedes_operation_id=supersedes_operation_id,
                style=style, edit_sections=unfreeze_json(edit_sections),
                working_receipts=execution_context.get("_working_receipts"))
        except ValueError as exc:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="报告目标契约不合法",
                details={"reason": type(exc).__name__}) from None
        if isinstance(receipt, dict):
            # 复合请求轻量核对事实：模型对照"用户请求 vs 已保存修改"自查，
            # 服务端不做语义判定，也不阻断。
            receipt = {**receipt, "run_facts": _run_facts(
                execution_context, expected_revision_id, expected_draft_version)}
        return receipt
    return AsyncTool(report_task_descriptor(), begin)


def build_simplified_report_tool(resolver):
    """全文与局部更新使用同一个事实渲染与原子发布入口。"""
    async def save(operation_id, title=None, content=None, edits=None, *, actor_user_id=None, thread_id=None,
                   run_id=None, execution_context=None, is_cancelled=None):
        service, token = _trusted(resolver, actor_user_id, thread_id, run_id,
                                  execution_context, is_cancelled)
        result = service.save_simplified(
            operation_id=operation_id, actor=actor_user_id, thread_id=thread_id,
            run_id=run_id, execution_token=token, title=title, content=content,
            edits=unfreeze_json(edits),
            is_cancelled=is_cancelled,
            working_receipts=(execution_context or {}).get("_working_receipts"),
            # 归档键用户名段（请求时快照，缺省时归档退化为仅用户ID）。
            actor_display_name=(execution_context or {}).get("_actor_display_name"))
        if isinstance(result, dict):
            # 模型工具回执不需要内部版本/诊断字段，避免把 report_version 等
            # 内部编号写进面向用户的回复；API/SSE 投影仍由服务层保留。
            result = {key: value for key, value in result.items()
                      if key not in {"report_version", "template_version", "generator",
                                     "fact_provenance", "trip_facts"}}
        return result

    async def reconcile(operation_id, title=None, content=None, edits=None, *, actor_user_id=None, thread_id=None,
                        run_id=None, execution_context=None, is_cancelled=None):
        result = await save(operation_id, title, content, edits,
                            actor_user_id=actor_user_id, thread_id=thread_id,
                            run_id=run_id, execution_context=execution_context,
                            is_cancelled=is_cancelled)
        return ProvenToolOutcome(result) if result is not None else None

    return AsyncTool(simplified_report_descriptor(), save, reconcile=reconcile)
