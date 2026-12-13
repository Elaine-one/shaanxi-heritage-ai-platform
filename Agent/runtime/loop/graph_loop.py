# -*- coding: utf-8 -*-
"""受控执行图：LangGraph ``StateGraph`` 承载正式规格 §5 执行循环（B07-C23）。

.. deprecated:: T2A（2026-11-01）
   **本模块不再是执行路径**：生产内核已迁 ``agent_kernel``（``create_agent``
   承载，见 ``loop.py`` 的 ``ControlledLoop``）。本图仅作**迁移读取器**保留：
   读取旧 Thread 的 legacy checkpoint（``checkpoint_migration``）。其内联的
   失败止损/签位计数已被 ``runtime/middlewares/loop_detection.py`` 与 T2-9
   持久计数取代；§9「删除期」在 T5 8.2 验收完成后执行（见完成度对照）。
   仅以下纯函数仍被内核复用：``_segment_budget`` / ``_tool_round_limit`` /
   ``_budget_exhausted_note`` / ``_progress_notes`` —— 清理时须先内联到内核。


形态（与 B03 受控 while 循环逐条对应）：

    START → context_step → model_step ─┬─ interaction → ask_user → context_step
                        ├─ tool_calls  → tool_step ──→ model_step
                        ├─ done        → END
                        └─ 其余        → model_step（继续下一模型步）

不变量（全部由既有 runtime 用例 + 本批新增用例固化）：

- **副作用集中在 context_step/model_step/tool_step**：上下文辅助调用、主模型、
  工具和事件分别由这些节点承载。context_step 同步提交检查点后才执行主调用。
  ``interrupt()`` 所在节点在恢复时从节点开头重跑（已
  实测），因此 ``ask_user`` 节点**零副作用**——只做 interrupt 与状态回填；
  model_step 完成的现场随 checkpoint 固化，挂起恢复时不重跑（模型不被
  重复调用）；
- **图状态只含 JSON 兼容值**：checkpoint 序列化边界在此收口（dataclass
  一律转 dict、未知对象转 str）；运行时依赖（model/executor/projector/
  limits/context/allowed_tools）经 ``config["configurable"]`` 传入，
  **不落 checkpoint**（不可序列化对象进状态会在 SqliteSaver 上抛
  TypeError——已实测）；
- **状态 schema 必须声明全部键**：LangGraph 会静默丢弃未声明键（已实测），
  新增状态字段必须同时加进 :class:`LoopGraphState`；
- 取消检查点（模型步前后、工具调度前后、完成态投影前）、四类限制
  （model_steps/tool_rounds/token 预算/墙钟）、tool_call_id 严格关联、
  capability 过滤（allowed_tools）与 B03 循环语义一一对应；
- 计数与墙钟**跨 resume 连续**（checkpoint 持有现场；不得在恢复时重置）。
"""

from __future__ import annotations

import json
import asyncio
from dataclasses import asdict, dataclass, is_dataclass, replace
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Callable, Mapping, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from Agent.core.contracts import (
    ErrorCode,
    EventType,
    RuntimeLimitsConfig,
    utc_now,
)
from Agent.core.contracts.immutable import unfreeze_json

from ..errors import HarnessRuntimeError
from ..events import RuntimeEventProjector
from ..model import ModelRequest, RuntimeModel, ToolCallRequest
from ..model_accounting import ModelBudget, ModelUsageReceipts, RESERVATION_SHORTFALL_MESSAGE
from ..stage_journal import STAGE_VERSION, digest, stage_id, stage_error, stage_usage, pack_output, unpack_output
from ..auxiliary_model import AuxiliaryUsage
from ..source_projection import (
    RAG_SEARCH_TOOL_NAME,
    emit_sources_event_from_tool_content,
)
from ..task_policy import task_terminal_content
from ..visible_text import VisibleTextRedactor, redact_visible_text

from .model_history import (
    assistant_entry,
    history_from_state,
    research_record_id,
    system_note_entry,
    interaction_entry,
    tool_call_signature,
    tool_exchange_entry,
)
from ..tools import ToolExecutor, ToolResult
from ..types import InteractionRequest

__all__ = ["LoopGraphState", "LoopRuntimeContext"]

# 单 Run 交互轮数上限（C22 §3.4；提示词护栏「连续 ask_user 不超过 3 轮」
# 之外的运行时硬收口）。跨挂起/恢复随 checkpoint 延续。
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
    "start_planning", "update_draft", "refresh_working_itinerary",
}) | EDIT_TOOL_NAMES | {READ_WORKING_DRAFT}
_MAX_TRACKED_SIGNATURES = 40


class LoopGraphState(TypedDict, total=False):
    """图状态（checkpoint 持久化对象；仅 JSON 兼容值）。

    LangGraph 静默丢弃未声明键——新增字段必须同时加在这里。
    """

    user_input: str
    execution_scope: dict[str, Any]
    stage_journal_version: int
    execution_archive_version: int
    terminal_payload: dict[str, Any]
    # 首次输入（B07-C26 修订）：``user_input`` 会被 ask_user 节点改写成
    # resume 答案，原始输入到那一刻就没了。多轮还原真实对话需要它作为
    # 第一条 user 消息，故单独保留、全程只读不写。
    initial_user_input: str
    pending_tool_results: list[dict[str, Any]]
    prior_tool_calls: list[dict[str, Any]]
    pending_calls: list[dict[str, Any]]
    content_parts: list[str]
    model_steps: int
    model_step_limit: int
    tool_rounds: int
    tool_round_limit: int
    total_tokens: int
    conversation_context_checkpoint: dict[str, Any]
    deadline: str
    route: str
    interaction: dict[str, Any] | None
    # 交互挂起瞬间的墙钟标记：resume 时据此把「等用户」的时间从墙钟预算中
    # 扣除（Run 墙钟衡量活动执行时间，人类思考时间不计入）。
    suspended_at: str | None
    # 单 Run 已发起的交互轮数（C22 二期上限硬收口的计数依据；
    # 随 checkpoint 跨挂起/恢复延续）。
    interaction_count: int
    # 已完成问答的完整历史（B07-C26：ask_user 节点曾把 resume 答案写进
    # ``user_input`` **覆盖**原输入，且 provider 侧只把 ``user_input`` 拼成
    # 单条 user 消息——多轮条件收集时模型看不到此前答案，会重复追问同一
    # 问题（实测 3 轮全在问「出发城市」，模型步撞顶 6 失败）。本字段随
    # checkpoint 跨挂起延续，按时间序保存 ``{"prompt":…, "answer":…}``。
    # **末条即当前轮**（append 发生在拿到答案之后），provider 组装时不再
    # 重复追加 ``user_input``。
    # 注意：LangGraph 静默丢弃未声明键——新增字段必须同时加在这里。
    interaction_history: list[dict[str, Any]]
    # 有序 Run 内模型消息现场。键缺失表示旧 checkpoint；[] 表示新格式的
    # 明确空历史，两者不可混淆，否则会把旧兼容投影重复拼入新历史。
    model_history: list[dict[str, Any]]
    # 静默收尾护栏（2026-10-17）：「继续」提示每 Run 只注入一次的标记；
    # 随 checkpoint 跨挂起/恢复延续。
    silent_done_nudged: bool
    # 分段预算（2026-10-18）：当前段的 token 基线——ask_user 恢复时重置为
    # 当时累计值；缺省 0 = 尚未分段（首段从零起算）。
    segment_token_base: int
    # 工具失败止损（2026-10-19）：同一工具连续失败计数（成功清零）；
    # 连续 3 次向模型注入一次系统提示，提示换工具/换查法/如实说明。
    tool_failure_streaks: dict[str, int]
    tool_failure_nudged: list[str]
    # 规划模式（2026-10-19）：本 Run 出现过规划/攻略工具调用后置 True，
    # 段预算切换到 planning_token_budget（普通问答不被长任务额度惯坏，
    # 长任务也不被问答额度砍断）；随 checkpoint 跨挂起延续。
    task_policy_key: str
    task_token_budget: int
    task_output_tokens: int
    task_completion_nudged: bool
    task_finalizing: bool
    pending_tool_content: str
    pending_tool_continuation: dict[str, Any] | None
    pending_interaction_content: str
    # 无进展研究识别（2026-10-24）：有界签名 → 次数；签名 → 最近一次研究
    # 记录 ID（供提示里给出可回读入口）；连续无推进轮数；已注入提示标记
    # （每条签名/紧凑状态各一次，每 Run 总量另有上限）。
    tool_call_signatures: dict[str, int]
    tool_signature_record_ids: dict[str, str]
    no_progress_rounds: int
    no_progress_nudged: list[str]
    # 规划轮识别（2026-10-27）：普通对话没有报告任务，但仍可能要交工作稿；
    # 本 Run 成功用过规划工具后置 True，使「连续只有检索」提示在有交付
    # 义务的规划轮同样生效（纯问答不触发）。
    planning_active: bool
    planning_delivery_requested: bool
    planning_delivery_nudged: bool
    # 工作稿是否已经有行程版本：读/改工作稿的真实返回里出现过
    # working_revision_id。为 False 时提示先落稿再补细节（真实现场：
    # 模型查完所有候选详情才想起落稿，预算已耗尽）。
    planning_has_revision: bool
    # 终答声明协议（本 Run）：baseline 在首个模型/工具步之前由 owner 快照
    # 捕获；receipts 只记录本 Run 成功的读/写回执；active 随规划上下文
    # 出现置位，恢复沿用 checkpoint 值，不被重建时的新快照覆盖。
    turn_claim_baseline: dict[str, Any]
    turn_claim_active: bool
    turn_claim_receipts: dict[str, Any]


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


# ── 图构建 ───────────────────────────────────────────────────────────────


def _runtime(config: Mapping[str, Any]) -> LoopRuntimeContext:
    return config["configurable"]["heritage_runtime"]


def _ids(config: Mapping[str, Any]) -> tuple[str, str]:
    conf = config["configurable"]
    return conf["heritage_run_id"], conf["heritage_thread_id"]


def _deadline(state: Mapping[str, Any]) -> datetime:
    return datetime.fromisoformat(str(state["deadline"]))


def _check_cancelled(rt: LoopRuntimeContext, run_id: str, thread_id: str) -> None:
    if rt.is_cancelled():
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.RUN_CANCELLED,
            message="Run 已被取消",
            run_id=run_id,
        )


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


def _route_after_model(state: Mapping[str, Any]) -> str:
    route = state.get("route")
    if route in ("ask", "tools", "end"):
        return str(route)
    return "again"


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
            "（replace_days 提交锚点安排，地点复用真实 place_id，地点变化写显式 transport），"
            "再逐日补细节；不要把所有候选的详情都查完才开始落稿。"))
        nudged.append("no_revision")
    # 报告任务有明确交付义务；普通对话只有在已经动过规划工具（本轮确实
    # 在排工作稿）时才有同样义务。纯咨询轮不提示，避免把问答推向交付。
    owing_delivery = task is not None or bool(state.get("planning_active"))
    if owing_delivery and rounds >= _STERILE_ROUND_THRESHOLD and "sterile" not in nudged:
        if len(nudged) < _MAX_PROGRESS_NOTES_PER_RUN:
            if task is not None:
                text = (f"已连续 {rounds} 轮只有检索、没有推进工作稿或交付。请停下来整理已有资料："
                        "先按已查事实修改工作稿并核对时间/位置链，再生成保存；若资料确实不足，"
                        "说明缺口并向用户确认，不要继续用新关键词检索。")
            else:
                text = (f"已连续 {rounds} 轮只有检索、没有推进工作稿。请停下来整理已有资料："
                        "先把已查到的项目排进行程工作稿，再补关键细节；若资料确实不足，"
                        "说明缺口并向用户确认，不要继续用新关键词检索。")
            notes.append(system_note_entry(text))
            nudged.append("sterile")
    return notes, nudged


def build_loop_graph(
    *, checkpointer: BaseCheckpointSaver
) -> Any:
    """编译受控执行图（节点逻辑即 B03 循环体的逐条搬家）。"""

    def recorded_stage(node, function):
        async def recorded(state, config):
            rt = _runtime(config)
            from ..execution_archive import ARCHIVE_VERSION, archive_error
            archive_version = state.get("execution_archive_version")
            if archive_version is not None and (type(archive_version) is not int or archive_version != ARCHIVE_VERSION):
                raise archive_error("archive_invalid")
            archive = rt.execution_archive if archive_version is not None else None
            if archive_version is not None and archive is None:
                raise archive_error("archive_unavailable")
            journal = getattr(rt.tool_journal, "stage_receipts", None)
            version = state.get("stage_journal_version")
            if version is not None and (type(version) is not int or version != STAGE_VERSION):
                raise stage_error("stage_identity_mismatch")
            if version is None or journal is None:
                result = await function(state, config)
                if node == "model_step" and rt.pending_model_usage is not None:
                    rt.pending_model_usage.drain()
                return result
            step = (config.get("metadata") or {}).get("langgraph_step")
            if type(step) is not int or step < 0:
                raise stage_error("stage_identity_mismatch")
            run_id, thread_id = _ids(config)
            key = (run_id, node, step)
            durable_result = node in {"context_step", "model_step"}
            identity, fingerprint = stage_id(rt.tool_journal.namespace, key), digest(state)
            scoped = replace(rt, projector=rt.projector.with_stage(identity, node, rt.execution_attempt))
            scoped_config = {**config, "configurable": {**config["configurable"], "heritage_runtime": scoped}}
            output, output_valid, committing, accounting_available = None, False, False, True

            def sync_archive(entries, *, deadline=None):
                try:
                    head = archive.sync(run_id=run_id, thread_id=thread_id, actor_user_id=rt.actor_user_id,
                        execution_token=(rt.execution_context or {}).get("_run_execution_token"), entries=entries)
                    _check_cancelled(rt, run_id, thread_id)
                    if utc_now() > datetime.fromisoformat(deadline or state["deadline"]):
                        raise HarnessRuntimeError.from_error(code=ErrorCode.RUN_LIMIT_EXCEEDED,
                            message="执行归档提交时已超过本轮时限，原记录及费用已保留")
                    return head
                except HarnessRuntimeError:
                    raise
                except Exception:
                    raise archive_error("archive_write_failed") from None

            def retain_costs():
                nonlocal accounting_available
                try:
                    tokens, steps = stage_usage(rt.projector.list_after(run_id), identity)
                except Exception:
                    accounting_available = False
                    tokens, steps = 0, 0  # Preserve known live costs; mark unavailable rather than claim zero.
                if output_valid:
                    tokens = max(tokens, int(output.get("total_tokens", state.get("total_tokens", 0)))-int(state.get("total_tokens", 0)))
                    steps = max(steps, int(output.get("model_steps", state.get("model_steps", 0)))-int(state.get("model_steps", 0)))
                ledgers = [value for value in (rt.auxiliary, rt.pending_model_usage) if value is not None]
                target = rt.auxiliary if node == "context_step" else rt.pending_model_usage
                if target is not None:
                    target.charge(max(0, tokens-sum(value.tokens for value in ledgers)),
                                  max(0, steps-sum(value.model_steps for value in ledgers)))

            def validate(value):
                if not isinstance(value, dict) or not set(value) <= set(LoopGraphState.__annotations__):
                    raise stage_error("stage_receipt_invalid")
                for field in ("execution_scope", "stage_journal_version", "execution_archive_version", "initial_user_input"):
                    if field in value and value[field] != state.get(field):
                        raise stage_error("stage_receipt_invalid")
                for field in ("model_history", "content_parts", "interaction_history"):
                    if field in value:
                        before = state.get(field) or []
                        if not isinstance(value[field], list) or value[field][:len(before)] != before:
                            raise stage_error("stage_receipt_invalid")
                for field in ("model_steps", "tool_rounds", "total_tokens"):
                    if field in value and (type(value[field]) is not int or value[field] < state.get(field, 0)):
                        raise stage_error("stage_receipt_invalid")
                if "terminal_payload" in value:
                    terminal = value["terminal_payload"]
                    if (not isinstance(terminal, dict) or not set(terminal) <= {"operation_id", "business_outcome", "assessment", "resume_kind"}
                            or any(item is not None and (not isinstance(item, str) or len(item) > 128)
                                   for item in terminal.values())):
                        raise stage_error("stage_receipt_invalid")
                if node == "model_step" and value.get("route") not in {"end", "ask", "tools", "again"}:
                    raise stage_error("stage_receipt_invalid")

            try:
                _check_cancelled(rt, run_id, thread_id)
                cached = (await journal.begin(key, fingerprint=fingerprint, attempt_id=rt.execution_attempt)
                          if durable_result else None)
                if cached is not None:
                    output = unpack_output(state, cached)
                    validate(output)
                    output_valid = True
                    if archive is not None:
                        sync_archive(output.get("model_history", state.get("model_history", [])), deadline=output.get("deadline"))
                    if _deadline(state) <= utc_now():
                        raise HarnessRuntimeError.from_error(code=ErrorCode.RUN_LIMIT_EXCEEDED, message="原执行时限已到，未重放阶段结果")
                    if node == "model_step" and rt.pending_model_usage is not None:
                        rt.pending_model_usage.drain()
                    return output
                if archive is not None:
                    head = sync_archive(state.get("model_history", []))
                    if durable_result and head.count > len(state.get("model_history", [])):
                        raise archive_error("archive_ahead")
                output = _jsonable(await function(state, scoped_config))
                if digest(state) != fingerprint:
                    raise stage_error("stage_identity_mismatch")
                validate(output)
                output_valid = True
                if archive is not None:
                    sync_archive(output.get("model_history", state.get("model_history", [])), deadline=output.get("deadline"))
                if durable_result:
                    committing = True
                    await journal.finish(key, fingerprint=fingerprint, attempt_id=rt.execution_attempt,
                                         output=pack_output(state, output))
                if node == "model_step" and rt.pending_model_usage is not None:
                    rt.pending_model_usage.drain()
                return output
            except asyncio.CancelledError:
                retain_costs()
                raise
            except Exception as error:
                retain_costs()
                normalized = error if isinstance(error, HarnessRuntimeError) else stage_error(
                    "stage_commit_failed" if committing else "stage_execution_failed")
                if not accounting_available:
                    normalized = stage_error("stage_accounting_unavailable")
                details = {**(normalized.error.details or {}), "execution_stage_id": identity,
                           "execution_stage": node, "execution_attempt_id": rt.execution_attempt}
                raise HarnessRuntimeError(normalized.error.model_copy(update={"details": details})) from None
        return recorded

    async def context_step(state: LoopGraphState, config: RunnableConfig) -> dict:
        rt = _runtime(config)
        prepare = getattr(rt.model, "prepare_context", None)
        if not callable(prepare):
            return {}
        run_id, thread_id = _ids(config)
        _check_cancelled(rt, run_id, thread_id)
        task = (rt.task_policy.current(run_id=run_id, thread_id=thread_id,
            actor_user_id=rt.actor_user_id, execution_context=rt.execution_context) if rt.task_policy else None)
        if task and task.status == "blocked":
            return {}
        deadline = _deadline(state)
        policy = {}
        if task:
            if not state.get("task_policy_key"):
                deadline += timedelta(seconds=max(0, task.wall_seconds-rt.limits.wall_clock_deadline_seconds))
            policy = {"task_policy_key": task.key, "deadline": deadline.isoformat(),
                "model_step_limit": task.model_steps, "tool_round_limit": task.tool_rounds,
                "task_token_budget": task.token_budget, "task_output_tokens": task.output_tokens}
        total = int(state.get("total_tokens", 0))
        used = total if task else max(0, total-int(state.get("segment_token_base", 0)))
        remaining = _segment_budget(rt, state, task) - used
        steps = int(state.get("model_steps", 0))
        step_limit = task.model_steps if task else int(state.get("model_step_limit", rt.limits.max_model_steps))
        if remaining <= 0 or steps >= step_limit or deadline <= utc_now():
            return policy
        checkpoint = dict(state.get("conversation_context_checkpoint") or {})
        def event(payload):
            rt.projector.emit(run_id=run_id, thread_id=thread_id, type=EventType.CONTEXT_STATUS, payload=payload)
        request = ModelRequest(thread_id=thread_id, run_id=run_id, actor_user_id=rt.actor_user_id,
            context=rt.context, user_input=str(state.get("user_input") or ""),
            **_request_history_fields(state, _current_task_note(task)),
            context_checkpoint=checkpoint, auxiliary_usage=rt.auxiliary,
            remaining_model_steps=step_limit-steps, is_cancelled=rt.is_cancelled,
            context_event_sink=event, allowed_tools=rt.allowed_tools,
            remaining_wall_clock_seconds=max(0, (deadline-utc_now()).total_seconds()),
            budget=ModelBudget(remaining, task.output_tokens if task else derived_output_limit(remaining),
                lambda receipt: rt.projector.emit(run_id=run_id, thread_id=thread_id,
                    type=EventType.MODEL_USAGE, payload={**receipt, "model_step": steps+1})))
        await prepare(request)
        _check_cancelled(rt, run_id, thread_id)
        tokens, extra_steps = rt.auxiliary.drain() if rt.auxiliary else (0, 0)
        return {**policy, "conversation_context_checkpoint": _jsonable(checkpoint),
                "total_tokens": total+tokens, "model_steps": steps+extra_steps}

    async def model_step(state: LoopGraphState, config: RunnableConfig) -> dict:
        rt = _runtime(config)
        run_id, thread_id = _ids(config)
        _check_cancelled(rt, run_id, thread_id)
        deadline = _deadline(state)
        model_steps = int(state.get("model_steps", 0))
        tool_rounds = int(state.get("tool_rounds", 0))
        model_step_limit = int(state.get("model_step_limit", rt.limits.max_model_steps))
        total_tokens = int(state.get("total_tokens", 0))
        task = (rt.task_policy.current(run_id=run_id, thread_id=thread_id,
            actor_user_id=rt.actor_user_id, execution_context=rt.execution_context) if rt.task_policy else None)
        policy_state = {}
        tool_round_limit = _tool_round_limit(rt, state, task)
        if task:
            model_step_limit = task.model_steps
            if not state.get("task_policy_key"):
                deadline += timedelta(seconds=max(0, task.wall_seconds - rt.limits.wall_clock_deadline_seconds))
            policy_state = {"task_policy_key": task.key, "deadline": deadline.isoformat(),
                "model_step_limit": model_step_limit, "tool_round_limit": tool_round_limit,
                # C71 §7：辅助调用（有限审阅）预算与主循环同源；工具轮不重复
                # 查询 TaskPolicy，只读这里固化的额度。
                "task_token_budget": task.token_budget, "task_output_tokens": task.output_tokens}
        if task and task.status == "blocked":
            # Authoritative business stop: no model call is needed to rediscover
            # an exhausted repair allowance. Existing work remains recoverable.
            _check_cancelled(rt, run_id, thread_id)
            parts = list(state.get("content_parts") or []) + [task.summary]
            rt.projector.emit(run_id=run_id, thread_id=thread_id, type=EventType.CONTENT_DELTA,
                              payload={"text": task.summary})
            return {**policy_state, "route": "end", "content_parts": parts,
                    "terminal_payload": {"operation_id": task.operation_id, "business_outcome": "incomplete"}}
        _check_limits(
            rt, run_id=run_id, model_steps=model_steps,
            model_step_limit=model_step_limit,
            deadline=deadline, total_tokens=total_tokens,
        )
        content_parts = list(state.get("content_parts") or [])
        visible = VisibleTextRedactor()

        def emit_stream_delta(text: str) -> None:
            safe = visible.feed(text)
            if safe:
                rt.projector.emit(
                    run_id=run_id, thread_id=thread_id,
                    type=EventType.CONTENT_DELTA, payload={"text": safe},
                )

        def emit_note_delta(text: str) -> None:
            safe = redact_visible_text(text)
            if safe:
                rt.projector.emit(
                    run_id=run_id, thread_id=thread_id,
                    type=EventType.CONTENT_DELTA, payload={"text": safe},
                )

        def emit_thinking_delta(text: str) -> None:
            # B07-D22：思考通道流式增量（provider reasoning_content 原生
            # 分离）；投影受装配期开关控制——False 时 sink 根本不注入。
            rt.projector.emit(
                run_id=run_id, thread_id=thread_id,
                type=EventType.THINKING_DELTA, payload={"text": text},
            )

        # 分段预算分级处置（2026-10-18；数据依据 temp/analyze_budget.py：
        # 失败 run 的每步增量从 ~8K 雪球到 ~40K，历史重读占大头，一刀切
        # 轮预算让跨多次问答的长规划回合在用户答完后被硬杀）。409600 自此
        # 是「每段」额度——段基线在 ask_user 恢复分支重置（用户回答即新段
        # 授权）；分级处置：>80% 在本步请求里注入收尾提示；>100% 在调模型
        # 之前体面落地（completed + 系统说明），不再中途 raise 让用户最后
        # 一条输入蒸发。Run 总顶仍在 _check_limits 硬失败兜底。
        segment_used = max(
            0, total_tokens - int(state.get("segment_token_base", 0)))
        token_budget = _segment_budget(rt, state, task)
        if task:
            segment_used = total_tokens
        if segment_used > token_budget:
            note = _budget_exhausted_note(task)
            if task:
                # Business settlement, not a Run terminal status: the report
                # owner records incomplete/budget_exhausted; the Run itself
                # ends normally with the visible note below.
                rt.task_policy.settle(run_id=run_id, actor_user_id=rt.actor_user_id,
                    execution_token=(rt.execution_context or {}).get("_run_execution_token"),
                    status="incomplete", error_code="RUN_LIMIT_EXCEEDED")
            emit_note_delta(note)
            content_parts.append(redact_visible_text(note))
            terminal = ({"operation_id": task.operation_id, "business_outcome": "incomplete"}
                        if task else {})
            return {**policy_state, "route": "end", "content_parts": content_parts,
                    "terminal_payload": terminal}
        budget_nudge = None
        finalizing = bool(task and (token_budget - total_tokens <= task.reserve_tokens
            or model_step_limit - model_steps <= task.reserve_steps
            or (deadline - utc_now()).total_seconds() <= task.reserve_seconds))
        if finalizing:
            budget_nudge = system_note_entry(
                "进入收尾预留：停止非关键研究和拓展，只做三件事——读取当前工作稿；"
                "用 update_activity 逐项修正具体冲突（每次只改一处，失败按返回的 "
                "next_step 修正一次，不重建整天、不重新研究）；调用 save_travel_report 保存完整攻略。"
                "来源确实变化时才用 begin_report_task + supersedes_operation_id 重绑定，保持 "
                "purpose/core_requirements 不变。不能把未完成任务说成成功；辅助未知可如实标注，"
                "核心缺口必须保留。")
        elif not task and segment_used > int(token_budget * 0.8):
            budget_nudge = system_note_entry(
                "处理预算将尽：不要再发起新的工具调用或扩展内容；用最短的"
                "话收尾——确认已记录的条件，并告知用户可直接继续对话。")
        # 工具失败止损 + 无进展研究（有界提示；不改写任务语义、不硬禁工具）。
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
        request_notes = ([budget_nudge] if budget_nudge else []) + failure_notes + progress_notes
        # C71 §5：任务状态**每步**注入（临时注，不进持久历史）——操作 ID
        # 与 pending 指令是"当前任务投影"，跨步骤持久化会变成第二份任务
        # 状态；只注入第一步则后续步骤（如 rebase 时需要操作 ID）会丢失
        # 该上下文。TaskContract 是唯一供源，每步按最新值刷新。
        request_notes = _current_task_note(task)+request_notes

        main_receipts = ModelUsageReceipts()
        logical_call_id = digest([run_id, "model", rt.execution_attempt, model_steps])
        def record_model_usage(receipt):
            if ":" not in str(receipt.get("phase", "")):
                main_receipts.record(receipt)
                if rt.pending_model_usage is not None:
                    rt.pending_model_usage.tokens = main_receipts.total_tokens
                    rt.pending_model_usage.model_steps = int(main_receipts.attempted)
            rt.projector.emit(run_id=run_id, thread_id=thread_id, type=EventType.MODEL_USAGE,
                              payload={**receipt, "model_step": model_steps+1, "logical_call_id": logical_call_id})

        request = ModelRequest(
            context_prepared=True,
            context_checkpoint=dict(state.get("conversation_context_checkpoint") or {}),
            auxiliary_usage=rt.auxiliary,
            remaining_model_steps=model_step_limit-model_steps,
            is_cancelled=rt.is_cancelled,
            context_event_sink=lambda payload: rt.projector.emit(
                run_id=run_id, thread_id=thread_id, type=EventType.CONTEXT_STATUS, payload=payload),
            budget=ModelBudget(remaining_tokens=token_budget - segment_used,
                max_output_tokens=task.output_tokens if task else derived_output_limit(token_budget - segment_used),
                record=record_model_usage),
            thread_id=thread_id,
            run_id=run_id,
            actor_user_id=rt.actor_user_id,
            context=rt.context,
            user_input=str(state.get("user_input", "")),
            **_request_history_fields(state, request_notes),
            remaining_wall_clock_seconds=max(
                0.0, (deadline - utc_now()).total_seconds()
            ),
            allowed_tools=rt.allowed_tools,
            stream_sink=emit_stream_delta if task is None else None,
            thinking_sink=(
                emit_thinking_delta if rt.expose_thinking else None
            ),
        )
        try:
            response = await rt.model.step(request)
        except HarnessRuntimeError as error:
            # 预扣不足（输入预估 + 输出预留 > 剩余额度）不是"Run 已损坏"：
            # 正式规格 §5 要求预算不足时体面收束并保留工作与旧报告。若不
            # 在这里接住，整个 Run 会被标成 failed（真机 2026-10-24 的
            # 自然语言入口就是这样在报告任务激活前死掉的）。
            if (error.code is not ErrorCode.RUN_LIMIT_EXCEEDED
                    or error.error.message != RESERVATION_SHORTFALL_MESSAGE):
                raise
            note = _budget_exhausted_note(task)
            if task:
                rt.task_policy.settle(run_id=run_id, actor_user_id=rt.actor_user_id,
                    execution_token=(rt.execution_context or {}).get("_run_execution_token"),
                    status="incomplete", error_code="RUN_LIMIT_EXCEEDED")
            emit_note_delta(note)
            content_parts.append(redact_visible_text(note))
            aux_tokens, aux_steps = rt.auxiliary.drain() if rt.auxiliary else (0, 0)
            main_tokens, main_steps = rt.pending_model_usage.drain() if rt.pending_model_usage else (0, 0)
            terminal = ({"operation_id": task.operation_id, "business_outcome": "incomplete"}
                        if task else {})
            return {**policy_state, "route": "end", "content_parts": content_parts,
                    "terminal_payload": terminal,
                    "total_tokens": total_tokens + aux_tokens + main_tokens,
                    "model_steps": model_steps + aux_steps + main_steps,
                    "conversation_context_checkpoint": request.context_checkpoint,
                    "no_progress_nudged": progress_nudged}
        model_steps += 1
        total_tokens += response.token_usage
        if rt.pending_model_usage is not None:
            rt.pending_model_usage.tokens = response.token_usage
            rt.pending_model_usage.model_steps = 1
        # await 边界 a：model.step 返回后立即重新检查取消。
        # 取消优先级：一旦 cancel_run 已置取消标记，任何后续完成态投影
        # （含 done=True / interaction）都不得把 Run 落为已完成。
        _check_cancelled(rt, run_id, thread_id)

        # Keep the live cost until the whole node returns successfully. A later
        # branch error must not erase a response already charged by the provider.

        aux_tokens, aux_steps = rt.auxiliary.drain() if rt.auxiliary else (0, 0)
        total_tokens += aux_tokens
        model_steps += aux_steps

        base: dict[str, Any] = {
            "conversation_context_checkpoint": request.context_checkpoint,
            **policy_state,
            "task_finalizing": finalizing,
            "model_steps": model_steps,
            "total_tokens": total_tokens,
            "content_parts": content_parts,
            "tool_failure_nudged": sorted(failure_nudged),
            "no_progress_nudged": progress_nudged,
        }

        # 一次响应的 assistant 文本可能和 tool_calls / interaction 同时存在；
        # 先保存并投影文本，避免分支提前返回而丢失这部分内容。所有用户可见
        # 文本都经过同一个 redactor（流式分片与最终正文同源）。
        if response.content and (task is None or response.request_interaction):
            if not getattr(response, "streamed", False):
                emit_stream_delta(response.content)
            tail = visible.flush()
            if tail:
                rt.projector.emit(
                    run_id=run_id, thread_id=thread_id,
                    type=EventType.CONTENT_DELTA, payload={"text": tail},
                )
            visible_content = visible.text or redact_visible_text(response.content)
            content_parts.append(visible_content)
            base["content_parts"] = content_parts

        # 交互请求：暂停，等待 resume 同一 Run（不新建普通 Run）。
        if response.request_interaction:
            # 完成态投影前再次检查取消（取消优先于 waiting_for_user）。
            _check_cancelled(rt, run_id, thread_id)
            interaction_count = int(state.get("interaction_count") or 0)
            if interaction_count >= _MAX_INTERACTIONS_PER_RUN:
                # 单 Run 交互轮数上限（C22 §3.4）：提示词护栏之外的硬收口。
                # 挂起前拦截，不产生半挂起状态；错误码族与既有 limits 一致。
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.RUN_LIMIT_EXCEEDED,
                    message=(
                        f"达到单 Run 交互轮数上限 {_MAX_INTERACTIONS_PER_RUN}"
                    ),
                    run_id=run_id,
                )
            interaction = InteractionRequest.create(
                run_id=run_id,
                thread_id=thread_id,
                type="clarification",
                prompt=response.interaction_prompt or "需要您确认",
                options=response.interaction_options,
                multi_select=response.interaction_multi_select,
                allow_free_text=response.interaction_allow_free_text,
                field=response.interaction_field,
            )
            # ask_user 节点恢复时才有答案，故在其完成后原子追加完整问答。
            base["pending_interaction_content"] = response.content
            rt.projector.emit(
                run_id=run_id, thread_id=thread_id,
                type=EventType.INTERACTION_REQUEST,
                payload={
                    "interaction_id": interaction.interaction_id,
                    "prompt": interaction.prompt,
                    "options": interaction.options,
                    "multi_select": interaction.multi_select,
                    "allow_free_text": interaction.allow_free_text,
                    # B07-C28：模型自报的规划字段名（空串=未声明）。
                    "field": interaction.field,
                },
            )
            base["interaction"] = _interaction_to_dict(interaction)
            base["route"] = "ask"
            base["interaction_count"] = interaction_count + 1
            # 挂起瞬间标记（纯计算，零副作用）：resume 时据此顺延墙钟预算。
            base["suspended_at"] = utc_now().isoformat()
            return base

        # 工具调用：调度前检查取消；结果按 tool_call_id 关联。
        if response.tool_calls:
            tool_rounds = int(state.get("tool_rounds", 0))
            tool_round_limit = _tool_round_limit(rt, state)
            if tool_rounds >= tool_round_limit:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.RUN_LIMIT_EXCEEDED,
                    message=f"达到最大工具轮数上限 {tool_round_limit}",
                    run_id=run_id,
                )
            _check_cancelled(rt, run_id, thread_id)
            base["pending_tool_content"] = response.content
            base["pending_tool_continuation"] = _jsonable(response.continuation)
            base["pending_calls"] = [
                _tool_call_to_dict(call) for call in response.tool_calls
            ]
            base["route"] = "tools"
            return base

        if response.content or response.continuation:
            history = history_from_state(
                state, decode_call=_tool_call_from_dict,
                decode_result=_tool_result_from_dict,
            )
            history.append(assistant_entry(response.content, continuation=response.continuation))
            base["model_history"] = _jsonable(history)

        if response.done:
            # await 边界 c：进入完成态投影前再次检查取消。
            _check_cancelled(rt, run_id, thread_id)
            if task:
                task = rt.task_policy.current(run_id=run_id, thread_id=thread_id,
                    actor_user_id=rt.actor_user_id, execution_context=rt.execution_context)
                if (task.status == "pending" and not state.get("task_completion_nudged") and not finalizing
                        and model_steps < model_step_limit and tool_rounds < tool_round_limit):
                    history = history_from_state(state, decode_call=_tool_call_from_dict, decode_result=_tool_result_from_dict)
                    if response.content:
                        history.append(assistant_entry(response.content, continuation=response.continuation))
                    history.append(system_note_entry(task.pending_instruction))
                    return {**base, "model_history": _jsonable(history), "task_completion_nudged": True, "route": "again"}
                final_text = task_terminal_content(
                    task, redact_visible_text(response.content))
                emit_note_delta(final_text)
                content_parts.append(final_text)
                terminal_payload = {"operation_id": task.operation_id,
                        "business_outcome": "incomplete" if task.status == "pending" else task.status,
                        **({"assessment": task.status} if task.status in {"complete", "partial", "needs_decision"} else {})}
                return {**base, "content_parts": content_parts, "route": "end", "terminal_payload": terminal_payload}
            # 静默收尾护栏（2026-10-17 真机 ×2，run 76e229ff / 7505f187）：
            # 模型宣布完成却零正文，或正文以冒号/破折号悬置（"先问同行的
            # 情况："之后再无下文）——用户面对的是无声卡住。每 Run 仅注入
            # 一次系统提示让模型继续；再次收尾则如实放行（有界，防死循环）。
            content = (response.content or "").strip()
            hanging = not content or content.endswith(("：", ":", "—", "…"))
            if hanging and not state.get("silent_done_nudged"):
                history = history_from_state(
                    state, decode_call=_tool_call_from_dict,
                    decode_result=_tool_result_from_dict,
                )
                if content:
                    history.append(assistant_entry(response.content))
                history.append(system_note_entry(
                    "你上一条回复没有写完就结束了回合（以冒号/破折号收尾，"
                    "或没有正文）。请继续完成它：用 ask_user 发出你说过要问"
                    "的问题，或给出完整回应；不要再次直接结束回合。"))
                base["model_history"] = _jsonable(history)
                base["silent_done_nudged"] = True
                base["route"] = "again"
                return base
            base["terminal_payload"] = {}
            base["route"] = "end"
            return base

        base["route"] = "again"
        return base

    async def tool_step(state: LoopGraphState, config: RunnableConfig) -> dict:
        rt = _runtime(config)
        run_id, thread_id = _ids(config)
        _check_cancelled(rt, run_id, thread_id)

        # C71 §7：本工具轮可用的有界模型网关。运行时只提供能力，不识别领域
        # 工具名；是否使用由显式声明注入上下文的工具决定。预算与主循环同源
        # （任务合同累计额度 / 普通段额度），审阅用量在轮末并入同一 Run。
        tool_execution_context = dict(rt.execution_context or {})
        from ..run_context import ExecutionHistoryReader
        reader_archive = rt.execution_archive if state.get("execution_archive_version") == 1 else None
        tool_execution_context["_execution_history_reader"] = ExecutionHistoryReader(
            [] if reader_archive is not None else history_from_state(
                state, decode_call=_tool_call_from_dict, decode_result=_tool_result_from_dict),
            run_id=run_id, thread_id=thread_id, actor_user_id=rt.actor_user_id,
            archive=reader_archive)
        if rt.allowed_tools is not None:
            tool_execution_context["_allowed_tool_names"] = list(rt.allowed_tools)
        if rt.auxiliary is not None:
            total_tokens = int(state.get("total_tokens", 0))
            segment_used = max(0, total_tokens - int(state.get("segment_token_base", 0)))
            token_budget = int(state.get("task_token_budget")
                               or _segment_budget(rt, state, None))
            if state.get("task_policy_key"):
                segment_used = total_tokens
            deadline = _deadline(state)

        round_index = int(state.get("tool_rounds", 0))
        reused_calls = []
        prior_events = rt.projector.list_after(run_id) if rt.tool_journal is not None else []
        emitted = {(e.type, e.payload.get("tool_call_id")) for e in prior_events
                   if e.payload.get("tool_round") == round_index}
        prior_usage = {}
        if rt.tool_journal is not None and rt.auxiliary is not None:
            # Previously paid costs survive even if current permissions prevent
            # exposing the cached result, or the tool never returned a receipt.
            prior_usage = await rt.tool_journal.completed_usage(run_id, round_index)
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
            rt.auxiliary.charge(sum(v[0] for v in prior_usage.values()), sum(v[1] for v in prior_usage.values()))

        def record_result(result):
            if (EventType.TOOL_RESULT, result.tool_call_id) in emitted:
                return
            payload = dict(tool_call_id=result.tool_call_id, name=result.name, ok=result.ok,
                duration_seconds=result.duration_seconds, attempt_count=result.attempt_count,
                tool_round=round_index)
            if result.reconciled:
                payload["reconciled"] = True
            if not result.ok:
                payload.update(retryable=bool(result.retryable))
                if result.error_code:
                    payload["error_code"] = result.error_code.value
            rt.projector.emit(run_id=run_id, thread_id=thread_id, type=EventType.TOOL_RESULT,
                payload=payload, correlation_id=result.tool_call_id)
            emitted.add((EventType.TOOL_RESULT, result.tool_call_id))
            if result.ok and result.name == RAG_SEARCH_TOOL_NAME:
                emit_sources_event_from_tool_content(rt.projector, run_id=run_id, thread_id=thread_id, content=result.content)
        calls = [
            _tool_call_from_dict(d) for d in (state.get("pending_calls") or [])
        ]
        if len({call.tool_call_id for call in calls}) != len(calls):
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR,
                message="同一工具轮的调用标识不能重复")
        if rt.tool_journal is not None:
            from ..tool_journal import call_fingerprint
            # Reconcile the batch before launching any new sibling calls.
            for call in calls:
                descriptor = rt.executor.get_descriptor(call.name)
                if descriptor is not None:
                    key = (run_id, round_index, call.tool_call_id)
                    fingerprint = call_fingerprint(run_id=run_id, thread_id=thread_id,
                        actor_user_id=rt.actor_user_id, round_index=round_index, call=call, descriptor=descriptor)
                    try:
                        await rt.tool_journal.check(key, fingerprint=fingerprint, attempt_id=rt.execution_attempt,
                            recovery_safe=descriptor.recovery_safe and descriptor.idempotent and descriptor.mutation_scope is None)
                    except HarnessRuntimeError as error:
                        if ((error.error.details or {}).get("reason") != "tool_execution_outcome_unknown"
                                or rt.allowed_tools is not None and call.name not in rt.allowed_tools):
                            raise
                        _check_cancelled(rt, run_id, thread_id)
                        resolved = await rt.executor.reconcile_one(call, actor_user_id=rt.actor_user_id,
                            thread_id=thread_id, run_id=run_id, execution_context=tool_execution_context,
                            is_cancelled=rt.is_cancelled, timeout_seconds=max(0, (_deadline(state)-utc_now()).total_seconds()))
                        if resolved is None or not resolved.ok:
                            raise error
                        _check_cancelled(rt, run_id, thread_id)
                        tokens, steps = prior_usage.get(call.tool_call_id, (0, 0))
                        await rt.tool_journal.resolve(key, fingerprint=fingerprint, attempt_id=rt.execution_attempt,
                            outcome={"result": _tool_result_to_dict(resolved), "auxiliary_tokens": tokens, "auxiliary_steps": steps})
        for call in calls:
            if (EventType.TOOL_CALL, call.tool_call_id) in emitted:
                continue
            rt.projector.emit(
                run_id=run_id, thread_id=thread_id,
                type=EventType.TOOL_CALL,
                payload={"tool_call_id": call.tool_call_id, "name": call.name, "tool_round": round_index},
                correlation_id=call.tool_call_id,
            )

        async def execute_journaled(call, *, retry_limit=0):
            from ..tool_journal import call_fingerprint, journal_error
            _check_cancelled(rt, run_id, thread_id)
            rejection = rt.executor.preflight(call, actor_user_id=rt.actor_user_id)
            if rejection is not None:
                return rejection
            descriptor = rt.executor.get_descriptor(call.name)
            fingerprint = call_fingerprint(run_id=run_id, thread_id=thread_id,
                actor_user_id=rt.actor_user_id, round_index=round_index, call=call, descriptor=descriptor)
            key = (run_id, round_index, call.tool_call_id)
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
                    reused_calls.append(call.tool_call_id)
                    return result
                context = dict(tool_execution_context)
                result = await rt.executor.execute_one(call, retry_limit=retry_limit,
                    retry_backoff_seconds=float(rt.limits.tool_retry_backoff_seconds),
                    retry_factor=float(rt.limits.tool_retry_factor),
                    retry_max_delay_seconds=float(rt.limits.tool_retry_max_delay_seconds),
                    actor_user_id=rt.actor_user_id, thread_id=thread_id, run_id=run_id,
                    execution_context=context, is_cancelled=rt.is_cancelled)
                await rt.tool_journal.finish(key, fingerprint=fingerprint, attempt_id=rt.execution_attempt,
                    outcome={"result": _tool_result_to_dict(result), "auxiliary_tokens": local_usage.tokens,
                             "auxiliary_steps": local_usage.model_steps})
                return result
            finally:
                if rt.auxiliary is not None:
                    rt.auxiliary.charge(local_usage.tokens, local_usage.model_steps)

        async def parallel_journaled(scheduled):
            async def one(call):
                result = await execute_journaled(call, retry_limit=rt.limits.tool_retry_limit)
                record_result(result)
                return result
            children = [asyncio.create_task(one(call)) for call in scheduled]
            try:
                return await asyncio.gather(*children)
            except BaseException:
                for child in children:
                    child.cancel()
                await asyncio.gather(*children, return_exceptions=True)
                raise
        # capability 策略（B07-C4）：不在 allowed 集合的调用不到达 executor，
        # 直接构造统一 THREAD_FORBIDDEN 结果（executor 既有 available/
        # permission 检查保留为纵深防御）。
        allowed_names = (
            set(rt.allowed_tools) if rt.allowed_tools is not None else None
        )
        scheduled: list[ToolCallRequest] = []
        rejected: list[ToolResult] = []
        if allowed_names is None:
            scheduled = list(calls)
        else:
            for call in calls:
                if call.name not in allowed_names:
                    rejected.append(ToolResult(
                        tool_call_id=call.tool_call_id,
                        name=call.name, ok=False,
                        error_message=f"工具不可用: {call.name}",
                        error_code=ErrorCode.THREAD_FORBIDDEN,
                        retryable=False,
                    ))
                else:
                    scheduled.append(call)
        scopes = {}
        for call in scheduled:
            descriptor = rt.executor.get_descriptor(call.name)
            if descriptor and descriptor.mutation_scope:
                scopes.setdefault(descriptor.mutation_scope, []).append(call)
        conflicting_ids = {call.tool_call_id for group in scopes.values() if len(group) > 1 for call in group}
        for call in scheduled:
            descriptor = rt.executor.get_descriptor(call.name)
            if call.tool_call_id in conflicting_ids:
                rejected.append(ToolResult(tool_call_id=call.tool_call_id, name=call.name, ok=False,
                    error_message="同一资源不能并行修改，请合并提案或使用上次返回的新版本逐次提交。",
                    error_code=ErrorCode.PLAN_REVISION_CONFLICT, retryable=False))
            elif state.get("task_finalizing") and descriptor and not descriptor.finalization:
                # 收尾预留只暂停**新的对外研究**，不是版本冲突。历史实现复用了
                # PLAN_REVISION_CONFLICT，模型据此误以为工作版本过期而去重读
                # 草稿（真机 2026-10-24 run 24fe22df 第 15/17 步）。
                rejected.append(ToolResult(tool_call_id=call.tool_call_id, name=call.name, ok=False,
                    error_message="当前处于任务收尾预留：新的检索已暂停。已有资料用 read_thread_research 读取，"
                        "随后修改工作稿并生成保存；不要把已经查到的资料当成未查。",
                    error_code=ErrorCode.VALIDATION_ERROR, retryable=False))
        rejected_ids = {result.tool_call_id for result in rejected}
        scheduled = [call for call in scheduled if call.tool_call_id not in rejected_ids]
        # Activation is a trusted descriptor property, not a business tool-name
        # classifier. It passes through the same executor and native call IDs.
        activations = [call for call in scheduled if rt.executor.get_descriptor(call.name) is not None
                       and rt.executor.get_descriptor(call.name).task_activation]
        scheduled = [call for call in scheduled if call not in activations]
        activation_results = []
        for call in activations:
            if rt.tool_journal is not None:
                result = await execute_journaled(call)
            else:
                result = await rt.executor.execute_one(call,
                actor_user_id=rt.actor_user_id, thread_id=thread_id, run_id=run_id,
                execution_context=tool_execution_context, is_cancelled=rt.is_cancelled)
            activation_results.append(result)
            record_result(result)
        if any(not result.ok for result in activation_results):
            rejected.extend(ToolResult(tool_call_id=call.tool_call_id, name=call.name, ok=False,
                error_message="本批任务声明未成功，请先修正声明后再继续。",
                error_code=ErrorCode.PLAN_REVISION_CONFLICT, retryable=False) for call in scheduled)
            scheduled = []
        for result in rejected:
            record_result(result)
        if scheduled and rt.tool_journal is not None:
            exec_results = await parallel_journaled(scheduled)
        elif scheduled:
            exec_results = await rt.executor.execute_parallel(
                scheduled,
                retry_limit=rt.limits.tool_retry_limit,
                retry_factor=float(rt.limits.tool_retry_factor),
                retry_max_delay_seconds=float(rt.limits.tool_retry_max_delay_seconds),
                retry_backoff_seconds=(
                    float(rt.limits.tool_retry_backoff_seconds)
                ),
                actor_user_id=rt.actor_user_id,
                thread_id=thread_id,
                execution_context=tool_execution_context,
                run_id=run_id,
                is_cancelled=rt.is_cancelled,
                on_result=record_result,
            )
        else:
            exec_results = []
        by_id = {r.tool_call_id: r for r in [*activation_results, *exec_results]}
        for result in rejected:
            by_id[result.tool_call_id] = result
        results = [by_id[c.tool_call_id] for c in calls]
        # 连续失败计数：一次失败 +1，成功清零（同一批并行失败会累加）。
        streaks = dict(state.get("tool_failure_streaks") or {})
        for result in results:
            if result.ok:
                streaks[result.name] = 0
            else:
                streaks[result.name] = int(streaks.get(result.name, 0)) + 1
        streaks = {name: count for name, count in streaks.items() if count > 0}
        # 无进展研究识别（有界状态）：签名计数与可回读记录 ID；"推进"只认
        # 真实的 mutation_scope 成功（工作稿修改/报告声明/发布）——新增检索
        # 关键词不算推进，否则"一直在查"永远不会被识别。
        signatures = dict(state.get("tool_call_signatures") or {})
        signature_records = dict(state.get("tool_signature_record_ids") or {})
        advanced = False
        planning_active = bool(state.get("planning_active"))
        planning_has_revision = bool(state.get("planning_has_revision"))
        for call, result in zip(calls, results):
            if call.tool_call_id in rejected_ids:
                continue  # 未执行的调用不参与进度统计（提示不得声称"已查过"）
            signature = tool_call_signature(
                {"name": call.name, "arguments": call.arguments})
            signatures[signature] = int(signatures.get(signature, 0)) + 1
            record_id = research_record_id(
                {"content": _jsonable(result.content)}) if result.ok else None
            if record_id:
                signature_records[signature] = record_id
            if result.ok and call.name in _PLANNING_TOOL_NAMES:
                planning_active = True
            if (result.ok and call.name in EDIT_TOOL_NAMES | {READ_WORKING_DRAFT}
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
            0 if advanced else int(state.get("no_progress_rounds") or 0) + 1)
        # await 边界 b：工具执行返回后重新检查取消（即使下一轮 model 正常
        # 返回，取消也必须优先于任何完成态投影）。
        _check_cancelled(rt, run_id, thread_id)
        # 到这里整轮工具结果均已按 call_id 汇合且未取消，才进入可重放历史。
        history = history_from_state(
            state, decode_call=_tool_call_from_dict,
            decode_result=_tool_result_from_dict,
        )
        history.append(tool_exchange_entry(
            content=str(state.get("pending_tool_content") or ""),
            calls=calls,
            results=results,
            continuation=state.get("pending_tool_continuation"),
        ))
        if reused_calls:
            identifiers = []
            for identity in reused_calls:
                if len(json.dumps([*identifiers, identity], ensure_ascii=False)) > 1500:
                    continue
                identifiers.append(identity)
            history.append(system_note_entry(
                "本轮部分工具结果从已完成的执行回执恢复，并非重新查询；时效与来源沿用原结果，"
                "不能把旧天气或路线当成刚刚核实。恢复的call_id："+
                json.dumps(identifiers, ensure_ascii=False)+f"；共{len(reused_calls)}项。"))
        # 只保留刚完成这一轮的精确调用信封；它与结果通过 tool_call_id
        # 一一关联，兼容旧 ModelRequest 消费者；Provider 新路径只读完整
        # model_history，不会把这些兼容字段再次拼接。
        updates = {
            "pending_tool_results": [_tool_result_to_dict(r) for r in results],
            "prior_tool_calls": [_tool_call_to_dict(c) for c in calls],
            "model_history": _jsonable(history),
            "pending_calls": [],
            "tool_rounds": int(state.get("tool_rounds", 0)) + 1,
            "tool_failure_streaks": streaks,
            "tool_call_signatures": signatures,
            "tool_signature_record_ids": signature_records,
            "no_progress_rounds": no_progress_rounds,
            "planning_active": planning_active,
            "planning_has_revision": planning_has_revision,
        }
        # C71 §7：辅助审阅调用（含其 provider 重试）的步数与用量并入同一
        # Run 计数——下一模型步的 _check_limits 与总预算按合并值生效。
        if rt.auxiliary is not None:
            aux_tokens, aux_steps = rt.auxiliary.drain()
            if aux_tokens or aux_steps:
                updates["total_tokens"] = int(state.get("total_tokens", 0)) + aux_tokens
                updates["model_steps"] = int(state.get("model_steps", 0)) + aux_steps
        return updates

    async def ask_user(state: LoopGraphState, config: RunnableConfig) -> dict:
        """挂起/恢复节点：**零副作用**（恢复时本节点从头重跑）。

        - 首次到达：``interrupt(payload)`` 抛出，执行现场随 checkpoint 固化；
        - resume 到达：本节点重跑，``interrupt`` 直接返回用户答案；答案经
          状态回填为下一模型步的 user_input。模型步/工具轮/token 计数在
          现场延续（不重放）；墙钟按挂起时长顺延——Run 墙钟衡量的是活动
          执行时间，等用户思考的时间不计入预算。
        - **B07-C26**：本节点重跑意味着「首挂起」与「每次 resume」走同一段
          代码，因此这里只**追加**本轮问答到 ``interaction_history``（末条
          即当前轮）；原始输入由 ``initial_user_input`` 全程保留，不随
          ``user_input`` 被改写。
        """
        payload = state.get("interaction")
        if not isinstance(payload, Mapping):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.CHECKPOINT_FAILURE,
                message="交互现场缺失（checkpoint 与挂起状态不一致）",
            )
        answer = interrupt(dict(payload))
        # `interrupt` 在首次到达时抛出（不返回），因此本段只在 resume 后
        # 执行一次/轮；每轮恰好追加一条，历史与图状态的其他计数一样
        # 随 checkpoint 延续、不重放。
        qa_history = [
            dict(item)
            for item in (state.get("interaction_history") or [])
            if isinstance(item, Mapping)
        ]
        qa_history.append({
            "prompt": str(payload.get("prompt") or ""),
            "answer": _answer_text(answer),
        })
        history = history_from_state(
            state, decode_call=_tool_call_from_dict,
            decode_result=_tool_result_from_dict,
        )
        history.append(interaction_entry(
            content=str(state.get("pending_interaction_content") or ""),
            prompt=str(payload.get("prompt") or ""),
            answer=_answer_text(answer),
        ))
        return {
            "user_input": _answer_text(answer),
            "interaction_history": qa_history,
            "model_history": _jsonable(history),
            "interaction": None,
            "deadline": _extend_deadline_over_pause(state),
            "suspended_at": None,
            # 分段预算（2026-10-18）：用户回答 = 新段授权，段基线取当前
            # 累计值——后续 model_step 的 80%/100% 分级按「段内增量」判。
            "segment_token_base": int(state.get("total_tokens", 0)),
            "route": "again",
        }

    builder = StateGraph(LoopGraphState)
    builder.add_node("context_step", recorded_stage("context_step", context_step))
    builder.add_node("model_step", recorded_stage("model_step", model_step))
    builder.add_node("ask_user", ask_user)
    builder.add_node("tool_step", recorded_stage("tool_step", tool_step))
    builder.add_edge(START, "context_step")
    builder.add_edge("context_step", "model_step")
    builder.add_conditional_edges(
        "model_step",
        _route_after_model,
        {
            "ask": "ask_user",
            "tools": "tool_step",
            "end": END,
            "again": "context_step",
        },
    )
    builder.add_edge("ask_user", "context_step")
    builder.add_edge("tool_step", "context_step")
    return builder.compile(checkpointer=checkpointer)


def initial_state(
    *, user_input: str, deadline_seconds: int,
    max_tool_rounds: int = 15, max_model_steps: int = 16,
) -> LoopGraphState:
    """首次执行（非 resume）的初始状态。"""
    return {
        "user_input": user_input,
        "initial_user_input": user_input,
        "pending_tool_results": [],
        "prior_tool_calls": [],
        "pending_calls": [],
        "tool_failure_streaks": {},
        "tool_failure_nudged": [],
        "tool_call_signatures": {},
        "tool_signature_record_ids": {},
        "no_progress_rounds": 0,
        "no_progress_nudged": [],
        "planning_active": False,
        "planning_has_revision": False,
        "turn_claim_baseline": {},
        "turn_claim_active": False,
        "turn_claim_receipts": {},
        "task_policy_key": "",
        "task_completion_nudged": False,
        "task_finalizing": False,
        "content_parts": [],
        "model_steps": 0,
        "model_step_limit": max_model_steps,
        "tool_rounds": 0,
        "tool_round_limit": max_tool_rounds,
        "total_tokens": 0,
        "conversation_context_checkpoint": {},
        "deadline": (
            utc_now() + timedelta(seconds=deadline_seconds)
        ).isoformat(),
        "route": "",
        "interaction": None,
        "suspended_at": None,
        "interaction_count": 0,
        "interaction_history": [],
        "model_history": [],
    }


def resume_command(answer: str) -> Command:
    """resume 输入（LangGraph ``Command``）。"""
    return Command(resume=answer)
