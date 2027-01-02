# -*- coding: utf-8 -*-
"""每步注记文本组装。

只消费结构化事实（工作回执、预算、deadline、交付缺口、任务声明文案）
并拼装模型注记；不读领域字段、不判断领域规则，也不修改输入状态。
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from Agent.core.contracts import utc_now
from Agent.core.contracts.tool_names import UPDATE_DRAFT_TOOL

from ..support import active_unresolved_edit_failures, _planning_stop_clause
from Agent.runtime.execution.task_policy import SAVED_TASK_STATUSES


def _delivery_gaps(delivery) -> list[Mapping]:
    if not isinstance(delivery, Mapping):
        return []
    rows = delivery.get("arrangement_gaps")
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, Mapping)]


def _delivery_gaps_text(gaps: list[Mapping]) -> str:
    first = gaps[0]
    missing = "、".join(
        {"place": "具体地点", "start_time": "建议时间"}.get(str(field), str(field))
        for field in (first.get("missing") or ()))
    # 具体补法由工作稿回执提供。这里仅提示已有缺口，避免建议修改无关字段。
    fields = {str(field) for gap in gaps for field in (gap.get("missing") or ())}
    target = "具体地点或时间说明"
    if fields == {"place"}:
        target = "具体地点"
    elif fields == {"start_time"}:
        target = "建议时间"
    return (f"当前工作稿仍有 {len(gaps)} 项核心安排缺{target}"
            f"（如第 {first.get('day')} 天「{first.get('title')}」缺{missing}）；"
            "按回执核对可补齐的字段，不要仅保存粗糙框架就收尾")


def _execution_facts_note(state, deadline, *, now=None, remaining_tokens=None,
                          last_prompt_tokens=None) -> str | None:
    """规划轮的执行事实注记（纯服务端回执派生，每步至多一条）。

    让模型不必回读自身执行记录就知道：当前工作成果与版本、本轮写入状态
    与未消解的修改失败、剩余墙钟。不含模型声明，不构成任何交付义务。
    ``now`` 仅用于确定性测试，生产调用保持默认。
    """
    if not state.get("planning_active"):
        return None
    receipts = state.get("working_receipts")
    if not isinstance(receipts, Mapping) or not receipts:
        if remaining_tokens is None:
            return None
        receipts = {}
    rows = []
    write = receipts.get("write")
    write = write if isinstance(write, Mapping) else None
    if write is not None and write.get("revision_id"):
        saved = f"已保存工作稿 rev={str(write['revision_id'])[:8]}"
        version = write.get("requirements_version")
        if isinstance(receipts.get("requirements_review"), Mapping):
            # 旧检查点可能用后续需求版本覆盖保存版本。待核对时仅陈述可证的保存事实。
            rows.append(saved)
        else:
            statement = str(write.get("saved_statement") or "").strip()
            rows.append(saved + (f" 需求v{version}" if version is not None else "")
                        + (f"：{statement[:120]}" if statement else ""))
    elif not receipts:
        rows.append("本轮尚未取得行程读写回执。若需交付行程，可先保存已有把握的安排，未确认项随稿保留")
    else:
        rows.append("本轮尚无成功保存的工作稿修改")
        if not state.get("planning_has_revision"):
            # 进度认知（仅陈述事实与建议，不固定步骤/强制保存）：避免把
            # 全部细节研究完才首次落稿；缺口可先保留待核实。
            rows.append("尚未保存任何工作稿：如已有可用的行程框架或核心安排，"
                        "先用编辑工具保存（缺口可留待补充），再继续查证完善")
    unresolved = active_unresolved_edit_failures(receipts)
    if unresolved:
        last = unresolved[-1]
        rows.append(f"未消解的修改失败 {len(unresolved)} 项"
                    f"（最近：{str(last.get('error') or '')[:120]}）"
                    "——按失败回执修正后重试或如实说明；生成攻略前必须先解决")
    delivery = receipts.get("delivery")
    gaps = _delivery_gaps(delivery)
    if gaps and receipts.get("gaps_unchanged"):
        rows.append("原稿已有未确认项，仍不代表完整攻略。按本轮委托说明实际变化")
    elif gaps:
        rows.append(_delivery_gaps_text(gaps))
    review = receipts.get("requirements_review")
    if isinstance(review, Mapping):
        fields = "、".join(str(field) for field in (review.get("review_fields") or ()))
        rows.append("条件更新后行程待按最新条件核对"
                    + (f"（{fields}）" if fields else "")
                    + "：先读取当前工作稿，按回执完成核对或局部调整并保存，再生成攻略")
    try:
        remaining = max(0, int((deadline - (now or utc_now())).total_seconds()))
    except (TypeError, ValueError):
        remaining = None
    if remaining is not None:
        rows.append(f"本轮剩余约 {remaining}s：不足时优先保存已有把握的内容并简短收尾")
    if remaining_tokens is not None:
        rows.append(f"本段还可用 {max(0, remaining_tokens)} tokens（含后续每步输入与输出）")
        if last_prompt_tokens:
            rows.append(f"上步输入 {last_prompt_tokens} tokens，留足写入与交付所需额度")
    return "〔执行事实〕" + "；".join(rows)


def _planning_gaps_nudge_text(state) -> str | None:
    """仅复核本轮已保存的工作稿。读取旧稿的缺口不应拦截当前答复。"""
    if not state.get("planning_active") or not state.get("planning_has_revision"):
        return None
    receipts = state.get("working_receipts")
    write = receipts.get("write") if isinstance(receipts, Mapping) else None
    if not isinstance(write, Mapping) or not write.get("revision_id"):
        return None
    delivery = receipts.get("delivery")
    if not isinstance(delivery, Mapping):
        return None
    if delivery.get("revision_id") and delivery["revision_id"] != write["revision_id"]:
        return None
    gaps = _delivery_gaps(delivery)
    if not gaps or receipts.get("gaps_unchanged"):
        return None
    return ("收尾前核对：" + _delivery_gaps_text(gaps) + "。"
            "若还有可补齐或可核实的信息，请继续调用工具改进；"
            "只有证据确实不足或需要用户决定时才结束，并在回复中如实说明未确认项，"
            "不要把框架说成完整或最终攻略。")


def _planning_review_nudge_text(state) -> str | None:
    """需求条件更新后，行程尚未按最新条件核对时的单次收尾前提醒。"""
    if not state.get("planning_active"):
        return None
    receipts = state.get("working_receipts")
    review = receipts.get("requirements_review") if isinstance(receipts, Mapping) else None
    if not isinstance(review, Mapping) or review.get("nudged"):
        return None
    fields = "、".join(str(field) for field in (review.get("review_fields") or ()))
    next_step = str(review.get("next_step") or "").strip()
    return ("收尾前核对：最新条件需要核对当前行程"
            + (f"（{fields}）" if fields else "")
            + "，当前行程还没有按最新条件核对。"
            + (next_step or ("请读取当前工作稿，按条件核对；无需修改时调用 "
                             + UPDATE_DRAFT_TOOL
                             + "(confirm_itinerary=true, fields={}) 确认现有行程，"
                             "需要修改时局部调整并保存，再提示用户生成攻略；"
                             "不要直接生成报告或声称行程已核对。")))


def _wall_clock_gate_note(task, state: Mapping[str, Any]) -> str:
    if task is not None:
        if task.status in SAVED_TASK_STATUSES:
            summary = str(task.summary or "").strip()
            return ((summary + " ") if summary else "") + (
                "本轮处理到时间上限；已保存的成果不受影响，如需补充或修改可继续说明。")
        # 任务声明的墙钟收尾文案（TaskContract.wall_clock_note）优先；空 =
        # 任务无关通用口径（领域任务应声明自己的文案，不靠内核措辞）。
        declared = str(getattr(task, "wall_clock_note", "") or "").strip()
        if declared:
            return declared
        return ("这次任务处理到时间上限前剩余时间不足，已停止继续调用模型；"
                "成果是否已保存以任务状态为准。"
                "如还有未完成事项，可回复「继续」接着处理。")
    # 非任务轮按真实成果状态措辞（与预算收尾同一六态口径）：
    # 零保存不得说"已保存的内容不会丢失"。
    outcome = _planning_stop_clause(state)
    return ("本轮处理到时间上限前剩余时间不足，已停止继续调用模型；"
            f"{outcome}如还有未完成事项，可回复「继续」接着处理。")


def _budget_exhausted_note(task: Any, state: Mapping[str, Any] | None = None) -> str:
    """预算用尽时的用户可见说明（体面收束；不虚构旧报告或输入回滚）。

    无任务版按真实成果状态区分措辞（零保存时不得暗示已有
    成果）；面向用户的表述不暴露内部工具名，执行细节由模型侧注记承担。
    """
    # 不再把执行限制说成"预算/额度耗尽"；
    # 上限、保留物与下一步用游客能理解的话说明。
    if task:
        if getattr(task, "status", None) in SAVED_TASK_STATUSES:
            summary = str(getattr(task, "summary", "") or "").strip()
            return ((summary + " ") if summary else "") + (
                "本轮处理到执行上限；已保存的成果不受影响，如需补充或修改可继续说明。")
        return ("这次攻略处理到执行上限就停了，还没做完的部分会保留；"
                "攻略是否已保存以攻略卡的实际状态为准。")
    if state is None:
        state = {}
    outcome = _planning_stop_clause(state)
    return (f"（系统：这次处理到执行上限就停了；{outcome} "
            "回复「继续」即可接着处理。）")


# ── 模型侧注记（awrap_model_call 每步拼装用；常量文本单一来源） ────────────

BUDGET_TIGHT_NOTE = (
    "本轮可用处理预算不足以再支撑一轮工具后的模型调用，本轮不提供工具调用。"
    "请不要再检索或扩展内容：直接基于已经拿到的资料给用户一个完整、简明的回答，"
    "已确认的事实与尚未核实的部分如实说明；确实未完成时提示用户回复继续。")

BUDGET_TAIL_NOTE = (
    "处理预算将尽，停止扩展研究。优先交付用户要求的成果，尚有必要写入时及时保存。"
    "只按成功回执说明实际保存的内容，未保存或未完成要明确说明。")

DEADLINE_NUDGE_NOTE = (
    "本轮剩余时间不多：不要开始新的检索或扩展内容；优先把已确认的"
    "安排保存下来并给用户简短结论，确实来不及的部分如实说明。")

MUTATING_TOOL_STREAK_NOTE = (
    "写入工具 {tool_name} 已连续失败 {count} 次。不要改用其他写入工具绕过校验，"
    "也不要重发整份草稿中的相同错误。先核对最近成功版本。独立变更可先提交能通过的部分，"
    "相互依赖的时间或位置变更须按回执合并成一次完整提交，不能靠后续操作修正中间冲突。")

READONLY_TOOL_STREAK_NOTE = (
    "工具 {tool_name} 已连续失败 {count} 次，应根据返回的错误类型判断原因。"
    "不要继续并行或立即重试它：改用其他工具、换一种查法，或基于已有"
    "信息继续；如果它决定结论，如实告诉用户该项暂时查不到。")

#: 任务未声明收尾文案（finalization_instruction 为空）时的通用兜底；
#: 现网任务（报告）一律由任务策略声明，兜底只覆盖测试替身等假想态。
GENERIC_FINALIZATION_NOTE = (
    "进入收尾预留：停止非关键研究和拓展，专注完成当前工作的保存与收尾；"
    "不能把未完成任务说成成功。")

SILENT_DONE_NOTE = (
    "你上一条回复没有写完就结束了回合（以冒号/破折号收尾，"
    "或没有正文）。请继续完成它：用 ask_user 发出你说过要问"
    "的问题，或给出完整回应；不要再次直接结束回合。")

LENGTH_CONTINUATION_NOTE = (
    "上一条回复因长度上限未写完。请不要重复已经输出的内容，"
    "从中断处继续完成剩余部分；接近结尾时直接收尾。")


def length_terminal_note(continuations: int) -> str:
    """长度触顶且不再续写时的终态说明（首次与再次措辞不同）。"""
    return ("回复达到长度上限，未能完整输出。" if not continuations
            else "回复达到长度上限，仍未写完，可直接说继续。")


def empty_delivery_note(outcome_clause: str) -> str:
    """空交付护栏的确定性事实说明（不编造成果，只陈述真实状态）。"""
    return ("（系统：本轮没有生成可展示的回复；" + outcome_clause
            + "可回复「继续」重试，或换个说法再问。）")


def truncated_retry_note(task, truncated_names: list[str], tool_label: str) -> str:
    """截断重试说明：正文由内核通用规则 + 任务声明文案拼装。

    任务声明（TaskContract）：``truncation_save_tool``（最终必须完整调用
    的保存工具）、``truncation_tool_note``（截断的是其他工具时的领域
    尾句）、``truncation_note``（保存调用本身被截断的领域说明）、
    ``truncation_resume_note``（无工具调用的正文截断续写说明）。
    """
    save_tool = str(getattr(task, "truncation_save_tool", "") or "")
    if truncated_names and (not save_tool or save_tool not in truncated_names):
        base = (f"上一条响应在调用 {tool_label} 时因单步输出上限被截断，"
                "工具未执行。请不要重复已输出的内容；下一次压缩输出长度后"
                "重新完整调用所需工具，")
        tail = str(getattr(task, "truncation_tool_note", "") or "")
        return base + tail
    if truncated_names:
        declared = str(getattr(task, "truncation_note", "") or "")
        if declared:
            return declared
        return (f"上一条响应在调用 {save_tool or '保存工具'} 时因单步输出上限"
                "被截断，工具未执行、成果未保存。请不要重复已输出的内容；"
                "下一次压缩输出长度后重新完整调用。")
    declared = str(getattr(task, "truncation_resume_note", "") or "")
    if declared:
        return declared
    return ("上一条回复因长度上限未写完。请不要重复已经输出的内容，"
            "从中断处继续前先压缩后续篇幅；成果尚未保存时以完整调用落库。")
