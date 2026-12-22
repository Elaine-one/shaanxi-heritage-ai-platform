# -*- coding: utf-8 -*-
"""管理一次模型调用前后的执行步骤。

before_model 结算上一批工具、消费已提交的回答、准备模型上下文。
wrap_model_call 检查额度和取消状态，装配请求，并提交响应及用量。
after_model 读取已检查点化的响应，决定提问、调度工具或结束运行。

响应语义存于 AIMessage，恢复后的调度与投影从同一消息读取。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any, Mapping

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, RemoveMessage
from langgraph.types import Command

import logging

_LOG = logging.getLogger(__name__)

from Agent.core.contracts import ErrorCode, EventType, utc_now

from Agent.runtime.errors import HarnessRuntimeError
from Agent.runtime.model import ModelRequest, ToolCallRequest
from Agent.runtime.model_capabilities import resolve_provider_output_tokens
from Agent.runtime.model_accounting import (
    RESERVATION_SHORTFALL_MESSAGE,
    ModelBudget,
    ModelUsageReceipts,
)
from Agent.runtime.stage_journal import STAGE_VERSION, digest
from Agent.runtime.tools import ToolResult
from Agent.runtime.task_policy import (
    SAVED_TASK_STATUSES,
    task_saved_before_provider_failure,
    task_terminal_content,
    visible_claim_correction,
)
from Agent.runtime.visible_text import VisibleTextRedactor, redact_visible_text
from Agent.runtime.tool_names import EDIT_TOOL_NAMES, READ_WORKING_DRAFT
from Agent.runtime.types import InteractionRequest
from ..support import (
    _MAX_INTERACTIONS_PER_RUN,
    _budget_exhausted_note,
    _check_limits,
    _current_task_note,
    _deadline,
    _extend_deadline_over_pause,
    _jsonable,
    _progress_notes,
    _request_history_fields,
    _segment_budget,
    _tool_call_from_dict,
    _tool_call_to_dict,
    _tool_result_from_dict,
    _tool_result_to_dict,
    _tool_round_limit,
    derived_output_limit,
    _interaction_to_dict,
)
from ..model_history import (
    assistant_entry,
    history_from_state,
    interaction_entry,
    research_record_id,
    system_note_entry,
    tool_call_signature,
    tool_exchange_entry,
)
from .spill import apply_tool_spill
from Agent.runtime.model_provider import ModelProviderFailureKind
from Agent.runtime.interaction_batch import (
    InteractionAnswersInvalid,
    normalize_questions,
)
from Agent.runtime.middlewares.tool_promotion import (
    catalog_hash,
    deferred_tool_names,
    merge_promotions,
    promoted_names,
    unproven_calls,
)
from Agent.runtime.middlewares.loop_detection import (
    LOOP_HARD_NOTE,
    WINDOW_SIZE,
    LoopDetectionConfig,
    batch_fingerprint,
    drop_invalid_overrides,
    evaluate_loop,
    parse_overrides,
)
from .adapter import ASK_USER_TOOL_NAME, response_view_from_message
from .ask import invalid_ask_result
from .context import KernelContext
from .execution import (
    build_tool_execution_context,
    execute_journaled_call,
    execute_scheduled_batch,
    execute_working_plan_chain,
    prior_round_usage,
    reconcile_journal_unknown,
    record_tool_result,
    sync_execution_archive,
)

__all__ = ["AgentStepsMiddleware"]


def _record_usage(rt, receipt, *, run_id: str, thread_id: str, model_step: int) -> None:
    """投影 MODEL_USAGE 事件并喂 Run 级收据（压缩触发时按 provider 精确
    口径）。收据是事件的派生缓存；record 严格校验，与事件同源。"""
    rt.projector.emit(run_id=run_id, thread_id=thread_id,
        type=EventType.MODEL_USAGE, payload={**receipt, "model_step": model_step})
    if rt.usage_receipts is not None:
        rt.usage_receipts.record(receipt)


def _budget_tight_for_next_tool_round(
        rt, *, token_budget: int, segment_used: int) -> bool:
    """非任务轮：预计本步之后剩余额度难以支撑下一轮模型调用时返回 True。

    早期只在累计用量 >80% 时提醒，但工具结果/上下文较大时，单次预留
    就需要数万 token，可能在 70% 用量时下一次调用直接撞预留不足而被迫
    中止。这里用最近一次真实 prompt 规模 + 本步最小受控输出（含模型推理
    预留）估算本步后余额；不足一轮时提前关闭工具面，让模型基于已有信息
    直接作答，而不是再发起工具后无额度收尾。
    """
    receipts = getattr(rt, "usage_receipts", None)
    last_prompt = getattr(receipts, "last_settled_prompt_tokens", None)
    if (isinstance(last_prompt, bool) or not isinstance(last_prompt, int)
            or last_prompt <= 0):
        return False
    prompt_estimate = last_prompt + 4096
    min_output = resolve_provider_output_tokens(rt.model, 4096)
    remaining = max(0, int(token_budget) - int(segment_used))
    after = remaining - (prompt_estimate + min_output)
    return after < (prompt_estimate + min_output)


def _check_cancelled(ctx: KernelContext) -> None:
    if ctx.rt.is_cancelled():
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.RUN_CANCELLED, message="Run 已被取消", run_id=ctx.run_id)


async def _retain_stage_costs(ctx: KernelContext, model_step: int) -> None:
    """阶段异常的成本保留（旧 retain_costs 的等价物）。

    从事件流读取本模型步已发生的真实费用（reserved/unknown/settled 全相，
    辅助调用按 phase 前缀排除），并入 pending 账本——门面的异常路径统一
    drain 入终态计数。账本不可用或计量失败时按零保留（不虚报）。
    """
    rt = ctx.rt
    if rt.pending_model_usage is None:
        return
    try:
        events = rt.projector.list_after(ctx.run_id)
    except Exception as exc:  # noqa: BLE001 — 事件流不可读时按零保留,但须留痕
        _LOG.warning("阶段成本保留失败(按零保留): run=%s step=%s err=%s",
                     ctx.run_id, model_step, type(exc).__name__)
        return
    receipts = ModelUsageReceipts()
    for event in events:
        if event.type is not EventType.MODEL_USAGE:
            continue
        payload = dict(event.payload)
        if int(payload.get("model_step") or 0) != model_step:
            continue
        if ":" in str(payload.get("phase", "")):
            continue  # 辅助调用（审阅/压缩）另有账本
        # 终态回执替换预扣（reserved→unknown/settled 同 call_id），与账本
        # 同一语义——逐事件求和会把预扣与终态重复计入。
        try:
            receipts.record(payload)
        except ValueError:
            continue
    tokens = receipts.total_tokens
    if tokens <= 0:
        return
    # 补差入账（与旧 retain_costs 同式）：账本已被 budget 闭包直写的部分
    # 不重复收取。
    existing_tokens = int(getattr(rt.pending_model_usage, "tokens", 0) or 0)
    existing_steps = int(getattr(rt.pending_model_usage, "model_steps", 0) or 0)
    rt.pending_model_usage.charge(max(0, tokens - existing_tokens), max(0, 1 - existing_steps))


def _execution_facts_note(state, deadline, *, now=None) -> str | None:
    """规划轮的执行事实注记（纯服务端回执派生，每步至多一条、≤4 行）。

    让模型不必回读自身执行记录就知道：当前工作成果与版本、本轮写入状态
    与未消解的修改失败、剩余墙钟。不含模型声明，不构成任何交付义务。
    ``now`` 仅用于确定性测试，生产调用保持默认。
    """
    if not state.get("planning_active"):
        return None
    receipts = state.get("working_receipts")
    if not isinstance(receipts, Mapping) or not receipts:
        return None
    rows = []
    write = receipts.get("write")
    write = write if isinstance(write, Mapping) else None
    if write is not None and write.get("revision_id"):
        statement = str(write.get("saved_statement") or "").strip()
        rows.append(f"已保存工作稿 rev={str(write['revision_id'])[:8]}"
                    f" 需求v{write.get('requirements_version')}"
                    + (f"：{statement[:120]}" if statement else ""))
    else:
        rows.append("本轮尚无成功保存的工作稿修改")
        if not state.get("planning_has_revision"):
            # 进度认知（仅陈述事实与建议，不固定步骤/强制保存）：避免把
            # 全部细节研究完才首次落稿；缺口可先保留待核实。
            rows.append("尚未保存任何工作稿：如已有可用的行程框架或核心安排，"
                        "先用编辑工具保存（缺口可留待补充），再继续查证完善")
    from ..support import active_unresolved_edit_failures
    unresolved = active_unresolved_edit_failures(receipts)
    if unresolved:
        last = unresolved[-1]
        rows.append(f"未消解的修改失败 {len(unresolved)} 项"
                    f"（最近：{str(last.get('error') or '')[:120]}）"
                    "——按失败回执修正后重试或如实说明；生成攻略前必须先解决")
    delivery = receipts.get("delivery")
    gaps = _delivery_gaps(delivery)
    if gaps:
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
    return "〔执行事实〕" + "；".join(rows)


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
    return (f"当前工作稿仍有 {len(gaps)} 项核心安排缺具体地点或时间说明"
            f"（如第 {first.get('day')} 天「{first.get('title')}」缺{missing}）；"
            "能查到的先补齐，无法确定具体时刻可用 time_note 标明建议时段或待核实原因，"
            "不要仅保存粗糙框架就收尾")


def _planning_gaps_nudge_text(state) -> str | None:
    """首次保存后存在核心缺口时的单次收尾前提醒（不固定步数/不强制继续）。"""
    if not state.get("planning_active") or not state.get("planning_has_revision"):
        return None
    receipts = state.get("working_receipts")
    gaps = _delivery_gaps(receipts.get("delivery") if isinstance(receipts, Mapping) else None)
    if not gaps:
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
            + (next_step or "请读取当前工作稿，按条件核对；无需修改时调用 "
                            "update_draft(confirm_itinerary=true, fields={}) 确认现有行程，"
                            "需要修改时局部调整并保存，再提示用户生成攻略；"
                            "不要直接生成报告或声称行程已核对。"))


_RESEARCH_DIGEST_CACHE_MISSING = object()


def _research_digest_note(ctx):
    """本会话已查资料摘要（跨 Run 研究记录的紧凑索引；缓存在 ctx，避免
    frozen rt 在阶段作用域重建时丢失）。"""
    rt = ctx.rt
    provider = getattr(rt, "research_digest_provider", None)
    if provider is None:
        return None
    cached = getattr(ctx, "_research_digest_cache", _RESEARCH_DIGEST_CACHE_MISSING)
    if cached is _RESEARCH_DIGEST_CACHE_MISSING:
        try:
            cached = provider(ctx.thread_id, rt.actor_user_id)
        except Exception as error:  # noqa: BLE001 — 摘要失败不阻断
            _LOG.warning("research digest provider failed: %s", type(error).__name__)
            cached = None
        ctx._research_digest_cache = cached
    return cached


def _stage_allowed_tools(rt, task):
    """将运行期可用工具收窄到任务阶段白名单。

    返回 None 表示没有额外限制，返回空元组表示拒绝全部工具。
    """
    allowed = getattr(rt, "allowed_tools", None)
    stage = tuple(getattr(task, "allowed_tools", ()) or ()) if task is not None else ()
    if not stage:
        return allowed
    if allowed is None:
        # 运行期不限制时，阶段白名单就是唯一限制（不能因为 None 而放行全量）。
        return stage
    return tuple(name for name in allowed if name in stage)


#: 保存窗口可用的工具面：编辑、读取当前工作稿、提问与收藏。
#: 规划已激活且尚无任何工作版本、墙钟已过半时，研究类工具暂时收起，
#: 先把已经掌握的内容保存成可继续编辑的行程，再恢复研究补齐细节。
#: 这不是固定轮次：只看 owner 状态（有无工作版本）与本 Run 剩余墙钟。
_SAVE_WINDOW_TOOLS = frozenset({
    *EDIT_TOOL_NAMES,
    "start_planning",
    "update_draft",
    READ_WORKING_DRAFT,
    ASK_USER_TOOL_NAME,
    "get_favorites",
})


def _save_window_active(rt, state: Mapping[str, Any], deadline) -> bool:
    """是否进入“先保存再研究”窗口（仅无任务的规划且零工作版本）。"""
    # 任务（报告/其他 TaskContract）有自己的阶段白名单与收尾预留；保存窗口
    # 只服务普通规划轮，不能把报告阶段的 save_travel_report 隐藏掉。
    if state.get("task_policy_key"):
        return False
    if not state.get("planning_active") or state.get("planning_has_revision"):
        return False
    wall = float(getattr(getattr(rt, "limits", None), "wall_clock_deadline_seconds", 0) or 0)
    if wall <= 0:
        return False
    try:
        remaining = (deadline - utc_now()).total_seconds()
    except (TypeError, ValueError):
        return False
    return remaining <= wall * 0.5


def _save_window_tools(allowed, *, active: bool):
    """保存窗口内的工具面；窗口外原样返回（不增加任何限制）。"""
    if not active:
        return allowed
    if allowed is None:
        return tuple(sorted(_SAVE_WINDOW_TOOLS))
    return tuple(sorted(set(allowed) & _SAVE_WINDOW_TOOLS))


def _reject_disallowed_calls(calls, effective_tools):
    """拒绝超出阶段权限的调用，包括直接从检查点恢复的批次。"""
    if effective_tools is None:
        return {}
    allowed = set(effective_tools)
    return {
        call.tool_call_id: {
            "kind": "reject",
            "call": _tool_call_to_dict(call),
            "result": _tool_result_to_dict(ToolResult(
                tool_call_id=call.tool_call_id, name=call.name, ok=False,
                error_message=f"工具不可用: {call.name}",
                error_code=ErrorCode.THREAD_FORBIDDEN, retryable=False)),
        }
        for call in calls if call.name not in allowed
    }


def _lookup_task(ctx: KernelContext):
    rt = ctx.rt
    if rt.task_policy is None:
        return None
    return rt.task_policy.current(run_id=ctx.run_id, thread_id=ctx.thread_id,
        actor_user_id=rt.actor_user_id, execution_context=rt.execution_context)


def _scope_stage(ctx: KernelContext, state: Mapping[str, Any], node: str, step: int) -> None:
    """把 ctx.rt 的 projector 作用域化为当前阶段（旧 recorded_stage 的
    ``with_stage`` 等价物）：阶段/用量事件携带 execution_stage_id，供
    stage_usage 记账与恢复归因。仅在回执协议激活时生效。"""
    rt = ctx.rt
    receipts = getattr(rt.tool_journal, "stage_receipts", None) if rt.tool_journal else None
    version = state.get("stage_journal_version")
    if receipts is None or version != STAGE_VERSION:
        return
    from dataclasses import replace as dataclass_replace

    from Agent.runtime.stage_journal import stage_id

    identity = stage_id(rt.tool_journal.namespace, (ctx.run_id, node, step))
    ctx.rt = dataclass_replace(rt, projector=rt.projector.with_stage(
        identity, node, rt.execution_attempt))


async def _retain_context_costs(ctx: KernelContext, step: int) -> None:
    """context 阶段异常的辅助成本保留（旧 retain_costs 的 context 分支）。

    事件按阶段身份过滤（身份跨 attempt 稳定），经 ``stage_usage`` 去重
    计量（终态回执替换预扣、invocations 计步），补差入 auxiliary 账本。"""
    rt = ctx.rt
    if rt.auxiliary is None:
        return
    receipts_attr = getattr(rt.tool_journal, "stage_receipts", None) if rt.tool_journal else None
    if receipts_attr is None:
        return
    try:
        from Agent.runtime.stage_journal import stage_id, stage_usage

        identity = stage_id(rt.tool_journal.namespace, (ctx.run_id, "context_step", step))
        events = rt.projector.list_after(ctx.run_id)
        tokens, steps = stage_usage(events, identity)
    except Exception as exc:  # noqa: BLE001 — 事件流不可读/计量失败按零保留,但须留痕
        _LOG.warning("上下文成本保留失败(按零保留): run=%s err=%s",
                     ctx.run_id, type(exc).__name__)
        return
    if tokens <= 0 and steps <= 0:
        return
    # 补差入账（与旧 retain_costs 同式）：账本已有部分不重复收取。
    existing_tokens = int(getattr(rt.auxiliary, "tokens", 0) or 0)
    existing_steps = int(getattr(rt.auxiliary, "model_steps", 0) or 0)
    rt.auxiliary.charge(max(0, tokens - existing_tokens), max(0, steps - existing_steps))


def _validate_stage_output(state: Mapping[str, Any], output: Mapping[str, Any],
                           *, node: str) -> None:
    """重放回执输出的完整性校验（旧 recorded_stage.validate 的收窄版）：
    计数器单调、历史只追加、完整性字段不变。违反即 stage_receipt_invalid。"""
    from Agent.runtime.stage_journal import stage_error

    if not isinstance(output, Mapping):
        raise stage_error("stage_receipt_invalid")
    for field in ("model_steps", "tool_rounds", "total_tokens"):
        if field in output:
            value = output[field]
            if type(value) is not int or value < int(state.get(field, 0) or 0):
                raise stage_error("stage_receipt_invalid")
    for field in ("model_history", "content_parts", "interaction_history"):
        if field in output:
            before = state.get(field) or []
            after = output[field]
            if not isinstance(after, list) or after[:len(before)] != before:
                raise stage_error("stage_receipt_invalid")
    for field in ("execution_scope", "stage_journal_version", "initial_user_input"):
        if field in output and output[field] != state.get(field):
            raise stage_error("stage_receipt_invalid")




def _edit_call_targets(call: ToolCallRequest) -> set[str]:
    """Extract stable target identifiers of an edit call (for failure tracking)."""
    args = dict(call.arguments or {})
    name = call.name
    targets: set[str] = set()

    def add_day(value) -> None:
        if isinstance(value, int) and not isinstance(value, bool):
            targets.add(f"day:{value}")

    if name == "replace_itinerary_days":
        for day in args.get("days") or ():
            if isinstance(day, Mapping):
                add_day(day.get("day_index"))
    elif name == "add_activities":
        add_day(args.get("day_index"))
        for act in args.get("activities") or ():
            if isinstance(act, Mapping):
                add_day(act.get("day_index"))
    elif name in {"update_activity", "remove_activities", "reorder_activities", "move_activity"}:
        # day_index 是工具定位/归属目标；保留它，后续整日 replace 才能
        # 证明覆盖了当日失败的 activity 修改（复合请求按目标消解）。
        add_day(args.get("day_index"))
        activity_ids = []
        if isinstance(args.get("activity_id"), str) and args.get("activity_id"):
            activity_ids.append(args["activity_id"])
        if isinstance(args.get("activity_ids"), (list, tuple)):
            activity_ids.extend(str(item) for item in args["activity_ids"] if item)
        if activity_ids:
            targets.update(f"activity:{item}" for item in activity_ids)
        if name == "move_activity":
            add_day(args.get("target_day_index"))
    if not targets:
        targets.add(f"tool:{name}")
    return targets


def _loop_config(rt) -> LoopDetectionConfig:
    """读取全局循环阈值并校验每个工具生效的覆盖值。"""
    overrides, _ignored = parse_overrides(
        getattr(rt.limits, "loop_detect_overrides", "") or "")
    return drop_invalid_overrides(LoopDetectionConfig(
        warn=int(getattr(rt.limits, "loop_detect_warn", 3)),
        hard=int(getattr(rt.limits, "loop_detect_hard", 5)),
        freq_warn=int(getattr(rt.limits, "loop_detect_freq_warn", 30)),
        freq_hard=int(getattr(rt.limits, "loop_detect_freq_hard", 50)),
        overrides=overrides,
    ))


#: 一次性提示状态位映射（kind → state 键）：新增提示只加一行映射与
#: 对应分支，不再散写字段名。列表型提示（按工具/按标记）不在此列。
_NUDGE_FIELDS = {
    "task_completion": "task_completion_nudged",
    "silent_done": "silent_done_nudged",
    "planning_gaps": "planning_gaps_nudged",
}


def _nudge_used(state: Mapping[str, Any], kind: str) -> bool:
    return bool(state.get(_NUDGE_FIELDS[kind]))


#: 续跑/收尾的墙钟预留（与 deadline_nudge 同一口径，30–90s）：模型单步延迟
#: 实测 30–100s，剩余不足该预留时再续跑只会被 deadline 截断并丢失已经保存
#: 的成果/终答（dc2e0079：剩余 <40s 仍续两步，最后一步被墙钟杀死）。
def _continuation_reserve_seconds(rt) -> float:
    wall = float(getattr(getattr(rt, "limits", None), "wall_clock_deadline_seconds", 0) or 0)
    if wall <= 0:
        return 30.0
    return max(30.0, min(90.0, wall * 0.2))


def _wall_clock_call_limits(rt, deadline, base_output_limit: int) -> tuple[bool, int]:
    """墙钟闸门：剩余不足安全下限则不发起下一次模型调用。

    只做“是否还有时间发起一次调用”的闸门，不再按保守吞吐压缩单步输出
    上限。旧实现用 ``35 tok/s * 剩余时间`` 压低输出额度，遇到慢推理模型时
    额度很快被 reasoning 吃掉，造成正文截断与工具参数截断；单步输出由
    预算派生的 ``base_output_limit`` 决定。
    """
    wall = float(getattr(getattr(rt, "limits", None), "wall_clock_deadline_seconds", 0) or 0)
    # 极小墙钟（测试/受控场景）下限不得高于总预算的一半，否则首次调用即被拦。
    floor = min(max(20.0, min(45.0, wall * 0.08)), wall * 0.5) if wall > 0 else 20.0
    remaining = (deadline - utc_now()).total_seconds()
    return _wall_clock_limits_for_remaining(remaining, floor, base_output_limit)


def _wall_clock_limits_for_remaining(remaining: float, floor: float,
                                     base_output_limit: int) -> tuple[bool, int]:
    base = max(1, int(base_output_limit or 4096))
    if remaining <= floor:
        return True, 0
    return False, base


def _wall_clock_gate_note(task, state: Mapping[str, Any]) -> str:
    if task is not None:
        if task.status in SAVED_TASK_STATUSES:
            summary = str(task.summary or "").strip()
            return ((summary + " ") if summary else "") + (
                "本轮处理到时间上限；已保存的成果不受影响，如需补充或修改可继续说明。")
        return ("这次攻略处理到时间上限前剩余时间不足，已停止继续调用模型；"
                "攻略是否已保存以攻略卡的实际状态为准。"
                "如还有未完成事项，可回复「继续」接着处理。")
    # 非任务轮按真实成果状态措辞（与预算收尾同一六态口径）：
    # 零保存不得说"已保存的内容不会丢失"。
    from ..support import _planning_stop_clause
    outcome = _planning_stop_clause(state)
    return ("本轮处理到时间上限前剩余时间不足，已停止继续调用模型；"
            f"{outcome}如还有未完成事项，可回复「继续」接着处理。")


def _gate_terminal_payload(task) -> dict:
    """Pre-call 预算/墙钟闸门终态：已保存任务保留真实业务状态与评估。

    未保存（pending）或非任务才记 incomplete；已保存的完成/部分结果
    不能因后续无法再调用模型而被终态投影改写。
    """
    if task is None:
        return {}
    payload = {"operation_id": task.operation_id,
               "business_outcome": "incomplete" if task.status == "pending" else task.status}
    if task.status in SAVED_TASK_STATUSES:
        payload["assessment"] = task.status
    return payload


def _wall_clock_deadline_error(error: HarnessRuntimeError) -> bool:
    """模型调用中途撞上 Run 墙钟截止点（provider 侧 asyncio 超时归一）。

    与供应方故障、用户取消、token 预算不足区分：这是执行时限到达，
    已保存成果与已发生费用必须保留，收尾文案与调用前闸门同一口径。
    """
    if error.code is not ErrorCode.RUN_LIMIT_EXCEEDED:
        return False
    details = error.error.details
    return isinstance(details, Mapping) and details.get("reason") == "wall_clock_deadline"


def _can_continue_one_more_step(rt, state: Mapping[str, Any], *, model_steps: int,
                                total_tokens: int, task: Any = None) -> bool:
    """所有「再走一步」类续跑（补稿/补文/续写/任务提示）的统一资格谓词。

    步数、工具轮、段预算、墙钟四项全查；任一项不满足即不再跳回模型，
    由各分支既有终态兜底收尾。禁止各分支再手写子集检查——子集不一致
    会让续跑跳进下一步的硬限额失败（FAILED），已投影正文与终态分叉。
    """
    # 段已用与模型节点同一口径（续跑时扣除 segment_token_base），
    # 避免谓词比硬门更严而少给一次续跑。
    segment_used = (total_tokens if task else max(
        0, total_tokens - int(state.get("segment_token_base", 0) or 0)))
    return (model_steps < int(state.get("model_step_limit", rt.limits.max_model_steps))
            and int(state.get("tool_rounds", 0)) < _tool_round_limit(rt, state, task)
            and segment_used < _segment_budget(rt, state, task)
            and (_deadline(state) - utc_now()).total_seconds()
                  > _continuation_reserve_seconds(rt))


def _visible_stream_active(*, task: Any, planning_active: bool) -> bool:
    """可见正文 sink 是否打开。

    报告任务与规划上下文的终答需要在投影前做事实核对（错误成功宣言纠正、
    保存回执兜底），因此关闭可见 sink 由 after_model 整段投影；普通对话
    维持流式。provider 的 ``streamed`` 只表示传输方式，不能证明已投影。
    """
    return task is None and not planning_active


def _decide_terminal(*, task_present: bool = False, planning_active: bool = False,
                     truncated: bool = False,
                     budget_exhausted: bool = False) -> dict[str, Any] | None:
    """终态事实（纯函数）。

    任务路径由任务策略自建终态；任务外只有预算/长度中断会标记未完成并
    附带规划恢复契约（供「继续」恢复规划段预算）。正常终答不写业务裁决：
    本轮任务是否完成、工作稿是否保存、行程成熟度与报告可执行性分别由
    模型回应、真实工具回执与 owner 状态呈现，不由程序按缺口替用户判定。
    """
    if task_present:
        return None
    if not (truncated or budget_exhausted):
        return {}
    if not planning_active:
        return {}
    return {"business_outcome": "incomplete",
            "resume_kind": "planning_budget" if budget_exhausted else "planning_continue"}


def _interrupted_terminal_payload(*, planning_active: bool, truncated: bool,
                                  budget_exhausted: bool = False) -> dict[str, Any]:
    """预算/长度中断的业务结算（_decide_terminal 的任务外薄包装）。"""
    result = _decide_terminal(planning_active=planning_active,
                              truncated=truncated,
                              budget_exhausted=budget_exhausted)
    return result or {}


def _project_final_answer(rt, ctx: KernelContext, state: Mapping[str, Any],
                          view: Mapping[str, Any], *,
                          projected: bool, streamed_to_user: bool) -> list[str]:
    """核对/失败收尾前投影模型终答正文（整段缓冲，不重复已投影）。

    声明核对、覆盖缺口补稿和权威状态不可读都不否定模型已经给出的可读
    回答；系统事实摘要只能追加，不能替换正文。``projected`` 为真表示旧
    model_step 已投影过同文（迁移现场），不再重复。
    """
    content_parts = list(state.get("content_parts") or [])
    if not view.get("content") or projected:
        return content_parts
    visible = (
        ctx.visible
        if isinstance(ctx.visible, VisibleTextRedactor)
        else VisibleTextRedactor())
    if not streamed_to_user:
        safe = visible.feed(str(view["content"]))
        if safe:
            rt.projector.emit(
                run_id=ctx.run_id, thread_id=ctx.thread_id,
                type=EventType.CONTENT_DELTA, payload={"text": safe})
    tail = visible.flush()
    if tail:
        rt.projector.emit(
            run_id=ctx.run_id, thread_id=ctx.thread_id,
            type=EventType.CONTENT_DELTA, payload={"text": tail})
    visible_content = visible.text or redact_visible_text(str(view["content"]))
    if visible_content:
        content_parts.append(visible_content)
    return content_parts


class AgentStepsMiddleware(AgentMiddleware):
    """执行步进（模型前结算/装配 + 模型后投影/分支）。"""

    name = "agent_steps"

    # ──────────────────────────────────────────────────────────────────
    # before_model
    # ──────────────────────────────────────────────────────────────────

    async def abefore_model(self, state, runtime):
        ctx: KernelContext = runtime.context
        # 在工具结算可能更新步数前，固定上下文阶段的回执键。
        ctx.context_stage_step = int(state.get("model_steps", 0))
        _scope_stage(ctx, state, "context_step", ctx.context_stage_step)
        # 恢复后的首个上下文步骤从已有事件重建用量回执。
        if (ctx.rt.usage_receipts is not None
                and not ctx.rt.usage_receipts.attempted):
            try:
                for event in ctx.rt.projector.list_after(ctx.run_id):
                    if event.type is EventType.MODEL_USAGE:
                        ctx.rt.usage_receipts.record(event.payload)
            except Exception as exc:  # noqa: BLE001 — 再水化失败回落纯估算口径,但须留痕
                _LOG.warning("用量回执再水化失败(回落估算): run=%s err=%s",
                             ctx.run_id, type(exc).__name__)
        # 先记录辅助费用基线，节点未提交时据此补回已发生的调用成本。
        aux_before = ((int(getattr(ctx.rt.auxiliary, "tokens", 0) or 0),
                       int(getattr(ctx.rt.auxiliary, "model_steps", 0) or 0))
                      if ctx.rt.auxiliary else (0, 0))
        working = dict(state)
        # 先同步原始历史，即使为空也创建归档头。暂停时间不计入执行截止时间。
        history_now = working.get("model_history") or []
        archived = sync_execution_archive(ctx, working, history_now)
        if archived > len(history_now):
            from Agent.runtime.execution_archive import archive_error

            raise archive_error("archive_ahead")
        updates: dict[str, Any] = {}
        if working.get("batch_plan"):
            settled = self._settle_tool_round(working, ctx)
            updates.update(settled)
            working.update(settled)
        interaction = working.get("interaction")
        if isinstance(interaction, Mapping):
            consumed = self._consume_ask_answer(working, ctx)
            updates.update(consumed)
            working.update(consumed)
        try:
            prepared = await self._prepare_context(working, ctx)
        except BaseException:
            # 结算已 drain 的审阅费用随节点失败会丢——从事件流补差回填
            # （账本不清零，费用仍进 LoopResult）。
            if ctx.rt.auxiliary is not None:
                try:
                    drained = (aux_before[0] - int(getattr(ctx.rt.auxiliary, "tokens", 0) or 0),
                               aux_before[1] - int(getattr(ctx.rt.auxiliary, "model_steps", 0) or 0))
                    if drained[0] > 0 or drained[1] > 0:
                        ctx.rt.auxiliary.charge(drained[0], drained[1])
                except Exception as exc:  # noqa: BLE001 — 回填失败按零保留,但须留痕
                    _LOG.warning("辅助费用回填失败(按零保留): run=%s err=%s",
                                 ctx.run_id, type(exc).__name__)
            raise
        updates.update(prepared)
        return updates or None

    def _settle_tool_round(self, working: dict, ctx: KernelContext) -> dict[str, Any]:
        """上一工具轮的簿记结算。

        结算守卫：``batch_plan`` 在场 = 未结算。节点状态写入是原子的——
        本钩子完成时批计划随其余更新一并清空；崩溃重跑时批计划仍在场，
        恰好再结算一次（不会双计）。
        """
        # 工具返回后先检查取消，再将结果加入下一步模型历史。
        _check_cancelled(ctx)
        rt = ctx.rt
        plan: dict[str, Any] = dict(working.get("batch_plan") or {})
        # messages 里的本轮 ToolMessage（委托执行的结果载体，结构化字段在
        # artifact 中——崩溃恢复后仍可读）。
        artifacts = _tool_artifacts_after_last_tool_ai(working)
        calls: list[ToolCallRequest] = []
        results: list[ToolResult] = []
        reused_calls: list[str] = []
        rejected_ids: set[str] = set()
        for call_id, entry in plan.items():
            call = _tool_call_from_dict(entry["call"])
            kind = entry.get("kind")
            if kind == "scheduled":
                # 恢复/迁移位点：委托中间件顺序执行，结果随 ToolMessage
                # artifact 回填（崩溃安全；批规划器执行的条目直接带 result）。
                artifact = artifacts.get(call_id)
                if not isinstance(artifact, Mapping) or not isinstance(
                        artifact.get("result"), Mapping):
                    raise HarnessRuntimeError.from_error(
                        code=ErrorCode.CHECKPOINT_FAILURE,
                        message="工具批结算缺少执行结果（执行节点未完成即结算）",
                        run_id=ctx.run_id)
                result = _tool_result_from_dict(artifact["result"])
                if artifact.get("reused"):
                    reused_calls.append(call_id)
            else:
                if kind == "reject":
                    rejected_ids.add(call_id)
                result = _tool_result_from_dict(entry["result"])
            calls.append(call)
            results.append(result)

        # fatal 工具错误（如报告工作稿缺口）：工具层已把异常转成 ToolResult，
        # 旧行为是模型继续重试、最终按预算耗尽结算（语义错误）。带
        # details.fatal=True 的结果在此终止 Run，由结算映射落到真实原因。
        fatal = next((result for result in results
                      if not result.ok and (result.details or {}).get("fatal") is True),
                     None)
        if fatal is not None:
            raise HarnessRuntimeError.from_error(
                code=fatal.error_code or ErrorCode.TOOL_ERROR,
                message=fatal.error_message or "工具执行失败",
                details={**(fatal.details or {}), "fatal_tool_error": True},
                run_id=ctx.run_id,
                correlation_id=fatal.tool_call_id)

        # 按已结算结果统计连败，成功后清零。任一编辑工具保存成功即视为
        # 本轮工作稿修改已落定：其它编辑工具的旧失败计数随之过期，避免
        # 旧失败计数继续污染失败止损提示。
        streaks = dict(working.get("tool_failure_streaks") or {})
        edit_ok_this_round = False
        for result in results:
            if result.tool_call_id in rejected_ids:
                # 执行门拒绝的调用从未执行，不代表编辑失败或连败。
                continue
            if result.ok:
                streaks[result.name] = 0
                if result.name in EDIT_TOOL_NAMES:
                    edit_ok_this_round = True
            else:
                streaks[result.name] = int(streaks.get(result.name, 0)) + 1
        if edit_ok_this_round:
            for edit_name in EDIT_TOOL_NAMES:
                streaks.pop(edit_name, None)
        streaks = {name: count for name, count in streaks.items() if count > 0}
        # 无进展研究识别（有界状态）；同签名/高频统计见 tool_call_signatures
        # 与 support._progress_notes。
        signatures = dict(working.get("tool_call_signatures") or {})
        signature_records = dict(working.get("tool_signature_record_ids") or {})
        planning_active = bool(working.get("planning_active"))
        planning_has_revision = bool(working.get("planning_has_revision"))
        receipts = dict(working.get("working_receipts") or {})
        for call, result in zip(calls, results):
            if call.tool_call_id in rejected_ids:
                continue  # 拒绝结果参与完成核对，未执行的调用不计作进度
            if call.name in EDIT_TOOL_NAMES:
                # 使用编辑工具即进入规划预算档（失败也说明在改稿）。
                planning_active = True
            signature = tool_call_signature(
                {"name": call.name, "arguments": call.arguments})
            signatures[signature] = int(signatures.get(signature, 0)) + 1
            record_id = research_record_id(
                {"content": _jsonable(result.content)}) if result.ok else None
            if record_id:
                signature_records[signature] = record_id
            if result.ok and call.name in _PLANNING_TOOL_NAMES:
                planning_active = True
            if (result.ok and call.name == "load_skill" and isinstance(result.content, dict)
                    and result.content.get("name") in {"travel-planning", "plan-revision"}):
                planning_active = True
            if (result.ok and call.name in EDIT_TOOL_NAMES | {READ_WORKING_DRAFT}
                    and isinstance(result.content, dict)
                    and result.content.get("working_revision_id")):
                planning_has_revision = True
            descriptor = rt.executor.get_descriptor(result.name)
        # 工具回执：只记本 Run 真实执行过的读/写结果，不把模型文字或历史
        # 轮次当成凭证。写入失败同样记录（最后一次尝试失败时，旧成功不能
        # 冒充最终保存）；下游据此核对用户可见结果与报告前置条件。
        for call, result in zip(calls, results):
            if call.name not in EDIT_TOOL_NAMES | {READ_WORKING_DRAFT} | {
                    "start_planning", "update_draft"}:
                continue
            if call.tool_call_id in rejected_ids:
                # 被阶段/权限门拒绝的调用从未执行，不计作真实编辑回执。
                continue
            content = result.content if isinstance(result.content, Mapping) else {}
            revision = content.get("working_revision_id")
            if result.ok and isinstance(content.get("delivery"), Mapping):
                # 编辑/读稿回执里的交付状态是服务端派生事实：供后续执行
                # 事实注记与收尾前核对复用，不依赖模型记忆。
                receipts["delivery"] = dict(content["delivery"])
            if call.name in {"start_planning", "update_draft"}:
                # 规划工具成功回执也是模型已掌握的快照：草稿版本来自回执，
                # 当前工作版本沿用此前已知值（首次为空）。后续编辑省略版本
                # 参数时据此对齐；若外部再次改变需求版本仍会 CAS 失败。
                if result.ok and isinstance(content, Mapping) and "version" in content:
                    new_version = content.get("version")
                    basis = receipts.get("basis")
                    known_revision = (basis.get("revision_id")
                                      if isinstance(basis, Mapping) else None)
                    if known_revision is None:
                        for key in ("write", "read"):
                            record = receipts.get(key)
                            if isinstance(record, Mapping):
                                known_revision = record.get("revision_id")
                                break
                    for key in ("read", "write"):
                        record = receipts.get(key)
                        if isinstance(record, Mapping):
                            receipts[key] = {**record,
                                             "requirements_version": new_version}
                    if not isinstance(receipts.get("read"), Mapping):
                        receipts["read"] = {"revision_id": known_revision,
                                            "requirements_version": new_version}
                    receipts["basis"] = {"revision_id": known_revision,
                                         "requirements_version": new_version}
                    # 需求条件已在成功回执中更新：此前针对旧需求版本的失败
                    # 修改不再作为当前阻断项（保留记录，标记 stale；新失败照常跟踪。
                    # 版本未推进（如幂等 start_planning/同版回执）不标 stale）。
                    failures = receipts.get("unresolved_edit_failures")
                    if failures and new_version is not None:
                        updated_failures = []
                        for item in failures:
                            if (isinstance(item, Mapping) and not item.get("stale")
                                    and (item.get("requirements_version") is None
                                         or item.get("requirements_version") != new_version)):
                                updated_failures.append({**item, "stale": True,
                                    "stale_reason": "requirements_version_changed"})
                            else:
                                updated_failures.append(item)
                        receipts["unresolved_edit_failures"] = updated_failures
                    sync = content.get("working_plan_sync")
                    if isinstance(sync, Mapping):
                        status = sync.get("status")
                        if status == "needs_itinerary_review":
                            receipts["requirements_review"] = {
                                "review_fields": list(sync.get("review_fields") or ()),
                                "changed_fields": list(sync.get("changed_fields") or ()),
                                "next_step": str(sync.get("next_step") or "")[:500],
                                "requirements_version": new_version,
                                **({"review_kind": sync.get("review_kind")}
                                   if sync.get("review_kind") else {}),
                            }
                        elif status in {"reconciled", "not_applicable",
                                        "no_change"}:
                            receipts.pop("requirements_review", None)
                continue
            if call.name in EDIT_TOOL_NAMES:
                receipts["edit_attempts"] = int(receipts.get("edit_attempts") or 0) + 1
                if (not result.ok
                        or not isinstance(revision, str) or not revision):
                    receipts["edit_failures"] = int(receipts.get("edit_failures") or 0) + 1
                    receipts["write_status"] = "failed"
                    error_text = str(result.error_message or result.error_code or "")[:300]
                    receipts["last_edit_failure"] = error_text
                    failures = list(receipts.get("unresolved_edit_failures") or ())
                    failure_version = None
                    basis = receipts.get("basis")
                    if isinstance(basis, Mapping):
                        failure_version = basis.get("requirements_version")
                    if failure_version is None:
                        for key in ("read", "write"):
                            record = receipts.get(key)
                            if (isinstance(record, Mapping)
                                    and record.get("requirements_version") is not None):
                                failure_version = record.get("requirements_version")
                                break
                    targets = sorted(_edit_call_targets(call))
                    if call.name == "update_activity" and "目标活动不存在" in error_text:
                        # 指向不存在的 activity_id 是无效目标而非可等待覆盖的
                        # 业务修改：按工具级失败跟踪，同工具后续成功即视为已修正。
                        targets = [f"tool:{call.name}"]
                    entry = {"tool": call.name,
                             "targets": targets,
                             "error": error_text}
                    if failure_version is not None:
                        entry["requirements_version"] = failure_version
                    failures.append(entry)
                    receipts["unresolved_edit_failures"] = failures
                    continue
                receipts["edit_successes"] = int(receipts.get("edit_successes") or 0) + 1
                change = content.get("change_summary")
                since = (change.get("since_run_start")
                         if isinstance(change, Mapping) else None)
                receipts["write"] = {
                    "revision_id": revision,
                    "requirements_version": content.get("requirements_version"),
                    "baseline_revision_id": (since.get("baseline_revision_id")
                                             if isinstance(since, Mapping) else None),
                    "saved_statement": (change.get("saved_statement")
                                        if isinstance(change, Mapping)
                                        and isinstance(change.get("saved_statement"), str)
                                        else None),
                }
                receipts["write_status"] = "ok"
                receipts["basis"] = {
                    "revision_id": revision,
                    "requirements_version": content.get("requirements_version"),
                }
                # 已按最新需求版本保存过行程：结构性变更的待核对提醒由
                # 真实编辑成功回执消解（不依赖模型自述）。
                receipts.pop("requirements_review", None)
                # 目标级失败消解（覆盖语义）：
                # - 失败调用没有稳定目标（tool:<name>）时，只有同一工具再次
                #   成功才算解决；
                # - 整日替换是最宽的编辑，其失败只能由另一次成功的整日替换
                #   覆盖同一批日期来消解（局部单条更新不能证明整日已重排）；
                # - 成功的整日替换覆盖该日所有活动，可消解该日内的局部失败；
                # - 其它局部失败只由同一工具对相同目标的成功调用消解。
                success_targets = _edit_call_targets(call)
                success_days = {target for target in success_targets
                                if target.startswith("day:")}
                remaining = []
                for failure in receipts.get("unresolved_edit_failures") or ():
                    if isinstance(failure, Mapping) and failure.get("stale"):
                        continue
                    failed_targets = (set(failure.get("targets") or ())
                                      if isinstance(failure, Mapping) else set())
                    failed_tool = (str(failure.get("tool") or "")
                                   if isinstance(failure, Mapping) else "")
                    failed_days = {target for target in failed_targets
                                   if target.startswith("day:")}
                    if failed_targets and all(
                            target.startswith("tool:") for target in failed_targets):
                        resolved = call.name == failed_tool
                    elif failed_tool == "replace_itinerary_days":
                        if call.name == "replace_itinerary_days" and failed_days:
                            leftover = failed_days - success_days
                            if not leftover:
                                resolved = True
                            elif leftover != failed_days:
                                # 多日整批替换失败后逐日修复：本次成功覆盖的
                                # 日期从失败目标移除，剩余日期继续跟踪。
                                remaining.append({**failure,
                                                  "targets": sorted(leftover)})
                                continue
                            else:
                                resolved = False
                        else:
                            resolved = False
                    elif (call.name == "replace_itinerary_days"
                          and failed_days and failed_days <= success_days):
                        resolved = True
                    else:
                        resolved = (call.name == failed_tool
                                    and bool(failed_targets)
                                    and failed_targets <= success_targets)
                    if resolved:
                        continue
                    remaining.append(failure)
                if remaining:
                    receipts["unresolved_edit_failures"] = remaining
                else:
                    receipts.pop("unresolved_edit_failures", None)
            else:
                if not result.ok or not isinstance(content, Mapping):
                    continue
                if "requirements_version" not in content:
                    continue
                # 首次规划时工作稿为空：working_revision_id 为 None 也是有效
                # 的读取快照（证明模型已读取当前需求版本），必须记录。
                if revision is not None and (not isinstance(revision, str) or not revision):
                    continue
                receipts["read"] = {
                    "revision_id": revision,
                    "requirements_version": content.get("requirements_version"),
                }
                receipts["basis"] = dict(receipts["read"])
        if len(signatures) > _MAX_TRACKED_SIGNATURES:
            for stale in list(signatures)[:-_MAX_TRACKED_SIGNATURES]:
                signatures.pop(stale, None)
                signature_records.pop(stale, None)
        history = history_from_state(
            working, decode_call=_tool_call_from_dict,
            decode_result=_tool_result_from_dict,
        )
        # 落盘外置：模型可见历史里超阈值结果替换为预览（capture 只读
        # 工具引用 record_id、其余落盘 + read_spill 读回）；pending_tool_
        # results 与回执保持全量——此处替换只影响模型视图。
        history.append(tool_exchange_entry(
            content=str(working.get("pending_tool_content") or ""),
            calls=calls,
            results=apply_tool_spill(rt, ctx, results),
            continuation=working.get("pending_tool_continuation"),
        ))
        if reused_calls:
            identifiers: list[str] = []
            for identity in reused_calls:
                if len(json.dumps([*identifiers, identity], ensure_ascii=False)) > 1500:
                    continue
                identifiers.append(identity)
            history.append(system_note_entry(
                "本轮部分工具结果从已完成的执行回执恢复，并非重新查询；时效与来源沿用原结果，"
                "不能把旧天气或路线当成刚刚核实。恢复的call_id："
                + json.dumps(identifiers, ensure_ascii=False)
                + f"；共{len(reused_calls)}项。"))
        # 工具目录晋升：本步可信发现（search_tools matches / load_skill
        # tools）并入持久通道；目录 hash 变化时旧晋升整体作废（merge 内部
        # 归一）。catalog 未装配时短路（兼容直接构造）。
        catalog = getattr(rt, "tool_catalog", None)
        if catalog is not None:
            from Agent.runtime.tool_catalog import discovered_tools as _discovered

            current_hash = catalog_hash(catalog)
            merged = merge_promotions(
                working.get("promoted_tools"), _discovered(history),
                current_hash=current_hash)
            if merged != dict(working.get("promoted_tools") or {}):
                updates_promotion = {"promoted_tools": merged}
            else:
                updates_promotion = {}
        else:
            updates_promotion = {}
        updates: dict[str, Any] = {
            **updates_promotion,
            "pending_tool_results": [_tool_result_to_dict(r) for r in results],
            "prior_tool_calls": [_tool_call_to_dict(c) for c in calls],
            "model_history": _jsonable(history),
            "pending_calls": [],
            "tool_rounds": int(working.get("tool_rounds", 0)) + 1,
            "tool_failure_streaks": streaks,
            "tool_call_signatures": signatures,
            "tool_signature_record_ids": signature_records,
            "planning_active": planning_active,
            "planning_has_revision": planning_has_revision,
            "working_receipts": receipts,
            "batch_plan": {},
        }
        # 辅助审阅调用的用量并入同一 Run 计数。
        if rt.auxiliary is not None:
            aux_tokens, aux_steps = rt.auxiliary.drain()
            if aux_tokens or aux_steps:
                updates["total_tokens"] = int(working.get("total_tokens", 0)) + aux_tokens
                updates["model_steps"] = int(working.get("model_steps", 0)) + aux_steps
        return updates

    def _consume_ask_answer(self, working: dict, ctx: KernelContext) -> dict[str, Any]:
        """挂起答案消费（旧 ask_user 节点 resume 分支的等价物）。

        答案唯一来源是门面注入的 ``ctx.resume_answer``（新现场经
        Command(resume)、迁移现场经普通 invoke，同一入口）。缺失即
        fail-closed，绝不禁用交互静默继续。
        """
        payload = working.get("interaction")
        if not isinstance(payload, Mapping):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.CHECKPOINT_FAILURE,
                message="交互现场缺失（checkpoint 与挂起状态不一致）",
                run_id=ctx.run_id,
            )
        answer = ctx.resume_answer
        if answer is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.CHECKPOINT_FAILURE,
                message="挂起现场恢复缺少答案",
                run_id=ctx.run_id,
            )
        answer_text = _answer_text(answer)
        qa_history = [
            dict(item)
            for item in (working.get("interaction_history") or [])
            if isinstance(item, Mapping)
        ]
        qa_history.append({
            "prompt": str(payload.get("prompt") or ""),
            "answer": answer_text,
        })
        history = history_from_state(
            working, decode_call=_tool_call_from_dict,
            decode_result=_tool_result_from_dict,
        )
        history.append(interaction_entry(
            content=str(working.get("pending_interaction_content") or ""),
            prompt=str(payload.get("prompt") or ""),
            answer=answer_text,
        ))
        # 报告任务由阶段策略提供指导；非任务轮只给事实性恢复说明。
        if _lookup_task(ctx) is None:
            history.append(system_note_entry(
                "已从中断恢复，用户已回答澄清问题；本会话已查过的资料可用 "
                "read_thread_research 复用，避免重复查询同一内容。"))
        updates = {
            "user_input": answer_text,
            # 用户原话证据累积：本轮回答进入 Run 级证据序列（与
            # ``user_input`` 的"最新一轮"语义分离），早前轮次的 Ask
            # 回答不因新一轮 resume 而从来源判定中消失。
            "user_evidence_texts": list(working.get("user_evidence_texts")
                                        or []) + [answer_text],
            "interaction_history": qa_history,
            "model_history": _jsonable(history),
            "interaction": None,
            "deadline_nudged": False,
            "deadline": _extend_deadline_over_pause(working),
            "suspended_at": None,
            # 分段预算：用户回答 = 新段授权，段基线取当前累计值。
            "segment_token_base": int(working.get("total_tokens", 0)),
        }
        execution_context = getattr(ctx.rt, "execution_context", None)
        sync = (execution_context.get("interaction_working_plan_sync")
                if isinstance(execution_context, Mapping) else None)
        if isinstance(sync, Mapping):
            receipts = dict(working.get("working_receipts") or {})
            status = sync.get("status")
            if status == "needs_itinerary_review":
                receipts["requirements_review"] = {
                    "review_fields": list(sync.get("review_fields") or ()),
                    "changed_fields": list(sync.get("changed_fields") or ()),
                    "next_step": str(sync.get("next_step") or "")[:500],
                    "requirements_version": sync.get("requirements_version"),
                    **({"review_kind": sync.get("review_kind")}
                       if sync.get("review_kind") else {}),
                    **({"reason": sync.get("reason")} if sync.get("reason") else {}),
                }
                updates["working_receipts"] = receipts
                updates["planning_active"] = True
            elif status in {"reconciled", "not_applicable", "no_change"}:
                if receipts.pop("requirements_review", None) is not None:
                    updates["working_receipts"] = receipts
        return updates

    async def _prepare_context(self, working: dict, ctx: KernelContext) -> dict[str, Any]:
        """上下文准备（旧 context_step 的逐条对应；含阶段回执事务）。

        回执产出为 ``pack_output`` 增量信封——kill 在 finish 提交之后、
        检查点落盘之前时，恢复经 begin 命中缓存直接重放，不重复准备
        （也不重复计辅助费用）。
        """
        rt = ctx.rt
        prepare = getattr(rt.model, "prepare_context", None)
        if not callable(prepare):
            return {}
        _check_cancelled(ctx)
        stage_receipts = getattr(rt.tool_journal, "stage_receipts", None) if rt.tool_journal else None
        stage_version = working.get("stage_journal_version")
        receipt_key = None
        if stage_receipts is not None and stage_version == STAGE_VERSION:
            receipt_key = (ctx.run_id, "context_step", ctx.context_stage_step)
            fingerprint = _digest_state(working)
            try:
                cached = await stage_receipts.begin(
                    receipt_key, fingerprint=fingerprint, attempt_id=rt.execution_attempt)
            except HarnessRuntimeError:
                # kill 后开放回执：保留本阶段已发生的辅助费用（旧
                # retain_costs 的 context_step 分支——目标账本是 auxiliary）。
                await _retain_context_costs(ctx, receipt_key[2])
                raise
            if cached is not None:
                from Agent.runtime.stage_journal import unpack_output

                output = unpack_output(dict(working), cached)
                _validate_stage_output(dict(working), output, node="context_step")
                # 旧 cached 分支同款：时限已到不重放阶段结果。交由模型前
                # 闸门体面收尾，不能把已提交的阶段结果变成 FAILED。
                if _deadline(working) <= utc_now():
                    return {}
                return output
        output = await self._run_prepare_context(working, ctx)
        if receipt_key is not None:
            from Agent.runtime.stage_journal import pack_output

            try:
                await stage_receipts.finish(receipt_key, fingerprint=fingerprint,
                    attempt_id=rt.execution_attempt, output=pack_output(dict(working), output))
            except HarnessRuntimeError:
                raise
            except Exception:
                from Agent.runtime.stage_journal import stage_error

                raise stage_error("stage_commit_failed") from None
        return output

    async def _run_prepare_context(self, working: dict, ctx: KernelContext) -> dict[str, Any]:
        """上下文准备本体（无回执包装）。"""
        rt = ctx.rt
        prepare = getattr(rt.model, "prepare_context", None)
        if not callable(prepare):
            return {}
        _check_cancelled(ctx)
        task = _lookup_task(ctx)
        if task and task.status == "blocked":
            return {}
        deadline = _deadline(working)
        policy: dict[str, Any] = {}
        if task:
            if not working.get("task_policy_key"):
                deadline += timedelta(seconds=max(0, task.wall_seconds - rt.limits.wall_clock_deadline_seconds))
            policy = {"task_policy_key": task.key, "deadline": deadline.isoformat(),
                "model_step_limit": task.model_steps, "tool_round_limit": task.tool_rounds,
                "task_token_budget": task.token_budget, "task_output_tokens": task.output_tokens}
        total = int(working.get("total_tokens", 0))
        used = total if task else max(0, total - int(working.get("segment_token_base", 0)))
        remaining = _segment_budget(rt, working, task) - used
        steps = int(working.get("model_steps", 0))
        step_limit = task.model_steps if task else int(working.get("model_step_limit", rt.limits.max_model_steps))
        if remaining <= 0 or steps >= step_limit or deadline <= utc_now():
            return policy
        checkpoint = dict(working.get("conversation_context_checkpoint") or {})

        def event(payload):
            rt.projector.emit(run_id=ctx.run_id, thread_id=ctx.thread_id,
                type=EventType.CONTEXT_STATUS, payload=payload)

        base_output_limit = task.output_tokens if task else derived_output_limit(remaining)
        gate, capped_output_limit = _wall_clock_call_limits(rt, deadline, base_output_limit)
        if gate:
            # 剩余墙钟已不足安全收尾：不刷新上下文，也不发起任何辅助摘要调用；
            # 模型闸门会直接落可读收尾说明。
            return {**policy}
        provider_output_limit = resolve_provider_output_tokens(
            rt.model, capped_output_limit)
        prepare_tools = _save_window_tools(
            _stage_allowed_tools(rt, task),
            active=_save_window_active(rt, working, deadline))
        request = ModelRequest(thread_id=ctx.thread_id, run_id=ctx.run_id,
            actor_user_id=rt.actor_user_id, context=rt.context,
            user_input=str(working.get("user_input") or ""),
            **_request_history_fields(working, _current_task_note(task)),
            context_checkpoint=checkpoint, auxiliary_usage=rt.auxiliary,
            usage_receipts=rt.usage_receipts,
            remaining_model_steps=step_limit - steps, is_cancelled=rt.is_cancelled,
            context_event_sink=event, allowed_tools=prepare_tools,
            task_key=task.key if task else None,
            remaining_wall_clock_seconds=max(0, (deadline - utc_now()).total_seconds()),
            budget=ModelBudget(remaining, provider_output_limit,
                lambda receipt: _record_usage(rt, receipt, run_id=ctx.run_id,
                    thread_id=ctx.thread_id, model_step=steps + 1)))
        await prepare(request)
        _check_cancelled(ctx)
        tokens, extra_steps = rt.auxiliary.drain() if rt.auxiliary else (0, 0)
        return {**policy, "conversation_context_checkpoint": _jsonable(checkpoint),
                "total_tokens": total + tokens, "model_steps": steps + extra_steps}

    # ──────────────────────────────────────────────────────────────────
    # wrap_model_call
    # ──────────────────────────────────────────────────────────────────

    async def awrap_model_call(self, request, handler):
        from langchain.agents.middleware.types import ExtendedModelResponse

        ctx: KernelContext = request.runtime.context
        rt = ctx.rt
        state = dict(request.state)
        _check_cancelled(ctx)
        task = _lookup_task(ctx)
        if task and task.status == "blocked":
            # 权威业务停止：无需模型调用重新发现已耗尽的修复额度。语义随
            # AIMessage checkpoint 化，after_model 据此落账（崩溃安全）。
            return AIMessage(
                content=task.summary,
                response_metadata={"heritage_done": True, "heritage_note": task.summary,
                                   "heritage_terminal": {"operation_id": task.operation_id,
                                                         "business_outcome": "incomplete"},
                                   "heritage_blocked": True},
            )
        model_steps = int(state.get("model_steps", 0))
        model_step_limit = (task.model_steps if task else
                            int(state.get("model_step_limit", rt.limits.max_model_steps)))
        _scope_stage(ctx, state, "model_step", model_steps)
        rt = ctx.rt
        deadline = _deadline(state)
        if utc_now() > deadline:
            # 步骤之间（例如工具批或归档提交）耗尽墙钟：与调用前闸门同一
            # 体面收尾口径，不能把已提交的成果/恢复契约落成 FAILED。
            note = _wall_clock_gate_note(task, state)
            terminal = _gate_terminal_payload(task)
            saved_task = task is not None and task.status in SAVED_TASK_STATUSES
            return AIMessage(content=note, response_metadata={
                "heritage_done": True, "heritage_note": note,
                "heritage_terminal": terminal,
                **({} if saved_task else {"heritage_budget_exhausted": True})})
        _check_limits(rt, run_id=ctx.run_id, model_steps=model_steps,
                      model_step_limit=model_step_limit, deadline=deadline,
                      total_tokens=int(state.get("total_tokens", 0)),
                      check_wall_clock=False)
        # 归档前置同步 + ahead 检查（旧 recorded_stage 对 durable 阶段的
        # 语义：归档领先于状态即 corruption，先于模型调用拦截）。
        archived = sync_execution_archive(ctx, state,
                                          state.get("model_history") or [])
        if archived > len(state.get("model_history") or []):
            from Agent.runtime.execution_archive import archive_error

            raise archive_error("archive_ahead")
        # 阶段回执（旧 recorded_stage 的 model_step 事务收口）：协议版本
        # fail-closed；begin 命中缓存 → 重放响应（不重调模型）；finish 失败
        # → 保留已发生成本并归一为 stage_commit_failed（不泄漏底层异常）。
        stage_receipts = getattr(rt.tool_journal, "stage_receipts", None) if rt.tool_journal else None
        stage_version = state.get("stage_journal_version")
        if stage_receipts is not None and stage_version is not None and (
                type(stage_version) is not int or stage_version != STAGE_VERSION):
            from Agent.runtime.stage_journal import stage_error

            raise stage_error("stage_identity_mismatch")
        receipt_key = None
        if stage_receipts is not None and stage_version == STAGE_VERSION:
            from Agent.runtime.stage_journal import stage_error

            receipt_key = (ctx.run_id, "model_step", model_steps)
            fingerprint = _digest_state(state)
            try:
                cached = await stage_receipts.begin(
                    receipt_key, fingerprint=fingerprint, attempt_id=rt.execution_attempt)
            except HarnessRuntimeError:
                await _retain_stage_costs(ctx, model_steps + 1)
                raise
            if cached is not None:
                # 只重放通过校验的回执，损坏时保留用量并停止。
                from Agent.runtime.stage_journal import stage_error, unpack_output

                replay_state = dict(state)
                try:
                    output = unpack_output(replay_state, cached)
                    _validate_stage_output(replay_state, output, node="model_step")
                except HarnessRuntimeError:
                    await _retain_stage_costs(ctx, model_steps + 1)
                    raise
                message = _replay_ai_message(output)
                if message is None:
                    await _retain_stage_costs(ctx, model_steps + 1)
                    raise stage_error("stage_receipt_invalid")
                from langchain.agents.middleware.types import ModelResponse

                return ExtendedModelResponse(
                    model_response=ModelResponse(result=[message]),
                    command=Command(update={
                        key: output[key] for key in
                        ("model_steps", "total_tokens", "task_finalizing",
                         "deadline_nudged",
                         "tool_failure_nudged", "no_progress_nudged",
                         "loop_warning_pending",
                         "conversation_context_checkpoint")
                        if key in output}),
                )
            ctx.stage_receipt_pending = (receipt_key, fingerprint)
        else:
            ctx.stage_receipt_pending = None
        # 分段预算分级处置：超过 100% 在调模型之前体面落地；任务进行
        # 收尾预留提示；非任务在 80% 提示收尾。
        total_tokens = int(state.get("total_tokens", 0))
        segment_used = max(0, total_tokens - int(state.get("segment_token_base", 0)))
        token_budget = _segment_budget(rt, state, task)
        if task:
            segment_used = total_tokens
        if segment_used > token_budget:
            note = _budget_exhausted_note(task, state)
            terminal = _gate_terminal_payload(task)
            saved_task = task is not None and task.status in SAVED_TASK_STATUSES
            return AIMessage(content=note, response_metadata={
                "heritage_done": True, "heritage_note": note,
                "heritage_terminal": terminal,
                # 无任务预算收尾同样是"预算中断"（≠业务完成）：标记随
                # state 落库，下一次「继续」据此恢复规划段预算；已保存
                # 任务不再追记预算中断/结算。
                **({} if saved_task else {"heritage_budget_exhausted": True})})
        base_output_limit = (task.output_tokens if task
                             else derived_output_limit(max(0, token_budget - segment_used)))
        wall_gate, wall_output_limit = _wall_clock_call_limits(
            rt, deadline, base_output_limit)
        if wall_gate:
            note = _wall_clock_gate_note(task, state)
            terminal = _gate_terminal_payload(task)
            saved_task = task is not None and task.status in SAVED_TASK_STATUSES
            return AIMessage(content=note, response_metadata={
                "heritage_done": True, "heritage_note": note,
                "heritage_terminal": terminal,
                **({} if saved_task else {"heritage_budget_exhausted": True})})
        provider_output_limit = resolve_provider_output_tokens(
            rt.model, wall_output_limit)
        finalizing = bool(task and (
            token_budget - total_tokens <= task.reserve_tokens
            or model_step_limit - model_steps <= task.reserve_steps
            or (deadline - utc_now()).total_seconds() <= task.reserve_seconds))
        # 收紧只服务普通问答（无状态、无规划/工作稿上下文）。规划/改稿一旦
        # 进入 planning_active（含规划技能、草稿/工作稿读写与编辑工具回执），
        # 工具面必须保留到硬预算门/收尾预留；否则未完成的保存、条件核对或
        # 修改会被提前关闭工具并按正常完成收尾，丢失 incomplete 恢复契约。
        # 报告的收尾由 TaskContract.finalizing 独立治理，不进入此分支。
        budget_tight = (
            not task and not finalizing
            and not state.get("planning_active")
            and not state.get("working_receipts")
            and _budget_tight_for_next_tool_round(
                rt, token_budget=token_budget,
                segment_used=segment_used))
        if finalizing:
            # 阶段感知：报告任务禁改稿时，收尾注记不能教模型使用被禁工具。
            # 以 TaskContract 自己的工具面为唯一判据，不按任务名硬编码。
            can_edit = not (task and task.allowed_tools
                            and not EDIT_TOOL_NAMES.intersection(task.allowed_tools))
            edit_step = (
                "用 update_activity 逐项修正具体冲突（每次只改一处，失败按返回的 "
                "next_step 修正一次，不重建整天、不重新研究）"
                if can_edit else
                "按 repair_feedback 只修正 notes 表达（本阶段不能修改工作稿；"
                "工作稿缺口如实标注并结束本次报告）")
            budget_nudge = system_note_entry(
                "进入收尾预留：停止非关键研究和拓展，只做三件事——读取当前工作稿；"
                + edit_step + "；调用 save_travel_report 保存完整攻略。"
                "来源确实变化时才用 begin_report_task + supersedes_operation_id 重绑定，保持 "
                "purpose/core_requirements 不变。不能把未完成任务说成成功；辅助未知可如实标注，"
                "核心缺口必须保留。")
        elif budget_tight:
            budget_nudge = system_note_entry(
                "本轮可用处理预算不足以再支撑一轮工具后的模型调用，本轮不提供工具调用。"
                "请不要再检索或扩展内容：直接基于已经拿到的资料给用户一个完整、简明的回答，"
                "已确认的事实与尚未核实的部分如实说明；确实未完成时提示用户回复继续。")
        elif not task and segment_used > int(token_budget * 0.8):
            budget_nudge = system_note_entry(
                "处理预算将尽：不要再发起新的工具调用或扩展内容；用最短的"
                "话收尾——确认已记录的条件，并告知用户可直接继续对话。")
        else:
            budget_nudge = None
        # 非任务轮（普通对话/规划）的墙钟收尾提示：与任务收尾预留同一
        # 思想，避免把全部时间耗在检索上而没有保存/回复机会。每 Run 一次。
        deadline_nudge = None
        if (not budget_tight and task is None and not state.get("deadline_nudged")
                and (state.get("planning_active") or int(state.get("tool_rounds", 0)) > 0)):
            remaining_seconds = (deadline - utc_now()).total_seconds()
            reserve_seconds = _continuation_reserve_seconds(rt)
            if remaining_seconds <= reserve_seconds:
                deadline_nudge = system_note_entry(
                    "本轮剩余时间不多：不要开始新的检索或扩展内容；优先把已确认的"
                    "安排保存下来并给用户简短结论，确实来不及的部分如实说明。")
        # 循环警告随模型节点消费和清空，调用与结果的原始历史保持成对。
        loop_pending = str(state.get("loop_warning_pending") or "")
        # 工具失败止损 + 无进展研究（有界提示）。
        failure_streaks = dict(state.get("tool_failure_streaks") or {})
        failure_nudged = set(state.get("tool_failure_nudged") or [])
        failure_notes: list[dict[str, Any]] = []
        for tool_name, streak in failure_streaks.items():
            count = int(streak)
            if count < _TOOL_FAILURE_NUDGE_THRESHOLD or tool_name in failure_nudged:
                continue
            descriptor = rt.executor.get_descriptor(tool_name)
            if descriptor is not None and descriptor.mutation_scope:
                failure_notes.append(system_note_entry(
                    f"写入工具 {tool_name} 已连续失败 {count} 次。不要改用其他写入工具，"
                    "也不要重发整份草稿/全量提案；只按返回的字段、活动位置和错误类型修一处。"
                    "若整日或整稿被拒，先提交能通过的部分，再单独提交修正后的失败部分。"))
            else:
                failure_notes.append(system_note_entry(
                    f"工具 {tool_name} 已连续失败 {count} 次，应根据返回的错误类型判断原因。"
                    "不要继续并行或立即重试它：改用其他工具、换一种查法，或基于已有"
                    "信息继续；如果它决定结论，如实告诉用户该项暂时查不到。"))
            failure_nudged.add(tool_name)
        progress_notes, progress_nudged = _progress_notes(state, task)
        loop_note = [system_note_entry(loop_pending)] if loop_pending else []
        if budget_tight:
            # 工具面已关闭：只保留收尾强提示，不再注入“请调用工具保存/重试”
            # 等不可执行指令，避免模型在最后一轮犹豫或编造已保存。
            request_notes = [budget_nudge] if budget_nudge else []
        else:
            request_notes = ([budget_nudge] if budget_nudge else []) + (
                [deadline_nudge] if deadline_nudge else []) + loop_note + failure_notes + progress_notes
        # 任务状态每步注入（临时注，不进持久历史）。
        request_notes = _current_task_note(task) + request_notes
        planning_active = bool(state.get("planning_active"))
        stream_visible = _visible_stream_active(task=task, planning_active=planning_active)
        # C-a：已查资料摘要（跨 Run 研究记录的紧凑索引）。规划阶段每步
        # 注入，让模型直接复用已有查询与 record_id，避免反复 read_thread_research；
        # 摘要折叠重复查询并保留可用性/时间，rt 缓存会在新研究记录落库后失效。
        model_steps_now = int(state.get("model_steps", 0))
        if not budget_tight and task is None and (model_steps_now <= 3
                or (planning_active and model_steps_now % 5 == 0)):
            digest_note = _research_digest_note(ctx)
        else:
            digest_note = None
        if digest_note:
            request_notes.append(system_note_entry(digest_note))
        # A′执行事实（纯回执派生）：当前工作成果/本轮写入与未消解失败/剩余
        # 时间。让模型不回读自身记录也知道进度，资源有限时优先保住已有价值。
        facts_note = (None if task is not None or budget_tight
                      else _execution_facts_note(state, deadline))
        if facts_note:
            request_notes.append(system_note_entry(facts_note))
        save_window = (False if budget_tight
                       else _save_window_active(rt, state, deadline))
        if save_window:
            request_notes.append(system_note_entry(
                "〔先保存再研究〕本轮已用超过一半时间且尚无已保存行程："
                "研究类工具暂时收起。请立即用编辑工具保存当前可用框架"
                "（缺口可留待核实，不要保存空白占位），保存成功后再继续补充。"))

        logical_call_id = digest([ctx.run_id, "model", rt.execution_attempt, model_steps])
        # 跟踪模型调用中尚无终态回执的预留，用于失败后的保守记账。
        abandoned: dict[str, int] = {}
        carried = 0

        def record_model_usage(receipt):
            # 记录每次供应方调用的回执，供正常结算及失败后的费用恢复。
            rt.projector.emit(run_id=ctx.run_id, thread_id=ctx.thread_id,
                type=EventType.MODEL_USAGE,
                payload={**receipt, "model_step": model_steps + 1,
                         "logical_call_id": logical_call_id})
            if rt.usage_receipts is not None:
                rt.usage_receipts.record(receipt)
            phase = receipt.get("phase")
            call_id = receipt.get("call_id")
            if isinstance(call_id, str) and call_id:
                if phase in {"reserved", "unknown"}:
                    abandoned.setdefault(call_id, int(receipt.get("reserved_tokens") or 0))
                elif phase in {"settled", "exceeded"}:
                    abandoned.pop(call_id, None)

        visible = VisibleTextRedactor()
        ctx.visible = visible

        def emit_stream_delta(text: str) -> None:
            safe = visible.feed(text)
            if safe:
                rt.projector.emit(run_id=ctx.run_id, thread_id=ctx.thread_id,
                    type=EventType.CONTENT_DELTA, payload={"text": safe})

        def emit_thinking_delta(text: str) -> None:
            rt.projector.emit(run_id=ctx.run_id, thread_id=ctx.thread_id,
                type=EventType.THINKING_DELTA, payload={"text": text})

        our_request = ModelRequest(
            context_prepared=True,
            context_checkpoint=dict(state.get("conversation_context_checkpoint") or {}),
            auxiliary_usage=rt.auxiliary,
            remaining_model_steps=model_step_limit - model_steps,
            is_cancelled=rt.is_cancelled,
            context_event_sink=lambda payload: rt.projector.emit(
                run_id=ctx.run_id, thread_id=ctx.thread_id,
                type=EventType.CONTEXT_STATUS, payload=payload),
            budget=ModelBudget(remaining_tokens=token_budget - segment_used,
                max_output_tokens=provider_output_limit,
                record=record_model_usage),
            thread_id=ctx.thread_id,
            run_id=ctx.run_id,
            actor_user_id=rt.actor_user_id,
            context=rt.context,
            user_input=str(state.get("user_input", "")),
            **_request_history_fields(state, request_notes),
            remaining_wall_clock_seconds=max(
                0.0, (deadline - utc_now()).total_seconds()),
            usage_receipts=rt.usage_receipts,
            allowed_tools=(() if budget_tight else _save_window_tools(
                _stage_allowed_tools(rt, task), active=save_window)),
            task_key=task.key if task else None,
            stream_sink=(emit_stream_delta if stream_visible else None),
            thinking_sink=(emit_thinking_delta if rt.expose_thinking else None),
        )
        ctx.current_model_request = our_request
        # 上一批工具结果未配对时停止，避免把残缺历史交给模型。
        dangling = _dangling_tool_call_ids(state)
        if dangling:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="检测到未闭合的工具调用，已停止；请重试或新开对话",
                run_id=ctx.run_id,
                details={"tool_call_ids": dangling[:8]},
            )
        overflow_retried = False
        overflow_checkpoint = None
        prepare = getattr(rt.model, "prepare_context", None)
        try:
            result = await handler(request)
        except HarnessRuntimeError as error:
            if (error.code is not ErrorCode.RUN_LIMIT_EXCEEDED
                    or error.error.message != RESERVATION_SHORTFALL_MESSAGE):
                # 供应方确认超出上下文窗口时，压缩后重试一次，并汇入同一次模型步记账。
                if (hasattr(error, "kind")
                        and error.kind is ModelProviderFailureKind.CONTEXT_OVERFLOW
                        and not overflow_retried and callable(prepare)):
                    overflow_retried = True
                    # 把失败尝试的预留结转给重试，避免丢失或重复计费。
                    carried += sum(abandoned.values())
                    abandoned.clear()
                    await prepare(our_request, force=True)
                    # 恢复用的压缩结果随本次模型步提交。
                    overflow_checkpoint = our_request.context_checkpoint
                    ctx.current_model_request = our_request
                    result = await handler(request)
                elif task_saved_before_provider_failure(
                        task, error,
                        has_pending_work=bool(state.get("pending_calls")
                                              or state.get("batch_plan"))):
                    # 报告已持久化且没有待执行工具/待结算批次；provider
                    # 失败只发生在最后的非必要回复阶段。保留已发生成本，
                    # 用任务摘要作为终态可见正文；其他失败仍走原失败路径。
                    await _retain_stage_costs(ctx, model_steps + 1)
                    note = task_terminal_content(task, "")
                    return AIMessage(content=note, response_metadata={
                        "heritage_done": True, "heritage_note": note,
                        "heritage_terminal": {
                            "operation_id": task.operation_id,
                            "business_outcome": task.status,
                            "assessment": task.status,
                        },
                    })
                elif _wall_clock_deadline_error(error):
                    # 模型调用中途撞上墙钟截止点：不是供应方故障，按与调用前
                    # 闸门相同的“时间不足”口径体面收尾（已保存成果保留、已
                    # 发生费用记入账本），避免整轮落成 FAILED 或丢失终态说明。
                    await _retain_stage_costs(ctx, model_steps + 1)
                    note = _wall_clock_gate_note(task, state)
                    terminal = _gate_terminal_payload(task)
                    saved_task = task is not None and task.status in SAVED_TASK_STATUSES
                    return AIMessage(content=note, response_metadata={
                        "heritage_done": True, "heritage_note": note,
                        "heritage_terminal": terminal,
                        **({} if saved_task else {
                            "heritage_budget_exhausted": True,
                            "heritage_deadline_timeout": True,
                        })})
                else:
                    await _retain_stage_costs(ctx, model_steps + 1)
                    raise
            else:
                note = _budget_exhausted_note(task, state)
                terminal = _gate_terminal_payload(task)
                saved_task = task is not None and task.status in SAVED_TASK_STATUSES
                return AIMessage(content=note, response_metadata={
                    "heritage_done": True, "heritage_note": note,
                    "heritage_terminal": terminal,
                    # 预留不足的体面收尾：未保存任务按预算中断；已保存成果不被降级。
                    **({} if saved_task else {"heritage_budget_exhausted": True})})
        # 模型响应、用量和任务限额随同一节点更新提交。
        response_view = _pack_response(result)
        # 备用模型响应保留降级原因，主服务故障沿既有失败路径结算。
        degraded_code = response_view["response_metadata"].get(
            "heritage_degraded_error_code")
        if degraded_code:
            await _retain_stage_costs(ctx, model_steps + 1)
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.MODEL_PROVIDER_UNAVAILABLE,
                message="主模型服务不可用，降级响应未作为正常结果，Run 已停止",
                run_id=ctx.run_id,
                details={"degraded_error_code": str(degraded_code)})
        usage = int(response_view["response_metadata"].get("heritage_token_usage") or 0)
        aux_tokens, aux_steps = rt.auxiliary.drain() if rt.auxiliary else (0, 0)
        model_step_update: dict[str, Any] = {
            "model_steps": model_steps + 1 + aux_steps,
            "total_tokens": int(state.get("total_tokens", 0)) + usage + aux_tokens
                + carried,
            "task_finalizing": finalizing,
            "deadline_nudged": bool(state.get("deadline_nudged")) or deadline_nudge is not None,
            "tool_failure_nudged": sorted(failure_nudged),
            "no_progress_nudged": list(progress_nudged),
        }
        if loop_pending:
            model_step_update["loop_warning_pending"] = ""
        if overflow_retried and overflow_checkpoint is not None:
            model_step_update["conversation_context_checkpoint"] = _jsonable(
                overflow_checkpoint)
        if task:
            model_step_update.update({
                "task_policy_key": task.key,
                "deadline": deadline.isoformat(),
                "model_step_limit": task.model_steps,
                "tool_round_limit": _tool_round_limit(rt, state, task),
                "task_token_budget": task.token_budget,
                "task_output_tokens": task.output_tokens,
            })
        # 阶段回执提交：产出与 Command **同一份**状态增量 + 响应信封；
        # finish 失败保留已发生成本并归一为 stage_commit_failed（与旧
        # recorded_stage 同 containment 语义）。
        pending_receipt = getattr(ctx, "stage_receipt_pending", None)
        if pending_receipt is not None and stage_receipts is not None:
            receipt_key, fingerprint = pending_receipt
            try:
                await stage_receipts.finish(receipt_key, fingerprint=fingerprint,
                    attempt_id=rt.execution_attempt,
                    output=_pack_stage_output(state, {
                        **model_step_update,
                        "response": response_view,
                    }))
            except HarnessRuntimeError:
                await _retain_stage_costs(ctx, model_steps + 1)
                raise
            except Exception:
                await _retain_stage_costs(ctx, model_steps + 1)
                from Agent.runtime.stage_journal import stage_error

                raise stage_error("stage_commit_failed") from None
        return ExtendedModelResponse(
            model_response=result,
            command=Command(update=model_step_update),
        )

    # ──────────────────────────────────────────────────────────────────
    # after_model
    # ──────────────────────────────────────────────────────────────────

    async def aafter_model(self, state, runtime):
        """模型后投影/分支 + 归档尾同步。

        尾同步对齐旧图每个 durable 阶段各同步一次的节奏（本步写入的
        model_history 落归档；ask/tools 早退分支同步既有历史——幂等）。
        """
        updates = await self._after_model(state, runtime) or {}
        ctx: KernelContext = runtime.context
        history = updates.get("model_history")
        if history is None:
            history = state.get("model_history") or []
        if history:
            sync_execution_archive(ctx, state, history)
        return updates or None

    async def _after_model(self, state, runtime):
        ctx: KernelContext = runtime.context
        rt = ctx.rt
        messages = state.get("messages") or []
        last = messages[-1] if messages else None
        if not isinstance(last, AIMessage):
            return None
        view = response_view_from_message(last)
        meta = dict(last.response_metadata or {})
        task = _lookup_task(ctx)
        updates: dict[str, Any] = {}
        planning_active = task is None and bool(state.get("planning_active"))
        truncated = view["finish_reason"] == "length"
        # 报告任务与规划上下文的终答在投影前需按回执核对事实，因此关闭可见
        # sink 由此处整段投影；普通对话维持流式。provider 的 streamed 只
        # 表示传输方式，不能证明已投影。
        stream_visible = _visible_stream_active(
            task=task, planning_active=planning_active)
        streamed_to_user = bool(view["streamed"]) and stream_visible
        # 迁移投影的结构消息（heritage_projected）已由旧 model_step 投影过同文。
        projected = bool(meta.get("heritage_projected"))

        # 模型节点可在实际调用之前结束，此时沿用节点附带的终态。
        if meta.get("heritage_note") is not None:
            _check_cancelled(ctx)
            note = str(meta.get("heritage_note") or "")
            if rt.pending_model_usage is not None:
                # 调用中断/任务已保存后收尾：预留回执可能已由
                # _retain_stage_costs 记入 pending 账本，这里并入本轮真实
                # 用量，避免预算账本漏记（正常完成路径 pending 为空则无影响）。
                pending_tokens, pending_steps = rt.pending_model_usage.drain()
                if pending_tokens or pending_steps:
                    updates["total_tokens"] = int(state.get("total_tokens", 0)) + pending_tokens
                    updates["model_steps"] = int(state.get("model_steps", 0)) + pending_steps
            if meta.get("heritage_budget_exhausted"):
                outcome = _interrupted_terminal_payload(
                    planning_active=bool(planning_active), truncated=False,
                    budget_exhausted=True)
                if outcome:
                    updates["terminal_payload"] = outcome
            rt.projector.emit(run_id=ctx.run_id, thread_id=ctx.thread_id,
                type=EventType.CONTENT_DELTA, payload={"text": redact_visible_text(note)})
            content_parts = list(state.get("content_parts") or []) + [redact_visible_text(note)]
            updates["content_parts"] = content_parts
            if "terminal_payload" not in updates and meta.get("heritage_terminal") is not None:
                updates["terminal_payload"] = dict(meta["heritage_terminal"])
            # 预算中断标记（任何任务的预算收尾；≠业务完成）：随 state 落库，
            # 门面投影到 LoopResult → RecoveryState，「继续」Run 据此恢复
            # 规划段预算；正常完成/任务阻断不带此标记。
            if meta.get("heritage_budget_exhausted"):
                updates["budget_exhausted"] = True
            # 预算耗尽分支做业务结算（incomplete）；任务阻断分支不做——
            # 阻断是权威业务停止，非预算事件（与旧图两分支语义一致）。
            if task and meta.get("heritage_budget_exhausted"):
                rt.task_policy.settle(run_id=ctx.run_id, actor_user_id=rt.actor_user_id,
                    execution_token=(rt.execution_context or {}).get("_run_execution_token"),
                    status="incomplete", error_code="RUN_LIMIT_EXCEEDED")
            return updates

        # 模型节点已经记账，此处只读取已提交用量。
        model_steps = int(state.get("model_steps", 0))
        total_tokens = int(state.get("total_tokens", 0))
        # 规划保存后仍有核心缺口且模型准备直接收尾：先不投影这条终答，
        # 给一次核对提醒后再决定是否收尾（与 task 完成提醒同型）。
        planning_gap_pending = bool(
            task is None and planning_active and view["done"]
            and not view["tool_calls"] and not truncated and not projected
            and _planning_gaps_nudge_text(state)
            and not _nudge_used(state, "planning_gaps")
            and _can_continue_one_more_step(
                rt, state, model_steps=model_steps, total_tokens=total_tokens))
        requirements_review_pending = bool(
            task is None and planning_active and view["done"]
            and not view["tool_calls"] and not truncated and not projected
            and _planning_review_nudge_text(state)
            and _can_continue_one_more_step(
                rt, state, model_steps=model_steps, total_tokens=total_tokens))
        planning_wait_pending = planning_gap_pending or requirements_review_pending

        # 一次响应的 assistant 文本可能和 tool_calls / interaction 同时存在；
        # 先保存并投影文本（流式已发增量则不重发）。迁移投影的结构消息
        # （heritage_projected）不再投影——旧 model_step 已投影过同文。
        if (view["content"] and not projected and not planning_wait_pending
                and (task is None or view["request_interaction"])
                and not (truncated and (planning_active or task))):
            # 模型正文声称已保存/已修改但本 Run 没有对应成功回执时，追加
            # 确定性事实说明（不替换模型有用回答，不虚构改动细节）。
            content_for_visible = view["content"]
            if task is None and (planning_active or state.get("working_receipts")):
                receipts = state.get("working_receipts")
                correction = visible_claim_correction(
                    content_for_visible,
                    receipts if isinstance(receipts, Mapping) else {})
                if correction:
                    text = str(content_for_visible).rstrip()
                    content_for_visible = (text + "\n\n" + correction) if text else correction
            visible = ctx.visible if isinstance(ctx.visible, VisibleTextRedactor) else VisibleTextRedactor()
            # Provider 的 streamed 只是传输方式；核对/报告路径关闭了可见
            # sink，这些路径即使 streamed=True 也必须整段缓冲后投影。
            if not streamed_to_user:
                safe = visible.feed(content_for_visible)
                if safe:
                    rt.projector.emit(run_id=ctx.run_id, thread_id=ctx.thread_id,
                        type=EventType.CONTENT_DELTA, payload={"text": safe})
            tail = visible.flush()
            if tail:
                rt.projector.emit(run_id=ctx.run_id, thread_id=ctx.thread_id,
                    type=EventType.CONTENT_DELTA, payload={"text": tail})
            visible_content = visible.text or redact_visible_text(content_for_visible)
            # 整段都是开头过程叙述（如「我先看看条件」）时守卫会丢掉全部
            # 正文——不能往 content_parts 塞空串，否则 Transcript 里多一条
            # 空白气泡。
            if visible_content:
                updates["content_parts"] = (
                    list(state.get("content_parts") or []) + [visible_content])

        # 兜底：本轮有成功保存回执但终答仍无任何正文时，用回执的权威
        # 保存表述收尾，保证用户看到确认而不是沉默；不编造改动细节。
        _parts_now = updates.get(
            "content_parts", list(state.get("content_parts") or []))
        if (not _parts_now and not truncated and not planning_wait_pending
                and view.get("done") and not view.get("tool_calls")):
            _receipts = state.get("working_receipts")
            _receipts = _receipts if isinstance(_receipts, Mapping) else {}
            _write = _receipts.get("write")
            _stmt = _write.get("saved_statement") if isinstance(_write, Mapping) else None
            if (_receipts.get("write_status") == "ok"
                    and isinstance(_stmt, str) and _stmt.strip()):
                text = _stmt.strip().split("；")[0].strip()
                rt.projector.emit(run_id=ctx.run_id, thread_id=ctx.thread_id,
                                  type=EventType.CONTENT_DELTA, payload={"text": text})
                updates["content_parts"] = [text]

        if truncated:
            _check_cancelled(ctx)
            continuations = int(state.get("length_continuations") or 0)
            # 报告任务是单次整篇保存：正文或 save_travel_report 参数被单步
            # 输出上限截断时，工具不会执行、报告尚未保存。直接在任务内重试
            # 一次并明确要求压缩下一次正文；不能把“未执行的截断工具调用”
            # 当成报告业务失败，也不能把半截正文展示给用户。
            report_retry = (
                task is not None
                and str(getattr(task, "key", "") or "") == "report"
                and str(getattr(task, "status", "") or "") == "pending"
                and continuations < 2
                and _can_continue_one_more_step(
                    rt, state, model_steps=model_steps, total_tokens=total_tokens,
                    task=task))
            if report_retry:
                history = history_from_state(
                    state, decode_call=_tool_call_from_dict,
                    decode_result=_tool_result_from_dict)
                if view["content"] and not (
                        history and history[-1].get("kind") == "assistant"
                        and history[-1].get("content") == view["content"]):
                    history.append(assistant_entry(
                        view["content"], continuation=view["continuation"]))
                truncated_names = [
                    str(call.get("name") if isinstance(call, Mapping)
                        else getattr(call, "name", "") or "")
                    for call in view["tool_calls"]
                ]
                if view["tool_calls"] and "save_travel_report" not in truncated_names:
                    tool_label = "、".join(
                        name for name in truncated_names if name) or "工具"
                    note = (
                        f"上一条响应在调用 {tool_label} 时因单步输出上限被截断，"
                        "工具未执行。请不要重复已输出的内容；下一次压缩输出长度后"
                        "重新完整调用所需工具，报告尚未保存时最终须以完整 "
                        "save_travel_report 调用落库。")
                else:
                    note = (
                        "上一条响应在准备调用 save_travel_report 时因单步输出上限"
                        "被截断，工具未执行、报告未保存。请不要重复已输出的内容；"
                        "下一次把报告正文压缩到单步可完整输出的长度，保留总览、"
                        "逐日解说要点与关键风险，删去重复铺陈，然后重新完整调用 "
                        "save_travel_report。"
                        if view["tool_calls"] else
                        "上一条报告回复因长度上限未写完。请不要重复已经输出的内容，"
                        "从中断处继续前先压缩后续篇幅；报告尚未保存，最终须以完整 "
                        "save_travel_report 调用落库。")
                history.append(system_note_entry(note))
                retry_update: dict[str, Any] = {
                    "model_history": _jsonable(history),
                    # 任务路径关闭了可见流；半截报告正文不得作为用户消息投影。
                    "content_parts": list(state.get("content_parts") or []),
                    "length_continuations": continuations + 1,
                    "jump_to": "model",
                }
                if view["tool_calls"] and getattr(last, "id", None):
                    # 截断的工具调用从未进入 tool 执行，也不得作为悬空调用
                    # 留在 LC 结构消息里；从结构视图移除，原文仍保存在
                    # model_history 的 assistant 条目中供模型看见已写部分。
                    retry_update["messages"] = [RemoveMessage(id=last.id)]
                return retry_update
            # 纯对话长度触顶先自动续写（最多 2 次）：保留已生成正文并投影，
            # 再让模型从中断处继续；任务路径的未完整工具调用不进入通用续写。
            if (task is None and not view["tool_calls"] and continuations < 2
                    and _can_continue_one_more_step(
                        rt, state, model_steps=model_steps, total_tokens=total_tokens,
                        task=task)):
                # 纯对话路径上方通用投影可能已投影本段正文：优先复用
                # updates，避免对同一 redactor 二次 feed 造成双投影。
                parts = updates.get("content_parts")
                if parts is None:
                    parts = _project_final_answer(
                        rt, ctx, state, view, projected=projected,
                        streamed_to_user=streamed_to_user)
                history = history_from_state(
                    state, decode_call=_tool_call_from_dict,
                    decode_result=_tool_result_from_dict)
                # 历史里补上被截断的原文（模型须先看见已写部分才能续写）。
                if view["content"] and not (
                        history and history[-1].get("kind") == "assistant"
                        and history[-1].get("content") == view["content"]):
                    history.append(assistant_entry(
                        view["content"], continuation=view["continuation"]))
                history.append(system_note_entry(
                    "上一条回复因长度上限未写完。请不要重复已经输出的内容，"
                    "从中断处继续完成剩余部分；接近结尾时直接收尾。"))
                return {"model_history": _jsonable(history), "content_parts": parts,
                        "length_continuations": continuations + 1,
                        "jump_to": "model"}
            note = ("回复达到长度上限，未能完整输出。" if not continuations
                    else "回复达到长度上限，仍未写完，可直接说继续。")
            terminal = _interrupted_terminal_payload(
                planning_active=bool(planning_active), truncated=True)
            if task:
                note = task_terminal_content(task, note)
                terminal = {"operation_id": task.operation_id,
                            "business_outcome": "incomplete" if task.status == "pending" else task.status}
                if task.status in SAVED_TASK_STATUSES:
                    terminal["assessment"] = task.status
            parts = updates.get("content_parts")
            if parts is None:
                # 未投影过的截断正文在终态前补投影（与声明失败分支同口径：
                # 正文照常保留，系统说明追加在后），任务路径维持原口径。
                parts = (list(state.get("content_parts") or []) if task is not None
                         else _project_final_answer(
                             rt, ctx, state, view, projected=projected,
                             streamed_to_user=streamed_to_user))
            text = "\n\n" + note if parts else note
            rt.projector.emit(run_id=ctx.run_id, thread_id=ctx.thread_id,
                              type=EventType.CONTENT_DELTA, payload={"text": text})
            return {"content_parts": parts + [text], "terminal_payload": terminal, "jump_to": "end"}

        # 需要用户回答时挂起，本响应中的普通工具不执行。
        if view["request_interaction"]:
            _check_cancelled(ctx)
            ask_args = next(call["arguments"] for call in view["tool_calls"]
                            if call["name"] == ASK_USER_TOOL_NAME)
            interaction_count = int(state.get("interaction_count") or 0)
            if interaction_count >= _MAX_INTERACTIONS_PER_RUN:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.RUN_LIMIT_EXCEEDED,
                    message=(f"达到单 Run 交互轮数上限 {_MAX_INTERACTIONS_PER_RUN}"),
                    run_id=ctx.run_id,
                )
            # T3：题目列表（空=单题旧形态）+ 两道护栏（每批/每 Run 题数）。
            raw_questions = list(ask_args.get("questions") or [])
            if raw_questions:
                try:
                    specs = normalize_questions(
                        raw_questions,
                        max_questions=int(getattr(
                            rt.limits, "interaction_max_questions_per_batch", 4)))
                except InteractionAnswersInvalid as error:
                    raise HarnessRuntimeError.from_error(
                        code=ErrorCode.VALIDATION_ERROR,
                        message=f"提问参数不合法：{error.reason}",
                        run_id=ctx.run_id,
                        details={"reason": error.reason},
                    ) from None
                questions_payload = [spec.to_payload() for spec in specs]
            else:
                questions_payload = []
            questions_before = int(state.get("question_count") or 0)
            questions_after = questions_before + max(1, len(questions_payload))
            run_limit = int(getattr(
                rt.limits, "interaction_max_questions_per_run", 16))
            if questions_after > run_limit:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.RUN_LIMIT_EXCEEDED,
                    message=(f"达到单 Run 提问数上限 {run_limit}"
                             "（AGENT_INTERACTION_MAX_QUESTIONS_PER_RUN）"),
                    run_id=ctx.run_id,
                    details={"limit_key": "AGENT_INTERACTION_MAX_QUESTIONS_PER_RUN",
                             "limit": run_limit, "current": questions_before},
                )
            interaction = InteractionRequest.create(
                run_id=ctx.run_id, thread_id=ctx.thread_id, type="clarification",
                prompt=str(ask_args.get("prompt") or "需要您确认"),
                options=list(ask_args.get("options") or []),
                multi_select=bool(ask_args.get("multi_select") or False),
                allow_free_text=bool(ask_args.get("allow_free_text", True)),
                field=str(ask_args.get("field") or ""),
                questions=questions_payload,
            )
            # interaction_request 事件不在此处投影：步骤函数先于 WAITING
            # 状态转换执行，若在挂起前先发事件而随后持久化失败/并发收敛，
            # 前端会进入"无交互可答"的提前等待态。事件由 harness 在
            # pending interaction 随状态转换持久化成功后统一投影
            # （_finalize_run），交互载荷经 interrupt 现场随 LoopResult 交给
            # finalize，事件顺序契约 = 持久化 → interaction_request →
            # transcript/其他既有事件。
            updates["pending_interaction_content"] = str(view["content"] or "")
            updates["interaction"] = _interaction_to_dict(interaction)
            updates["interaction_count"] = interaction_count + 1
            updates["question_count"] = questions_after
            updates["suspended_at"] = utc_now().isoformat()
            return updates

        # 工具调用：批级规划（+激活先行执行）。
        # 真 ask（heritage_ask 标记）已在上方分支返回；**幻觉的 ask_user
        # 调用按普通工具进批计划**——工具节点里 AskIntercept 会因无交互
        # 现场 fail-closed（防 livelock：排除它会让带 tool_calls 的消息
        # 走默认跳转循环到步数上限）。
        real_calls = [call for call in view["tool_calls"]
                      if not (call["name"] == ASK_USER_TOOL_NAME
                              and view["request_interaction"])]
        if real_calls:
            _check_cancelled(ctx)
            tool_rounds = int(state.get("tool_rounds", 0))
            tool_round_limit = _tool_round_limit(rt, state)
            if tool_rounds >= tool_round_limit:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.RUN_LIMIT_EXCEEDED,
                    message=f"达到最大工具轮数上限 {tool_round_limit}",
                    run_id=ctx.run_id,
                )
            _scope_stage(ctx, state, "tool_step", int(state.get("tool_rounds", 0)))
            rt = ctx.rt
            updates["pending_tool_content"] = str(view["content"] or "")
            # 投影消息无响应侧续传标记：保留迁移来的旧现场续传元数据。
            continuation = view["continuation"]
            if continuation is None and projected:
                continuation = state.get("pending_tool_continuation")
            updates["pending_tool_continuation"] = _jsonable(continuation)
            updates["pending_calls"] = [
                {"tool_call_id": call["tool_call_id"], "name": call["name"],
                 "arguments": _jsonable(dict(call["arguments"]))}
                for call in real_calls
            ]
            # 本步用量已随模型节点 Command 提交（先于 after_model/工具
            # 节点），state 即规划期权威预算视图。
            loop_updates = self._record_and_detect_loop(state, ctx, real_calls)
            updates.update(loop_updates)
            if not loop_updates.get("loop_hard_stop"):
                updates["batch_plan"] = await self._plan_tool_batch(state, ctx, real_calls, task)
                return updates
            # 硬停：本批调度整体拒绝（不执行），模型基于已有结果收尾。
            stop_note = str(loop_updates.pop("loop_hard_stop_message"))
            updates.pop("loop_hard_stop", None)
            plan: dict[str, Any] = {}
            for call in real_calls:
                plan[str(call["tool_call_id"])] = {
                    "kind": "reject", "call": call,
                    "result": _tool_result_to_dict(ToolResult(
                        tool_call_id=str(call["tool_call_id"]), name=str(call["name"]),
                        ok=False, error_message=stop_note,
                        error_code=ErrorCode.PLAN_REVISION_CONFLICT, retryable=False)),
                }
            updates["batch_plan"] = plan
            updates["content_parts"] = list(state.get("content_parts") or []) + [stop_note]
            rt.projector.emit(run_id=ctx.run_id, thread_id=ctx.thread_id,
                type=EventType.CONTENT_DELTA, payload={"text": stop_note})
            return updates

        if view["content"] or view["continuation"]:
            history = history_from_state(
                state, decode_call=_tool_call_from_dict,
                decode_result=_tool_result_from_dict,
            )
            history.append(assistant_entry(view["content"], continuation=view["continuation"]))
            updates["model_history"] = _jsonable(history)

        if view["done"]:
            # await 边界 c：进入完成态投影前再次检查取消。
            _check_cancelled(ctx)
            if task:
                task = _lookup_task(ctx)
                if (task.status == "pending" and not _nudge_used(state, "task_completion")
                        and not state.get("task_finalizing")
                        and _can_continue_one_more_step(
                            rt, state, model_steps=model_steps,
                            total_tokens=total_tokens, task=task)):
                    history = history_from_state(
                        state, decode_call=_tool_call_from_dict,
                        decode_result=_tool_result_from_dict)
                    if view["content"]:
                        history.append(assistant_entry(view["content"], continuation=view["continuation"]))
                    history.append(system_note_entry(task.pending_instruction))
                    updates["model_history"] = _jsonable(history)
                    updates["task_completion_nudged"] = True
                    updates["jump_to"] = "model"
                    return updates
                final_text = task_terminal_content(
                    task, redact_visible_text(view["content"]))
                rt.projector.emit(run_id=ctx.run_id, thread_id=ctx.thread_id,
                    type=EventType.CONTENT_DELTA, payload={"text": final_text})
                updates["content_parts"] = list(state.get("content_parts") or []) + [final_text]
                updates["terminal_payload"] = _gate_terminal_payload(task)
                return updates
            # 规划保存后的单次收尾前核对：有服务端派生的核心缺口时提醒
            # 模型先补齐可补齐项；只提醒一次，证据不足仍可如实收尾。
            gap_note = _planning_gaps_nudge_text(state) if planning_gap_pending else None
            if gap_note:
                history = history_from_state(
                    state, decode_call=_tool_call_from_dict,
                    decode_result=_tool_result_from_dict)
                if view["content"]:
                    history.append(assistant_entry(
                        view["content"], continuation=view["continuation"]))
                history.append(system_note_entry(gap_note))
                updates["model_history"] = _jsonable(history)
                updates["planning_gaps_nudged"] = True
                updates["jump_to"] = "model"
                return updates
            review_note = (_planning_review_nudge_text(state)
                           if requirements_review_pending else None)
            if review_note:
                history = history_from_state(
                    state, decode_call=_tool_call_from_dict,
                    decode_result=_tool_result_from_dict)
                if view["content"]:
                    history.append(assistant_entry(
                        view["content"], continuation=view["continuation"]))
                history.append(system_note_entry(review_note))
                receipts = dict(state.get("working_receipts") or {})
                review = dict(receipts.get("requirements_review") or {})
                review["nudged"] = True
                receipts["requirements_review"] = review
                updates["model_history"] = _jsonable(history)
                updates["working_receipts"] = receipts
                updates["jump_to"] = "model"
                return updates
            # 静默收尾护栏（每 Run 一次；再次收尾如实放行）。
            content = (view["content"] or "").strip()
            hanging = not content or content.endswith(("：", ":", "—", "…"))
            # 已有兜底/先前正文时不按空终答再提示，避免与回执兜底叠加空转。
            if (hanging and not _nudge_used(state, "silent_done")
                    and _can_continue_one_more_step(
                        rt, state, model_steps=model_steps, total_tokens=total_tokens)
                    and not (not content and updates.get("content_parts"))):
                history = history_from_state(
                    state, decode_call=_tool_call_from_dict,
                    decode_result=_tool_result_from_dict,
                )
                if content:
                    history.append(assistant_entry(view["content"]))
                history.append(system_note_entry(
                    "你上一条回复没有写完就结束了回合（以冒号/破折号收尾，"
                    "或没有正文）。请继续完成它：用 ask_user 发出你说过要问"
                    "的问题，或给出完整回应；不要再次直接结束回合。"))
                updates["model_history"] = _jsonable(history)
                updates["silent_done_nudged"] = True
                updates["jump_to"] = "model"
                return updates
            # 空交付护栏：提示机会用尽后模型仍直接结束、本轮没有任何可见
            # 正文（既无回答也无保存回执兜底）时，给出确定性事实说明，
            # 不让 Run 以 completed 状态留下空回复；只陈述真实成果，不编造。
            parts_now = updates.get("content_parts")
            if parts_now is None:
                parts_now = list(state.get("content_parts") or [])
            if not parts_now:
                from ..support import _planning_stop_clause
                outcome = _planning_stop_clause(state)
                note = ("（系统：本轮没有生成可展示的回复；" + outcome
                        + "可回复「继续」重试，或换个说法再问。）")
                rt.projector.emit(run_id=ctx.run_id, thread_id=ctx.thread_id,
                    type=EventType.CONTENT_DELTA, payload={"text": note})
                updates["content_parts"] = [note]
            updates.setdefault("terminal_payload", {})
            return updates
        # 继续下一次模型调用，重新准备上下文。
        updates["jump_to"] = "model"
        return updates

    def _record_and_detect_loop(self, state: Mapping[str, Any], ctx: KernelContext,
                                calls: list[dict[str, Any]]) -> dict[str, Any]:
        """每轮只计一次批指纹与调用次数，再判断是否允许该批调度。"""
        rt = ctx.rt
        round_index = int(state.get("tool_rounds", 0))
        updates: dict[str, Any] = {}
        window = list(state.get("loop_call_window") or [])
        freq = dict(state.get("loop_tool_freq") or {})
        already_recorded = int(state.get("loop_recorded_round", -1)) == round_index
        if not already_recorded:
            for call in calls:
                name = str(call["name"])
                freq[name] = int(freq.get(name, 0)) + 1
            window = [*window, batch_fingerprint(calls)][-WINDOW_SIZE:]
            updates["loop_call_window"] = window
            updates["loop_tool_freq"] = freq
            updates["loop_recorded_round"] = round_index
        verdict = evaluate_loop(
            window=window, tool_freq=freq, calls=calls,
            config=_loop_config(rt),
        )
        if verdict.hard_stop_tool:
            updates["loop_hard_stop"] = verdict.hard_stop_tool
            updates["loop_hard_stop_message"] = verdict.hard_stop_message or LOOP_HARD_NOTE
        elif verdict.warning:
            updates["loop_warning_pending"] = verdict.warning
        return updates

    async def _plan_tool_batch(self, state: Mapping[str, Any], ctx: KernelContext,
                               calls: list[dict[str, Any]], task=None) -> dict[str, Any]:
        """批级决策：能力过滤、互斥、收尾暂停与激活先行。"""
        rt = ctx.rt
        round_index = int(state.get("tool_rounds", 0))
        # 阶段工具面是**唯一**执行权威：schema 披露与执行门必须用同一个集合。
        # 只按运行期全量放行会让报告阶段仍可执行白名单外的
        # update_draft/start_planning——白名单形同虚设。
        # task 由 after_model 传入：避免每轮重复查库（含 digest 读取）。
        # schema 披露与执行门使用同一保存窗口投影：窗口内模型即使从旧历史
        # 发出研究调用，也不会绕过执行门真正联网查询。
        effective_tools = _save_window_tools(
            _stage_allowed_tools(rt, task),
            active=_save_window_active(rt, state, _deadline(state)))
        call_objs = [
            ToolCallRequest(tool_call_id=str(call["tool_call_id"]),
                            name=str(call["name"]),
                            arguments=dict(call["arguments"]))
            for call in calls
        ]
        if len({call.tool_call_id for call in call_objs}) != len(call_objs):
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR,
                message="同一工具轮的调用标识不能重复", run_id=ctx.run_id)
        prior_events = rt.projector.list_after(ctx.run_id) if rt.tool_journal is not None else []
        emitted = {(e.type, e.payload.get("tool_call_id")) for e in prior_events
                   if e.payload.get("tool_round") == round_index}
        prior_usage = await prior_round_usage(ctx, round_index=round_index,
                                              prior_events=prior_events)
        for call in call_objs:
            if (EventType.TOOL_CALL, call.tool_call_id) in emitted:
                continue
            rt.projector.emit(run_id=ctx.run_id, thread_id=ctx.thread_id,
                type=EventType.TOOL_CALL,
                payload={"tool_call_id": call.tool_call_id, "name": call.name,
                         "tool_round": round_index},
                correlation_id=call.tool_call_id)
        tool_execution_context = build_tool_execution_context(
            ctx, state, deadline=_deadline(state),
            allowed_tool_names=effective_tools)
        if rt.tool_journal is not None:
            for call in call_objs:
                descriptor = rt.executor.get_descriptor(call.name)
                # working_plan 链内调用由 execute_working_plan_chain 按改写后
                # 的 effective 参数逐个 reconcile/执行，不能在此用原始参数预校准。
                if descriptor is not None and descriptor.mutation_scope == "working_plan":
                    continue
                await reconcile_journal_unknown(ctx, call, state=dict(state),
                    round_index=round_index, tool_execution_context=tool_execution_context,
                    prior_usage=prior_usage)

        plan: dict[str, Any] = {}
        for call in call_objs:
            plan[call.tool_call_id] = {"kind": "scheduled", "call": _tool_call_to_dict(call)}
        # 模型直调 ask_user 且参数未通过 provider 校验：批计划必须回传与
        # AskInterceptMiddleware 相同的可纠正文案，不能落到 executor 的
        # “工具不存在”（否则模型会误判提问能力不可用）。
        for call in call_objs:
            if call.name != ASK_USER_TOOL_NAME:
                continue
            plan[call.tool_call_id] = {
                "kind": "reject", "call": _tool_call_to_dict(call),
                "result": _tool_result_to_dict(ToolResult(
                    tool_call_id=call.tool_call_id, name=call.name, ok=False,
                    error_message=json.dumps(invalid_ask_result(), ensure_ascii=False),
                    error_code=ErrorCode.VALIDATION_ERROR, retryable=False)),
            }
        # capability 策略：不在阶段允许集合的调用不到达 executor。
        # 必须用 effective_tools（阶段交集），不能用 rt.allowed_tools（运行期
        # 全量）——否则报告阶段可执行白名单外的 update_draft/start_planning。
        plan.update(_reject_disallowed_calls(call_objs, effective_tools))
        # 工具目录晋升：延迟披露的工具未经 search_tools/load_skill 确认可用，
        # 或目录已变化致旧晋升作废 → 拒绝该调用（可修正，不终止 Run）。
        # 常驻工具与非延迟工具不受影响；catalog 未装配时不启用此门。
        catalog = getattr(rt, "tool_catalog", None)
        if catalog is not None:
            current_hash = catalog_hash(catalog)
            promoted = promoted_names(state.get("promoted_tools"),
                                      current_hash=current_hash)
            deferred = deferred_tool_names(catalog)
            offenders = set(unproven_calls(calls, promoted=promoted,
                                           deferred=deferred))
            for call in call_objs:
                if call.name not in offenders:
                    continue
                if plan[call.tool_call_id]["kind"] != "scheduled":
                    continue
                plan[call.tool_call_id] = {
                    "kind": "reject", "call": _tool_call_to_dict(call),
                    "result": _tool_result_to_dict(ToolResult(
                        tool_call_id=call.tool_call_id, name=call.name, ok=False,
                        error_message=("该查询需先经检索确认可用：请先用 search_tools "
                                       "确认该工具可用与参数，再发起查询。"),
                        error_code=ErrorCode.VALIDATION_ERROR, retryable=False)),
                }
        # 非 working_plan 的 mutation_scope 批级互斥保持原语义；working_plan
        # 同批多个写调用由执行段串行链式应用（服务端对齐版本）。
        scopes: dict[str, list[ToolCallRequest]] = {}
        for call in call_objs:
            if plan[call.tool_call_id]["kind"] != "scheduled":
                continue
            descriptor = rt.executor.get_descriptor(call.name)
            if (descriptor and descriptor.mutation_scope
                    and descriptor.mutation_scope != "working_plan"):
                scopes.setdefault(descriptor.mutation_scope, []).append(call)
        conflicting_ids = {call.tool_call_id for group in scopes.values()
                           if len(group) > 1 for call in group}
        for call in call_objs:
            if plan[call.tool_call_id]["kind"] != "scheduled":
                continue
            descriptor = rt.executor.get_descriptor(call.name)
            if call.tool_call_id in conflicting_ids:
                plan[call.tool_call_id] = {
                    "kind": "reject", "call": _tool_call_to_dict(call),
                    "result": _tool_result_to_dict(ToolResult(
                        tool_call_id=call.tool_call_id, name=call.name, ok=False,
                        error_message="同一资源不能并行修改，请合并提案或使用上次返回的新版本逐次提交。",
                        error_code=ErrorCode.PLAN_REVISION_CONFLICT, retryable=False))}
            elif state.get("task_finalizing") and descriptor and not descriptor.finalization:
                # 收尾预留只暂停新的对外研究，不是版本冲突。
                plan[call.tool_call_id] = {
                    "kind": "reject", "call": _tool_call_to_dict(call),
                    "result": _tool_result_to_dict(ToolResult(
                        tool_call_id=call.tool_call_id, name=call.name, ok=False,
                        error_message="当前处于任务收尾预留：新的检索已暂停。已有资料用 read_thread_research 读取，"
                            "随后修改工作稿并生成保存；不要把已经查到的资料当成未查。",
                        error_code=ErrorCode.VALIDATION_ERROR, retryable=False))}
        # 激活先行：串行 journal 化执行；任一失败整批拒绝。
        activations = [call for call in call_objs
                       if plan[call.tool_call_id]["kind"] == "scheduled"
                       and (rt.executor.get_descriptor(call.name) is not None
                            and rt.executor.get_descriptor(call.name).task_activation)]
        activation_results: list[ToolResult] = []
        for call in activations:
            result = await execute_journaled_call(ctx, call, state=dict(state),
                round_index=round_index, emitted=emitted,
                tool_execution_context=tool_execution_context)
            activation_results.append(result)
        if any(not result.ok for result in activation_results):
            for call in call_objs:
                if plan[call.tool_call_id]["kind"] == "scheduled":
                    plan[call.tool_call_id] = {
                        "kind": "reject", "call": _tool_call_to_dict(call),
                        "result": _tool_result_to_dict(ToolResult(
                            tool_call_id=call.tool_call_id, name=call.name, ok=False,
                            error_message="本批任务声明未成功，请先修正声明后再继续。",
                            error_code=ErrorCode.PLAN_REVISION_CONFLICT, retryable=False))}
        else:
            for call, result in zip(activations, activation_results):
                plan[call.tool_call_id] = {
                    "kind": "activation", "call": _tool_call_to_dict(call),
                    "result": _tool_result_to_dict(result)}
            # 激活先行改变了阶段工具面(规划→报告):按激活后的新任务重算
            # 其余调用的执行门,不得按激活前快照放行同批编辑类调用。
            # current() 每次构造新契约,不能按实例同一性判断任务是否变化,
            # 激活成功后一律按最新任务重算;None=不限制,不能当空集。
            fresh_task = _lookup_task(ctx)
            narrowed = (_stage_allowed_tools(rt, fresh_task)
                        if fresh_task is not None else None)
            if narrowed is not None:
                narrowed = set(narrowed)
                for call in call_objs:
                    if plan[call.tool_call_id]["kind"] != "scheduled":
                        continue
                    if call.name not in narrowed:
                        plan[call.tool_call_id] = {
                            "kind": "reject", "call": _tool_call_to_dict(call),
                            "result": _tool_result_to_dict(ToolResult(
                                tool_call_id=call.tool_call_id, name=call.name, ok=False,
                                error_message="报告任务已在本批激活：该调用不在报告阶段工具面内"
                                              "（不能在此阶段修改工作稿），不执行；"
                                              "请在下一轮改用报告阶段允许的工具。",
                                error_code=ErrorCode.VALIDATION_ERROR, retryable=False))}
        # 调度批**并行** journal 化执行（共享助手：reconcile 整批先于兄弟
        # 启动；单个失败取消全部兄弟）。
        scheduled = [call for call in call_objs
                     if plan[call.tool_call_id]["kind"] == "scheduled"]
        if scheduled:
            reuse_by_call: dict = {}
            plan_calls, parallel_calls = [], []
            for call in scheduled:
                descriptor = rt.executor.get_descriptor(call.name)
                if descriptor is not None and descriptor.mutation_scope == "working_plan":
                    plan_calls.append(call)
                else:
                    parallel_calls.append(call)
            if parallel_calls:
                batch_results = await execute_scheduled_batch(
                    ctx, state, parallel_calls, round_index=round_index, emitted=emitted,
                    tool_execution_context=tool_execution_context,
                    prior_usage=prior_usage, reuse_by_call=reuse_by_call)
                for call in parallel_calls:
                    result, reused = batch_results[call.tool_call_id]
                    plan[call.tool_call_id] = {
                        "kind": "executed", "call": _tool_call_to_dict(call),
                        "result": _tool_result_to_dict(result),
                        **({"reused": True} if reused else {})}
            if plan_calls:
                chain_results = await execute_working_plan_chain(
                    ctx, state, plan_calls, round_index=round_index, emitted=emitted,
                    tool_execution_context=tool_execution_context,
                    prior_usage=prior_usage, reuse_by_call=reuse_by_call)
                for call in plan_calls:
                    result, reused = chain_results[call.tool_call_id]
                    plan[call.tool_call_id] = {
                        "kind": "executed", "call": _tool_call_to_dict(call),
                        "result": _tool_result_to_dict(result),
                        **({"reused": True} if reused else {})}
        # 新增研究记录后失效研究摘要缓存，使下一轮模型看到最新跨 Run 索引。
        for entry in plan.values():
            if not isinstance(entry, dict):
                continue
            result_dict = entry.get("result")
            if not isinstance(result_dict, dict):
                continue
            content = result_dict.get("content")
            if not isinstance(content, dict):
                continue
            status = content.get("research_record_status")
            if isinstance(status, dict) and status.get("status") == "persisted":
                try:
                    ctx._research_digest_cache = _RESEARCH_DIGEST_CACHE_MISSING
                except Exception:  # noqa: BLE001
                    pass
                break
        # 被拒调用的事件投影（执行类事件已在 execute_journaled_call 内）。
        for call in call_objs:
            entry = plan[call.tool_call_id]
            if entry["kind"] == "reject":
                record_tool_result(ctx, _tool_result_from_dict(entry["result"]),
                                   round_index=round_index, emitted=emitted)
        return plan


# ── 模块级工具 ────────────────────────────────────────────────────────────
# 护栏常量的单一来源在 ``loop.support``：历史投影与预算派生由该模块承载，
# 不得在此重复定义。

from ..support import (  # noqa: E402
    _MAX_TRACKED_SIGNATURES,
    _PLANNING_TOOL_NAMES,
    _TOOL_FAILURE_NUDGE_THRESHOLD,
)


def _answer_text(value: Any) -> str:
    """resume 值 → 下一模型步的 user_input（按字符串传递）。"""
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping) and "answer" in value:
        return str(value["answer"])
    return "" if value is None else str(value)


def _pack_stage_output(state: Mapping[str, Any], output: Mapping[str, Any]) -> dict[str, Any]:
    """阶段产出 → 回执信封（``pack_output`` 增量 + 单值变更，统一经
    seal 校验的 ``{"version", "changes"}`` 形态）。"""
    from Agent.runtime.stage_journal import pack_output

    packed = pack_output(dict(state), dict(output))
    return packed




def _dangling_tool_call_ids(state: Mapping[str, Any]) -> list[str]:
    """最后一条带 tool_calls 的 AIMessage 之后缺失的 ToolMessage 配对。"""
    messages = state.get("messages") or []
    last_tool_ai = None
    for message in messages:
        if isinstance(message, AIMessage) and getattr(message, "tool_calls", None):
            last_tool_ai = message
    if last_tool_ai is None:
        return []
    answered: set[str] = set()
    seen = False
    for message in messages:
        if message is last_tool_ai:
            seen = True
            continue
        if seen and getattr(message, "tool_call_id", None) is not None:
            answered.add(str(message.tool_call_id))
    return [str(call.get("id") or "") for call in last_tool_ai.tool_calls
            if str(call.get("id") or "") not in answered]

def _digest_state(state: Mapping[str, Any]) -> str:
    """阶段指纹：旧 ``digest`` 的语义 + messages 通道的 LC 消息序列化。"""
    from langchain_core.messages import message_to_dict

    prepared = {
        key: ([message_to_dict(message) for message in value]
              if key == "messages" and isinstance(value, list) else value)
        for key, value in state.items()
    }
    return digest(prepared)


def _pack_response(result: Any) -> dict[str, Any]:
    """模型响应 → 回执可序列化形态（LC ModelResponse / AIMessage 双形态）。"""
    inner = getattr(result, "result", None)
    message = None
    if isinstance(inner, list) and inner:
        message = inner[-1]
    elif inner is not None:
        message = inner
    if message is None:
        message = getattr(result, "message", None)
    if message is None and isinstance(result, AIMessage):
        message = result
    if message is None:
        raise ValueError("unrecognized model response shape")
    return {
        "content": str(getattr(message, "content", "") or ""),
        "tool_calls": [
            {"name": str(call.get("name") or ""), "args": dict(call.get("args") or {}),
             "id": str(call.get("id") or "")}
            for call in (getattr(message, "tool_calls", None) or [])
        ],
        "response_metadata": dict(getattr(message, "response_metadata", None) or {}),
    }


def _replay_ai_message(output: Mapping[str, Any]) -> AIMessage | None:
    """回执产出（unpack 后）→ 重放响应；形态不合法返回 None。"""
    if not isinstance(output, Mapping):
        return None
    response = output.get("response")
    if not isinstance(response, Mapping):
        return None
    return AIMessage(
        content=str(response.get("content") or ""),
        tool_calls=[
            {"name": call["name"], "args": dict(call.get("args") or {}), "id": call["id"]}
            for call in (response.get("tool_calls") or [])
            if isinstance(call, Mapping) and call.get("name") and call.get("id")
        ],
        response_metadata=dict(response.get("response_metadata") or {}),
    )


def _tool_artifacts_after_last_tool_ai(state: Mapping[str, Any]) -> dict[str, Any]:
    """取最后一条带 tool_calls 的 AIMessage 之后的 ToolMessage artifacts。"""
    messages = state.get("messages") or []
    last_tool_ai = None
    for message in messages:
        if isinstance(message, AIMessage) and getattr(message, "tool_calls", None):
            last_tool_ai = message
    if last_tool_ai is None:
        return {}
    artifacts: dict[str, Any] = {}
    seen = False
    for message in messages:
        if message is last_tool_ai:
            seen = True
            continue
        if seen and getattr(message, "tool_call_id", None) is not None:
            artifact = getattr(message, "artifact", None)
            if artifact is not None:
                artifacts[str(message.tool_call_id)] = artifact
    return artifacts
