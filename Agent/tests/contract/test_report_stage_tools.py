# -*- coding: utf-8 -*-
"""报告阶段的工具面（根治"报告里改稿/查地图"）。

真机 2026-11-02：报告 Run 与规划轮拿到同一套工具，模型在报告里
- 调 `edit_working_draft` 补行程 → report_operation 被 superseded(source_changed)
  → 重开报告 → 再改 → 再作废（单会话 2 次 superseded + 2 次 budget_exhausted）；
- 逐页 `read_thread_research`（17 次）→ 13 步烧掉 45.8 万 token。

修复：任务契约声明阶段白名单，运行期与目录可用集取交集。
"""

from __future__ import annotations

from types import SimpleNamespace

from Agent.orchestration.report_task_policy import REPORT_STAGE_TOOLS
from Agent.runtime.loop.agent_kernel.steps import _stage_allowed_tools


def test_report_stage_excludes_editing_planning_and_research_tools():
    forbidden = {
        "edit_working_draft", "update_draft", "start_planning",
        "query_heritage", "query_nearby", "query_heritage_graph",
        "search_heritage_knowledge", "lookup_travel_location",
        "lookup_travel_weather", "lookup_travel_route", "lookup_travel_transit",
        "amap_maps_text_search", "amap_maps_around_search",
        "amap_maps_search_detail", "internet_search",
    }
    assert forbidden.isdisjoint(REPORT_STAGE_TOOLS)
    # 报告必需的能力必须在白名单里
    assert {"begin_report_task", "prepare_travel_report",
            "read_working_draft", "read_thread_research"} <= set(REPORT_STAGE_TOOLS)


def test_stage_tools_intersect_runtime_catalog():
    rt = SimpleNamespace(allowed_tools=("ask_user", "edit_working_draft",
                                        "read_working_draft", "prepare_travel_report"))
    task = SimpleNamespace(allowed_tools=REPORT_STAGE_TOOLS)
    narrowed = _stage_allowed_tools(rt, task)
    assert narrowed == ("ask_user", "read_working_draft", "prepare_travel_report")


def test_unknown_task_or_open_whitelist_keeps_runtime_set():
    rt = SimpleNamespace(allowed_tools=("a", "b"))
    # 没有任务：保持运行期集合
    assert _stage_allowed_tools(rt, None) == ("a", "b")
    # 任务没声明白名单：不额外收窄
    assert _stage_allowed_tools(rt, SimpleNamespace(allowed_tools=())) == ("a", "b")
    # None 表示"不限制"，不能被归一成空元组
    rt_none = SimpleNamespace(allowed_tools=None)
    assert _stage_allowed_tools(rt_none, SimpleNamespace(allowed_tools=REPORT_STAGE_TOOLS)) is None


def test_empty_intersection_falls_back_to_runtime_set():
    """白名单与目录完全不重合时回退（避免模型一个工具都看不到）。"""
    rt = SimpleNamespace(allowed_tools=("only_tool",))
    task = SimpleNamespace(allowed_tools=("prepare_travel_report",))
    assert _stage_allowed_tools(rt, task) == ("only_tool",)
