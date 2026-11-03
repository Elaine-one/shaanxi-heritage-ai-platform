# -*- coding: utf-8 -*-
"""工具执行机制（旧 ``tool_step`` 的 journal 化执行体的内核搬迁）。

承载与旧图逐条对应的机制：回执（tool_journal）begin/finish 与 unknown
结果的 reconcile、权限 preflight、有界审阅网关注入、TOOL_CALL/TOOL_RESULT
事件投影（prior 事件去重）、RAG sources 事件。批级**决策**（能力过滤、
mutation_scope 互斥、收尾暂停、激活先行）在 ``steps.py`` 的 after_model；
本模块只做"给定一个调用，journal 化执行并记录"。

与旧图的**已登记偏差**：旧 tool_step 在启动并行批次前先 reconcile 整批的
journal-unknown 调用；新形态下 reconcile 发生在各调用执行入口（并发委托），
批内兄弟调用的启动顺序不再严格先于 reconcile——回执的 exactly-once 语义
（unknown 不重调、fail-closed）不受影响，登记入档供审核核对。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any, Mapping, Sequence

from Agent.core.contracts import ErrorCode, EventType, utc_now

from Agent.runtime.auxiliary_model import AuxiliaryUsage
from Agent.runtime.errors import HarnessRuntimeError
from Agent.runtime.model import ToolCallRequest
from Agent.runtime.model_accounting import ModelUsageReceipts
from Agent.runtime.review_gateway import BoundedReviewGateway
from Agent.runtime.run_context import ExecutionHistoryReader
from Agent.runtime.source_projection import (
    RAG_SEARCH_TOOL_NAME,
    emit_sources_event_from_tool_content,
)
from Agent.runtime.tool_journal import call_fingerprint, journal_error
from Agent.runtime.tools import ToolResult

from Agent.runtime.execution_archive import ARCHIVE_VERSION, archive_error
from ..graph_loop import (
    _deadline,
    _segment_budget,
    _tool_call_from_dict,
    _tool_result_from_dict,
    _tool_result_to_dict,
    history_from_state,
)

__all__ = [
    "build_tool_execution_context",
    "execute_journaled_call",
    "execute_scheduled_batch",
    "prior_round_usage",
    "reconcile_journal_unknown",
    "record_tool_result",
    "rendered_tool_content",
    "resolve_archive",
    "sync_execution_archive",
]


_UNSET = object()


def build_tool_execution_context(
    ctx, state: Mapping[str, Any], *, deadline: datetime,
    allowed_tool_names: Sequence[str] | None | object = _UNSET,
) -> dict[str, Any]:
    """构造单次工具执行的上下文（旧 tool_step 头部的等价物）。

    含执行历史读取器、allowed_tools 注入与有界审阅网关（预算与主循环同源）。

    ``allowed_tool_names`` 是**阶段有效工具面**（``_stage_allowed_tools`` 的
    结果）。旧实现固定取 ``rt.allowed_tools``（运行期全量），导致
    ``search_tools`` 在报告阶段仍披露并晋升白名单外工具（契约审计 P0）。
    未传时保持旧行为（兼容非阶段调用点）。
    """
    rt = ctx.rt
    tool_execution_context = dict(rt.execution_context or {})
    # 本轮用户原话（run 级、不持久化）：报告工具用它判断"用户是否明确要求生成"，
    # 避免模型在"帮我安排一下"这类规划请求里自行启动报告（E1）。
    user_input = state.get("user_input") or state.get("initial_user_input")
    if isinstance(user_input, str) and user_input.strip():
        tool_execution_context["_user_input"] = user_input
    reader_archive = rt.execution_archive if state.get("execution_archive_version") == 1 else None
    tool_execution_context["_execution_history_reader"] = ExecutionHistoryReader(
        [] if reader_archive is not None else history_from_state(
            dict(state), decode_call=_tool_call_from_dict, decode_result=_tool_result_from_dict),
        run_id=ctx.run_id, thread_id=ctx.thread_id, actor_user_id=rt.actor_user_id,
        archive=reader_archive)
    effective = (getattr(rt, "allowed_tools", None)
                 if allowed_tool_names is _UNSET else allowed_tool_names)
    if effective is not None:
        tool_execution_context["_allowed_tool_names"] = list(effective)
    if rt.auxiliary is not None:
        segment_used, token_budget = _segment_state(rt, state)
        tool_execution_context["_bounded_review_gateway"] = BoundedReviewGateway(
            model=rt.model, projector=rt.projector, ledger=rt.auxiliary,
            run_id=ctx.run_id, thread_id=ctx.thread_id, actor_user_id=rt.actor_user_id,
            remaining_tokens=token_budget - segment_used,
            remaining_wall_clock_seconds=max(0.0, (deadline - utc_now()).total_seconds()),
            is_cancelled=rt.is_cancelled)
    return tool_execution_context


def _segment_state(rt, state: Mapping[str, Any]) -> tuple[int, int]:
    """（段内已用量，段预算）——任务段按全额（与旧图口径一致）。"""
    total_tokens = int(state.get("total_tokens", 0))
    segment_used = max(0, total_tokens - int(state.get("segment_token_base", 0)))
    token_budget = int(state.get("task_token_budget")
                       or _segment_budget(rt, state, None))
    if state.get("task_policy_key"):
        segment_used = total_tokens
    return segment_used, token_budget


def _check_cancelled(ctx) -> None:
    if ctx.rt.is_cancelled():
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.RUN_CANCELLED, message="Run 已被取消", run_id=ctx.run_id)


def resolve_archive(ctx, state: Mapping[str, Any]):
    """按现场标记解析执行归档（旧 recorded_stage 的版本门 + 装配门）。"""
    rt = ctx.rt
    version = state.get("execution_archive_version")
    if version is None:
        return None
    if type(version) is not int or version != ARCHIVE_VERSION:
        raise archive_error("archive_invalid")
    archive = rt.execution_archive
    if archive is None:
        raise archive_error("archive_unavailable")
    return archive


def sync_execution_archive(ctx, state: Mapping[str, Any], entries, *, deadline) -> int:
    """归档同步（旧 ``sync_archive`` 的逐条对应：前缀冲突即 corruption、
    提交后复查取消与时限；失败一律 archive_error，不静默降级）。

    返回归档当前条数（供 ahead 检查）。"""
    rt = ctx.rt
    archive = resolve_archive(ctx, state)
    if archive is None:
        return 0
    try:
        head = archive.sync(run_id=ctx.run_id, thread_id=ctx.thread_id,
            actor_user_id=rt.actor_user_id,
            execution_token=(rt.execution_context or {}).get("_run_execution_token"),
            entries=list(entries or []))
        _check_cancelled(ctx)
        if utc_now() > deadline:
            raise HarnessRuntimeError.from_error(code=ErrorCode.RUN_LIMIT_EXCEEDED,
                message="执行归档提交时已超过本轮时限，原记录及费用已保留")
        return head.count
    except HarnessRuntimeError:
        raise
    except Exception:
        raise archive_error("archive_write_failed") from None


def record_tool_result(ctx, result: ToolResult, *, round_index: int, emitted: set) -> None:
    """TOOL_RESULT 事件投影（prior 去重 + RAG sources 派生，与旧图一致）。"""
    if (EventType.TOOL_RESULT, result.tool_call_id) in emitted:
        return
    payload: dict[str, Any] = dict(
        tool_call_id=result.tool_call_id, name=result.name, ok=result.ok,
        duration_seconds=result.duration_seconds, attempt_count=result.attempt_count,
        tool_round=round_index)
    if result.reconciled:
        payload["reconciled"] = True
    if not result.ok:
        payload.update(retryable=bool(result.retryable))
        if result.error_code:
            payload["error_code"] = result.error_code.value
        # 失败原因必须可诊断：真机 2026-11-02 报告 Run 连续 5 次
        # prepare_travel_report VALIDATION_ERROR，事件里只有 code、没有消息，
        # 事后无法判断是内容冲突还是结构不合法。截断 300 字，不落全文。
        message = getattr(result, "error_message", None)
        if isinstance(message, str) and message:
            payload["error_message"] = message[:300]
    ctx.rt.projector.emit(run_id=ctx.run_id, thread_id=ctx.thread_id,
        type=EventType.TOOL_RESULT, payload=payload, correlation_id=result.tool_call_id)
    emitted.add((EventType.TOOL_RESULT, result.tool_call_id))
    if result.ok and result.name == RAG_SEARCH_TOOL_NAME:
        emit_sources_event_from_tool_content(ctx.rt.projector, run_id=ctx.run_id,
            thread_id=ctx.thread_id, content=result.content)


async def execute_journaled_call(
    ctx, call: ToolCallRequest, *, state: Mapping[str, Any], round_index: int,
    emitted: set, tool_execution_context: Mapping[str, Any], reuse_box: list[str] | None = None,
) -> ToolResult:
    """journal 化执行单个调用（旧 ``execute_journaled`` 的逐条对应）。

    - preflight（权限/可用性）失败直接返回拒绝结果（不写回执）；
    - 回执 begin 命中缓存 → 返回缓存结果并标记 reused（恢复路径的
      "不是重新查询"语义）；
    - 执行经既有 ``ToolExecutor.execute_one``（超时/重试/schema 校验全在
      原实现），成功/失败都 finish 回执；
    - 每次执行前检查取消。
    """
    rt = ctx.rt
    _check_cancelled(ctx)
    deadline = _deadline(state)
    rejection = rt.executor.preflight(call, actor_user_id=rt.actor_user_id)
    if rejection is not None:
        record_tool_result(ctx, rejection, round_index=round_index, emitted=emitted)
        return rejection
    descriptor = rt.executor.get_descriptor(call.name)
    key = (ctx.run_id, round_index, call.tool_call_id)
    cached = None
    if rt.tool_journal is not None:
        fingerprint = call_fingerprint(run_id=ctx.run_id, thread_id=ctx.thread_id,
            actor_user_id=rt.actor_user_id, round_index=round_index, call=call, descriptor=descriptor)
        cached = await rt.tool_journal.begin(key, fingerprint=fingerprint,
            attempt_id=rt.execution_attempt, recovery_safe=descriptor.recovery_safe
            and descriptor.idempotent and descriptor.mutation_scope is None)
    local_usage = AuxiliaryUsage()
    try:
        if cached is not None:
            try:
                if (set(cached) != {"result", "auxiliary_tokens", "auxiliary_steps"}
                        or any(type(cached[k]) is not int or cached[k] < 0
                               for k in ("auxiliary_tokens", "auxiliary_steps"))
                        or type(cached["result"]["ok"]) is not bool):
                    raise ValueError("invalid receipt")
                result = _tool_result_from_dict(cached["result"])
                if (result.tool_call_id, result.name) != (call.tool_call_id, call.name):
                    raise ValueError("invalid result identity")
            except (KeyError, TypeError, ValueError):
                raise journal_error("tool_receipt_invalid") from None
            if reuse_box is not None:
                reuse_box.append(call.tool_call_id)
            record_tool_result(ctx, result, round_index=round_index, emitted=emitted)
            return result
        context = dict(tool_execution_context)
        if rt.auxiliary is not None:
            segment_used, token_budget = _segment_state(rt, state)
            context["_bounded_review_gateway"] = BoundedReviewGateway(
                model=rt.model, projector=rt.projector, ledger=local_usage,
                run_id=ctx.run_id, thread_id=ctx.thread_id, actor_user_id=rt.actor_user_id,
                remaining_tokens=token_budget - segment_used - rt.auxiliary.tokens,
                remaining_wall_clock_seconds=max(0, (deadline - utc_now()).total_seconds()),
                is_cancelled=rt.is_cancelled,
                usage_metadata={"tool_round": round_index, "tool_call_id": call.tool_call_id})
        result = await rt.executor.execute_one(call, retry_limit=rt.limits.tool_retry_limit,
            retry_backoff_seconds=float(rt.limits.tool_retry_backoff_seconds),
            retry_factor=float(rt.limits.tool_retry_factor),
            retry_max_delay_seconds=float(rt.limits.tool_retry_max_delay_seconds),
            actor_user_id=rt.actor_user_id, thread_id=ctx.thread_id, run_id=ctx.run_id,
            execution_context=context, is_cancelled=rt.is_cancelled)
        if rt.tool_journal is not None:
            await rt.tool_journal.finish(key, fingerprint=fingerprint, attempt_id=rt.execution_attempt,
                outcome={"result": _tool_result_to_dict(result), "auxiliary_tokens": local_usage.tokens,
                         "auxiliary_steps": local_usage.model_steps})
        record_tool_result(ctx, result, round_index=round_index, emitted=emitted)
        return result
    finally:
        if rt.auxiliary is not None:
            rt.auxiliary.charge(local_usage.tokens, local_usage.model_steps)


async def reconcile_journal_unknown(
    ctx, call: ToolCallRequest, *, state: Mapping[str, Any], round_index: int,
    tool_execution_context: Mapping[str, Any], prior_usage: Mapping[str, tuple[int, int]],
) -> None:
    """journal-unknown 调用的 reconcile（旧 tool_step 批前对账的调用体）。

    仅当调用不在 allowed 集合外（与旧图同判）且描述符满足
    recovery_safe/idempotent/无 mutation_scope 时走恢复；resolve 失败原样
    上抛（fail-closed，不伪造结果）。
    """
    rt = ctx.rt
    descriptor = rt.executor.get_descriptor(call.name)
    if descriptor is None:
        return
    key = (ctx.run_id, round_index, call.tool_call_id)
    fingerprint = call_fingerprint(run_id=ctx.run_id, thread_id=ctx.thread_id,
        actor_user_id=rt.actor_user_id, round_index=round_index, call=call, descriptor=descriptor)
    try:
        await rt.tool_journal.check(key, fingerprint=fingerprint, attempt_id=rt.execution_attempt,
            recovery_safe=descriptor.recovery_safe and descriptor.idempotent and descriptor.mutation_scope is None)
    except HarnessRuntimeError as error:
        if ((error.error.details or {}).get("reason") != "tool_execution_outcome_unknown"
                or rt.allowed_tools is not None and call.name not in rt.allowed_tools):
            raise
        _check_cancelled(ctx)
        resolved = await rt.executor.reconcile_one(call, actor_user_id=rt.actor_user_id,
            thread_id=ctx.thread_id, run_id=ctx.run_id, execution_context=dict(tool_execution_context),
            is_cancelled=rt.is_cancelled,
            timeout_seconds=max(0, (_deadline(state) - utc_now()).total_seconds()))
        if resolved is None or not resolved.ok:
            raise
        _check_cancelled(ctx)
        tokens, steps = prior_usage.get(call.tool_call_id, (0, 0))
        await rt.tool_journal.resolve(key, fingerprint=fingerprint, attempt_id=rt.execution_attempt,
            outcome={"result": _tool_result_to_dict(resolved), "auxiliary_tokens": tokens,
                     "auxiliary_steps": steps})


async def execute_scheduled_batch(ctx, state, call_objs, *, round_index: int,
                                  emitted: set, tool_execution_context: Mapping[str, Any],
                                  prior_usage: Mapping[str, tuple[int, int]],
                                  reuse_by_call: dict | None = None) -> dict:
    """调度批**并行** journal 化执行（旧 tool_step 的逐条对应）。

    - reconcile 整批的 journal-unknown 调用**先于**任何兄弟启动；
    - 单个失败取消全部兄弟（不确定结果的调用不得假装未发生）；
    - 事件投影在各 execute_journaled_call 内完成；prior 用量整轮一次性
      入账（调用方保证只入一次）。

    返回 ``{call_id: (ToolResult, reused: bool)}``。
    """
    rt = ctx.rt
    if rt.tool_journal is not None:
        for call in call_objs:
            await reconcile_journal_unknown(ctx, call, state=dict(state),
                round_index=round_index, tool_execution_context=tool_execution_context,
                prior_usage=prior_usage)

    async def _one(call: ToolCallRequest):
        return await execute_journaled_call(ctx, call, state=dict(state),
            round_index=round_index, emitted=emitted,
            tool_execution_context=tool_execution_context,
            reuse_box=None if reuse_by_call is None else
            reuse_by_call.setdefault(call.tool_call_id, []))

    children = [asyncio.create_task(_one(call)) for call in call_objs]
    try:
        results = await asyncio.gather(*children)
    except BaseException:
        for child in children:
            child.cancel()
        await asyncio.gather(*children, return_exceptions=True)
        raise
    return {call.tool_call_id: (result, bool(reuse_by_call.get(call.tool_call_id))
                                if reuse_by_call is not None else False)
            for call, result in zip(call_objs, results)}


async def prior_round_usage(ctx, *, round_index: int, prior_events: list,
                            charge: bool = True) -> dict[str, tuple[int, int]]:
    """已付费先于可见：上一现场同轮的辅助用量并账（与旧图一致）。

    ``charge=False`` 只计算不入账——恢复路径的委托按**调用**入账各自的
    份额（整轮一次性入账会因逐调用重算而翻倍）。
    """
    rt = ctx.rt
    prior_usage: dict[str, tuple[int, int]] = {}
    if rt.tool_journal is None or rt.auxiliary is None:
        return prior_usage
    prior_usage.update(await rt.tool_journal.completed_usage(ctx.run_id, round_index))
    receipts, invocations = {}, {}
    for event in prior_events:
        if event.type is not EventType.MODEL_USAGE or event.payload.get("tool_round") != round_index:
            continue
        value = dict(event.payload)
        identity = value.get("tool_call_id")
        value["phase"] = str(value.get("phase", "")).split(":")[-1]
        receipts.setdefault(identity, ModelUsageReceipts()).record(value)
        invocations.setdefault(identity, set()).add(value.get("auxiliary_invocation_id") or value["call_id"])
    for identity, values in receipts.items():
        saved = prior_usage.get(identity, (0, 0))
        prior_usage[identity] = (max(saved[0], values.total_tokens), max(saved[1], len(invocations[identity])))
    if charge:
        rt.auxiliary.charge(sum(v[0] for v in prior_usage.values()), sum(v[1] for v in prior_usage.values()))
    return prior_usage


def rendered_tool_content(result: ToolResult) -> str:
    """工具结果 → 模型可见文本（与 ``decode_history_messages`` 同口径）。"""
    if result.ok:
        rendered = json.dumps(result.content, ensure_ascii=False, default=str)
    else:
        rendered = result.error_message or "工具执行失败"
        if isinstance(result.details, dict):
            rendered = f"{rendered}\n" + json.dumps(
                dict(result.details), ensure_ascii=False, default=str)
    return rendered
