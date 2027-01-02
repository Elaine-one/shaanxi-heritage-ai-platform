# -*- coding: utf-8 -*-
"""工具执行机制：journal 化地执行单个工具调用并投影事件。

承载机制：回执（tool_journal）begin/finish 与 unknown 结果的 reconcile、
权限 preflight、有界审阅网关注入、TOOL_CALL/TOOL_RESULT 事件投影（prior
事件去重）、RAG sources 事件。批级决策（能力过滤、mutation_scope 互斥、
收尾暂停、激活先行）在 ``steps.py`` 的 after_model；本模块只负责
"给定一个调用，journal 化执行并记录"。

reconcile 发生在各调用执行入口；并行批次中兄弟调用可能先于 reconcile
启动。重复执行的防线是每个调用的回执状态：复用已完成结果，对无法安全
恢复的 unknown 停止执行，不能仅靠批次启动顺序推断执行结果。
"""

from __future__ import annotations

import asyncio
import copy
import json
from dataclasses import replace
from datetime import datetime
from typing import Any, Mapping, Sequence

from Agent.core.contracts import ErrorCode, EventType, utc_now

from Agent.runtime.models.auxiliary_model import AuxiliaryUsage
from Agent.core.contracts import HarnessRuntimeError
from Agent.runtime.models.model import ToolCallRequest
from Agent.runtime.models.model_accounting import ModelUsageReceipts
from Agent.runtime.execution.run_context import ExecutionHistoryReader
from Agent.runtime.presentation.write_progress import write_progress
from Agent.runtime.presentation.source_projection import (
    RAG_SEARCH_TOOL_NAME,
    emit_sources_event_from_tool_content,
)
from Agent.runtime.tooling.tool_cache import VERSIONED_READ_TOOLS
from Agent.runtime.checkpointing.tool_journal import call_fingerprint, journal_error
from Agent.runtime.tooling.tools import ToolResult

from Agent.core.contracts.execution_archive import ARCHIVE_VERSION, archive_error
from ..model_history import history_from_state
from ..support import (
    _deadline,
    _tool_call_from_dict,
    _tool_result_from_dict,
    _tool_result_to_dict,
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
    """构造单次工具执行的上下文。

    含执行历史读取器、allowed_tools 注入与有界审阅网关（预算与主循环同源）。

    ``allowed_tool_names`` 是**阶段有效工具面**（``_stage_allowed_tools`` 的
    结果），必须与 schema 披露使用同一集合；否则阶段外工具仍可能被披露并
    晋升。未传时沿用 ``rt.allowed_tools``（兼容非阶段调用点）。
    """
    rt = ctx.rt
    tool_execution_context = dict(rt.execution_context or {})
    # 本轮用户原话（run 级、不持久化）：报告工具用它判断"用户是否明确要求生成"，
    # 避免模型在"帮我安排一下"这类规划请求里自行启动报告。
    user_input = state.get("user_input") or state.get("initial_user_input")
    if isinstance(user_input, str) and user_input.strip():
        tool_execution_context["_user_input"] = user_input
    # 交互（Ask）恢复会把 state["user_input"] 换成用户回答；报告编辑守卫
    # 需要的是本轮原始请求，否则“修改后生成攻略”的校验会在回答后静默跳过。
    original_input = state.get("initial_user_input")
    if isinstance(original_input, str) and original_input.strip():
        tool_execution_context["_original_user_input"] = original_input
    # 本 Run 全部用户原话证据记录（初始消息 + 历次 Ask 答案，按时间序）：
    # 需求来源判定以结构化记录为证据域——题干只作上下文，答案按问题
    # 字段作用域隔离；多轮 Ask 后才落草稿时早前回答不丢。
    evidence = state.get("user_evidence")
    if isinstance(evidence, list) and evidence:
        tool_execution_context["_user_evidence"] = [
            dict(item) for item in evidence if isinstance(item, Mapping)]
    # 本 Run 真实工具回执（读/写/失败目标）：供报告工具核对未完成修改等
    # 事实前置条件；不含模型声明，不进入持久历史。
    receipts = state.get("working_receipts")
    tool_execution_context.pop("_working_receipts", None)
    if isinstance(receipts, Mapping):
        tool_execution_context["_working_receipts"] = dict(receipts)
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
    return tool_execution_context


def _check_cancelled(ctx) -> None:
    if ctx.rt.is_cancelled():
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.RUN_CANCELLED, message="Run 已被取消", run_id=ctx.run_id)


def resolve_archive(ctx, state: Mapping[str, Any]):
    """按现场标记解析执行归档（版本门 + 装配门）。"""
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


def sync_execution_archive(ctx, state: Mapping[str, Any], entries) -> int:
    """归档同步（旧 ``sync_archive`` 的逐条对应：前缀冲突即 corruption、
    提交后复查取消；失败一律 archive_error，不静默降级）。

    归档提交后再判超时会使历史与恢复状态矛盾。这里检查提交和取消，
    时间限制由下一次模型调用前的统一检查处理。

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
        return head.count
    except HarnessRuntimeError:
        raise
    except Exception:
        raise archive_error("archive_write_failed") from None


def record_tool_result(ctx, result: ToolResult, *, round_index: int, emitted: set) -> None:
    """TOOL_RESULT 事件投影（按 tool_call_id 去重 + RAG sources 派生）。"""
    if (EventType.TOOL_RESULT, result.tool_call_id) in emitted:
        return
    payload: dict[str, Any] = dict(
        tool_call_id=result.tool_call_id, name=result.name, ok=result.ok,
        duration_seconds=result.duration_seconds, attempt_count=result.attempt_count,
        tool_round=round_index)
    if result.reconciled:
        payload["reconciled"] = True
    progress = write_progress(result)
    if progress is not None:
        payload["write_progress"] = progress
    if (isinstance(result.content, Mapping)
            and result.content.get("cache_hit") is True):
        # 缓存复用命中：事件仍保留（审计完整），但 UI 过程聚合不把它计入
        # 真实执行次数，避免重复读取看起来像反复执行。
        payload["cached"] = True
    elif result.ok and not result.reconciled and isinstance(result.content, Mapping):
        # 并行调用可能乱序结束，保留落库回执供报告核验，不投影研究正文。
        status = result.content.get("research_record_status")
        if isinstance(status, Mapping):
            # 空值表示没有成功落库，区别于尚未记录该字段的历史事件。
            record_id = status.get("record_id") if status.get("status") == "persisted" else None
            payload["research_record_id"] = record_id if isinstance(record_id, str) else None
    if not result.ok:
        payload.update(retryable=bool(result.retryable))
        if result.error_code:
            payload["error_code"] = result.error_code.value
        # 失败原因必须可诊断：只有 error_code 时无法区分内容冲突与结构
        # 不合法；附带截断到 300 字的错误消息，不落全文。
        message = getattr(result, "error_message", None)
        if isinstance(message, str) and message:
            payload["error_message"] = message[:300]
    ctx.rt.projector.emit(run_id=ctx.run_id, thread_id=ctx.thread_id,
        type=EventType.TOOL_RESULT, payload=payload, correlation_id=result.tool_call_id)
    emitted.add((EventType.TOOL_RESULT, result.tool_call_id))
    if result.ok and result.name == RAG_SEARCH_TOOL_NAME:
        emit_sources_event_from_tool_content(ctx.rt.projector, run_id=ctx.run_id,
            thread_id=ctx.thread_id, content=result.content)


#: 同批合并复用结果的内容标注（模型可见：该结果是同批同调用首查的副本）。
_BATCH_REUSE_NOTE = "同批存在完全相同的只读调用，本结果复用首查副本，未重复执行。"


def _batch_merge_identity(call: ToolCallRequest) -> str | None:
    """同批合并身份：工具名 + 键序归一参数（值精确匹配）。

    必须包含工具名：不同只读工具可能接受相同参数名（如两个历史读取工具
    都有 text_offset/limit），只按参数折叠会把 A 工具结果冒充成 B 工具
    结果。参数不可 JSON 序列化时返回 ``None``（不合并，照常真实执行）。
    """
    try:
        arguments = json.dumps(call.arguments or {}, ensure_ascii=False,
                               sort_keys=True, default=str)
    except (TypeError, ValueError):
        return None
    return json.dumps([call.name, arguments], ensure_ascii=False)


def _batch_reads_mergeable(rt, call_objs: Sequence[ToolCallRequest]) -> bool:
    """整批同批合并资格：**全部**调用均为描述符声明的无副作用纯读取。

    按描述符显式字段判定：recovery_safe 幂等读取、无 mutation_scope、
    非任务激活、且显式 ``persists_research=False``。capture 包装的研究
    落库工具（含高德 walking 等 recovery_safe 读取）不满足末条，不得
    合并——否则跳过执行会丢失研究记录/record_id。工作稿/研究记录的
    版本化读取有独立复用契约，同样排除。
    任一调用是写工具、任务激活或未知工具时整批不合并，保持逐调用真实
    执行（读取可能与同批写/研究生产存在状态依赖）。
    """
    if not call_objs:
        return False
    for call in call_objs:
        descriptor = rt.executor.get_descriptor(call.name)
        if descriptor is None or call.name in VERSIONED_READ_TOOLS:
            return False
        if not (descriptor.recovery_safe and descriptor.idempotent
                and descriptor.mutation_scope is None
                and not descriptor.task_activation
                and not getattr(descriptor, "persists_research", False)):
            return False
    return True


def _merge_reuse_result(first: ToolResult, call: ToolCallRequest) -> ToolResult:
    """同批合并复用：以首查结果副本作为本调用的结果。

    ``tool_call_id`` 归本调用（回执/事件/历史关联键不变），dict 内容标注
    ``cache_hit``；副本独立深拷贝，两个结果互不共享可变内容。
    """
    content = copy.deepcopy(first.content)
    if isinstance(content, dict):
        content["cache_hit"] = True
        content["cache_note"] = _BATCH_REUSE_NOTE
    return replace(first, tool_call_id=call.tool_call_id, content=content)


async def execute_journaled_call(
    ctx, call: ToolCallRequest, *, state: Mapping[str, Any], round_index: int,
    emitted: set, tool_execution_context: Mapping[str, Any], reuse_box: list[str] | None = None,
    precomputed: ToolResult | None = None,
) -> ToolResult:
    """journal 化执行单个调用。

    - preflight（权限/可用性）失败直接返回拒绝结果（不写回执）；
    - 回执 begin 命中缓存 → 返回缓存结果并标记 reused（恢复路径的
      "不是重新查询"语义）——**既有回执优先于同批预计算结果**；
    - ``precomputed`` 非空（同批合并：本调用与先执行的兄弟调用 name+参数
      完全相同且首查成功）时不再真实执行，复用其结果副本并 finish 回执、
      标记 reused；回执照常写入（恢复重跑时本调用有自己的完成回执）；
    - 执行经 ``ToolExecutor.execute_one``（超时/重试/schema 校验由其负责），
      成功/失败都 finish 回执；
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
        if precomputed is not None:
            # 同批合并复用：不真实执行，但回执/事件/reused 记账照常。此处
            # 只在 journal begin 未命中（无既有回执）时到达——恢复路径的
            # 既有回执已在上一个分支优先返回。
            result = _merge_reuse_result(precomputed, call)
        else:
            context = dict(tool_execution_context)
            # 本调用的执行身份：capture 包装据此生成确定性研究记录
            # ID——未知回执重试时同一 tool_call_id 落同一条记录，不重复插入。
            context["_tool_call_id"] = call.tool_call_id
            # 工具超时/重试不得越过 Run 墙钟：留 10s 给收尾投影与终态提交。
            tool_deadline_seconds = max(
                0.1, (deadline - utc_now()).total_seconds() - 10.0)
            result = await rt.executor.execute_one(call, retry_limit=rt.limits.tool_retry_limit,
                retry_backoff_seconds=float(rt.limits.tool_retry_backoff_seconds),
                retry_factor=float(rt.limits.tool_retry_factor),
                retry_max_delay_seconds=float(rt.limits.tool_retry_max_delay_seconds),
                actor_user_id=rt.actor_user_id, thread_id=ctx.thread_id, run_id=ctx.run_id,
                execution_context=context, is_cancelled=rt.is_cancelled,
                deadline_seconds=tool_deadline_seconds)
        if rt.tool_journal is not None:
            await rt.tool_journal.finish(key, fingerprint=fingerprint, attempt_id=rt.execution_attempt,
                outcome={"result": _tool_result_to_dict(result), "auxiliary_tokens": local_usage.tokens,
                         "auxiliary_steps": local_usage.model_steps})
        if precomputed is not None and reuse_box is not None:
            reuse_box.append(call.tool_call_id)
        record_tool_result(ctx, result, round_index=round_index, emitted=emitted)
        return result
    finally:
        if rt.auxiliary is not None:
            rt.auxiliary.charge(local_usage.tokens, local_usage.model_steps)


async def reconcile_journal_unknown(
    ctx, call: ToolCallRequest, *, state: Mapping[str, Any], round_index: int,
    tool_execution_context: Mapping[str, Any], prior_usage: Mapping[str, tuple[int, int]],
) -> None:
    """对 journal-unknown 的调用执行 reconcile。

    仅当调用未被运行期工具面排除，且描述符满足 recovery_safe/idempotent、
    无 mutation_scope 时走恢复；resolve 失败原样上抛（fail-closed，不伪造
    结果）。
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
    - 整批均为描述符声明的无副作用纯读取（``_batch_reads_mergeable``）时，
      同批 name+规范化参数完全相同的调用只真实执行一次，其余复用首查
      结果副本（``reused`` 标记；回执 begin/finish、TOOL_RESULT 事件与
      preflight 照常逐调用发生；首查失败不合并）；同批混有写/任务激活/
      研究落库工具时不合并，保持逐调用真实执行；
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

    # 同批安全合并（生产路径）：整批均为无副作用纯读取时按 name+规范化参数
    # 折叠重复调用；首查真实执行完成后，重复调用带 precomputed 复用副本。
    unique_calls: list[ToolCallRequest] = []
    duplicate_calls: list[tuple[ToolCallRequest, str]] = []
    if _batch_reads_mergeable(rt, call_objs):
        first_by_identity: dict[str, str] = {}
        for call in call_objs:
            identity = _batch_merge_identity(call)
            first_id = first_by_identity.get(identity) if identity is not None else None
            if first_id is None:
                if identity is not None:
                    first_by_identity[identity] = call.tool_call_id
                unique_calls.append(call)
            else:
                duplicate_calls.append((call, first_id))
    else:
        unique_calls = list(call_objs)

    async def _one(call: ToolCallRequest, *, precomputed: ToolResult | None = None):
        return await execute_journaled_call(ctx, call, state=dict(state),
            round_index=round_index, emitted=emitted,
            tool_execution_context=tool_execution_context,
            reuse_box=None if reuse_by_call is None else
            reuse_by_call.setdefault(call.tool_call_id, []),
            precomputed=precomputed)

    async def _gather(children: list) -> list:
        try:
            return await asyncio.gather(*children)
        except BaseException:
            for child in children:
                child.cancel()
            await asyncio.gather(*children, return_exceptions=True)
            raise

    children = [asyncio.create_task(_one(call)) for call in unique_calls]
    unique_results = await _gather(children)
    ordered_calls, ordered_results = list(unique_calls), list(unique_results)
    if duplicate_calls:
        first_results = {call.tool_call_id: result
                         for call, result in zip(unique_calls, unique_results)}

        async def _duplicate(call: ToolCallRequest, first_id: str):
            first = first_results.get(first_id)
            # 失败不合并：首查失败/无结果时重复调用照常真实执行。
            precomputed = first if (first is not None and bool(first.ok)) else None
            return await _one(call, precomputed=precomputed)

        children = [asyncio.create_task(_duplicate(call, first_id))
                    for call, first_id in duplicate_calls]
        ordered_results.extend(await _gather(children))
        ordered_calls.extend(call for call, _first_id in duplicate_calls)
    return {call.tool_call_id: (result, bool(reuse_by_call.get(call.tool_call_id))
                                if reuse_by_call is not None else False)
            for call, result in zip(ordered_calls, ordered_results)}


async def execute_working_plan_chain(ctx, state, call_objs, *, round_index: int,
                                      emitted: set,
                                      tool_execution_context: Mapping[str, Any],
                                      prior_usage: Mapping[str, tuple[int, int]],
                                      reuse_by_call: dict | None = None) -> dict:
    """同一批次的多个 working_plan 写调用按模型顺序串行应用。

    服务端机械对齐版本链：模型基于同一快照并行提交多条编辑时，后续调用
    若省略版本参数、或显式版本与首条调用相同，则自动改写为该条成功保存
    后的新 revision/需求版本；显式不同的期望版本保持原样交给 CAS 失败，
    绝不盲目覆盖最新版本。返回 ``{call_id: (ToolResult, reused)}``。
    """
    rt = ctx.rt
    _MISSING = object()
    first_args = dict(call_objs[0].arguments or {})
    base_revision = first_args.get("expected_revision_id", _MISSING)
    base_version = first_args.get("expected_draft_version", _MISSING)
    results: dict = {}
    last_success = None
    for index, call in enumerate(call_objs):
        effective = call
        if index > 0 and last_success is not None:
            content = last_success.content if isinstance(last_success.content, Mapping) else {}
            new_revision = content.get("working_revision_id")
            new_version = content.get("requirements_version")
            if new_revision is not None and new_version is not None:
                args = dict(call.arguments or {})
                revision_matches = (
                    "expected_revision_id" not in args
                    or (base_revision is not _MISSING
                        and args.get("expected_revision_id") == base_revision))
                version_matches = (
                    "expected_draft_version" not in args
                    or (base_version is not _MISSING
                        and args.get("expected_draft_version") == base_version))
                if revision_matches and version_matches:
                    args["expected_revision_id"] = new_revision
                    args["expected_draft_version"] = new_version
                    effective = ToolCallRequest(
                        tool_call_id=call.tool_call_id, name=call.name,
                        arguments=args)
        # 重入时前序缓存结果先还原，再按同一 effective 参数做 reconcile，
        # 保证 journal 指纹与首次执行一致（不能拿原始参数预校准）。
        if rt.tool_journal is not None:
            await reconcile_journal_unknown(ctx, effective, state=dict(state),
                round_index=round_index, tool_execution_context=tool_execution_context,
                prior_usage=prior_usage)
        result = await execute_journaled_call(
            ctx, effective, state=dict(state), round_index=round_index,
            emitted=emitted, tool_execution_context=tool_execution_context,
            reuse_box=None if reuse_by_call is None else
            reuse_by_call.setdefault(call.tool_call_id, []))
        results[call.tool_call_id] = (
            result,
            bool(reuse_by_call.get(call.tool_call_id))
            if reuse_by_call is not None else False)
        if result.ok:
            last_success = result
    return results


async def prior_round_usage(ctx, *, round_index: int, prior_events: list,
                            charge: bool = True) -> dict[str, tuple[int, int]]:
    """已付费先于可见：上一现场同轮的辅助用量并账。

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
