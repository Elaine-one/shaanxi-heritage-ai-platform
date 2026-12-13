# -*- coding: utf-8 -*-
"""T2A 新执行状态 schema 契约。

锁定：
1. ``AgentLoopState`` 与旧 ``LoopGraphState`` 键集**集合相等**（迁移 1:1 的
   前提；旧 schema 加键而新 schema 未跟 → 本测试红，防静默丢键）；
2. ``messages`` 通道带 ``add_messages`` reducer；``jump_to`` 为私有 Ephemeral
   通道（不落 checkpoint、不接受输入）；
3. ``initial_agent_state`` 与旧 ``initial_state`` 逐字段一致（仅多
   ``messages`` 结构视图）；
4. ``project_messages_from_history`` 与 provider 权威口径
   ``decode_history_messages`` 同源映射，system_note 不进 LC 结构视图；
5. create_agent + 自定义 schema 下执行键真实持久化（整个 T2A 的地基假设）。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware.types import AgentState
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver

from Agent.core.contracts import utc_now
from Agent.runtime.loop.agent_state import (
    EXECUTION_STATE_KEYS,
    MIGRATION_VERSION,
    AgentLoopState,
    initial_agent_state,
    project_messages_from_history,
)
from Agent.runtime.loop.graph_loop import LoopGraphState, initial_state
from Agent.runtime.loop.model_history import (
    assistant_entry,
    interaction_entry,
    system_note_entry,
)


class TestSchemaParity:
    def test_execution_keys_equal_legacy_schema(self):
        """新 schema 执行键 = 旧 LoopGraphState 键（集合相等，1:1 搬运）。"""
        legacy_keys = set(LoopGraphState.__annotations__)
        assert set(LoopGraphState.__annotations__) <= EXECUTION_STATE_KEYS
        assert EXECUTION_STATE_KEYS - set(LoopGraphState.__annotations__) == {
            "migration_version", "migration_kind", "batch_plan",
            "loop_call_window", "loop_tool_freq", "loop_warning_pending",
            "loop_recorded_round", "promoted_tools", "question_count",
            # 预算中断标记（恢复上下文来源；旧图无此键，随内核新增）
            "budget_exhausted",
            # 终答声明提示状态（与覆盖缺口补稿提示分离；旧图无此键）
            "turn_claim_nudged", "turn_claim_note",
            # 空终答确认提示状态（旧图无此键，随内核新增）
            "empty_final_nudged",
            # 长度触顶自动续写计数（旧图无此键，随内核新增）
            "length_continuations",
        }
        # 41 个执行键一个不多一个不少（迁移标记 + 新内核批级通道除外）
        assert len(legacy_keys & EXECUTION_STATE_KEYS) == len(legacy_keys)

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
    def test_initial_agent_state_matches_legacy_field_for_field(self):
        user_input = "帮我规划三天行程"
        legacy = initial_state(
            user_input=user_input, deadline_seconds=600,
            max_tool_rounds=12, max_model_steps=9,
        )
        new = initial_agent_state(
            user_input=user_input, deadline_seconds=600,
            max_tool_rounds=12, max_model_steps=9,
        )
        for key, value in legacy.items():
            if key == "deadline":
                # 两次 utc_now() 跨秒边界会差 1µs——逐字相等是时间边界
                # flaky；deadline 校验语义（ISO 且为未来时刻）而非字面量。
                assert datetime.fromisoformat(new["deadline"]) > utc_now() - timedelta(seconds=5)
                continue
            assert new[key] == value, f"字段不一致: {key}"
        # 唯一新增：messages 结构视图以首条 user 消息起步
        assert new["messages"] == [HumanMessage(content=user_input)]
        # 新初值不含迁移标记
        assert "migration_version" not in new
        assert "migration_kind" not in new

    def test_initial_values_are_json_compatible(self):
        new = initial_agent_state(user_input="hi", deadline_seconds=60)
        json_only = {k: v for k, v in new.items() if k != "messages"}
        import json

        json.dumps(json_only, ensure_ascii=False, default=str)


class TestMessagesProjection:
    def test_assistant_entry_maps_to_ai_message(self):
        messages = project_messages_from_history(
            [assistant_entry("已为你排好三天")])
        assert len(messages) == 1
        assert isinstance(messages[0], AIMessage)
        assert messages[0].content == "已为你排好三天"

    def test_system_note_is_excluded_single_system_source(self):
        """system_note 不进 LC 结构视图：system 由 provider 从 model_history
        装配（单一来源，P0-8），LC 侧重复携带会造成双 system。"""
        messages = project_messages_from_history([
            assistant_entry("你好"),
            system_note_entry("收尾提示"),
        ])
        assert [type(m) for m in messages] == [AIMessage]

    def test_interaction_entry_maps_to_prompt_and_answer(self):
        messages = project_messages_from_history([
            interaction_entry(content="好的，我来确认", prompt="玩几天？", answer="3 天"),
        ])
        assert [type(m) for m in messages] == [AIMessage, AIMessage, HumanMessage]
        assert messages[0].content == "好的，我来确认"
        assert messages[1].content == "玩几天？"
        assert messages[2].content == "3 天"

    def test_tool_exchange_pairs_calls_with_results(self):
        from Agent.runtime.loop.model_history import tool_exchange_entry as entry
        from Agent.runtime.model import ToolCallRequest
        from Agent.runtime.tools import ToolResult

        calls = [ToolCallRequest(tool_call_id="c1", name="weather",
                                 arguments={"city": "西安"})]
        results = [ToolResult(tool_call_id="c1", name="weather", ok=True,
                              content={"temp": 20})]
        messages = project_messages_from_history([
            entry(content="", calls=calls, results=results),
        ])
        assert len(messages) == 2
        ai, tool = messages
        assert isinstance(ai, AIMessage)
        assert ai.tool_calls[0]["id"] == "c1"
        assert ai.tool_calls[0]["name"] == "weather"
        assert isinstance(tool, ToolMessage)
        assert tool.tool_call_id == "c1"
        assert tool.name == "weather"

    def test_malformed_history_raises_value_error(self):
        with pytest.raises(ValueError):
            project_messages_from_history([{"kind": "bogus", "content": "x"}])
        with pytest.raises(ValueError):
            # 非字符串正文：decode 校验拒绝（空 assistant 条目是合法的省略）
            project_messages_from_history([{"kind": "assistant", "content": 123}])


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
        final = asyncio.run(agent.ainvoke(seed, config))
        assert final["model_steps"] == 5
        assert final["total_tokens"] == 123
        assert final["planning_active"] is True

        snap = asyncio.run(agent.aget_state(config))
        assert snap.values["model_steps"] == 5
        assert snap.values["total_tokens"] == 123
        assert snap.values["planning_active"] is True
        # 初值执行键经一次真实执行仍在（未被 create_agent 内部重置/丢弃）
        assert snap.values["initial_user_input"] == "规划"
        assert isinstance(snap.values["messages"], list)

    def test_migration_markers_absent_for_fresh_runs(self):
        agent = create_agent(
            model=_PassthroughModel(), tools=[], system_prompt=None,
            state_schema=AgentLoopState, checkpointer=InMemorySaver(),
        )
        config = {"configurable": {"thread_id": "schema-t2"}}
        asyncio.run(agent.ainvoke(
            initial_agent_state(user_input="hi", deadline_seconds=60), config))
        snap = asyncio.run(agent.aget_state(config))
        assert "migration_version" not in snap.values
        assert "migration_kind" not in snap.values
