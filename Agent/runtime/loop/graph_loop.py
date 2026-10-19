# -*- coding: utf-8 -*-
"""受控执行图：LangGraph ``StateGraph`` 承载正式规格 §5 执行循环（B07-C23）。

形态（与 B03 受控 while 循环逐条对应）：

    START → model_step ─┬─ interaction → ask_user ──→ model_step
                        ├─ tool_calls  → tool_step ──→ model_step
                        ├─ done        → END
                        └─ 其余        → model_step（继续下一模型步）

不变量（全部由既有 runtime 用例 + 本批新增用例固化）：

- **副作用集中在 model_step/tool_step**：模型调用、工具执行、事件投影只
  发生在这两个节点。``interrupt()`` 所在节点在恢复时从节点开头重跑（已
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

from dataclasses import asdict, dataclass, is_dataclass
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

from ..errors import HarnessRuntimeError
from ..events import RuntimeEventProjector
from ..model import ModelRequest, RuntimeModel, ToolCallRequest
from ..source_projection import (
    RAG_SEARCH_TOOL_NAME,
    emit_sources_event_from_tool_content,
)

#: B3 输入雪球治理（2026-10-18）：模型历史超过该字符量即压缩老工具轮
#: （最近 4 轮完整保留）。字符量是 token 的粗代理，仅作触发阈值——
#: 真机失败 run 的每步增量 8K→40K 雪球，历史重读占大头。
_HISTORY_COMPACT_CHARS = 72000
_HISTORY_KEEP_RECENT_TOOL_EXCHANGES = 4

from .model_history import (
    assistant_entry,
    compact_history_entries,
    history_chars,
    history_from_state,
    system_note_entry,
    interaction_entry,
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


class LoopGraphState(TypedDict, total=False):
    """图状态（checkpoint 持久化对象；仅 JSON 兼容值）。

    LangGraph 静默丢弃未声明键——新增字段必须同时加在这里。
    """

    user_input: str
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
    planning_mode: bool
    pending_tool_content: str
    pending_interaction_content: str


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
    )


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


def build_loop_graph(
    *, checkpointer: BaseCheckpointSaver
) -> Any:
    """编译受控执行图（节点逻辑即 B03 循环体的逐条搬家）。"""

    async def model_step(state: LoopGraphState, config: RunnableConfig) -> dict:
        rt = _runtime(config)
        run_id, thread_id = _ids(config)
        _check_cancelled(rt, run_id, thread_id)
        deadline = _deadline(state)
        model_steps = int(state.get("model_steps", 0))
        tool_rounds = int(state.get("tool_rounds", 0))
        model_step_limit = int(state.get("model_step_limit", rt.limits.max_model_steps))
        tool_round_limit = int(state.get("tool_round_limit", rt.limits.max_tool_rounds))
        total_tokens = int(state.get("total_tokens", 0))
        _check_limits(
            rt, run_id=run_id, model_steps=model_steps,
            model_step_limit=model_step_limit,
            deadline=deadline, total_tokens=total_tokens,
        )
        content_parts = list(state.get("content_parts") or [])

        def emit_stream_delta(text: str) -> None:
            rt.projector.emit(
                run_id=run_id, thread_id=thread_id,
                type=EventType.CONTENT_DELTA, payload={"text": text},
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
        token_budget = rt.limits.model_token_budget
        if state.get("planning_mode"):
            token_budget = int(
                rt.limits.planning_token_budget or token_budget)
        if segment_used > token_budget:
            note = ("（系统：本轮处理额度已用完，处理到此为止；你最后一条"
                    "输入未生效。已记录的条件不会丢——回复「继续」即可接着"
                    "处理。）")
            emit_stream_delta(note)
            content_parts.append(note)
            rt.projector.emit(
                run_id=run_id, thread_id=thread_id, type=EventType.DONE,
            )
            return {"route": "end", "content_parts": content_parts}
        budget_nudge = None
        if segment_used > int(token_budget * 0.8):
            budget_nudge = system_note_entry(
                "处理预算将尽：不要再发起新的工具调用或扩展内容；用最短的"
                "话收尾——确认已记录的条件，并告知用户可直接继续对话。")
        # 工具失败止损：同一工具连续失败 3 次 → 每工具每 Run 注入一次提示。
        # 不硬禁工具本身（路线查询按行程段数本就要多次调用），只要求换方式，
        # 打断「并行失败 → 立即重试 → 继续限流」的螺旋。
        failure_streaks = dict(state.get("tool_failure_streaks") or {})
        failure_nudged = set(state.get("tool_failure_nudged") or [])
        failure_notes: list[dict[str, Any]] = []
        for tool_name, streak in failure_streaks.items():
            count = int(streak)
            if count < _TOOL_FAILURE_NUDGE_THRESHOLD or tool_name in failure_nudged:
                continue
            failure_notes.append(system_note_entry(
                f"工具 {tool_name} 已连续失败 {count} 次，可能是服务限流或暂时不可用。"
                "不要继续并行或立即重试它：改用其他工具、换一种查法，或基于已有"
                "信息继续；如果它决定结论，如实告诉用户该项暂时查不到。"))
            failure_nudged.add(tool_name)
        request_notes = ([budget_nudge] if budget_nudge else []) + failure_notes

        request = ModelRequest(
            thread_id=thread_id,
            run_id=run_id,
            actor_user_id=rt.actor_user_id,
            context=rt.context,
            user_input=str(state.get("user_input", "")),
            # B07-C26 修订：原始输入需单独保留——``user_input`` 在 ask_user
            # 节点已被答案改写。旧 checkpoint 无此键时回退到 user_input
            # （仅影响开发期遗留现场，不改变新 Run 行为）。
            initial_user_input=str(
                state.get("initial_user_input") or state.get("user_input") or ""
            ),
            # B07-C26：问答历史随 checkpoint 延续，透传给 provider 还原
            # 真实对话形态（此前答案不再被覆盖丢失）。
            interaction_history=tuple(
                (str(item.get("prompt") or ""), str(item.get("answer") or ""))
                for item in (state.get("interaction_history") or [])
                if isinstance(item, Mapping)
            ),
            model_history=(
                tuple(list(state.get("model_history") or []) + request_notes)
                if "model_history" in state else None
            ),
            pending_tool_results=[
                _tool_result_from_dict(d)
                for d in (state.get("pending_tool_results") or [])
            ],
            prior_tool_calls=tuple(
                _tool_call_from_dict(d)
                for d in (state.get("prior_tool_calls") or [])
            ),
            remaining_wall_clock_seconds=max(
                0.0, (deadline - utc_now()).total_seconds()
            ),
            allowed_tools=rt.allowed_tools,
            stream_sink=emit_stream_delta,
            thinking_sink=(
                emit_thinking_delta if rt.expose_thinking else None
            ),
        )
        response = await rt.model.step(request)
        model_steps += 1
        total_tokens += response.token_usage
        # await 边界 a：model.step 返回后立即重新检查取消。
        # 取消优先级：一旦 cancel_run 已置取消标记，任何后续完成态投影
        # （含 done=True / interaction）都不得把 Run 落为已完成。
        _check_cancelled(rt, run_id, thread_id)

        base: dict[str, Any] = {
            "model_steps": model_steps,
            "total_tokens": total_tokens,
            "content_parts": content_parts,
            "tool_failure_nudged": sorted(failure_nudged),
        }

        # 一次响应的 assistant 文本可能和 tool_calls / interaction 同时存在；
        # 先保存并投影文本，避免分支提前返回而丢失这部分内容。
        if response.content:
            if not getattr(response, "streamed", False):
                rt.projector.emit(
                    run_id=run_id, thread_id=thread_id,
                    type=EventType.CONTENT_DELTA,
                    payload={"text": response.content},
                )
            content_parts.append(response.content)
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
            tool_round_limit = int(state.get("tool_round_limit", rt.limits.max_tool_rounds))
            if tool_rounds >= tool_round_limit:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.RUN_LIMIT_EXCEEDED,
                    message=f"达到最大工具轮数上限 {tool_round_limit}",
                    run_id=run_id,
                )
            _check_cancelled(rt, run_id, thread_id)
            base["pending_tool_content"] = response.content
            base["pending_calls"] = [
                _tool_call_to_dict(call) for call in response.tool_calls
            ]
            base["route"] = "tools"
            return base

        if response.content and not response.done:
            history = history_from_state(
                state, decode_call=_tool_call_from_dict,
                decode_result=_tool_result_from_dict,
            )
            history.append(assistant_entry(response.content))
            base["model_history"] = _jsonable(history)

        if response.done:
            # await 边界 c：进入完成态投影前再次检查取消。
            _check_cancelled(rt, run_id, thread_id)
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
            rt.projector.emit(
                run_id=run_id, thread_id=thread_id, type=EventType.DONE,
            )
            base["route"] = "end"
            return base

        base["route"] = "again"
        return base

    async def tool_step(state: LoopGraphState, config: RunnableConfig) -> dict:
        rt = _runtime(config)
        run_id, thread_id = _ids(config)
        _check_cancelled(rt, run_id, thread_id)
        calls = [
            _tool_call_from_dict(d) for d in (state.get("pending_calls") or [])
        ]
        for call in calls:
            rt.projector.emit(
                run_id=run_id, thread_id=thread_id,
                type=EventType.TOOL_CALL,
                payload={"tool_call_id": call.tool_call_id, "name": call.name},
                correlation_id=call.tool_call_id,
            )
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
        # Work-draft edits use revision CAS. Executing multiple edits from one
        # model response in parallel would make their expected revisions race;
        # ask the model to combine them into one add_many call instead.
        parallel_draft_edits = [
            call for call in scheduled if call.name == "edit_working_draft"
        ]
        if len(parallel_draft_edits) > 1:
            rejected.extend(ToolResult(
                tool_call_id=call.tool_call_id, name=call.name, ok=False,
                error_message="同一工作稿不能并行修改：新增活动请合并为 add_many；更新、移动或删除请逐次调用，并使用上次返回的最新版本。",
                error_code=ErrorCode.PLAN_REVISION_CONFLICT, retryable=True,
            ) for call in parallel_draft_edits)
            duplicate_ids = {call.tool_call_id for call in parallel_draft_edits}
            scheduled = [call for call in scheduled if call.tool_call_id not in duplicate_ids]
        if scheduled:
            exec_results = await rt.executor.execute_parallel(
                scheduled,
                retry_limit=rt.limits.tool_retry_limit,
                retry_backoff_seconds=(
                    float(rt.limits.tool_retry_backoff_seconds)
                ),
                actor_user_id=rt.actor_user_id,
                thread_id=thread_id,
                execution_context=rt.execution_context,
                run_id=run_id,
                is_cancelled=rt.is_cancelled,
            )
        else:
            exec_results = []
        by_id = {r.tool_call_id: r for r in exec_results}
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
        for result in results:
            result_payload = {
                "tool_call_id": result.tool_call_id,
                "name": result.name,
                "ok": result.ok,
            }
            if not result.ok:
                if result.error_code is not None:
                    result_payload["error_code"] = result.error_code.value
                result_payload["retryable"] = bool(result.retryable)
            rt.projector.emit(
                run_id=run_id, thread_id=thread_id,
                type=EventType.TOOL_RESULT,
                payload=result_payload,
                correlation_id=result.tool_call_id,
            )
        # B07-C17/P4 补账：检索工具命中的证据投影为 sources——模型自主查到的
        # 来源用户此前看不到（此前由装配期检索"代打"，其 query 与对话常不相关，
        # 且已被 Profile 策略门控收闸）。内容形态非法时静默跳过，不阻断工具轮。
        for result in results:
            if result.ok and result.name == RAG_SEARCH_TOOL_NAME:
                emit_sources_event_from_tool_content(
                    rt.projector, run_id=run_id, thread_id=thread_id,
                    content=result.content,
                )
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
        ))
        # B3 输入雪球治理：超阈值即把老工具轮压缩为可见叙述（最近数轮
        # 完整保留）——压缩随 checkpoint 持久化，此后每步提示的历史部分
        # 有界，token 增量不再随轮数雪球（每步 8K→40K 实测曲线）。
        if history_chars(history) > _HISTORY_COMPACT_CHARS:
            history = compact_history_entries(
                history,
                keep_recent_tool_exchanges=_HISTORY_KEEP_RECENT_TOOL_EXCHANGES,
            )
        # Only an actual permitted planning/report tool call raises this Run's
        # ceiling. Existing drafts or unrelated weather tools do not classify
        # the Run as planning work. 名称与 tools/ 注册表一致（update_draft 与
        # refresh_working_itinerary 是现有实名；edit_working_draft 保留兼容
        # 旧 checkpoint/旧技能文本）。
        planning_tool_names = {
            "start_planning", "update_draft", "edit_working_draft",
            "refresh_working_itinerary", "prepare_travel_report",
        }
        planning_task = any(call.name in planning_tool_names for call in scheduled)
        planning_mode = bool(state.get("planning_mode")) or planning_task
        tool_round_limit = int(state.get("tool_round_limit", rt.limits.max_tool_rounds))
        model_step_limit = int(state.get("model_step_limit", rt.limits.max_model_steps))
        if planning_task:
            tool_round_limit = max(tool_round_limit, rt.limits.max_planning_tool_rounds)
            model_step_limit = max(model_step_limit, tool_round_limit + 2)
        # 只保留刚完成这一轮的精确调用信封；它与结果通过 tool_call_id
        # 一一关联，兼容旧 ModelRequest 消费者；Provider 新路径只读完整
        # model_history，不会把这些兼容字段再次拼接。
        return {
            "pending_tool_results": [_tool_result_to_dict(r) for r in results],
            "prior_tool_calls": [_tool_call_to_dict(c) for c in calls],
            "model_history": _jsonable(history),
            "pending_calls": [],
            "tool_rounds": int(state.get("tool_rounds", 0)) + 1,
            "tool_failure_streaks": streaks,
            "planning_mode": planning_mode,
            "tool_round_limit": tool_round_limit,
            "model_step_limit": model_step_limit,
        }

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
    builder.add_node("model_step", model_step)
    builder.add_node("ask_user", ask_user)
    builder.add_node("tool_step", tool_step)
    builder.add_edge(START, "model_step")
    builder.add_conditional_edges(
        "model_step",
        _route_after_model,
        {
            "ask": "ask_user",
            "tools": "tool_step",
            "end": END,
            "again": "model_step",
        },
    )
    builder.add_edge("ask_user", "model_step")
    builder.add_edge("tool_step", "model_step")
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
        "planning_mode": False,
        "content_parts": [],
        "model_steps": 0,
        "model_step_limit": max_model_steps,
        "tool_rounds": 0,
        "tool_round_limit": max_tool_rounds,
        "total_tokens": 0,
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
