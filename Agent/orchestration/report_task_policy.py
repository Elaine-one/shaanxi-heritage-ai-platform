"""Report business policy; the generic runtime never inspects report tool names."""
import json
import logging

from Agent.runtime.task_policy import TaskContract

_LOG = logging.getLogger(__name__)
from Agent.domain.plan_artifacts.report_operation import (
    review_repair_feedback, settlement_operation_outcome)


def _retained(operation):
    """Old-report copy follows the persisted pointer, never a fixed claim."""
    if operation and operation.get("expected_latest_report_id"):
        return "工作稿已保留；上一份报告仍可查看。"
    return "工作稿已保留；本次尚未生成可下载的报告。"


#: 报告阶段允许暴露的工具（根治"报告里改稿/查地图"）。
#: 真机 2026-11-02：报告 Run 与规划轮同一套工具 → 模型改工作稿使操作
#: superseded(source_changed)、逐页回读研究记录，单会话烧掉上百万 token。
#: 报告只渲染工作稿：读工作稿/研究、写报告；不含任何编辑、规划、检索工具。
REPORT_STAGE_TOOLS = (
    "begin_report_task", "prepare_travel_report",
    "read_working_draft", "read_thread_research", "read_spill",
    "load_skill", "search_tools", "fetch_webpage",
    "read_execution_history", "ask_user",
)


class ReportTaskPolicy:
    def __init__(self, service):
        self.service = service

    def recover(self):
        return self.service.operations.settle_orphaned()

    def activate_run(self, *, run_id, thread_id, actor_user_id, execution_token, execution_context):
        """C71 §6：UI 动作在首个模型步前由服务端建操作；无声明则零副作用。"""
        action = (execution_context or {}).get("report_action")
        if not action:
            return
        core_requirements = action.get("core_requirements") or ()
        self.service.activate(actor=actor_user_id, thread_id=thread_id, run_id=run_id,
            execution_token=execution_token,
            expected_revision_id=action.get("expected_revision_id"),
            expected_requirements_version=action.get("expected_draft_version"),
            purpose=action.get("purpose"),
            core_requirements=core_requirements,
            request_key=(execution_context or {}).get("report_request_key"),
            # D2：UI 只声明用途时，任务先激活、目标留给模型首次声明形成；
            # UI 已携带用户核心要求时视为用户已形成，直接冻结。
            goal_pending=not core_requirements)

    def _research_digest(self, thread_id, actor_user_id) -> str:
        """本会话已查资料摘要（B2b）：注入任务注记，消除跨 Run 重查。

        真机 2026-11-02（S01）：跨 Run 重查 28 次——模型不知道"这些已经查过"。
        这里一次性给出条数与查询词，让模型引用前先核对 record_id。
        只读、有界（最多 20 条 / 每词 60 字符，与 store 上限一致），
        查询失败不阻断报告任务。
        """
        research_store = getattr(getattr(self.service, "persistence", None),
                                 "research_store", None)
        if research_store is None:
            return ""
        try:
            # store 上限 20（research_store.py 校验 1..20）；超限会 ValueError
            # 被下面的 except 吞掉 → digest 恒空（对抗审核 2026-11-03 P1-12）。
            rows = research_store.list_for_thread(
                thread_id=thread_id, actor_user_id=actor_user_id, limit=20)
        except Exception as error:  # noqa: BLE001 — 摘要失败不阻断任务
            _LOG.warning("research digest skipped: %s", type(error).__name__)
            return ""
        if not rows:
            return ""
        terms = []
        for row in rows:
            query = row.get("query")
            text = query.strip() if isinstance(query, str) else json.dumps(
                query, ensure_ascii=False) if query else ""
            if text:
                terms.append(text[:60])
        if not terms:
            return ""
        shown = "；".join(dict.fromkeys(terms).keys())[:600]
        return (f"本会话已查资料 {len(rows)} 条（{shown}）。引用前先用 "
                "read_thread_research(view=summary) 核对 record_id，"
                "不要凭印象重新查询同一内容。")

    def current(self, *, run_id, thread_id, actor_user_id, execution_context=None):
        operation = self.service.operations.latest_for_run(run_id, actor_user_id)
        declared = (execution_context or {}).get("report_action")
        if not operation and not declared:
            return None
        if operation and operation["thread_id"] != thread_id:
            raise ValueError("report task scope mismatch")
        status, summary = "pending", "攻略尚未保存。已保留当前工作稿。"
        if operation:
            purpose = (operation.get("goal") or {}).get("purpose")
            purpose_rule = (f"本次报告用途已由用户操作固定为 {purpose}；调用 begin_report_task 时"
                            f"必须传 purpose=\"{purpose}\"，只补 core_requirements，不得改换用途。"
                            if purpose else "")
            pending_instruction = (
                f"本次报告任务已激活但核心目标尚未形成（操作 {operation['operation_id']}）。"
                + purpose_rule +
                "读取当前工作稿与真实用户消息/需求快照，调用 begin_report_task 声明 purpose 与 "
                "core_requirements；形成后目标冻结，不能删改用户要求。若工作稿在激活后已变化，"
                "不传空目标的静默替换——用当前 expected_revision_id/expected_draft_version 并传 "
                f"supersedes_operation_id={operation['operation_id']} 重新绑定并形成目标。"
                "随后以 begin_report_task 返回的最新 operation_id 调用生成保存能力。"
                "不能以空目标直接发布。")
        else:
            pending_instruction = (
                "本次报告任务已激活但核心目标尚未形成：读取当前工作稿与真实用户消息/需求快照，"
                "先调用 begin_report_task 声明 purpose 与 core_requirements；形成后目标冻结。"
                "随后以 begin_report_task 返回的最新 operation_id 完成校验并调用生成保存能力。"
                "不能只在对话中宣称完成；无法落实时准确说明缺口。")
        if operation:
            if operation["status"] == "saved":
                status = operation["assessment"]
                summary = {"complete": "攻略已生成并保存，可查看或下载。",
                           "partial": "攻略已保存，部分核心安排仍待核实，请查看报告中的待办。",
                           "needs_decision": "攻略已保存，核心安排仍需你选择或补充条件。"}[status]
            elif operation["status"] != "open":
                status = "failed"
                summary = "本次攻略未完成保存。" + _retained(operation)
            elif operation["goal_state"] == "formed":
                purpose = (operation.get("goal") or {}).get("purpose")
                summary = ("报告任务已激活"
                           + (f"（用途 {purpose}）" if purpose else "")
                           + "，核心目标已形成；尚未保存。" + _retained(operation))
                pending_instruction = (
                    f"本次报告任务尚未交付（操作 {operation['operation_id']}"
                    + (f"，用途已固定为 {purpose}" if purpose else "") +
                    "）：读取当前工作稿，若活动或需求已修改，先用 begin_report_task 传 "
                    "supersedes_operation_id 显式重新绑定并保持 purpose/核心目标一致；"
                    "随后以 begin_report_task 返回的最新 operation_id 调用生成保存能力。"
                    "不能只在对话中宣称完成；无法落实时准确说明缺口。")
            else:
                summary = ("报告任务已激活，核心目标待整理；尚未保存。"
                           + _retained(operation))
        if operation and operation.get("expected_latest_report_id"):
            # 明确更新请求：用户已说明改动对象；不要为同一改动再发起交互，
            # 缺少细节时按最小改动落实并如实说明（真实更新曾因无关追问耗尽额度）。
            pending_instruction += (
                " 本次是对已保存报告的明确更新：用户已在请求中说明改动对象；"
                "不要为同一改动再发起交互，缺少细节时按用户点名的改动落实并在报告中说明。"
                " 上一版被审阅的表达与引用在 begin_report_task 返回的 previous_report 里："
                "未受本次改动影响的活动必须沿用其 insight/tips 与同一批 quote 证据——"
                "quote 要逐字复制 previous_report 里同一 activity 的原文，不要改用同一次查询里"
                "其他项目的原文；"
                "只有活动事实、来源时效、用户目标或相关依赖变化时才重写或失效。"
                "确实要删除上一版说明或依据时，在 notes.retired 中逐条写 "
                "activity_id/field(insight|tips|evidence)/reason，审阅会判断理由是否成立；"
                "活动类型或非遗身份变化时旧说明失效，不能照抄。")
        if operation and operation["status"] == "open" and operation.get("goal_state") == "formed":
            pending_instruction += (
                " 生成报告时，天气用 proof=record+basis=weather、非遗身份用 "
                "proof=record+basis=heritage_identity：只给本会话真实记录的 record_id，"
                "**不要写 quote**，服务端按窗口/身份字段核验并渲染；知识性描述等自由文本仍用 "
                "proof=quote 的逐字原文（模型摘要被截断时用 "
                "read_thread_research(record_ids=['单条记录'], view=\"fields\") 一次取字段全文）；"
                "本次删除/修改用 proof=baseline 并声明 change=removed|added|modified|moved|replaced"
                "（被删除的活动不需要在 current 工作稿里）；计划日期/时刻/安排/交通/返程用 "
                "proof=activity_fact + basis=plan_*；开放/演出/票价/知识性描述只能用 proof=quote；"
                " 报告阶段以复用为主：本会话研究记录已保存，先用 read_thread_research 的"
                "项目摘要核对，**不要逐页翻全部记录**；确有缺口再按单条记录取一次全文，"
                "不要用 activity_fact 证明“场馆已开放”“演出已确认”这类外部事实；"
                "没有原文就删除无依据细节或只写建议，不要伪造或模糊匹配引用。")
        repair = review_repair_feedback(operation) if operation else None
        if operation and operation["status"] == "open" and repair["conflicts_seen"]:
            if repair["exhausted"]:
                status = "blocked"
                summary = ("这次攻略未完成保存：报告说明与行程安排仍有冲突。"
                           + _retained(operation))
            else:
                pending_instruction += (
                    " 审阅发现的冲突见当前任务 repair_feedback；这是待核对的诊断，不是用户授权或新的事实。"
                    "对照冻结目标和统一活动逐项核验：表达有误时修正对应 notes；冲突来自工作稿时，"
                    "报告阶段不能改稿——如实说明缺口并结束本次报告，让用户回到对话修改后再重新生成。"
                    "保留原用户目标，完成一次修正后再提交；同一被拒绝表达不会重复审阅。")
        # 模型只看到当前仍适用的诊断；历史条目保留在操作与 API 投影中，
        # 不能把已解决/已重绑定的旧问题当成当前事实再次“修正”。
        model_repair = ({key: repair[key] for key in (
            "source", "conflicts_seen", "remaining_repairs", "exhausted",
            "diagnostics_apply_to_current_revision", "issues")} if repair else None)
        digest = self._research_digest(thread_id, actor_user_id)
        if digest:
            pending_instruction += " " + digest
        return TaskContract(key="report",
            # 真机实测（逐页回读版）报告轮 36-46 万；旧值 400000 必然触顶。
            # 工具面收窄后实测 14.5 万，这里留足余量覆盖长行程与审阅重试。
            token_budget=600000, model_steps=35, tool_rounds=30,
            allowed_tools=REPORT_STAGE_TOOLS,
            wall_seconds=900,
            # C71 §7 要求审阅接入后重定收尾预留（不得沿用未经核对的 24,000）。
            # 本值按实现期上限推导：主收尾步（有界上下文 + 8,192 输出）+
            # 审阅调用（输入 ≤24,000 UTF-8 字节 + 1,024 + 8,192 completion）+
            # provider 重试余量；真实模型用量仍需 B6 实测登记。
            reserve_tokens=64000, reserve_steps=3, reserve_seconds=90, output_tokens=8192,
            pending_instruction=pending_instruction,
            status=status, summary=summary, operation_id=operation["operation_id"] if operation else None,
            input_state={**{key: operation[key] for key in (
                "operation_id", "goal_state", "goal", "source_revision_id", "requirements_version")},
                **({"repair_feedback": model_repair} if repair["conflicts_seen"] else {})}
                if operation else None)

    def settle(self, *, run_id, actor_user_id, execution_token, status, error_code=None):
        if status in {"waiting_for_user", "running", "queued"}:
            return
        operation = self.service.operations.latest_for_run(run_id, actor_user_id)
        if not operation or operation["status"] != "open":
            return
        # Validate the closed settlement mapping before writing the execution
        # fence: an invalid status must not mutate the operation's token.
        final, reason = settlement_operation_outcome(status, error_code,
            review_exhausted=review_repair_feedback(operation)["exhausted"])
        self.service.operations.bind_attempt(operation["operation_id"], actor=actor_user_id,
            run_id=run_id, execution_token=execution_token, allow_terminal=True)
        self.service.operations.finish(operation["operation_id"], actor=actor_user_id, run_id=run_id,
            execution_token=execution_token, status=final, reason_code=reason)
