# -*- coding: utf-8 -*-
"""内核共用纯函数与运行时上下文（旧图执行体退役后由内核直接持有）。

原归属 ``graph_loop`` 旧执行图；旧图与其检查点迁移一并删除后，
仅以下被 ``agent_kernel`` 与兼容门面实际消费的部分迁入本模块：
运行时上下文、序列化边界、预算/限额派生、进度提示。
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Callable, Mapping

from Agent.core.contracts import (
    ErrorCode,
    RuntimeLimitsConfig,
    utc_now,
)
from Agent.core.contracts.immutable import unfreeze_json

from ..errors import HarnessRuntimeError
from ..events import RuntimeEventProjector
from ..model import RuntimeModel, ToolCallRequest

from .model_history import system_note_entry
from ..tools import ToolExecutor, ToolResult
from ..types import InteractionRequest


_MAX_INTERACTIONS_PER_RUN = 8

# 同一工具连续失败达到该次数 → 向模型注入一次「换工具/换方式」提示。
# 不硬禁：路线查询等工具本就需要多次调用，成功一次即清零；这里只打断
# 「并行失败 → 立即重试 → 继续限流」的螺旋（真机 2026-10-19：高德 QPS
# 被打满，6 次路线查询失败后模型仍重试，整轮拖到 92 秒后被 provider 拒绝）。
_TOOL_FAILURE_NUDGE_THRESHOLD = 3

# 无进展研究（2026-10-24 真机 run 24fe22df）：400,000 预算的报告任务里
# 17 个模型步、60 次工具调用、53 次相同参数重查，工作稿 0 次修改、0 次
# 发布。原因是较早工具轮被投影省略后模型丢失已查事实，同时没有任何机制
# 识别"一直在查、从没推进"。以下是**有界提示**而不是硬禁：只注入系统
# 说明，重复调用照常执行（模型可能有意重试），每条/紧凑上限各一次。
_REPEAT_CALL_THRESHOLD = 3
_MAX_PROGRESS_NOTES_PER_RUN = 3
# 同类工具变参高频兜底阈值（参数各不相同、形不成相同签名时按工具累计）
_TOOL_FREQ_THRESHOLD = 30
# 出现即说明本轮可能要交工作稿（而非纯咨询）：这些工具成功执行过之后，
# 「连续只有检索」提示按有交付义务处理。
from Agent.runtime.tool_names import EDIT_TOOL_NAMES, READ_WORKING_DRAFT

_PLANNING_TOOL_NAMES = frozenset({
    "start_planning", "update_draft",
}) | EDIT_TOOL_NAMES | {READ_WORKING_DRAFT}
_MAX_TRACKED_SIGNATURES = 40



@dataclass(frozen=True)
class LoopRuntimeContext:
    """单次执行的运行时依赖（经 config 传入，不落 checkpoint）。"""

    model: RuntimeModel
    executor: ToolExecutor
    projector: RuntimeEventProjector
    limits: RuntimeLimitsConfig
    is_cancelled: Callable[[], bool]
    actor_user_id: str | None = None
    context: Any | None = None
    execution_context: Mapping[str, Any] | None = None
    allowed_tools: tuple[str, ...] | None = None
    # B07-D22：思考通道投影开关（装配期从 AGENT_STREAM_THINKING 解析，
    # 默认 False=思考增量不产生任何事件）。经 ControlledLoop 构造透传。
    expose_thinking: bool = False
    task_policy: Any | None = None
    # C71 §7：Run 内辅助模型调用（有限审阅）用量累加器。每次 run()/resume
    # 新建，工具轮结束时由本循环并入同一 Run 的计数与 model_usage。
    auxiliary: Any | None = None
    pending_model_usage: Any | None = None
    tool_journal: Any | None = None
    execution_archive: Any | None = None
    execution_attempt: str = ""
    # T2-2：工具输出落盘外置 owner（结算期替换模型可见正文 + read_spill
    # 读回 + 删除/退休清理共用同一实例）。None=未装配（spill 关闭）。
    spill_store: Any | None = None
    # T2-5：工具目录（延迟披露名单 + catalog_hash 用途）。None=未装配
    # （晋升校验短路，保持直接构造的兼容语义）。
    tool_catalog: Any | None = None
    # T2-8①：本 Run 的用量收据（门面每次 run()/resume 新建；record 闭包
    # 喂入、随 ModelRequest 传给上下文层做压缩触发的精确口径）。
    usage_receipts: Any | None = None


# ── 序列化边界（图状态 ↔ 运行时对象） ────────────────────────────────────


def _jsonable(value: Any) -> Any:
    """递归转换为 JSON 兼容值（checkpoint 序列化边界收口）。

    工具实现返回的 content 形态不受运行时控制（可能含 dataclass/枚举/任意
    对象）；不能序列化的对象降级为 ``str``——工具结果对下游（模型上下文）
    本就是文本/结构化数据，降级不丢语义类别，且绝不因序列化失败炸掉 Run。
    """
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Enum):
        return _jsonable(value.value)
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v) for v in value]
    if is_dataclass(value) and not isinstance(value, type):
        return _jsonable(asdict(value))
    return str(value)


def _tool_call_to_dict(call: ToolCallRequest) -> dict[str, Any]:
    return {
        "tool_call_id": call.tool_call_id,
        "name": call.name,
        "arguments": _jsonable(dict(call.arguments)),
    }


def _tool_call_from_dict(data: Mapping[str, Any]) -> ToolCallRequest:
    return ToolCallRequest(
        tool_call_id=data["tool_call_id"],
        name=data["name"],
        arguments=dict(data.get("arguments") or {}),
    )


def _tool_result_to_dict(result: ToolResult) -> dict[str, Any]:
    return {
        "tool_call_id": result.tool_call_id,
        "name": result.name,
        "ok": result.ok,
        "content": _jsonable(result.content),
        "error_message": result.error_message,
        "error_code": (
            result.error_code.value if result.error_code is not None else None
        ),
        "retryable": result.retryable,
        "duration_seconds": result.duration_seconds,
        "attempt_count": result.attempt_count,
        "details": _jsonable(result.details) if result.details else None,
        "reconciled": result.reconciled,
    }


def _tool_result_from_dict(data: Mapping[str, Any]) -> ToolResult:
    code = data.get("error_code")
    return ToolResult(
        tool_call_id=data["tool_call_id"],
        name=data["name"],
        ok=bool(data["ok"]),
        content=data.get("content"),
        error_message=data.get("error_message"),
        error_code=ErrorCode(code) if code else None,
        retryable=bool(data.get("retryable", False)),
        duration_seconds=float(data.get("duration_seconds", 0.0)),
        attempt_count=int(data.get("attempt_count", 0)),
        details=data.get("details") if isinstance(data.get("details"), dict) else None,
        reconciled=data.get("reconciled") is True,
    )


def _request_history_fields(state, notes=()):
    raw = list(state.get("model_history") or [])
    return dict(
        initial_user_input=str(state.get("initial_user_input") or state.get("user_input") or ""),
        interaction_history=tuple((str(item.get("prompt") or ""), str(item.get("answer") or ""))
            for item in (state.get("interaction_history") or []) if isinstance(item, Mapping)),
        model_history=tuple(raw+list(notes)) if "model_history" in state else None,
        raw_history_length=len(raw) if "model_history" in state else None,
        pending_tool_results=[_tool_result_from_dict(d) for d in (state.get("pending_tool_results") or [])],
        prior_tool_calls=tuple(_tool_call_from_dict(d) for d in (state.get("prior_tool_calls") or [])))


def _segment_budget(rt, state, task) -> int:
    """读取当前执行段的 token 预算。

    报告任务采用任务预算。普通对话采用 model_token_budget，规划工具或
    规划技能的成功回执激活 planning_token_budget。已用额度继续累计。
    """
    if task is not None:
        return task.token_budget
    if state.get("planning_active") and rt.limits.planning_token_budget:
        return int(rt.limits.planning_token_budget)
    return int(rt.limits.model_token_budget)


def derived_output_limit(remaining_tokens: int) -> int:
    """单步输出上限由剩余段预算派生（下限 4096、上限 16384）。

    固定 8192 与段预算脱钩：规划段预算动辄数十万，多日行程的单次终答
    天然超过该值而触顶。派生值取剩余预算的四分之一，封顶 16384 保证
    输入+输出预留不轻易越过模型窗口；仍触顶时由续写机制接续。
    """
    if remaining_tokens <= 0:
        return 4096
    from Agent.runtime.model_capabilities import CONTENT_STEP_CAP_TOKENS
    return max(4096, min(CONTENT_STEP_CAP_TOKENS, int(remaining_tokens) // 4))


def _tool_round_limit(rt, state, task=None) -> int:
    """规划段的工具轮上限可与普通问答不同。

    TaskPolicy 的额度优先（报告任务有自己的轮数）；否则规划段取
    ``max_planning_tool_rounds``，但绝不把运行中的上限调低（恢复现场可能
    已经带着更高的 task 值）。普通段仍是 ``max_tool_rounds``。
    """
    if task is not None:
        return int(task.tool_rounds)
    base = int(state.get("tool_round_limit") or rt.limits.max_tool_rounds)
    if state.get("planning_active"):
        return max(base, int(rt.limits.max_planning_tool_rounds))
    return base


def _current_task_note(task):
    if task is None or task.status != "pending":
        return []
    text = f"本次报告任务已激活：{task.pending_instruction}"
    if task.input_state is not None:
        text += "\n当前任务状态："+json.dumps(unfreeze_json(task.input_state), ensure_ascii=False, separators=(",", ":"))
    return [system_note_entry(text)]


def _interaction_to_dict(interaction: InteractionRequest) -> dict[str, Any]:
    return {
        "interaction_id": interaction.interaction_id,
        "run_id": interaction.run_id,
        "thread_id": interaction.thread_id,
        "type": interaction.type,
        "prompt": interaction.prompt,
        "options": list(interaction.options),
        "created_at": interaction.created_at.isoformat(),
        "expiry_at": (
            interaction.expiry_at.isoformat()
            if interaction.expiry_at is not None
            else None
        ),
        # B07-C22 二期：``ask_user`` 呈现元数据（checkpoint 往返保留）。
        "multi_select": interaction.multi_select,
        "allow_free_text": interaction.allow_free_text,
        # B07-C28：模型自报的规划字段名（checkpoint 往返保留）。
        "field": interaction.field,
        # T3：批量题目（空 = 旧单题现场；checkpoint 往返保留原始映射）。
        "questions": [dict(item) for item in
                      (getattr(interaction, "questions", ()) or ())],
    }


def interaction_from_value(value: Any) -> InteractionRequest:
    """把 interrupt 值（checkpoint 内的 dict）还原为 ``InteractionRequest``。"""
    if isinstance(value, InteractionRequest):  # 防御：同进程直通形态
        return value
    if not isinstance(value, Mapping):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.CHECKPOINT_FAILURE,
            message="交互现场格式非法（checkpoint 内容与运行时不一致）",
        )
    created = value.get("created_at")
    expiry = value.get("expiry_at")
    return InteractionRequest(
        interaction_id=str(value["interaction_id"]),
        run_id=str(value["run_id"]),
        thread_id=str(value["thread_id"]),
        type=str(value.get("type") or "clarification"),
        prompt=str(value.get("prompt") or ""),
        options=[str(o) for o in (value.get("options") or [])],
        created_at=(
            datetime.fromisoformat(str(created)) if created else utc_now()
        ),
        expiry_at=datetime.fromisoformat(str(expiry)) if expiry else None,
        # 旧 checkpoint 现场无这两个键：按字段默认值读出，不猜测。
        multi_select=bool(value.get("multi_select") or False),
        allow_free_text=(
            bool(value["allow_free_text"])
            if "allow_free_text" in value else True
        ),
        # 同上：旧现场无 ``field`` 键按「未声明」读出（空串）。
        field=str(value.get("field") or ""),
        # T3：旧现场无 ``questions`` 键 → 空元组（单题兼容投影）。
        questions=tuple(dict(item) for item in (value.get("questions") or ())
                        if isinstance(item, Mapping)),
    )


def _answer_text(value: Any) -> str:
    """resume 值 → 下一模型步的 user_input（C23 契约为字符串）。"""
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping) and "answer" in value:
        return str(value["answer"])
    return "" if value is None else str(value)


def _deadline(state: Mapping[str, Any]) -> datetime:
    return datetime.fromisoformat(str(state["deadline"]))


def _check_limits(
    rt: LoopRuntimeContext,
    *,
    run_id: str,
    model_steps: int,
    model_step_limit: int,
    deadline: datetime,
    total_tokens: int,
    check_wall_clock: bool = True,
) -> None:
    limits = rt.limits
    if model_steps >= model_step_limit:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.RUN_LIMIT_EXCEEDED,
            message=f"达到最大模型步数上限 {model_step_limit}",
            run_id=run_id,
        )
    if check_wall_clock and utc_now() > deadline:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.RUN_LIMIT_EXCEEDED,
            message=f"超过墙钟截止时间 {limits.wall_clock_deadline_seconds}s",
            run_id=run_id,
        )


def _extend_deadline_over_pause(state: Mapping[str, Any]) -> str:
    """把交互挂起期间经过的墙钟时间从 Run 预算中扣除（resume 路径）。

    ``suspended_at`` 由挂起瞬间的 model_step 写入并随 checkpoint 固化；
    缺少标记（旧现场/异常写入）时原样返回原截止时间，不猜测。
    """
    deadline = _deadline(state)
    suspended_at = state.get("suspended_at")
    if not suspended_at:
        return deadline.isoformat()
    try:
        paused = (utc_now() - datetime.fromisoformat(str(suspended_at)))
    except ValueError:  # 现场标记损坏：不顺延，按原截止执行
        return deadline.isoformat()
    if paused.total_seconds() <= 0:
        return deadline.isoformat()
    return (deadline + paused).isoformat()


def active_unresolved_edit_failures(receipts: Mapping[str, Any] | None) -> list[dict]:
    """仍有效的未消解修改失败（排除需求版本变更后标记为 stale 的旧失败）。"""
    data = receipts if isinstance(receipts, Mapping) else {}
    return [dict(item) for item in (data.get("unresolved_edit_failures") or ())
            if isinstance(item, Mapping) and not item.get("stale")]


def _planning_stop_state(state: Mapping[str, Any]) -> str:
    """规划/普通轮停止时的真实成果状态（纯回执派生，供用户可见文案）。

    返回 saved_clean / unresolved_failures / has_revision / no_revision /
    chat 五态之一——禁止"零保存却暗示已有成果"的措辞。
    """
    receipts = state.get("working_receipts")
    receipts = receipts if isinstance(receipts, Mapping) else {}
    if active_unresolved_edit_failures(receipts):
        return "unresolved_failures"
    if receipts.get("write_status") == "ok":
        return "saved_clean"
    if not state.get("planning_active"):
        return "chat"
    return "has_revision" if state.get("planning_has_revision") else "no_revision"


def _planning_stop_clause(state: Mapping[str, Any]) -> str:
    """按成果状态给出停止文案的成果子句（游客话术，不暴露工具名）。"""
    state_kind = _planning_stop_state(state)
    if state_kind == "saved_clean":
        return "本轮的修改已成功保存进你的行程。"
    if state_kind == "unresolved_failures":
        receipts = state.get("working_receipts")
        count = len(active_unresolved_edit_failures(receipts))
        if state.get("planning_has_revision"):
            return (f"这轮有 {count} 处修改没有保存成功，此前已保存的内容不受影响；"
                    "继续后请按提示逐处修正。")
        # 从未保存过任何工作稿时不能说“此前已保存的内容不受影响”（历史
        # 48d041a9：两天行程首次保存失败后停止，实际上没有任何已保存内容）。
        return (f"这轮有 {count} 处修改没有保存成功，当前还没有已保存的行程安排；"
                "继续后请按提示逐处修正。")
    if state_kind == "has_revision":
        return "此前保存的行程都还在；这一轮没有新的修改保存成功。"
    if state_kind == "no_revision":
        return "这轮还没有保存任何行程安排。"
    return "已记录的内容不会丢。"


def _budget_exhausted_note(task: Any, state: Mapping[str, Any] | None = None) -> str:
    """预算用尽时的用户可见说明（体面收束；不虚构旧报告或输入回滚）。

    无任务版按真实成果状态区分措辞（2026-12-18：零保存时不得暗示已有
    成果）；面向用户的表述不暴露内部工具名，执行细节由模型侧注记承担。
    """
    # 2026-11-08 阅读统一：不再把执行限制说成"预算/额度耗尽"；
    # 上限、保留物与下一步用游客能理解的话说明。
    if task:
        from Agent.runtime.task_policy import SAVED_TASK_STATUSES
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


def _progress_notes(state: Mapping[str, Any], task: Any) -> tuple[list[dict], list[str]]:
    """资料复用提示（有界，每 Run 至多 ``_MAX_PROGRESS_NOTES_PER_RUN`` 条）。

    只陈述可核对的事实（相同参数重复调用、同工具高频调用、可回读的记录），
    不规定研究、编辑或交付节奏；是否继续检索由模型自行判断。
    """
    del task  # 提示只含资料事实，不按任务/阶段区别对待
    nudged = [str(item) for item in (state.get("no_progress_nudged") or [])]
    notes: list[dict] = []
    if len(nudged) >= _MAX_PROGRESS_NOTES_PER_RUN:
        return notes, nudged
    signatures = state.get("tool_call_signatures") or {}
    record_ids = state.get("tool_signature_record_ids") or {}
    for signature, count in signatures.items():
        marker = f"repeat:{signature}"
        if int(count) < _REPEAT_CALL_THRESHOLD or marker in nudged:
            continue
        if len(nudged) >= _MAX_PROGRESS_NOTES_PER_RUN:
            break
        record_id = record_ids.get(signature)
        reader = (f'read_thread_research(record_ids=["{record_id}"])' if record_id
                  else "read_thread_research")
        notes.append(system_note_entry(
            f"你已用相同参数调用 {signature} {int(count)} 次，结果没有变化；"
            f"已有结果可用 {reader} 读取，无须重复相同查询。"))
        nudged.append(marker)
    # 同类高频兜底：变参反复检索（换日期/换关键词）不形成相同签名，
    # 按工具名累计计数提醒（每工具每 Run 至多一条，受总上限约束）。
    freq_totals: dict[str, int] = {}
    for signature, count in signatures.items():
        tool_name = str(signature).split("(", 1)[0].split("#", 1)[0]
        freq_totals[tool_name] = freq_totals.get(tool_name, 0) + int(count)
    for tool_name, total in freq_totals.items():
        marker = f"freq:{tool_name}"
        if total < _TOOL_FREQ_THRESHOLD or marker in nudged:
            continue
        if len(nudged) >= _MAX_PROGRESS_NOTES_PER_RUN:
            break
        notes.append(system_note_entry(
            f"本轮已调用 {tool_name} 共 {total} 次（参数各不相同）；"
            "继续检索前可先复用已有结果，只补确实缺少的事实。"))
        nudged.append(marker)
    return notes, nudged
