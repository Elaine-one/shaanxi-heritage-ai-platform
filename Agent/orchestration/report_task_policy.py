"""Report business policy; the generic runtime never inspects report tool names."""
import json
import logging

from Agent.runtime.task_policy import TaskContract

_LOG = logging.getLogger(__name__)
from Agent.domain.plan_artifacts.report_operation import settlement_operation_outcome


def _retained(operation):
    """Old-report copy follows the persisted pointer, never a fixed claim."""
    if operation and operation.get("expected_latest_report_id"):
        return "工作稿已保留；上一份报告仍可查看。"
    return "工作稿已保留；本次尚未生成可下载的报告。"


#: 报告阶段允许暴露的工具（根治"报告里改稿/反复全量检索"）。
#: 保留工作稿/研究只读与少量补查能力；不含编辑、规划工具。
REPORT_STAGE_TOOLS = (
    "begin_report_task", "save_travel_report",
    "read_working_draft", "read_thread_research", "read_spill",
    "query_heritage", "lookup_travel_route", "lookup_travel_weather",
    "search_heritage_knowledge", "load_skill", "search_tools",
    "fetch_webpage", "read_execution_history", "ask_user",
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
                "begin_report_task 成功后直接使用返回的 operation_id 调用 save_travel_report，不要重复 begin 或改写已形成目标。"
                "不能以空目标直接发布。")
        else:
            pending_instruction = (
                "本次报告任务已激活但核心目标尚未形成：读取当前工作稿与真实用户消息/需求快照，"
                "先调用 begin_report_task 声明 purpose 与 core_requirements；形成后目标冻结。"
                "begin_report_task 成功后直接使用返回的 operation_id 调用 save_travel_report，不要重复 begin 或改写已形成目标。"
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
                    "随后以 begin_report_task 返回的最新 operation_id 调用 save_travel_report。"
                    "不能只在对话中宣称完成；无法落实时准确说明缺口。")
            else:
                summary = ("报告任务已激活，核心目标待整理；尚未保存。"
                           + _retained(operation))
        if operation and operation.get("expected_latest_report_id"):
            # 明确更新请求：报告阶段只能改解说；改行程事实必须先回规划链路。
            pending_instruction += (
                " 本次是对已保存报告的明确更新。报告阶段只能更新解说、结构和表达，"
                "不能修改工作稿里的价格、时间、地点、交通、活动或顺序。"
                "如果用户要求改这些行程事实：不要保存新版，先用一句话说明需要回到规划对话"
                "修改工作稿，等 revision 更新后再重新生成；不得在正文里声称已经改好。"
                "只有纯内容改写（不动行程事实）才直接保存新版；未变化的行程事实由服务端渲染，"
                "不要重写逐日时间表。")
        if operation and operation["status"] == "open" and operation.get("goal_state") == "formed":
            pending_instruction += (
                " 生成攻略时先用 read_working_draft 核对活动与时间；再用 "
                "read_thread_research(view=summary, limit=20) 取一次最近记录，"
                "不要用重叠 offset 翻页，只对明确缺口做一次 query_text 或单条 record_id 读取。"
                "把完整内容通过 save_travel_report(operation_id, title, content) 保存。"
                "只写用户明确给出的数量；不要推断车辆数、座位数、门票张数等未明确条件。"
                "content 用 Markdown，包含 `## 总览`、`### 第 1 天` 到 `### 第 N 天`、"
                "`## 住宿与预算`、`## 出发前清单`、`## 待核实`；逐日部分只写解说、看点、"
                "建议和取舍，具体时间/地点/交通由服务端渲染，不要另写时间表。"
                "资料没有明确覆盖的价格、开放时间、预约、场次等写“待核实”，不要编造。"
                "服务端发现冻结行程冲突时只做标记，正文要如实说明并请用户决定，"
                "不能自行改时间或把调整后的时间写成既定安排。")
            conflicts = (self.service.current_report_conflicts(operation)
                         if hasattr(self.service, "current_report_conflicts") else [])
            if conflicts:
                pending_instruction += (
                    " 服务端已检测到以下冻结行程冲突，必须在对应日解说里逐条写明："
                    "原安排时间、资料开放时段、调整后会与什么重叠、需要用户决定调整或取消。"
                    "不能忽略，也不能把调整后的时间写成已定安排："
                    + "；".join(f"第 {row['day']} 天「{row['activity_title']}」："
                                f"{row['message']}" for row in conflicts[:5]))
        digest = self._research_digest(thread_id, actor_user_id)
        if digest:
            pending_instruction += " " + digest
        return TaskContract(key="report",
            # 融合版实测：单次生成约 5–12 步；保留余量覆盖补查与一次结构修正。
            token_budget=600000, model_steps=35, tool_rounds=30,
            allowed_tools=REPORT_STAGE_TOOLS,
            wall_seconds=900,
            reserve_tokens=64000, reserve_steps=3, reserve_seconds=90, output_tokens=8192,
            pending_instruction=pending_instruction,
            status=status, summary=summary, operation_id=operation["operation_id"] if operation else None,
            input_state={**{key: operation[key] for key in (
                "operation_id", "goal_state", "goal", "source_revision_id", "requirements_version")}}
                if operation else None)

    def settle(self, *, run_id, actor_user_id, execution_token, status, error_code=None):
        if status in {"waiting_for_user", "running", "queued"}:
            return
        operation = self.service.operations.latest_for_run(run_id, actor_user_id)
        if not operation or operation["status"] != "open":
            return
        # Validate the closed settlement mapping before writing the execution
        # fence: an invalid status must not mutate the operation's token.
        final, reason = settlement_operation_outcome(status, error_code)
        self.service.operations.bind_attempt(operation["operation_id"], actor=actor_user_id,
            run_id=run_id, execution_token=execution_token, allow_terminal=True)
        self.service.operations.finish(operation["operation_id"], actor=actor_user_id, run_id=run_id,
            execution_token=execution_token, status=final, reason_code=reason)
