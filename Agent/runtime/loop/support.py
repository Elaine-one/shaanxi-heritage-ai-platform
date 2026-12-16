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
_STERILE_ROUND_THRESHOLD = 5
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
    planning_gap: Callable[[], str | None] | None = None
    # 终答声明协议（可选）：owner 权威快照是运行期回调（harness 闭包绑定
    # thread/actor），不进入 execution_context，避免 live callable 被归档/
    # 序列化。请求开始基线是检查点状态（见 turn_claim_baseline），运行时
    # 不保留第二份。未装配回调时协议保持关闭。
    planning_claim_snapshot: Callable[[], Mapping[str, Any] | None] | None = None

    @property
    def planning_claim_configured(self) -> bool:
        return self.planning_claim_snapshot is not None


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
    return max(4096, min(16384, int(remaining_tokens) // 4))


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
) -> None:
    limits = rt.limits
    if model_steps >= model_step_limit:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.RUN_LIMIT_EXCEEDED,
            message=f"达到最大模型步数上限 {model_step_limit}",
            run_id=run_id,
        )
    if utc_now() > deadline:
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


def _budget_exhausted_note(task: Any) -> str:
    """预算用尽时的用户可见说明（体面收束；不虚构旧报告或输入回滚）。

    无任务版向用户说明继续的路径（真机 2026-11-07：此前只说「回复继续」，
    实际下一轮模型不看现场再碎查询，再次耗尽毫无落稿——反复给无法推进
    的承诺）；面向用户的表述不暴露内部工具名，执行细节由模型侧注记承担。
    """
    # 2026-11-08 阅读统一：不再把执行限制说成"预算/额度耗尽"；
    # 上限、保留物与下一步用游客能理解的话说明。
    return ("这次攻略处理到执行上限就停了，还没做完的部分会保留；"
            "攻略是否已保存以攻略卡的实际状态为准。" if task else
            # 纯咨询轮没有行程与"未完成的修改"，措辞不虚构前提。
            "（系统：这次处理到执行上限就停了；已记录的内容不会丢——"
            "回复「继续」即可接着处理。）")


def _progress_notes(state: Mapping[str, Any], task: Any) -> tuple[list[dict], list[str]]:
    """无进展研究的**有界**提示（每 Run 至多 ``_MAX_PROGRESS_NOTES_PER_RUN`` 条）。

    - 相同参数重复调用：告诉模型已有结果与可回读记录，不要把它当成未查；
    - 报告任务连续多轮只有检索、没有工作稿/交付推进：要求整理已有资料后
      推进，或准确说明缺口。只在任务存在时提示（普通问答没有交付义务）。
    """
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
        advance = ("请基于已有资料推进工作稿或交付；确实缺少条件时，直接说明缺什么并向用户确认。"
                   if task is not None else
                   "请基于已有资料回答用户，或说明还缺什么；不要重复相同查询。")
        notes.append(system_note_entry(
            f"你已用相同参数调用 {signature} {int(count)} 次，资料没有变化。"
            f"已有结果用 {reader} 读取，不要重复相同查询。" + advance))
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
            f"本轮已调用 {tool_name} 共 {total} 次（参数各不相同）。继续检索前先用"
            "已有结果推进回答或工作稿；确实缺少的事实按项补查，不要整批重复检索。"))
        nudged.append(marker)
    rounds = int(state.get("no_progress_rounds") or 0)
    # 真实现场（2026-10-27）：普通规划轮没有报告任务，模型把候选项目的
    # 详情一条条查完才准备落稿，400,000 预算在落稿前耗尽。工作稿还没有
    # 任何行程版本时，尽早提示先落稿、再补细节（每 Run 一次）。
    if (state.get("planning_active") and not state.get("planning_has_revision")
            and rounds >= 2 and "no_revision" not in nudged
            and len(nudged) < _MAX_PROGRESS_NOTES_PER_RUN):
        notes.append(system_note_entry(
            "工作稿目前还没有任何行程活动。请先按已查到的项目建立框架行程"
            "（调用 replace_itinerary_days 提交锚点安排，地点复用真实 place_id，地点变化写显式 transport），"
            "再逐日补细节；不要把所有候选的详情都查完才开始落稿。"))
        nudged.append("no_revision")
    # 已有工作稿但连续多轮只检索、不更新：先增量应用已有事实，再继续补缺口。
    # 不强制落稿、不限制检索轮次；仅把研究拉回工作稿缺口，避免所有查证
    # 攒到最后一次编辑（预算/墙钟耗尽时工作稿仍停在首版）。每 Run 一次。
    if (task is None and state.get("planning_active")
            and state.get("planning_has_revision")
            and rounds >= 2 and "apply_findings" not in nudged
            and len(nudged) < _MAX_PROGRESS_NOTES_PER_RUN):
        notes.append(system_note_entry(
            "已连续多轮只检索、没有更新工作稿。请先把已查到的可用事实增量写入当前"
            "工作稿（update_activity/add_activities 只改受影响的日期或活动），"
            "再继续补剩余缺口；不要等所有细节查完再一次性更新，也不要重复查询已有记录。"))
        nudged.append("apply_findings")
    # 报告任务有明确交付义务；普通对话只有在已经动过规划工具（本轮确实
    # 在排工作稿）时才有同样义务。纯咨询轮不提示，避免把问答推向交付。
    owing_delivery = task is not None or bool(state.get("planning_active"))
    if owing_delivery and rounds >= _STERILE_ROUND_THRESHOLD and "sterile" not in nudged:
        if len(nudged) < _MAX_PROGRESS_NOTES_PER_RUN:
            if task is not None:
                text = (f"已连续 {rounds} 轮只有检索、没有推进任务或交付。请停下来整理已有资料："
                        "按当前阶段契约直接推进并保存/交付（报告任务基于现有工作稿与研究记录"
                        "撰写并调用保存工具，不能修改工作稿或重复读取同一批记录）；若资料确实不足，"
                        "说明缺口并向用户确认，不要继续用新关键词检索。")
            else:
                text = (f"已连续 {rounds} 轮只有检索、没有推进工作稿。请停下来整理已有资料："
                        "先把已查到的项目排进行程工作稿，再补关键细节；若资料确实不足，"
                        "说明缺口并向用户确认，不要继续用新关键词检索。")
            notes.append(system_note_entry(text))
            nudged.append("sterile")
    return notes, nudged


