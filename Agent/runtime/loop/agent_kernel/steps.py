# -*- coding: utf-8 -*-
"""执行步进中间件（旧 ``context_step``/``model_step`` 语义的内核搬迁）。

三钩子与旧图节点的对应（语义 1:1，行号见旧 graph_loop.py）：

- ``before_model`` ＝ 旧 tool_step 尾部结算 + ask_user 节点 + context_step：
  工具轮簿记（连败/签名/无进展/历史追加/计数）→ 挂起答案消费（交互历史、
  墙钟顺延、分段基线重置）→ 上下文准备（辅助调用、任务政策、分段预算）。
  三段在同一钩子内按旧图节点顺序串行，值经 working 副本传递。
- ``wrap_model_call`` ＝ 旧 model_step 前半：取消/限额检查、任务阻断与
  预算耗尽的**体面短路**（不调模型，语义标记进 AIMessage）、收尾/80% 预算
  提示、工具连败与无进展提示注入、ModelRequest 装配（脱敏流/思考通道/
  账本闭包）。nudge 标记经 ``ExtendedModelResponse`` 的 Command **与模型
  节点同检查点**落账（消除旧图的崩溃重放窗口）。
- ``after_model`` ＝ 旧 model_step 后半：计数与文本投影（流式已发增量则不
  重发）、ask 分支（交互创建/事件/挂起标记）、工具批规划（能力过滤、
  mutation_scope 互斥、收尾暂停、**激活先行串行执行**）、done 分支（任务
  完成催办、静默收尾护栏、terminal_payload）。

响应语义的**唯一**来源是 checkpoint 里的 AIMessage（``response_metadata``
标记 + 合成 ask_user tool_call），after_model 重跑（崩溃恢复）也不依赖
进程内槽位。

**已登记偏差**（供审核核对）：① 旧图批前整批 reconcile journal-unknown
调用 → 新形态下在各调用执行入口 reconcile（exactly-once 语义不变）；②
nudge 标记由模型节点 Command 原子落账（强于旧图）；③ ``route`` 通道不再
写入（create_agent 由 tool_calls/\\_jump\\_to 驱动路由；通道保留供迁移）。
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
from Agent.runtime.model import ModelRequest, ToolCallRequest
from Agent.runtime.model_accounting import (
    RESERVATION_SHORTFALL_MESSAGE,
    ModelBudget,
    ModelUsageReceipts,
)
from Agent.runtime.stage_journal import STAGE_VERSION, digest
from Agent.runtime.tools import ToolResult
from Agent.runtime.task_policy import task_saved_before_provider_failure, task_terminal_content
from Agent.runtime.visible_text import VisibleTextRedactor, redact_visible_text
from Agent.runtime.types import InteractionRequest
from ..graph_loop import (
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
    _interaction_to_dict,
    history_from_state,
    assistant_entry,
    system_note_entry,
    interaction_entry,
    tool_exchange_entry,
)
from ..model_history import research_record_id, tool_call_signature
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
    """T2-8①：投影 MODEL_USAGE 事件 + 喂 Run 级收据（压缩触发的 provider
    精确口径）。收据是事件的派生缓存；record 严格校验（与事件同源）。"""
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
    except Exception:  # noqa: BLE001 — 事件流不可读时按零保留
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
    """任务阶段工具面：任务白名单与运行期可用集取交集。

    ``allowed_tools=None`` 表示"不限制"，``()`` 表示"一个都不许"——两者语义
    不同，不能把 None 归一成空元组（审核前车：会让测试与无目录装配全禁工具）。

    阶段白名单是**收窄**，不是提示：交集为空必须 fail-closed（返回空元组，
    调用方拒绝全部工具），不能回退到运行期全量集。旧实现
    ``narrowed or allowed`` 在工具改名/目录裁剪时会让整段收窄静默消失，
    模型拿到全量工具（2026-11-03 契约审计 P0）。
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
    """把阶段外的已调度调用改写成 reject 结果（planner 与恢复批次共用）。

    恢复批次的 ``kind=scheduled`` 条目来自旧 checkpoint，不会再走 planner；
    只把阶段集传给执行上下文而不做 reject，会让旧现场的 ``update_draft``
    直接到达 executor（对抗审核已复现）。执行门必须与规划器同源。
    """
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
    except Exception:  # noqa: BLE001 — 事件流不可读/计量失败按零保留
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
    """循环检测配置（limits 字段；overrides fail-closed 解析，告警计数）。

    装配期做生效阈值对校验（组二审核 P2-a）：部分键覆盖经全局回落后
    ``hard<warn`` 的条目整体忽略（解析期看不到回落对）。"""
    overrides, _ignored = parse_overrides(
        getattr(rt.limits, "loop_detect_overrides", "") or "")
    return drop_invalid_overrides(LoopDetectionConfig(
        warn=int(getattr(rt.limits, "loop_detect_warn", 3)),
        hard=int(getattr(rt.limits, "loop_detect_hard", 5)),
        freq_warn=int(getattr(rt.limits, "loop_detect_freq_warn", 30)),
        freq_hard=int(getattr(rt.limits, "loop_detect_freq_hard", 50)),
        overrides=overrides,
    ))


class AgentStepsMiddleware(AgentMiddleware):
    """执行步进（模型前结算/装配 + 模型后投影/分支）。"""

    name = "agent_steps"

    # ──────────────────────────────────────────────────────────────────
    # before_model
    # ──────────────────────────────────────────────────────────────────

    async def abefore_model(self, state, runtime):
        ctx: KernelContext = runtime.context
        # 阶段步号在结算前捕获：结算（审阅 aux 步并入）会改 model_steps，
        # context 作用域与回执键必须同源（P2-6）。
        ctx.context_stage_step = int(state.get("model_steps", 0))
        _scope_stage(ctx, state, "context_step", ctx.context_stage_step)
        # 组二审核 P2-d（第二轮复核）：收据是"每次执行"生命周期（resume
        # 新建）——再水化必须在**首个上下文准备之前**（压缩触发的精确口
        # 径消费点在 _prepare_context，晚于 wrap）；从事件流回填本 Run 已
        # 有回执（best effort，保留窗外事件不追溯）。
        if (ctx.rt.usage_receipts is not None
                and not ctx.rt.usage_receipts.attempted):
            try:
                for event in ctx.rt.projector.list_after(ctx.run_id):
                    if event.type is EventType.MODEL_USAGE:
                        ctx.rt.usage_receipts.record(event.payload)
            except Exception:  # noqa: BLE001 — 再水化失败回落纯估算口径
                pass
        # 结算把审阅辅助费用 drain 入 state；同节点后续失败（答案消费/
        # 上下文准备）会使节点不提交——在结算**前**捕获账本基线，失败
        # 路径按差额回填（P2-4 修正：此前捕获点位于结算之后，回填恒为零）。
        aux_before = ((int(getattr(ctx.rt.auxiliary, "tokens", 0) or 0),
                       int(getattr(ctx.rt.auxiliary, "model_steps", 0) or 0))
                      if ctx.rt.auxiliary else (0, 0))
        working = dict(state)
        # 归档预同步（旧 context_step 每阶段的 sync 语义：**无条件**——
        # 空历史也要建 head，恢复路径的 _require_archive 才能通过；
        # ahead 即 corruption 拦截）。
        # deadline 必须扣掉交互挂起时长（_extend_deadline_over_pause）：
        # 预同步发生在 resume 答案消费**之前**，working 里的 deadline 仍是
        # 挂起前写入的值——真机 2026-11-07：挂起超过 wall_clock 的 Ask 在
        # 恢复第一钩子就报"执行归档提交时已超过本轮时限"，延长逻辑本身
        # （_consume_ask_answer）根本没机会执行。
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
        # 循环警告注入（组二审核 P1-3/P2-2 修正）：**不再经 ctx 槽转移**——
        # ctx 槽不落 checkpoint，崩溃即丢且无法清空（每步重复注入）。改为
        # wrap_model_call 直读 state 的 pending、随模型节点 Command 清空：
        # 一次性语义由"读后即清"承载，崩溃窗口内 pending 持久保留（重放
        # 后仍注入恰一次）。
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
                except Exception:  # noqa: BLE001 — 回填失败按零保留
                    pass
            raise
        updates.update(prepared)
        return updates or None

    def _settle_tool_round(self, working: dict, ctx: KernelContext) -> dict[str, Any]:
        """上一工具轮的簿记结算（旧 tool_step 尾部的等价物）。

        结算守卫：``batch_plan`` 在场 = 未结算。节点状态写入是原子的——
        本钩子完成时批计划随其余更新一并清空；崩溃重跑时批计划仍在场，
        恰好再结算一次（不会双计）。
        """
        # await 边界 b（旧图语义）：工具执行返回后、任何可重放历史提交
        # 前重新检查取消——已执行的轮次不得被后续模型步读到。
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

        # 连续失败计数：一次失败 +1，成功清零（含被拒调用——与旧图一致）。
        streaks = dict(working.get("tool_failure_streaks") or {})
        for result in results:
            if result.ok:
                streaks[result.name] = 0
            else:
                streaks[result.name] = int(streaks.get(result.name, 0)) + 1
        streaks = {name: count for name, count in streaks.items() if count > 0}
        # 无进展研究识别（有界状态）；"推进"只认真实 mutation_scope 成功。
        signatures = dict(working.get("tool_call_signatures") or {})
        signature_records = dict(working.get("tool_signature_record_ids") or {})
        advanced = False
        planning_active = bool(working.get("planning_active"))
        planning_has_revision = bool(working.get("planning_has_revision"))
        planning_delivery_requested = bool(working.get("planning_delivery_requested"))
        for call, result in zip(calls, results):
            if call.tool_call_id in rejected_ids:
                continue  # 未执行的调用不参与进度统计
            # 实际尝试落稿即进入交付核对；不能只靠首句意图正则。
            # 包括写入失败和 ask 恢复后补条件，避免正文完成、工作稿仍旧版。
            if call.name == "edit_working_draft":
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
            if (result.ok and call.name in {"read_working_draft", "edit_working_draft"}
                    and isinstance(result.content, dict)
                    and result.content.get("working_revision_id")):
                planning_has_revision = True
            descriptor = rt.executor.get_descriptor(result.name)
            if result.ok and descriptor is not None and descriptor.mutation_scope and not descriptor.task_activation:
                advanced = True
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
            "batch_plan": {},
        }
        # C71 §7：辅助审阅调用并入同一 Run 计数。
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
        # 恢复注记按任务上下文分支（真机 2026-11-07 复核）：Ask 可能用于
        # 咨询、修改或报告澄清，不能一律引导成"读稿改稿/立即建稿"。
        # - 任务进行中（报告等）：TaskContract 注记每步注入，不重复引导；
        # - 规划进行中（挂起前已 start_planning）：把第一步引到读稿/建稿，
        #   避免碎查询烧普通段预算（该场景挂起前 planning_active=True，
        #   resume 后预算已是规划档）；
        # - 其余（纯咨询等）：只保留防重复研究一句，新研究照常允许。
        if _lookup_task(ctx) is None:
            if bool(working.get("planning_active")):
                history.append(system_note_entry(
                    "已从中断恢复，用户已回答澄清问题。接下来直接完成规划，"
                    "不要再重复研究：若会话已有工作稿，先用 read_working_draft"
                    " 确认当前版本与要改的活动，再按返回的 expected_revision_id"
                    " 逐项提交修改；若还没有工作稿，立即用 start_planning 建立"
                    "规划并按已确认条件排稿。已查过的资料用 read_thread_research"
                    " 复用，不要重新查询同一内容。"))
            else:
                history.append(system_note_entry(
                    "已从中断恢复。本会话已查过的资料用 read_thread_research "
                    "复用，不要重新查询同一内容。"))
        return {
            "user_input": answer_text,
            "interaction_history": qa_history,
            "model_history": _jsonable(history),
            "interaction": None,
            "planning_delivery_nudged": False,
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

        request = ModelRequest(thread_id=ctx.thread_id, run_id=ctx.run_id,
            actor_user_id=rt.actor_user_id, context=rt.context,
            user_input=str(working.get("user_input") or ""),
            **_request_history_fields(working, _current_task_note(task)),
            context_checkpoint=checkpoint, auxiliary_usage=rt.auxiliary,
            usage_receipts=rt.usage_receipts,
            remaining_model_steps=step_limit - steps, is_cancelled=rt.is_cancelled,
            context_event_sink=event, allowed_tools=_stage_allowed_tools(rt, task),
            remaining_wall_clock_seconds=max(0, (deadline - utc_now()).total_seconds()),
            budget=ModelBudget(remaining, task.output_tokens if task else 8192,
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
                # 旧 cached 分支同款：unpack 校验信封、validate 校验计数
                # 单调/历史追加——损坏回执一律 stage_receipt_invalid，
                # 绝不回落重调模型（P0 门 2 / exactly-once）；失败时保留
                # 本步已发生成本（与 begin 失败同 containment）。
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
                         "tool_failure_nudged", "no_progress_nudged",
                         "loop_warning_pending",
                         "conversation_context_checkpoint")
                        if key in output}),
                )
            ctx.stage_receipt_pending = (receipt_key, fingerprint)
        else:
            ctx.stage_receipt_pending = None
        # 分段预算分级处置（旧 model_step 793-835）：>100% 在调模型之前
        # 体面落地；任务进行收尾预留提示；非任务 80% 提示收尾。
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
        finalizing = bool(task and (
            token_budget - total_tokens <= task.reserve_tokens
            or model_step_limit - model_steps <= task.reserve_steps
            or (deadline - utc_now()).total_seconds() <= task.reserve_seconds))
        if finalizing:
            # 阶段感知：报告任务禁改稿，收尾注记不能教被禁工具（契约审计 2026-11-03 P0）。
            # 以 TaskContract 自己的工具面为唯一判据，不按任务名硬编码。
            can_edit = not (task and task.allowed_tools
                            and "edit_working_draft" not in task.allowed_tools)
            edit_step = (
                "用 edit_working_draft 的 update 逐项修正具体冲突（每次只改一处，失败按返回的 "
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
        # 循环检测延迟注入（T2-1，deer-flow 同型）：批规划期判定的警告
        # 在下一次模型调用前进入请求级注——不破坏 tool_call/result 配对。
        # 直读 state（组二审核 P1-3/P2-2）：注入后随本节点 Command 清空，
        # 崩溃窗口内 pending 持久保留（重放后仍恰注入一次）。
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
        request_notes = ([budget_nudge] if budget_nudge else []) + loop_note + failure_notes + progress_notes
        # C71 §5：任务状态每步注入（临时注，不进持久历史）。
        request_notes = _current_task_note(task) + request_notes
        planning_delivery = task is None and rt.planning_gap is not None and state.get("planning_delivery_requested")
        if planning_delivery and model_steps == 0:
            request_notes.append(system_note_entry(
                "用户委托你排定这趟行程。先用现有资料形成可用安排并保存，再查会改变安排的事实。"
                "明确留作休息或自由活动的日期用 rest 保存，时间和地点可留空；尚未想好怎么排的日期不要拿休息占位。"
                "普通待核实事项可以保留说明，只有影响行程且无法合理代用户决定时才提问。"))
        if (planning_delivery and "sterile" in progress_nudged
                and "sterile" not in (state.get("no_progress_nudged") or [])):
            gap = rt.planning_gap()
            if gap:
                request_notes.append(system_note_entry(f"当前已保存的行程：{gap}"))
        # C-a：已查资料摘要（前 3 个模型步注入——规划决策发生处）。
        # provider 每 Run 查一次 DB 并缓存在 rt 上，避免每步查询。
        if int(state.get("model_steps", 0)) <= 3:
            digest_note = _research_digest_note(rt, ctx.thread_id)
        else:
            digest_note = None
        if digest_note:
            request_notes.append(digest_note)

        logical_call_id = digest([ctx.run_id, "model", rt.execution_attempt, model_steps])
        # 组二审核 P2-9/P1-9：本调用内"已预留但无终态回执"的记账格
        # （call_id → reserved_tokens）。**只补跨 handler 失败边界**：
        # provider 返回的 token_usage = accounting.charged 已含其内部重试
        # 的全部净成本（reserve 即入 charged），内核层不得再补——仅当本次
        # handler 整体失败、其账目对象被放弃（超窗重试重建 accounting）时，
        # 该格在进入重试前结转为 ``carried`` 并清零，随 Command 计入总量。
        abandoned: dict[str, int] = {}
        carried = 0

        def record_model_usage(receipt):
            # 只投影事件；计数由模型节点 Command 统一落账（P1-4）——异常
            # 保留路径从事件流按 ModelUsageReceipts 语义补差。
            rt.projector.emit(run_id=ctx.run_id, thread_id=ctx.thread_id,
                type=EventType.MODEL_USAGE,
                payload={**receipt, "model_step": model_steps + 1,
                         "logical_call_id": logical_call_id})
            # T2-8①：同回执喂 Run 级收据（压缩触发的 provider 精确口径）。
            if rt.usage_receipts is not None:
                rt.usage_receipts.record(receipt)
            # 组二审核 P2-9：本调用内被放弃尝试的预留（超窗重试的首次失败
            # /provider 未知用量）不进入重试账目的 charged——记录其预留，
            # 随模型节点 Command 计入 total_tokens。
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
                max_output_tokens=task.output_tokens if task else 8192,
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
            stream_sink=emit_stream_delta if task is None and not planning_delivery else None,
            thinking_sink=(emit_thinking_delta if rt.expose_thinking else None),
        )
        ctx.current_model_request = our_request
        # T2-6 悬空调用 fail-fast：模型步入口若有未闭合的工具调用（上一
        # AIMessage(tool_calls) 之后没有配对的 ToolMessage），停止执行——
        # 绝不把悬空现场喂回模型（正式规格：缺失/不完整必须 fail-closed，
        # 不得伪造历史）。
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
                # T2-7 压缩超窗恢复：provider 专用超窗码 → prepare_context(force)
                # 压缩 → 重试一次（重试仍超窗则按原语义失败）。仅 provider
                # 异常携带 kind——非 provider 错误（含预扣不足）不经此路径。
                # 组二审核 P2-9：重试结果**落入统一记账装配**（此前
                # `return await handler(request)` 直接返回，跳过 total_tokens
                # /nudge/回执/警告清空——整个模型步账目在重试路径上丢失）。
                if (hasattr(error, "kind")
                        and error.kind is ModelProviderFailureKind.CONTEXT_OVERFLOW
                        and not overflow_retried and callable(prepare)):
                    overflow_retried = True
                    # 组二审核 P1-9：失败 handler 的账目对象整体被放弃——
                    # 其预留（含 provider 内部重试的历次 reserve）在此结转
                    # 一次并清空；重试 handler 自身的 charged 已含其内部
                    # 重试，不再补差。
                    carried += sum(abandoned.values())
                    abandoned.clear()
                    await prepare(our_request, force=True)
                    # 组二审核 P2-10：force 压缩写在本步请求的 checkpoint
                    # 副本上——随模型节点 Command 落账，防止下一步重做同
                    # 一轮运行级压缩。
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
        # 模型步计数 + 任务政策 + nudge 标记：**随模型节点一次落账**（经
        # ExtendedModelResponse 的 Command）——旧 model_step 在节点输出里
        # 提交计数；after_model 失败不得丢持久计数（P1-4）。任务政策每步
        # 刷新是旧 model_step 的既有语义（C71 §7：工具轮/审阅预算读这里
        # 固化的额度，不重复查询 TaskPolicy）。
        response_view = _pack_response(result)
        # T2-3 降级终态：主模型不可用、次模型接管成功——降级响应**不冒充
        # 正常结果**（方案 v4 裁定）：构造 MODEL_PROVIDER_UNAVAILABLE 走
        # 既有唯一 FAILED 终结路径（失败通知 + 已产出正文保留），不新增
        # 状态机。费用保留路径与超窗同 containment。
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
            "tool_failure_nudged": sorted(failure_nudged),
            "no_progress_nudged": list(progress_nudged),
        }
        if loop_pending:
            # 组二审核 P1-3：注入即消费（随模型节点一次清空）。
            model_step_update["loop_warning_pending"] = ""
        if overflow_retried and overflow_checkpoint is not None:
            # 组二审核 P2-10：force 压缩的运行级摘要随本步落账。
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
        planning_gap = (rt.planning_gap if task is None and state.get("planning_delivery_requested")
                        else None)

        # 短路终局（任务阻断 / 预算耗尽）：语义来自模型节点的 AIMessage。
        # **不计数**——模型步没有被消费（与旧图两分支一致：计数在预算
        # 检查与模型调用之后才递增）。
        if meta.get("heritage_note") is not None:
            _check_cancelled(ctx)
            note = str(meta.get("heritage_note") or "")
            if planning_gap is not None and meta.get("heritage_budget_exhausted"):
                gap = planning_gap()
                if gap:
                    note += "\n\n" + gap
                updates["terminal_payload"] = {"business_outcome": "incomplete" if gap else "complete"}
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

        # 计数已随模型节点 Command 落账（P1-4）：此处只读。pending 账本
        # 仅服务异常保留路径（节点未提交时的 drain 补偿），正常步不登记。
        model_steps = int(state.get("model_steps", 0))
        total_tokens = int(state.get("total_tokens", 0))

        if planning_gap is not None and view["done"] and not view["tool_calls"]:
            _check_cancelled(ctx)
            gap = planning_gap()
            if gap:
                can_continue = (
                    not state.get("planning_delivery_nudged")
                    and model_steps < int(state.get("model_step_limit", rt.limits.max_model_steps))
                    and int(state.get("tool_rounds", 0)) < _tool_round_limit(rt, state)
                    and total_tokens < _segment_budget(rt, state, None)
                    and utc_now() < _deadline(state)
                )
                if can_continue:
                    history = history_from_state(state, decode_call=_tool_call_from_dict,
                                                 decode_result=_tool_result_from_dict)
                    history.append(system_note_entry(
                        f"核对实际保存的行程：{gap} 优先用已有事实补齐真实安排并保存。"
                        "有意留白可记为休息；确实需要用户决定才能推进时用 ask_user 询问。"))
                    return {"model_history": _jsonable(history), "planning_delivery_nudged": True,
                            "jump_to": "model"}
                text = "\n\n" + gap if state.get("content_parts") else gap
                rt.projector.emit(run_id=ctx.run_id, thread_id=ctx.thread_id,
                                  type=EventType.CONTENT_DELTA, payload={"text": text})
                return {"content_parts": list(state.get("content_parts") or []) + [text],
                        "terminal_payload": {"business_outcome": "incomplete"}}
            updates["terminal_payload"] = {"business_outcome": "complete"}

        # 一次响应的 assistant 文本可能和 tool_calls / interaction 同时存在；
        # 先保存并投影文本（流式已发增量则不重发）。迁移投影的结构消息
        # （heritage_projected）不再投影——旧 model_step 已投影过同文。
        projected = bool(meta.get("heritage_projected"))
        if (view["content"] and not projected
                and (task is None or view["request_interaction"])):
            visible = ctx.visible if isinstance(ctx.visible, VisibleTextRedactor) else VisibleTextRedactor()
            # Provider 的 streamed 表示使用流式传输；规划核对关闭了可见 sink。
            if planning_gap is not None or not view["streamed"]:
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

        # 交互请求：暂停等待 resume（ask 分支优先于工具分支，与旧图一致）。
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
                tool_rounds = int(state.get("tool_rounds", 0))
                tool_round_limit = _tool_round_limit(rt, state)
                if (task.status == "pending" and not state.get("task_completion_nudged")
                        and not state.get("task_finalizing")
                        and model_steps < int(state.get("model_step_limit", rt.limits.max_model_steps))
                        and tool_rounds < tool_round_limit):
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
                        **({"assessment": task.status} if task.status in {"complete", "partial", "needs_decision"} else {})}
                return updates
            # 静默收尾护栏（每 Run 一次；再次收尾如实放行）。
            content = (view["content"] or "").strip()
            hanging = not content or content.endswith(("：", ":", "—", "…"))
            if hanging and not state.get("silent_done_nudged"):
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
        # 非终态、非工具、非问答的普通响应：继续下一模型步（旧图
        # route="again" 的等价物；jump_to="model" 的目的地是 before_model，
        # 上下文准备每步照跑——与旧图 route=again → context_step 一致）。
        updates["jump_to"] = "model"
        return updates

    def _record_and_detect_loop(self, state: Mapping[str, Any], ctx: KernelContext,
                                calls: list[dict[str, Any]]) -> dict[str, Any]:
        """批规划期的循环检测（T2-1）：记录本批指纹/频率并评估。

        记录口径（组二审核 P1-4/P2-1 修正）：窗口按**轮**存批指纹
        （``batch_fingerprint``，与评估侧同源）；频率按调用名 +1。评估在
        落账后状态上进行（记录 → 评估；评估纯读不再 +1）——崩溃重入
        （幂等键 ``loop_recorded_round``）时对同一落账后状态重评，结论
        一致。硬停时返回 ``loop_hard_stop``/``loop_hard_stop_message``，
        调用方据此拒绝整批调度。"""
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
        """批级决策（旧 tool_step 批处理段的等价物；激活先行串行执行）。"""
        rt = ctx.rt
        round_index = int(state.get("tool_rounds", 0))
        # 阶段工具面是**唯一**执行权威：schema 披露与执行门必须用同一个集合。
        # 旧实现执行门取 rt.allowed_tools（运行期全量），报告阶段模型仍可执行
        # update_draft/start_planning（只是看不见）——白名单形同虚设。
        # task 由 after_model 传入：不再每轮重复查库（含 digest 读取）。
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
        # T2-5 工具目录晋升：延迟披露工具未晋升（未经 search_tools/load_skill
        # 确认可用，或目录已变化致旧晋升作废）→ 拒绝该调用（可修正，不终止
        # Run）。常驻工具与非延迟工具不受影响；catalog 未装配时短路。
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
# 护栏常量单一来源：从旧图模块导入（T2A 期旧模块仍承载历史投影；删除门
# 完成后随迁至本包常量）。

from ..graph_loop import (  # noqa: E402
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
