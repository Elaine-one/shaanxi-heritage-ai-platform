# -*- coding: utf-8 -*-
"""工具恢复安全（recovery_safe）声明契约。

崩溃后结果未知（回执未落账）的调用，只有描述符显式声明
``recovery_safe=True`` 才允许安全重试。本契约锁定：

1. 无副作用、幂等、无 mutation_scope 的读取类工具必须在**各自描述符
   定义处**显式声明 ``recovery_safe=True``（不做运行时集中改写或按名
   通配）；
2. 写工具、任务激活、报告保存等有副作用的工具保持 ``False``；
3. ``ToolDescriptor`` 既有校验不被放宽（recovery_safe 仍要求幂等且无
   mutation_scope）。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from Agent.core.contracts import ToolDescriptor
from Agent.tools.agent_tools import (
    build_ask_user_descriptor,
    build_favorites_descriptor,
    build_start_planning_descriptor,
    build_update_draft_descriptor,
)
from Agent.tools.amap_mcp_tools import AMAP_MCP_READ_ALLOWLIST, build_amap_mcp_tools
from Agent.tools.conversation_history import conversation_history_descriptor
from Agent.tools.execution_history import execution_history_descriptor
from Agent.tools.knowledge_tools import graph_descriptor, rag_descriptor
from Agent.tools.report_preparation import (
    report_task_descriptor,
    simplified_report_descriptor,
)
from Agent.tools.research_records import research_descriptor
from Agent.tools.skill_tools import (
    build_load_skill_descriptor,
    build_search_tools_descriptor,
)
from Agent.tools.spill_read import build_read_spill_descriptor
from Agent.tools.travel_read_tools import build_travel_read_tools
from Agent.tools.web_research_tools import WebResearchTools
from Agent.tools.working_draft import (
    edit_working_draft_descriptors,
    read_working_draft_descriptor,
)


class _StubProvider:
    """仅用于装配描述符的占位 provider；不参与执行。"""

    async def resolve_location(self, text, admin_hint=None):
        return None

    async def get_weather_window(self, location, start, end):
        return None

    async def get_route(self, origin, destination, transport_mode="self_driving"):
        return None

    async def get_transit_options(self, origin, destination):
        return None


def _travel_descriptors() -> dict[str, ToolDescriptor]:
    bundle = SimpleNamespace(geocoding=_StubProvider(), weather=_StubProvider(),
                             route=_StubProvider(), transit=_StubProvider())
    return {tool.descriptor.name: tool.descriptor
            for tool in build_travel_read_tools(bundle).tools}


def _amap_descriptors() -> dict[str, ToolDescriptor]:
    specs = [SimpleNamespace(name=name, description="stub 只读查询",
                             input_schema={"type": "object", "properties": {}})
             for name in AMAP_MCP_READ_ALLOWLIST]
    bundle = SimpleNamespace(mcp_read_specs=specs, mcp_client=object())
    return {tool.descriptor.name: tool.descriptor
            for tool in build_amap_mcp_tools(bundle).tools}


def _web_descriptors() -> dict[str, ToolDescriptor]:
    return {tool.descriptor.name: tool.descriptor for tool in WebResearchTools().tools}


def _read_only_descriptors() -> dict[str, ToolDescriptor]:
    descriptors: dict[str, ToolDescriptor] = {
        # 已有声明（本任务前）：
        conversation_history_descriptor().name: conversation_history_descriptor(),
        execution_history_descriptor().name: execution_history_descriptor(),
        research_descriptor().name: research_descriptor(),
        build_read_spill_descriptor().name: build_read_spill_descriptor(),
        read_working_draft_descriptor().name: read_working_draft_descriptor(),
        build_load_skill_descriptor().name: build_load_skill_descriptor(),
        build_search_tools_descriptor().name: build_search_tools_descriptor(),
        build_favorites_descriptor().name: build_favorites_descriptor(),
        graph_descriptor().name: graph_descriptor(),
        rag_descriptor().name: rag_descriptor(),
    }
    descriptors.update(_travel_descriptors())
    descriptors.update(_amap_descriptors())
    descriptors.update(_web_descriptors())
    return descriptors


def _write_descriptors() -> dict[str, ToolDescriptor]:
    descriptors: dict[str, ToolDescriptor] = {
        build_ask_user_descriptor().name: build_ask_user_descriptor(),
        build_update_draft_descriptor().name: build_update_draft_descriptor(),
        build_start_planning_descriptor().name: build_start_planning_descriptor(),
        report_task_descriptor().name: report_task_descriptor(),
        simplified_report_descriptor().name: simplified_report_descriptor(),
    }
    descriptors.update({descriptor.name: descriptor
                        for descriptor in edit_working_draft_descriptors()})
    return descriptors


def test_read_only_tools_declare_recovery_safe_at_descriptor_site():
    descriptors = _read_only_descriptors()
    expected = {
        "read_conversation_history", "read_execution_history",
        "read_thread_research", "read_spill", "read_working_draft",
        "load_skill", "search_tools", "get_favorites",
        "query_heritage_graph", "search_heritage_knowledge",
        "lookup_travel_location", "lookup_travel_weather",
        "lookup_travel_route", "lookup_travel_transit",
        "internet_search", "fetch_webpage",
        "amap_maps_regeocode", "amap_maps_direction_walking",
        "amap_maps_direction_bicycling", "amap_maps_around_search",
        "amap_maps_text_search", "amap_maps_search_detail",
    }
    assert expected <= set(descriptors), sorted(expected - set(descriptors))
    for name, descriptor in descriptors.items():
        assert descriptor.recovery_safe is True, name
        assert descriptor.idempotent is True, name
        assert descriptor.mutation_scope is None, name
        assert descriptor.task_activation is False, name


def test_write_and_activation_tools_stay_not_recovery_safe():
    descriptors = _write_descriptors()
    expected = {
        "ask_user", "update_draft", "start_planning",
        "begin_report_task", "save_travel_report",
        "replace_itinerary_days", "add_activities", "update_activity",
        "remove_activities", "reorder_activities", "move_activity",
    }
    assert expected <= set(descriptors), sorted(expected - set(descriptors))
    for name, descriptor in descriptors.items():
        assert descriptor.recovery_safe is False, name


def test_descriptor_validator_still_enforced():
    """既有校验不放宽：recovery_safe 仍要求幂等且无 mutation_scope。"""
    with pytest.raises(ValidationError):
        ToolDescriptor(name="x", description="x", input_schema={},
                       timeout_seconds=1, idempotent=False, recovery_safe=True)
    with pytest.raises(ValidationError):
        ToolDescriptor(name="x", description="x", input_schema={},
                       timeout_seconds=1, idempotent=True,
                       mutation_scope="draft", recovery_safe=True)
