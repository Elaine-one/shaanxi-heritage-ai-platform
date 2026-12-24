# -*- coding: utf-8 -*-
"""执行图的持久化状态。

messages 用于框架的工具配对和中断恢复，model_history 才是模型输入的依据。
系统提示由供应方适配器统一装配，避免在两个通道中重复。

LangGraph 不保存未声明的键。新增执行状态时需同时维护声明和初值。
只有 messages 使用追加合并，其余通道由顺序执行的中间件完整替换。
消息对象交给检查点序列化器，其余状态保持 JSON 兼容。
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
    #: 本 Run 全部用户原话证据记录（初始消息 + 历次 Ask 答案，按时间序）：
    #: Ask 记录保留 question_id/field/prompt/answer，题干只作上下文；
    #: 多轮 Ask 后才落草稿时证据不丢，且不同问题之间不互相污染。
    user_evidence: list[dict[str, Any]]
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
    planning_gaps_nudged: bool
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
    no_progress_nudged: list[str]
    planning_active: bool
    planning_has_revision: bool
    #: 非任务轮墙钟收尾提示已注入（进入收尾窗口后只提醒一次）。
    deadline_nudged: bool
    #: 本 Run 真实工具回执（只记执行事实，不是模型声明）：last read_working_draft
    #: 的 revision/需求版本；最近一次编辑尝试的成败与保存版本、变更摘要；
    #: 编辑尝试/成功/失败计数。用户可见结果与报告闸门据此核对，不由模型自报。
    working_receipts: dict[str, Any]
    #: 长度触顶自动续写已用次数（上限 2 次；仍触顶则截断终态收尾）。
    length_continuations: int
    #: 本 Run 以预算收尾话术结束（≠业务完成）。由预算耗尽分支写入，门面
    #: 投影到 LoopResult 并随 RecoveryState 落库——下一次「继续」据此判断
    #: 恢复上下文决定是否沿用规划预算，已有行程无法区分继续规划和转问知识。
    budget_exhausted: bool
    terminal_payload: dict[str, Any]
    stage_journal_version: int
    execution_archive_version: int
    execution_scope: dict[str, Any]
    # ── 批量工具执行状态 ──────────────────────
    # after_model（批规划）写入：call_id → 决策
    # {"kind": "reject"|"activation"|"scheduled", ...}；工具节点消费，
    # 下一模型步前的 before_model 结算后清空（在场即「未结算」的守卫）。
    # 委托执行的结构化结果不另设通道：随 ToolMessage.artifact 走 messages
    # 通道（add_messages 语义下无并发写冲突，且随 checkpoint 崩溃安全）。
    batch_plan: dict[str, Any]
    # ── 循环检测（状态入 checkpoint 持久通道——跨 resume 连续） ──
    # 批指纹滑动窗口（最近 20 轮，FIFO）
    loop_call_window: list[str]
    # 工具名 → 全 Run 累计调用次数（频率层）
    loop_tool_freq: dict[str, int]
    # 待注入的循环警告（批规划期写入，wrap_model_call 消费后清空——
    # 延迟注入与 deer-flow 同型：不破坏 tool_call/result 配对）
    loop_warning_pending: str
    # 已记录指纹的轮次（幂等键：崩溃重入同轮不重复计数）
    loop_recorded_round: int
    # 本 Run 累计提问数（多题批次按题数累计；挂起前校验每 Run 上限）。
    question_count: int
    # ── 工具目录晋升 ─────────────────────────────────────────────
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
    planning_has_revision: bool = False,
) -> dict[str, Any]:
    """首次执行（非 resume）的初始状态。

    ``messages`` 以首条 user 消息起步（LC 结构视图）；其余执行键的初值
    由契约测试逐字段锁定（``test_agent_state_schema``）。

    ``planning_active`` / ``planning_has_revision``：组装方按 owner 仓储
    状态预置（已有草稿/工作版本，或恢复未完成的规划段）——只决定预算档与
    状态展示，不表示任何意图分类或交付义务。
    """
    return {
        "messages": [HumanMessage(content=user_input)],
        "user_input": user_input,
        "initial_user_input": user_input,
        "user_evidence": [{"kind": "message", "text": user_input}],
        "pending_tool_results": [],
        "prior_tool_calls": [],
        "pending_calls": [],
        "tool_failure_streaks": {},
        "tool_failure_nudged": [],
        "tool_call_signatures": {},
        "tool_signature_record_ids": {},
        "no_progress_nudged": [],
        "planning_active": bool(planning_active),
        "planning_has_revision": bool(planning_has_revision),
        "deadline_nudged": False,
        "working_receipts": {},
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
      装配，LC 结构视图不重复携带，避免双 system。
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
