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


# ── B2b：任务注记注入"本会话已查资料摘要"（消 28 次跨 Run 重查）────────

def _policy_with(rows):
    from Agent.orchestration.report_task_policy import ReportTaskPolicy

    class _Ops:
        def latest_for_run(self, run_id, actor):
            return None

    class _Store:
        def list_for_thread(self, **kwargs):
            return rows

    class _Service:
        persistence = SimpleNamespace(research_store=_Store())
        operations = _Ops()

    return ReportTaskPolicy(_Service())


def _context_with_action():
    return {"report_action": {"purpose": "draft"}}


def test_research_digest_lists_terms_and_count():
    policy = _policy_with([
        {"query": "华阴老腔", "record_id": "r1"},
        {"query": {"name": "陕西皮影戏"}, "record_id": "r2"},
    ])
    contract = policy.current(run_id="r-1", thread_id="t-1",
                              actor_user_id="u1",
                              execution_context=_context_with_action())
    assert "已查资料 2 条" in contract.pending_instruction
    assert "华阴老腔" in contract.pending_instruction
    assert "不要凭印象重新查询" in contract.pending_instruction


def test_research_digest_empty_store_means_no_injection():
    policy = _policy_with([])
    contract = policy.current(run_id="r-1", thread_id="t-1",
                              actor_user_id="u1",
                              execution_context=_context_with_action())
    assert "已查资料" not in contract.pending_instruction


def test_research_digest_failure_does_not_block_task():
    from Agent.orchestration.report_task_policy import ReportTaskPolicy

    class _Broken:
        persistence = SimpleNamespace(research_store=SimpleNamespace(
            list_for_thread=lambda **kwargs: (_ for _ in ()).throw(RuntimeError("db down"))))

    class _Service:
        persistence = _Broken.persistence
        operations = SimpleNamespace(
            latest_for_run=lambda run_id, actor: None)

    policy = ReportTaskPolicy(_Service())
    contract = policy.current(run_id="r-1", thread_id="t-1",
                              actor_user_id="u1",
                              execution_context=_context_with_action())
    assert contract is not None
    assert "已查资料" not in contract.pending_instruction
