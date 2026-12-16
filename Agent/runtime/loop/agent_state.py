# -*- coding: utf-8 -*-
"""T2A 执行内核的新状态 schema（``create_agent`` 承载的执行图）。

设计依据：P0 spike 报告 §4 六条件与 §5 状态映射清单。

- **messages 通道**沿用 ``AgentState`` 的 ``add_messages``，是 LC 侧的**结构
  视图**（工具调用/结果配对、interrupt 载荷回填都靠它）；语义历史仍以
  ``model_history`` 为唯一权威——模型输入由中间件从 state 的
  ``model_history`` 装配，create_agent 以 ``system_prompt=None`` 运行
  （单一 system 来源，P0-8）。
- **执行键**全部声明在本 schema（LangGraph 静默丢弃未声明键）；
  契约测试锁定执行键集与初值覆盖，防新增键只写消费方不写声明。
- 其余通道维持 LangGraph 默认 LastValue：执行逻辑在中间件中顺序执行且每
  次返回完整替换值，无需额外 reducer；``messages`` 是唯一
  带 reducer 的通道。

序列化边界：``messages`` 通道持有 LC ``BaseMessage`` 对象，由
checkpointer 的 serde 处理；执行键全部保持 JSON 兼容
（``initial_agent_state`` 不引入非 JSON 值）。
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage

from langchain.agents.middleware.types import AgentState

from Agent.core.contracts import utc_now

# 经包内路径引用语义历史解码（model_history）。
from .model_history import decode_history_messages

__all__ = [
    "AgentLoopState",
    "EXECUTION_STATE_KEYS",
    "initial_agent_state",
    "project_messages_from_history",
]


class AgentLoopState(AgentState, total=False):
    """执行图状态（checkpoint 持久化）。

    LangGraph 会静默丢弃未声明键——新增状态字段必须同时声明在这里，
    且 ``test_agent_state_schema`` 锁定执行键集与初值覆盖。
    """

    # ── LC 结构视图（AgentState 原生） ──────────────────────────────────
    # messages: Annotated[list[AnyMessage], add_messages]（继承自 AgentState）
    # jump_to: EphemeralValue（继承，不落 checkpoint）

    # ── 执行键（checkpoint 持久化；仅 JSON 兼容值） ───────────────────
    user_input: str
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
    suspended_at: str | None
    interaction_count: int
    interaction_history: list[dict[str, Any]]
    model_history: list[dict[str, Any]]
    silent_done_nudged: bool
    segment_token_base: int
    tool_failure_streaks: dict[str, int]
    tool_failure_nudged: list[str]
    task_policy_key: str
    task_token_budget: int
    task_output_tokens: int
    task_completion_nudged: bool
    task_finalizing: bool
    pending_tool_content: str
    pending_tool_continuation: dict[str, Any] | None
    pending_interaction_content: str
    tool_call_signatures: dict[str, int]
    tool_signature_record_ids: dict[str, str]
    no_progress_rounds: int
    no_progress_nudged: list[str]
    planning_active: bool
    planning_delivery_requested: bool
    planning_delivery_nudged: bool
    #: 规划交付段的「先落稿、再补查」提醒已注入（与 _after_model 缺口补稿
    #: 的 planning_delivery_nudged 分离；Ask 恢复后重置一次）。
    planning_delivery_note_sent: bool
    planning_has_revision: bool
    #: 本 Run 最近一次成功保存的工作稿已无覆盖缺口（planning_gap()==None）。
    #: 首次进入该状态后最多再开放 1 轮研究/润色，随后收窄工具面强制交付。
    planning_saved_complete: bool
    #: 进入 planning_saved_complete 之后已完成的工具轮数（0=保存轮本身）。
    planning_post_save_rounds: int
    #: 非任务轮墙钟收尾提示已注入（进入收尾窗口后只提醒一次）。
    deadline_nudged: bool
    # 终答声明协议（本 Run）：baseline 在首个模型/工具步之前由 owner 快照
    # 捕获（有界 identity/version/digest，可带 exists/unverifiable 标记）；
    # receipts 只记录本 Run 成功的读/写回执；active 随规划上下文出现置位，
    # 恢复沿用 checkpoint 值（不被重建时的新快照覆盖）。
    turn_claim_baseline: dict[str, Any]
    turn_claim_active: bool
    turn_claim_receipts: dict[str, Any]
    #: 终答声明缺失/无效后的专用一次性提示已用（与覆盖缺口补稿的
    #: ``planning_delivery_nudged`` 分离：两者共享标记会让模型从未被要求
    #: 声明就被判“无法核对”）。
    turn_claim_nudged: bool
    #: 下一模型步前消费的声明协议纠正注（例如上一轮声明与普通工具同轮
    #: 被忽略）；空串=无待注入内容。
    turn_claim_note: str
    #: 本轮有成功保存但终答正文为空时，已提示模型补一句面向用户的确认
    #:（只用一次；再次为空由回执保存表述兜底，不循环提示）。
    empty_final_nudged: bool
    #: 长度触顶自动续写已用次数（上限 2 次；仍触顶则截断终态收尾）。
    length_continuations: int
    #: 本 Run 以预算收尾话术结束（≠业务完成）。由预算耗尽分支写入，门面
    #: 投影到 LoopResult 并随 RecoveryState 落库——下一次「继续」据此判断
    #: 是否恢复规划段预算（真机 2026-11-07：仓储状态无法区分继续规划与
    #: 转问知识，恢复上下文可以）。
    budget_exhausted: bool
    terminal_payload: dict[str, Any]
    stage_journal_version: int
    execution_archive_version: int
    execution_scope: dict[str, Any]
    # ── 新内核批级通道（旧图无对应；T2A 内核专用） ──────────────────────
    # after_model（批规划）写入：call_id → 决策
    # {"kind": "reject"|"activation"|"scheduled", ...}；工具节点消费，
    # 下一模型步前的 before_model 结算后清空（在场即「未结算」的守卫）。
    # 委托执行的结构化结果不另设通道：随 ToolMessage.artifact 走 messages
    # 通道（add_messages 语义下无并发写冲突，且随 checkpoint 崩溃安全）。
    batch_plan: dict[str, Any]
    # ── 循环检测（T2-1；状态入 checkpoint 持久通道——跨 resume 连续） ──
    # 批指纹滑动窗口（最近 20 轮，FIFO）
    loop_call_window: list[str]
    # 工具名 → 全 Run 累计调用次数（频率层）
    loop_tool_freq: dict[str, int]
    # 待注入的循环警告（批规划期写入，wrap_model_call 消费后清空——
    # 延迟注入与 deer-flow 同型：不破坏 tool_call/result 配对）
    loop_warning_pending: str
    # 已记录指纹的轮次（幂等键：崩溃重入同轮不重复计数）
    loop_recorded_round: int
    # T3：本 Run 累计提问数（多题批次按题数累计；挂起前校验每 Run 上限）。
    question_count: int
    # ── 工具目录晋升（T2-5） ─────────────────────────────────────────────
    # {"catalog_hash": str, "tools": [name, ...]}：已确认可用的延迟披露工具；
    # 目录变化（catalog_hash 不符）时旧晋升整体作废（下一次并入时重置）。
    # 未晋升的延迟工具调用 → VALIDATION_ERROR（先经 search_tools 确认可用）。
    promoted_tools: dict[str, Any]


_AGENT_STATE_OWN_KEYS = frozenset({
    "messages", "jump_to", "structured_response",
})

#: 全部执行键（由注解派生，与回执校验共用同一清单，不手工复制）。
EXECUTION_STATE_KEYS: frozenset[str] = (
    frozenset(AgentLoopState.__annotations__) - _AGENT_STATE_OWN_KEYS
)


def initial_agent_state(
    *, user_input: str, deadline_seconds: int,
    max_tool_rounds: int = 15, max_model_steps: int = 16,
    planning_active: bool = False,
    planning_claim_baseline: dict[str, Any] | None = None,
    planning_claim_active: bool = False,
) -> dict[str, Any]:
    """首次执行（非 resume）的初始状态。

    ``messages`` 以首条 user 消息起步（LC 结构视图）；其余执行键的初值
    由契约测试逐字段锁定（``test_agent_state_schema``）。

    ``planning_active``：组装方按仓储状态预置（需求草稿已建、工作稿未落）
    ——规划前的必要研究直接用规划段预算，不靠模型先调规划工具。
    """
    return {
        "messages": [HumanMessage(content=user_input)],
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
        "planning_active": bool(planning_active),
        **({"planning_delivery_requested": True} if planning_active else {}),
        "planning_has_revision": False,
        "planning_saved_complete": False,
        "planning_post_save_rounds": 0,
        "planning_delivery_note_sent": False,
        "deadline_nudged": False,
        "turn_claim_baseline": dict(planning_claim_baseline or {}),
        "turn_claim_active": bool(planning_claim_active),
        "turn_claim_receipts": {},
        "turn_claim_nudged": False,
        "turn_claim_note": "",
        "empty_final_nudged": False,
        "length_continuations": 0,
        "budget_exhausted": False,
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
        "loop_call_window": [],
        "loop_tool_freq": {},
        "loop_warning_pending": "",
        "loop_recorded_round": -1,
        "question_count": 0,
        "promoted_tools": {"catalog_hash": "", "tools": []},
        "interaction": None,
        "suspended_at": None,
        "interaction_count": 0,
        "interaction_history": [],
        "model_history": [],
    }


def project_messages_from_history(
    model_history: list[dict[str, Any]],
) -> list[AnyMessage]:
    """把语义历史（``model_history``）投影为 LC 结构视图。

    映射与 provider 权威口径 ``decode_history_messages`` 同源（先经它校验
    与映射，再转 LC 消息类型），保证结构视图不与语义历史漂移：

    - ``assistant`` → ``AIMessage``；
    - ``interaction`` → ``AIMessage``（正文）+ ``AIMessage``（提问）+
      ``HumanMessage``（回答）；
    - ``tool_exchange`` → ``AIMessage``（tool_calls）+ 每调用一条
      ``ToolMessage``（严格按 tool_call_id 配对）；
    - ``system_note`` → **跳过**：system 由 provider 从 ``model_history``
      装配（单一来源，P0-8），LC 结构视图不重复携带，避免双 system。
    """
    messages: list[AnyMessage] = []
    for envelope in decode_history_messages(model_history):
        role = envelope.get("role")
        if role == "assistant":
            tool_calls = [
                {
                    "name": call["name"],
                    "args": dict(call.get("arguments") or {}),
                    "id": call["tool_call_id"],
                }
                for call in (envelope.get("tool_calls") or [])
            ]
            messages.append(AIMessage(
                content=envelope.get("content") or "",
                tool_calls=tool_calls,
            ))
        elif role == "user":
            messages.append(HumanMessage(content=str(envelope.get("content") or "")))
        elif role == "tool":
            messages.append(ToolMessage(
                content=str(envelope.get("content") or ""),
                tool_call_id=str(envelope.get("tool_call_id") or ""),
                name=str(envelope.get("tool_name") or ""),
            ))
        elif role == "system":
            continue
        else:  # decode_history_messages 只产出上述四类 role
            raise ValueError(f"未知历史消息 role: {role!r}")
    return messages
