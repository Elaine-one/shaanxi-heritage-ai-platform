# -*- coding: utf-8 -*-
"""执行状态 schema 契约。

锁定：
1. ``EXECUTION_STATE_KEYS`` 由 ``AgentLoopState`` 注解派生（防手写清单漂移），
   且 ``initial_agent_state`` 的初值逐字段锁定（字面量对照，删键/改值即红）；
2. ``messages`` 通道带 ``add_messages`` reducer；``jump_to`` 为私有 Ephemeral
   通道（不落 checkpoint、不接受输入）；
3. ``initial_agent_state`` 初值齐备（含 messages 结构视图以首条 user 消息起步）；
4. create_agent + 自定义 schema 下执行键真实持久化。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from langchain.agents import create_agent
from langchain.agents.middleware.types import AgentState
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver

from Agent.core.contracts import utc_now
from Agent.runtime.loop.agent_state import (
    EXECUTION_STATE_KEYS,
    AgentLoopState,
    initial_agent_state,
)


class TestSchemaParity:
    def test_execution_keys_derived_from_annotations(self):
        """执行键集 = AgentLoopState 注解减框架自有键（派生单一来源）。"""
        from Agent.runtime.loop.agent_state import _AGENT_STATE_OWN_KEYS

        assert EXECUTION_STATE_KEYS == (
            frozenset(AgentLoopState.__annotations__) - _AGENT_STATE_OWN_KEYS)
        # 内核自有通道键必须在执行集内（防注解增减漂移）
        for key in ("batch_plan", "budget_exhausted", "working_receipts",
                    "length_continuations", "deadline_nudged",
                    "planning_active", "planning_has_revision"):
            assert key in EXECUTION_STATE_KEYS

    def test_messages_channel_inherits_add_messages(self):
        """messages 注解与 AgentState 全等：reducer 语义（add_messages）
        随父类注解原样继承，不是 LastValue。"""
        new_annotation = AgentLoopState.__annotations__["messages"]
        old_annotation = AgentState.__annotations__["messages"]
        assert new_annotation == old_annotation
        assert "add_messages" in str(new_annotation)

    def test_jump_to_is_ephemeral_private(self):
        """jump_to 是 EphemeralValue：不落 checkpoint（路由意图只在当步）。"""
        annotation = AgentLoopState.__annotations__["jump_to"]
        assert "EphemeralValue" in str(annotation)
        assert "PrivateStateAttr" in str(annotation)


class TestInitialStateParity:
    def test_initial_agent_state_matches_locked_literal(self):
        """初值逐字段锁定：删任一执行键、改任一默认值即红。

        ``deadline`` 为运行时派生值（单独断言在未来），``messages`` 是
        唯一视图键；其余键与值以字面量全等锁定——防"初值只写消费方不写
        声明"一类漂移（执行键集本身由注解派生，见
        ``test_execution_keys_derived_from_annotations``）。
        """
        user_input = "帮我规划三天行程"
        new = initial_agent_state(
            user_input=user_input, deadline_seconds=600,
            max_tool_rounds=12, max_model_steps=9,
            evidence_at="2026-12-19T15:59:00+00:00",
        )
        assert set(new) - EXECUTION_STATE_KEYS == {"messages"}
        assert new["messages"] == [HumanMessage(content=user_input)]
        assert datetime.fromisoformat(new["deadline"]) > utc_now() - timedelta(seconds=5)
        actual = {k: v for k, v in new.items() if k not in ("messages", "deadline")}
        assert actual == {
            "budget_exhausted": False,
            "content_parts": [],
            "conversation_context_checkpoint": {},
            "deadline_nudged": False,
            "initial_user_input": user_input,
            "interaction": None,
            "interaction_count": 0,
            "interaction_history": [],
            "length_continuations": 0,
            "loop_call_window": [],
            "loop_recorded_round": -1,
            "loop_tool_freq": {},
            "loop_warning_pending": "",
            "model_history": [],
            "model_step_limit": 9,
            "model_steps": 0,
            "no_progress_nudged": [],
            "pending_calls": [],
            "pending_tool_results": [],
            "planning_active": False,
            "planning_has_revision": False,
            "prior_tool_calls": [],
            "promoted_tools": {"catalog_hash": "", "tools": []},
            "question_count": 0,
            "suspended_at": None,
            "task_completion_nudged": False,
            "task_finalizing": False,
            "task_policy_key": "",
            "tool_call_signatures": {},
            "tool_failure_nudged": [],
            "tool_failure_streaks": {},
            "tool_round_limit": 12,
            "tool_rounds": 0,
            "tool_signature_record_ids": {},
            "total_tokens": 0,
            "user_input": user_input,
            "user_evidence": [{"kind": "message", "text": user_input,
                               "answered_at": "2026-12-19T15:59:00+00:00"}],
            "working_receipts": {},
        }

    def test_initial_values_are_json_compatible(self):
        new = initial_agent_state(user_input="hi", deadline_seconds=60)
        json_only = {k: v for k, v in new.items() if k != "messages"}
        import json

        json.dumps(json_only, ensure_ascii=False, default=str)

    def test_initial_state_seeds_existing_revision_from_owner_baseline(self):
        """已有工作版本是 owner 持久状态：从 run 前基线预置，而非固定 False。"""
        plain = initial_agent_state(user_input="继续", deadline_seconds=60)
        assert plain["planning_has_revision"] is False
        seeded = initial_agent_state(
            user_input="继续", deadline_seconds=60,
            planning_has_revision=True,
        )
        assert seeded["planning_has_revision"] is True
        empty = initial_agent_state(
            user_input="继续", deadline_seconds=60,
            planning_has_revision=False,
        )
        assert empty["planning_has_revision"] is False

    def test_progress_notes_only_report_research_facts(self):
        from Agent.runtime.loop.support import _progress_notes
        base = {
            "planning_active": True,
            "no_progress_nudged": [], "tool_call_signatures": {},
            "tool_signature_record_ids": {},
        }
        # 不再注入"先落稿/整理资料"等流程指令：纯状态无提示
        notes, nudged = _progress_notes({**base, "planning_has_revision": False}, None)
        assert notes == [] and nudged == []
        notes, nudged = _progress_notes({**base, "planning_has_revision": True}, None)
        assert notes == [] and nudged == []
        # 相同参数重复调用仍给出事实性提示与可回读记录
        sig = "lookup_travel_weather(city=西安)#x"
        notes, nudged = _progress_notes({
            **base,
            "tool_call_signatures": {sig: 3},
            "tool_signature_record_ids": {sig: "rec-1"},
        }, None)
        assert len(notes) == 1
        content = str(notes[0].get("content") or "")
        assert "相同参数调用" in content and "rec-1" in content
        assert "工作稿" not in content
        assert f"repeat:{sig}" in nudged


class _PassthroughModel(BaseChatModel):
    """最小模型替身：create_agent 只需要它能产出一条 AIMessage。"""

    @property
    def _llm_type(self) -> str:
        return "passthrough"

    def bind_tools(self, tools, **kwargs):
        return self.bind(tools=tools, **kwargs)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        raise NotImplementedError

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(
            message=AIMessage(content="ok"))])


class TestCreateAgentCarriesCustomChannels:
    def test_execution_keys_persist_through_create_agent(self):
        """地基假设：create_agent(state_schema=AgentLoopState) 下执行键被
        图真实承载并随 checkpointer 持久化（而不是被静默丢弃）。"""
        agent = create_agent(
            model=_PassthroughModel(), tools=[], system_prompt=None,
            state_schema=AgentLoopState, checkpointer=InMemorySaver(),
        )
        config = {"configurable": {"thread_id": "schema-t1"}}
        seed = initial_agent_state(user_input="规划", deadline_seconds=60)
        seed["model_steps"] = 5
        seed["total_tokens"] = 123
        seed["planning_active"] = True
        seed["deadline_nudged"] = True
        seed["working_receipts"] = {"write_status": "ok"}
        final = asyncio.run(agent.ainvoke(seed, config))
        assert final["model_steps"] == 5
        assert final["total_tokens"] == 123
        assert final["planning_active"] is True
        assert final["deadline_nudged"] is True
        assert final["working_receipts"] == {"write_status": "ok"}

        snap = asyncio.run(agent.aget_state(config))
        assert snap.values["model_steps"] == 5
        assert snap.values["total_tokens"] == 123
        assert snap.values["planning_active"] is True
        # 初值执行键经一次真实执行仍在（未被 create_agent 内部重置/丢弃）
        assert snap.values["initial_user_input"] == "规划"
        assert isinstance(snap.values["messages"], list)
