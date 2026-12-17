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
from langchain_core.messages import AIMessage
from langgraph.types import Command

import logging

_LOG = logging.getLogger(__name__)

from Agent.core.contracts import ErrorCode, EventType, utc_now

from Agent.runtime.errors import HarnessRuntimeError
from Agent.runtime.model import ModelRequest, ToolCallRequest, parse_turn_claim
from Agent.runtime.run_context import ExecutionHistoryReader, iter_history_entries
from Agent.runtime.model_accounting import (
    RESERVATION_SHORTFALL_MESSAGE,
    ModelBudget,
    ModelUsageReceipts,
)
from Agent.runtime.stage_journal import STAGE_VERSION, digest
from Agent.runtime.tools import ToolResult
from Agent.runtime.task_policy import SAVED_TASK_STATUSES, task_saved_before_provider_failure, task_terminal_content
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
from .context import KernelContext
from .execution import (
    build_tool_execution_context,
    execute_journaled_call,
    execute_scheduled_batch,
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


def _research_digest_note(rt, thread_id):
    """本会话已查资料摘要（前 3 个模型步注入；provider 结果缓存在 rt）。"""
    provider = getattr(rt, "research_digest_provider", None)
    if provider is None:
        return None
    cache_key = "_research_digest_cache"
    cached = getattr(rt, cache_key, None)
    if cached is None:
        try:
            cached = provider(thread_id, rt.actor_user_id)
        except Exception as error:  # noqa: BLE001 — 摘要失败不阻断
            _LOG.warning("research digest provider failed: %s", type(error).__name__)
            cached = None
        object.__setattr__(rt, cache_key, cached)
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


def _claim_issue_nudge(issue: str | None) -> str | None:
    """声明存在但未被采纳时的可纠正提示（安全枚举，不含模型原文）。"""
    if issue == "mixed_with_tools":
        return (
            "上一轮的 submit_turn_claim 与普通工具同轮提交，未被采纳。"
            "请先完成工具轮，再在最终回答中单独调用 submit_turn_claim。")
    if issue == "with_interaction":
        return (
            "上一轮的 submit_turn_claim 与 ask_user 同轮提交，用户澄清优先。"
            "收到回答后，请在最终回答中单独调用 submit_turn_claim。")
    if issue == "nonterminal_finish":
        return (
            "上一轮回复没有正常结束，submit_turn_claim 未被采纳。"
            "请重新给出完整终答并单独提交声明。")
    if issue == "invalid_arguments":
        return (
            "submit_turn_claim 参数不合法：mode 只能为 changed/no_change/"
            "answer_only；changed 必须给出本 Run 成功保存返回的 revision_id，"
            "no_change 必须给出已登记 reason，answer_only 不带 revision_id 或 "
            "reason；一次终答只能声明一次。")
    return None


def _planning_claim_decision(ctx: KernelContext, state: Mapping[str, Any],
                             raw: Any, issue: str | None = None) -> dict[str, Any]:
    """终答声明 → 系统裁决（唯一语义入口）。

    声明只解释本轮；保存状态、版本与最终呈现由本 Run 回执与当前 owner
    权威快照决定。无法读取权威状态时 fail closed，不把旧成功路径当默认。
    ``raw`` 缺失但 ``issue`` 存在表示模型提交了未被采纳的声明：必须与
    “完全没有声明”区分，否则模型只会收到重复的同一提示。
    """
    rt = ctx.rt
    receipts = state.get("turn_claim_receipts")
    receipts = receipts if isinstance(receipts, Mapping) else {}
    read = receipts.get("read") if isinstance(receipts.get("read"), Mapping) else None
    write = receipts.get("write") if isinstance(receipts.get("write"), Mapping) else None
    write_status = receipts.get("write_status")
    snapshot = None
    provider = getattr(rt, "planning_claim_snapshot", None)
    if provider is not None:
        try:
            snapshot = provider()
        except Exception as exc:  # noqa: BLE001 — 权威读取失败不得降级为成功
            _LOG.warning("turn claim snapshot unavailable: %s", type(exc).__name__)
            snapshot = None
    baseline = state.get("turn_claim_baseline")
    baseline = baseline if isinstance(baseline, Mapping) else {}
    if not isinstance(snapshot, Mapping):
        return {"kind": "incomplete", "facts": {},
                "text": "当前无法读取行程的权威状态，本轮不能确认保存结果。"}
    current_revision = snapshot.get("revision_id")
    current_version = snapshot.get("requirements_version")
    facts = {"gap": snapshot.get("gap")}

    # 强义务：明确交付接续、本 Run 实际编辑尝试、或需求版本已变化。
    # planning_active 只是预算档（加载规划技能也会置位），不独立构成强义务。
    strong = bool(state.get("planning_delivery_requested"))
    if write is not None or write_status == "failed":
        strong = True
    if (baseline.get("exists") and baseline.get("requirements_version") is not None
            and current_version != baseline.get("requirements_version")):
        strong = True

    if raw is None:
        nudge = _claim_issue_nudge(issue)
        if nudge is None:
            if not strong:
                # 弱上下文（有工作稿但本轮无交付义务）：普通咨询按原语义
                # 完成，不要求声明，也不声称已交付/已保存。
                return {"kind": "complete", "facts": facts}
            return {"kind": "no_claim", "facts": facts, "nudge": (
                "本轮是终答：必须同时调用 submit_turn_claim 声明本轮结果。"
                "changed 需给出本 Run 成功保存返回的 revision_id；no_change 需给出 "
                "reason（已满足/有意回退/受阻）；本轮没有写入时用 answer_only。"
                "没有本 Run 保存回执不得声称已修改。")}
        if not strong:
            return {"kind": "complete", "facts": facts}
        return {"kind": "invalid", "facts": facts, "nudge": nudge}
    claim = None
    if isinstance(raw, Mapping):
        try:
            claim = parse_turn_claim(raw)
        except (TypeError, ValueError):
            claim = None
    if claim is None:
        if not strong:
            return {"kind": "complete", "facts": facts}
        return {"kind": "invalid", "facts": facts, "nudge": (
            "submit_turn_claim 参数不合法：mode 只能为 changed/no_change/"
            "answer_only；changed 必须给 revision_id，no_change 必须给已登记 "
            "reason，answer_only 不带其它字段。")}

    if claim.mode == "answer_only":
        if strong:
            return {"kind": "incomplete", "facts": facts, "text": (
                "本轮仍有未完成的行程交付（接续排程、实际编辑或条件已更新），"
                "不能按普通咨询结束。")}
        return {"kind": "complete", "facts": facts}

    if claim.mode == "changed":
        if write is None:
            text = "本轮没有成功保存的记录，无法确认行程修改已保存。"
        elif write_status != "ok":
            text = "本轮最后一次保存没有成功，无法确认行程修改已保存。"
        elif claim.revision_id != write.get("revision_id"):
            text = "本轮提交的工作版本不是成功保存的版本，无法确认修改已保存。"
        elif current_revision != claim.revision_id:
            text = "本轮提交的工作版本不是当前行程版本，请以最新行程为准。"
        elif write.get("requirements_version") != current_version:
            text = "保存后行程条件又有更新，需要按最新条件重新核对。"
        else:
            return {"kind": "complete", "facts": facts}
        return {"kind": "incomplete", "facts": facts, "text": text}

    # no_change(reason=blocked)：本轮未完成交付，如实收尾但不能算保存完成。
    if claim.reason == "blocked":
        return {"kind": "incomplete", "facts": facts, "text": (
            "本轮没有完成行程修改；当前行程仍是上一次保存的版本。")}

    if claim.reason == "already_satisfied":
        if read is None:
            text = "本轮没有成功读取当前行程，无法确认行程已满足要求。"
        elif read.get("revision_id") != current_revision:
            text = "本轮读取的行程已不是当前版本，不能据此确认状态。"
        elif read.get("requirements_version") != current_version:
            text = "行程条件已更新，本轮读取的内容已过期。"
        else:
            return {"kind": "complete", "facts": facts}
        return {"kind": "incomplete", "facts": facts, "text": text}

    # intentional_revert：真实本 Run 写回执 + 最终内容指纹回到请求开始版本。
    if write is None or write_status != "ok":
        text = "本轮没有成功保存修改，无法确认回到原版本。"
    elif write.get("revision_id") != current_revision:
        text = "回退后的行程不是当前版本，不能确认最终状态。"
    elif (not baseline.get("payload_digest")
            or snapshot.get("payload_digest") != baseline.get("payload_digest")):
        text = "当前行程内容与本次请求开始时的版本不一致，不能算回到原状。"
    elif write.get("requirements_version") != current_version:
        text = "保存后行程条件又有更新，需要按最新条件重新核对。"
    else:
        return {"kind": "complete", "facts": facts}
    return {"kind": "incomplete", "facts": facts, "text": text}


#: 一次性提示状态位映射（kind → state 键）：新增提示只加一行映射与
#: 对应分支，不再散写字段名。列表型提示（按工具/按标记）不在此列。
_NUDGE_FIELDS = {
    "planning_delivery": "planning_delivery_nudged",
    "turn_claim": "turn_claim_nudged",
    "empty_final": "empty_final_nudged",
    "task_completion": "task_completion_nudged",
    "silent_done": "silent_done_nudged",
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
    """统一墙钟收尾/输出上限：剩余不足安全下限则不发起下一次模型调用。

    以当前 Run 墙钟上限推导一个最小收尾余量，并用保守吞吐（35 token/s）
    把单步输出上限压到剩余可用时间内能完成的量；避免 16k 输出/思考在只剩
    十几秒时仍发起调用、被 deadline 杀死而零产出。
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
    available = max(1.0, remaining - floor)
    # 保守按 35 tok/s 估算可完成输出；下限 256 防止工具参数被折断。
    cap = max(256, int(available * 35))
    return False, max(256, min(base, cap))


def _wall_clock_gate_note(task, state: Mapping[str, Any]) -> str:
    receipts = state.get("turn_claim_receipts")
    write = receipts.get("write") if isinstance(receipts, Mapping) else None
    write_ok = (isinstance(receipts, Mapping) and receipts.get("write_status") == "ok"
                and isinstance(write, Mapping))
    if task is not None:
        text = ("这次攻略处理到时间上限前剩余时间不足，已停止继续调用模型；"
                "攻略是否已保存以攻略卡的实际状态为准。")
    else:
        text = ("本轮处理到时间上限前剩余时间不足，已停止继续调用模型；"
                "已记录/已保存的内容不会丢失。")
    if write_ok:
        text += "本轮已成功保存的行程修改仍然有效。"
    return text + "如还有未完成事项，可回复「继续」接着处理。"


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


def _visible_stream_active(*, task: Any, planning_delivery: bool,
                           claim_active: bool) -> bool:
    """可见正文 sink 是否打开（唯一判据）。

    provider 的 ``streamed`` 只表示该次调用使用流式传输，不表示增量已经
    投影给用户：规划交付核对、终答声明核对与报告任务都会关闭可见 sink。
    这些路径必须由 after_model 在裁决后整段投影，不能依赖 ``streamed``。
    """
    return task is None and not planning_delivery and not claim_active


def _decide_terminal(*, task_present: bool = False, planning_delivery: bool,
                     claim_active: bool, gap: str | None, truncated: bool,
                     budget_exhausted: bool = False,
                     claim_kind: str | None = None) -> dict[str, Any] | None:
    """终态裁决（纯函数；规则自上而下，第一条命中生效）。

    1. 任务路径不归本裁决器（终态由任务策略在调用方自建）→ None；
    2. 声明核对未完成（claim_kind == "incomplete"）→ incomplete；
    3. 预算/长度中断：声明激活一律 incomplete；规划交付截断一律
       incomplete，未截断按覆盖缺口（有缺口 incomplete、无缺口
       complete）；纯普通对话保持原空载荷语义；
    4. 无中断且规划交付无缺口、声明未激活 → complete。

    规划上下文的 incomplete 附带恢复契约 ``resume_kind``：预算收尾为
    planning_budget，其余未完成为 planning_continue；门面据此落
    RecoveryState，下一次「继续」优先读契约（旧终端无契约时保留
    历史回查兜底）。

    优先级注记：``claim_kind`` 结论短路于中断口径——调用方须保证
    complete 只在非截断终答上产生（现有守卫如此）；未知 claim_kind
    属编程错误，直接拒绝而不是静默落入中断规则。
    """
    if claim_kind not in (None, "complete", "incomplete"):
        raise ValueError(f"未知终态声明类别: {claim_kind!r}")
    if task_present:
        return None
    if claim_kind == "complete":
        return {"business_outcome": "complete"}
    if claim_kind == "incomplete":
        result = {"business_outcome": "incomplete"}
    elif claim_active:
        result = {"business_outcome": "incomplete"}
    elif planning_delivery:
        result = {"business_outcome": (
            "incomplete" if (truncated or gap) else "complete")}
    else:
        return {}
    if result.get("business_outcome") == "incomplete" and (planning_delivery or claim_active):
        result["resume_kind"] = ("planning_budget" if budget_exhausted
                                 else "planning_continue")
    return result


def _interrupted_terminal_payload(*, planning_delivery: bool,
                                  claim_active: bool, gap: str | None,
                                  truncated: bool,
                                  budget_exhausted: bool = False) -> dict[str, Any]:
    """预算/长度中断的业务结算（_decide_terminal 的任务外薄包装）。"""
    result = _decide_terminal(planning_delivery=planning_delivery,
                              claim_active=claim_active, gap=gap,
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


def _planning_claim_summary(ctx: KernelContext, state: Mapping[str, Any],
                            decision: Mapping[str, Any]) -> str:
    """无声明/声明不成立时的用户可读收尾（不含内部协议词汇）。"""
    receipts = state.get("turn_claim_receipts")
    receipts = receipts if isinstance(receipts, Mapping) else {}
    write = receipts.get("write") if isinstance(receipts.get("write"), Mapping) else None
    write_ok = write is not None and receipts.get("write_status") == "ok"
    lines: list[str] = []
    text = str(decision.get("text") or "").strip()
    if text:
        lines.append(text)
    write_line = "本轮行程修改已保存。" if write_ok else "本轮没有成功保存的行程修改。"
    if write_line not in lines:
        lines.append(write_line)
    gap = (decision.get("facts") or {}).get("gap")
    if gap and str(gap) not in lines:
        lines.append(str(gap))
    return "\n".join(lines)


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
        archived = sync_execution_archive(ctx, working, history_now,
                                          deadline=datetime.fromisoformat(
                                              _extend_deadline_over_pause(working)))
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
        # 本轮工作稿修改已落定：其它编辑工具的旧失败计数随之过期，否则
        # planning_gap 会凭旧计数误判“本轮最后一次行程修改未保存”。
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
        # 无进展研究识别（有界状态）；"推进"只认真实 mutation_scope 成功。
        signatures = dict(working.get("tool_call_signatures") or {})
        signature_records = dict(working.get("tool_signature_record_ids") or {})
        advanced = False
        planning_active = bool(working.get("planning_active"))
        planning_has_revision = bool(working.get("planning_has_revision"))
        planning_delivery_requested = bool(working.get("planning_delivery_requested"))
        claim_draft_touched = False
        for call, result in zip(calls, results):
            if call.tool_call_id in rejected_ids:
                continue  # 拒绝结果参与完成核对，未执行的调用不计作进度
            if call.name in EDIT_TOOL_NAMES:
                # 编辑意图已经明确，修正非法参数仍属于规划执行；保存进度
                # 则只由成功回执决定，不能把失败当成已推进。
                planning_active = True
                planning_delivery_requested = True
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
            if (result.ok and call.name in {"start_planning", "update_draft"}
                    and isinstance(result.content, dict)
                    and result.content.get("ready") is True):
                # 关键路线条件已具备（ready 仅由关键条件决定）即进入规划
                # 交付义务；预算/偏好等非关键建议项不再阻塞。
                planning_delivery_requested = True
            if result.ok and call.name in {"start_planning", "update_draft"}:
                # 规划草稿已在本 Run 建立/更新：即使还没有工作版本，也进入
                # 终答声明协议（首次规划不能漏）。
                claim_draft_touched = True
            if (result.ok and call.name in EDIT_TOOL_NAMES | {READ_WORKING_DRAFT}
                    and isinstance(result.content, dict)
                    and result.content.get("working_revision_id")):
                planning_has_revision = True
            descriptor = rt.executor.get_descriptor(result.name)
            if result.ok and descriptor is not None and descriptor.mutation_scope and not descriptor.task_activation:
                advanced = True
        # 终答声明回执：只记本 Run 真实执行过的读/写结果，不把模型文字或
        # 历史轮次当成凭证。写入失败同样记录（最后一次尝试失败时，旧成功
        # 不能冒充最终保存）。规划上下文在本 Run 首次出现时激活协议。
        claim_receipts = dict(working.get("turn_claim_receipts") or {})
        allowed = getattr(rt, "allowed_tools", None)
        claim_configured = bool(
            getattr(rt, "planning_claim_configured", False)
            and (allowed is None
                 or ({READ_WORKING_DRAFT} <= set(allowed)
                     and bool(EDIT_TOOL_NAMES & set(allowed)))))
        if claim_configured:
            for call, result in zip(calls, results):
                if call.name not in EDIT_TOOL_NAMES | {READ_WORKING_DRAFT}:
                    continue
                content = result.content if isinstance(result.content, Mapping) else {}
                revision = content.get("working_revision_id")
                rejected = call.tool_call_id in rejected_ids
                if call.name in EDIT_TOOL_NAMES:
                    if (rejected or not result.ok
                            or not isinstance(revision, str) or not revision):
                        claim_receipts["write_status"] = "failed"
                        continue
                    change = content.get("change_summary")
                    since = (change.get("since_run_start")
                             if isinstance(change, Mapping) else None)
                    claim_receipts["write"] = {
                        "revision_id": revision,
                        "requirements_version": content.get("requirements_version"),
                        "baseline_revision_id": (since.get("baseline_revision_id")
                                                 if isinstance(since, Mapping) else None),
                        "saved_statement": (change.get("saved_statement")
                                            if isinstance(change, Mapping)
                                            and isinstance(change.get("saved_statement"), str)
                                            else None),
                    }
                    claim_receipts["write_status"] = "ok"
                else:
                    if (rejected or not result.ok
                            or not isinstance(revision, str) or not revision):
                        continue
                    claim_receipts["read"] = {
                        "revision_id": revision,
                        "requirements_version": content.get("requirements_version"),
                    }
        claim_active = bool(working.get("turn_claim_active"))
        if claim_configured and not claim_active:
            baseline = working.get("turn_claim_baseline")
            if ((isinstance(baseline, Mapping) and baseline.get("exists"))
                    or claim_receipts.get("read")
                    or claim_receipts.get("write")
                    or claim_receipts.get("write_status")
                    or planning_has_revision
                    or claim_draft_touched):
                claim_active = True
        if len(signatures) > _MAX_TRACKED_SIGNATURES:
            for stale in list(signatures)[:-_MAX_TRACKED_SIGNATURES]:
                signatures.pop(stale, None)
                signature_records.pop(stale, None)
        no_progress_rounds = (
            0 if advanced else int(working.get("no_progress_rounds") or 0) + 1)

        history = history_from_state(
            working, decode_call=_tool_call_from_dict,
            decode_result=_tool_result_from_dict,
        )
        # T2-2 落盘外置：模型可见历史里超阈值结果替换为预览（capture 只读
        # 工具引用 record_id、其余落盘 + read_spill 读回）；pending_tool_
        # results 与回执保持全量——此处替换只影响模型视图。
        history.append(tool_exchange_entry(
            content=str(working.get("pending_tool_content") or ""),
            calls=calls,
            results=apply_tool_spill(rt, ctx, results),
            continuation=working.get("pending_tool_continuation"),
        ))
        if (planning_active and not planning_has_revision
                and any(call.name not in _PLANNING_TOOL_NAMES
                        | {"ask_user", "load_skill", "search_tools"} for call in calls)):
            # 工作稿还是空的：把“先落框架”放在刚结束的工具结果之后（紧邻下一次
            # 模型决策），而不是只在系统提醒里重复；一旦有首个工作版本即停止。
            history.append(system_note_entry(
                "工作稿尚未保存。请先调用 replace_itinerary_days 保存框架：可用已知条件"
                "先排城市/主题级锚点（每天至少一条，地点或项目未核实可留空并标待核实），"
                "保存后再针对具体缺口补查资料和增量更新；不要先批量检索所有日期再一次性落稿。"))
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
        # T2-5 工具目录晋升：本步可信发现（search_tools matches / load_skill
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
            "no_progress_rounds": no_progress_rounds,
            "planning_active": planning_active,
            "planning_has_revision": planning_has_revision,
            "planning_delivery_requested": planning_delivery_requested,
            "turn_claim_active": claim_active,
            "turn_claim_receipts": claim_receipts,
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
        # 报告任务由阶段策略提供指导。规划优先接续工作稿，普通咨询复用研究记录。
        if _lookup_task(ctx) is None:
            if bool(working.get("planning_active")):
                history.append(system_note_entry(
                    "已从中断恢复，用户已回答澄清问题。接下来继续推进规划，"
                    "不要再重复研究：若会话已有工作稿，先用 read_working_draft"
                    " 确认当前版本、已覆盖日期与待核实项，再按返回的 expected_revision_id"
                    " 增量补齐缺口；若还没有工作稿，先用 start_planning 建立规划，"
                    "再用 replace_itinerary_days 保存可讨论的框架，随后逐日补充细节。"
                    "已查过的资料用 read_thread_research 复用，不要重新查询同一内容。"))
            else:
                history.append(system_note_entry(
                    "已从中断恢复。本会话已查过的资料用 read_thread_research "
                    "复用，不要重新查询同一内容。"))
        return {
            "user_input": answer_text,
            "interaction_history": qa_history,
            "model_history": _jsonable(history),
            "interaction": None,
            # 规划草稿/工作稿已在本 Run 建立时的用户回答 = 继续排程的授权：
            # 即使此前没有编辑尝试或 ready=False，也建立交付义务。仅加载技能
            # 而未触碰草稿的纯条件讨论不因 Ask 升级为交付义务。
            "planning_delivery_requested": bool(
                working.get("planning_delivery_requested")
                or (working.get("planning_active")
                    and (working.get("planning_has_revision")
                         or working.get("turn_claim_active")))),
            "planning_delivery_nudged": False,
            "planning_delivery_note_sent": False,
            "deadline_nudged": False,
            "deadline": _extend_deadline_over_pause(working),
            "suspended_at": None,
            # 分段预算：用户回答 = 新段授权，段基线取当前累计值。
            "segment_token_base": int(working.get("total_tokens", 0)),
        }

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
                # 旧 cached 分支同款：时限已到不重放阶段结果。
                if _deadline(working) <= utc_now():
                    raise HarnessRuntimeError.from_error(
                        code=ErrorCode.RUN_LIMIT_EXCEEDED,
                        message="原执行时限已到，未重放阶段结果")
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
        request = ModelRequest(thread_id=ctx.thread_id, run_id=ctx.run_id,
            actor_user_id=rt.actor_user_id, context=rt.context,
            user_input=str(working.get("user_input") or ""),
            **_request_history_fields(working, _current_task_note(task)),
            context_checkpoint=checkpoint, auxiliary_usage=rt.auxiliary,
            usage_receipts=rt.usage_receipts,
            remaining_model_steps=step_limit - steps, is_cancelled=rt.is_cancelled,
            context_event_sink=event, allowed_tools=_stage_allowed_tools(rt, task),
            task_key=task.key if task else None,
            remaining_wall_clock_seconds=max(0, (deadline - utc_now()).total_seconds()),
            budget=ModelBudget(remaining, capped_output_limit,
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
        _check_limits(rt, run_id=ctx.run_id, model_steps=model_steps,
                      model_step_limit=model_step_limit, deadline=deadline,
                      total_tokens=int(state.get("total_tokens", 0)))
        # 归档前置同步 + ahead 检查（旧 recorded_stage 对 durable 阶段的
        # 语义：归档领先于状态即 corruption，先于模型调用拦截）。
        archived = sync_execution_archive(ctx, state,
                                          state.get("model_history") or [], deadline=deadline)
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
                         "deadline_nudged", "planning_delivery_note_sent",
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
            note = _budget_exhausted_note(task)
            terminal = ({"operation_id": task.operation_id, "business_outcome": "incomplete"}
                        if task else {})
            return AIMessage(content=note, response_metadata={
                "heritage_done": True, "heritage_note": note,
                "heritage_terminal": terminal,
                # 无任务预算收尾同样是"预算中断"（≠业务完成）：标记随
                # state 落库，下一次「继续」据此恢复规划段预算。
                "heritage_budget_exhausted": True})
        base_output_limit = (task.output_tokens if task
                             else derived_output_limit(max(0, token_budget - segment_used)))
        wall_gate, wall_output_limit = _wall_clock_call_limits(
            rt, deadline, base_output_limit)
        if wall_gate:
            note = _wall_clock_gate_note(task, state)
            terminal = ({"operation_id": task.operation_id, "business_outcome": "incomplete"}
                        if task else {})
            return AIMessage(content=note, response_metadata={
                "heritage_done": True, "heritage_note": note,
                "heritage_terminal": terminal,
                "heritage_budget_exhausted": True})
        finalizing = bool(task and (
            token_budget - total_tokens <= task.reserve_tokens
            or model_step_limit - model_steps <= task.reserve_steps
            or (deadline - utc_now()).total_seconds() <= task.reserve_seconds))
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
        elif not task and segment_used > int(token_budget * 0.8):
            budget_nudge = system_note_entry(
                "处理预算将尽：不要再发起新的工具调用或扩展内容；用最短的"
                "话收尾——确认已记录的条件，并告知用户可直接继续对话。")
        else:
            budget_nudge = None
        # 非任务轮（普通对话/规划）的墙钟收尾提示：与任务收尾预留同一
        # 思想，避免把全部时间耗在检索上而没有保存/回复机会。每 Run 一次。
        deadline_nudge = None
        if (task is None and not state.get("deadline_nudged")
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
        claim_note = (system_note_entry(str(state.get("turn_claim_note") or ""))
                      if state.get("turn_claim_note") else None)
        request_notes = ([budget_nudge] if budget_nudge else []) + (
            [deadline_nudge] if deadline_nudge else []) + loop_note + failure_notes + progress_notes
        if claim_note is not None:
            request_notes.append(claim_note)
        # C71 §5：任务状态每步注入（临时注，不进持久历史）。
        request_notes = _current_task_note(task) + request_notes
        planning_delivery = task is None and state.get("planning_delivery_requested")
        claim_active = (bool(state.get("turn_claim_active"))
                        and getattr(rt, "planning_claim_configured", False))
        stream_visible = _visible_stream_active(
            task=task, planning_delivery=bool(planning_delivery),
            claim_active=claim_active)
        planning_delivery_note_sent = bool(state.get("planning_delivery_note_sent"))
        if planning_delivery and not planning_delivery_note_sent:
            # 每个规划交付段只提示一次：Ask 恢复后 start_planning 才激活本轮
            # 规划意图时同样要收到「先落稿、再补查」的提醒（此前只在
            # model_steps==0 注入，Ask 之后恢复的会话永远收不到）。
            request_notes.append(system_note_entry(
                "用户委托你排定这趟行程。若还没有工作稿，先调用 replace_itinerary_days 保存日期框架"
                "（每天至少一条城市/主题锚点，地点或项目未核实可留空标待核实），保存后再围绕缺口"
                "逐日补查和补充；不要在保存前批量检索所有日期，也不要等所有细节查全再一次性保存。"
                "明确留作休息或自由活动的日期用 rest 保存，时间和地点可留空；尚未想好怎么排的日期"
                "不要拿休息占位。普通待核实事项可以保留说明，只有影响行程且无法合理代用户决定时才提问。"))
            planning_delivery_note_sent = True
        if (planning_delivery and rt.planning_gap is not None and "sterile" in progress_nudged
                and "sterile" not in (state.get("no_progress_nudged") or [])):
            gap = rt.planning_gap()
            if gap:
                request_notes.append(system_note_entry(f"当前已保存的行程：{gap}"))
        # C-a：已查资料摘要（前 3 个模型步注入——规划决策发生处）。
        # provider 每 Run 查一次 DB 并缓存在 rt 上，避免每步查询。
        if int(state.get("model_steps", 0)) <= 3 and task is None:
            digest_note = _research_digest_note(rt, ctx.thread_id)
        else:
            digest_note = None
        if digest_note:
            request_notes.append(digest_note)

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
                max_output_tokens=wall_output_limit,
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
            allowed_tools=_stage_allowed_tools(rt, task),
            task_key=task.key if task else None,
            turn_claim_enabled=claim_active,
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
                else:
                    await _retain_stage_costs(ctx, model_steps + 1)
                    raise
            else:
                note = _budget_exhausted_note(task)
                terminal = ({"operation_id": task.operation_id, "business_outcome": "incomplete"}
                            if task else {})
                return AIMessage(content=note, response_metadata={
                    "heritage_done": True, "heritage_note": note,
                    "heritage_terminal": terminal,
                    # 预留不足的体面收尾同样是预算中断（≠业务完成）。
                    "heritage_budget_exhausted": True})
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
            "planning_delivery_note_sent": planning_delivery_note_sent,
            "tool_failure_nudged": sorted(failure_nudged),
            "no_progress_nudged": list(progress_nudged),
        }
        if state.get("turn_claim_note"):
            # 一次性纠正注只进入刚刚结束的模型调用，不留在持久历史里。
            model_step_update["turn_claim_note"] = ""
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
            sync_execution_archive(ctx, state, history, deadline=_deadline(state))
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
        check_planning = task is None and state.get("planning_delivery_requested")
        claim_active = (task is None and bool(state.get("turn_claim_active"))
                        and getattr(rt, "planning_claim_configured", False))
        truncated = view["finish_reason"] == "length"
        # 只有可见 sink 真正打开时，provider 的 streamed 增量才等于
        # “用户已经看到”；核对/报告任务关闭 sink，正文必须在此补投影。
        stream_visible = _visible_stream_active(
            task=task, planning_delivery=bool(check_planning),
            claim_active=claim_active)
        streamed_to_user = bool(view["streamed"]) and stream_visible
        # 迁移投影的结构消息（heritage_projected）已由旧 model_step 投影过
        # 同文；声明核对失败时同样不能重复投影。
        projected = bool(meta.get("heritage_projected"))

        def planning_gap():
            # 工具结算写入失败计数，恢复时沿用同一结果。
            _streaks = state.get("tool_failure_streaks") or {}
            edit_failed = any(_streaks.get(name) for name in EDIT_TOOL_NAMES)
            coverage_gap = rt.planning_gap() if rt.planning_gap is not None else None
            if not edit_failed:
                return coverage_gap
            failed_edit = "本轮最后一次行程修改未保存。"
            return failed_edit + (coverage_gap or "")

        # 模型节点可在实际调用之前结束，此时沿用节点附带的终态。
        if meta.get("heritage_note") is not None:
            _check_cancelled(ctx)
            note = str(meta.get("heritage_note") or "")
            if meta.get("heritage_budget_exhausted"):
                gap = planning_gap() if check_planning else None
                if check_planning and gap:
                    note += "\n\n" + gap
                # 与长度截断共用同一结算口径：规划交付按覆盖缺口，声明协议
                # 已激活但终答未能核对时不得落到默认 complete。
                outcome = _interrupted_terminal_payload(
                    planning_delivery=bool(check_planning),
                    claim_active=claim_active, gap=gap, truncated=False,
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

        if check_planning and not truncated and view["done"] and not view["tool_calls"]:
            _check_cancelled(ctx)
            gap = planning_gap()
            if gap:
                can_continue = (
                    not _nudge_used(state, "planning_delivery")
                    and _can_continue_one_more_step(
                        rt, state, model_steps=model_steps, total_tokens=total_tokens))
                if can_continue:
                    history = history_from_state(state, decode_call=_tool_call_from_dict,
                                                 decode_result=_tool_result_from_dict)
                    history.append(system_note_entry(
                        f"核对实际保存的行程：{gap} 优先用已有事实补齐并保存；"
                        "没有依据的具体地点或时间不要编造，可保留待核实并在答复中说明；"
                        "有意留白可记为休息；确实需要用户决定才能推进时用 ask_user 询问。"))
                    return {"model_history": _jsonable(history), "planning_delivery_nudged": True,
                            "jump_to": "model"}
                # 缺口提示只能追加，不能替换模型已经给出的可读回答：
                # 先投影本轮终答正文（与下方声明核对失败分支同一口径），
                # 再追加系统缺口；否则用户只看到一条无上下文的缺口句。
                parts = _project_final_answer(
                    rt, ctx, state, view, projected=projected,
                    streamed_to_user=streamed_to_user)
                text = "\n\n" + gap if parts else gap
                rt.projector.emit(run_id=ctx.run_id, thread_id=ctx.thread_id,
                                  type=EventType.CONTENT_DELTA, payload={"text": text})
                return {"content_parts": parts + [text],
                        "terminal_payload": _decide_terminal(
                            task_present=task is not None,
                            planning_delivery=True, claim_active=claim_active,
                            gap=gap, truncated=False)}
            # 声明协议激活时由下方声明裁决唯一决定终态，避免覆盖缺口
            # 与声明各写一次 complete/incomplete 互相覆盖。
            if not claim_active:
                updates["terminal_payload"] = _decide_terminal(
                    task_present=task is not None,
                    planning_delivery=True, claim_active=False, gap=None,
                    truncated=False)

        # 终答声明协议：已有规划上下文时，纯文本终答不能直接宣称交付；声明
        # 只解释本轮，完成仍由本 Run 回执与当前 owner 快照裁决。
        if (task is None and claim_active
                and not truncated and view["done"] and not view["tool_calls"]):
            _check_cancelled(ctx)
            decision = _planning_claim_decision(
                ctx, state, view.get("turn_claim"),
                issue=view.get("turn_claim_issue"))
            if decision["kind"] in {"no_claim", "invalid"}:
                # 声明提示与覆盖缺口补稿提示分离：覆盖缺口可能已经消耗过
                # 自己的 nudge，不能让模型从未被要求声明就被判“无法核对”。
                if (not _nudge_used(state, "turn_claim")
                        and _can_continue_one_more_step(
                            rt, state, model_steps=model_steps, total_tokens=total_tokens)):
                    history = history_from_state(
                        state, decode_call=_tool_call_from_dict,
                        decode_result=_tool_result_from_dict)
                    history.append(system_note_entry(
                        decision.get("nudge")
                        or "本轮终答必须调用 submit_turn_claim 提交结构化声明；"
                           "没有本 Run 保存回执不得声称已修改。"))
                    return {"model_history": _jsonable(history),
                            "turn_claim_nudged": True, "jump_to": "model"}
                decision = {"kind": "incomplete",
                            "facts": decision.get("facts") or {},
                            "text": decision.get("text")}
            if decision["kind"] == "incomplete":
                # 声明核对失败不能抹掉模型已经给出的可读回答：正文照常
                # 投影，系统事实摘要追加在后，而不是替换正文。
                content_parts = _project_final_answer(
                    rt, ctx, state, view, projected=projected,
                    streamed_to_user=streamed_to_user)
                text = _planning_claim_summary(ctx, state, decision)
                if content_parts:
                    text = "\n\n" + text
                rt.projector.emit(run_id=ctx.run_id, thread_id=ctx.thread_id,
                                  type=EventType.CONTENT_DELTA, payload={"text": text})
                return {"content_parts": content_parts + [text],
                        "terminal_payload": _decide_terminal(
                            task_present=task is not None,
                            planning_delivery=bool(check_planning),
                            claim_active=True, gap=None, truncated=False,
                            claim_kind="incomplete")}
            if decision["kind"] == "complete":
                # 本轮确有成功保存但终答正文为空（模型只提交了声明）：
                # 先提示模型用面向用户的文字确认改动，避免已完成却沉默
                # 收尾；再次为空时由下方回执保存表述兜底，不循环提示。
                _receipts = state.get("turn_claim_receipts")
                _receipts = _receipts if isinstance(_receipts, Mapping) else {}
                _write = _receipts.get("write")
                if (not state.get("content_parts") and not view.get("content")
                        and isinstance(_write, Mapping)
                        and _receipts.get("write_status") == "ok"
                        and not _nudge_used(state, "empty_final")
                        and _can_continue_one_more_step(
                            rt, state, model_steps=model_steps, total_tokens=total_tokens)):
                    history = history_from_state(
                        state, decode_call=_tool_call_from_dict,
                        decode_result=_tool_result_from_dict)
                    history.append(system_note_entry(
                        "本轮行程修改已成功保存。请用 2–3 句自然中文告诉用户："
                        "行程已保存、主要安排或改动了什么、还有哪些待核实事项；"
                        "不要只提交声明，也不要复述回执原文或字段名。"))
                    return {"model_history": _jsonable(history),
                            "empty_final_nudged": True, "jump_to": "model"}
                updates["terminal_payload"] = _decide_terminal(
                    task_present=task is not None,
                    planning_delivery=bool(check_planning), claim_active=claim_active,
                    gap=None, truncated=False, claim_kind="complete")

        # 一次响应的 assistant 文本可能和 tool_calls / interaction 同时存在；
        # 先保存并投影文本（流式已发增量则不重发）。迁移投影的结构消息
        # （heritage_projected）不再投影——旧 model_step 已投影过同文。
        if (view["content"] and not projected
                and (task is None or view["request_interaction"])
                and not (truncated and (check_planning or task or claim_active))):
            visible = ctx.visible if isinstance(ctx.visible, VisibleTextRedactor) else VisibleTextRedactor()
            # Provider 的 streamed 只是传输方式；核对/报告路径关闭了可见
            # sink，这些路径即使 streamed=True 也必须整段缓冲后投影。
            if not streamed_to_user:
                safe = visible.feed(view["content"])
                if safe:
                    rt.projector.emit(run_id=ctx.run_id, thread_id=ctx.thread_id,
                        type=EventType.CONTENT_DELTA, payload={"text": safe})
            tail = visible.flush()
            if tail:
                rt.projector.emit(run_id=ctx.run_id, thread_id=ctx.thread_id,
                    type=EventType.CONTENT_DELTA, payload={"text": tail})
            visible_content = visible.text or redact_visible_text(view["content"])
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
        if not _parts_now and not truncated and view.get("done") and not view.get("tool_calls"):
            _receipts = state.get("turn_claim_receipts")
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
            # 长度触顶先自动续写（最多 2 次）：保留已生成正文并投影，
            # 再让模型从中断处继续；未完整的工具调用不进入续写（响应含
            # tool_calls 时直接走截断终态，正文仍按下方口径投影）。
            continuations = int(state.get("length_continuations") or 0)
            if (task is None and not view["tool_calls"] and continuations < 2
                    and _can_continue_one_more_step(
                        rt, state, model_steps=model_steps, total_tokens=total_tokens)):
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
            gap = planning_gap() if check_planning else None
            # 截断不采信声明，也不按覆盖缺口默认完成；声明协议激活时同样
            # 必须落未完成，不能因 check_planning=False 退回空载荷。
            terminal = _interrupted_terminal_payload(
                planning_delivery=bool(check_planning),
                claim_active=claim_active, gap=gap, truncated=True)
            if task:
                note = task_terminal_content(task, note)
                terminal = {"operation_id": task.operation_id,
                            "business_outcome": "incomplete" if task.status == "pending" else task.status}
                if task.status in SAVED_TASK_STATUSES:
                    terminal["assessment"] = task.status
            elif gap:
                note += gap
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
            rt.projector.emit(run_id=ctx.run_id, thread_id=ctx.thread_id,
                type=EventType.INTERACTION_REQUEST,
                payload={
                    "interaction_id": interaction.interaction_id,
                    "prompt": interaction.prompt,
                    "options": interaction.options,
                    "multi_select": interaction.multi_select,
                    "allow_free_text": interaction.allow_free_text,
                    "field": interaction.field,
                    # T3：多题卡渲染载荷（空=单题，前端走旧卡）。
                    "questions": [dict(item) for item in interaction.questions],
                })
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
            # 声明与普通工具同轮时 provider 会移出声明；模型看不到被丢弃的
            # 调用，必须在下一模型步明确告知，否则它以为本轮已声明并在
            # 最终纯文本轮不再提交。
            issue = view.get("turn_claim_issue")
            if claim_active and issue:
                claim_note = _claim_issue_nudge(issue)
                if claim_note:
                    updates["turn_claim_note"] = claim_note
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
            from Agent.runtime.stage_journal import digest as _dg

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
                updates["terminal_payload"] = {"operation_id": task.operation_id,
                        "business_outcome": "incomplete" if task.status == "pending" else task.status,
                        **({"assessment": task.status} if task.status in SAVED_TASK_STATUSES else {})}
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
        effective_tools = _stage_allowed_tools(rt, task)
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
                await reconcile_journal_unknown(ctx, call, state=dict(state),
                    round_index=round_index, tool_execution_context=tool_execution_context,
                    prior_usage=prior_usage)

        plan: dict[str, Any] = {}
        for call in call_objs:
            plan[call.tool_call_id] = {"kind": "scheduled", "call": _tool_call_to_dict(call)}
        # capability 策略（B07-C4）：不在阶段允许集合的调用不到达 executor。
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
        # mutation_scope 批级互斥 + 收尾暂停。
        scopes: dict[str, list[ToolCallRequest]] = {}
        for call in call_objs:
            if plan[call.tool_call_id]["kind"] != "scheduled":
                continue
            descriptor = rt.executor.get_descriptor(call.name)
            if descriptor and descriptor.mutation_scope:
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
            batch_results = await execute_scheduled_batch(
                ctx, state, scheduled, round_index=round_index, emitted=emitted,
                tool_execution_context=tool_execution_context,
                prior_usage=prior_usage, reuse_by_call=reuse_by_call)
            for call in scheduled:
                result, reused = batch_results[call.tool_call_id]
                plan[call.tool_call_id] = {
                    "kind": "executed", "call": _tool_call_to_dict(call),
                    "result": _tool_result_to_dict(result),
                    **({"reused": True} if reused else {})}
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
    """resume 值 → 下一模型步的 user_input（C23 契约为字符串）。"""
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
