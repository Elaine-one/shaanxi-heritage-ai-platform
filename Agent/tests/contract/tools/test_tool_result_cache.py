# -*- coding: utf-8 -*-
"""Run 内工具结果缓存（真实失败案例：同一查询换写法重复查 3 次）。

覆盖边界：
- 同一归一化查询只真正执行一次，第二次带 cache_hit；
- 不同 Run 之间**不共享**（进程级执行器 + Run 维度键）；
- 无 Run/Thread 上下文不缓存；
- 不同查询（换关键词 / 跨城市同名 / 含市字真实地名）各自执行；
- 写工具永不缓存；失败结果不缓存；
- 同批并行里重复调用也只执行一次（fake 会真实让出事件循环）。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pytest

from Agent.core.contracts import ToolDescriptor
from Agent.runtime.tooling.tool_cache import CachingToolExecutor
from Agent.runtime.tooling.tools import ToolResult


@dataclass
class _Call:
    name: str
    arguments: dict
    tool_call_id: str


class _Inner:
    """执行体替身；``delay`` 让出事件循环，复现真实 provider 的并发行为。"""

    def __init__(self, delay: float = 0.0) -> None:
        self.calls: list[str] = []
        self._delay = delay

    async def execute_one(self, call, **kwargs):
        if self._delay:
            await asyncio.sleep(self._delay)
        self.calls.append(getattr(call, "tool_call_id", ""))
        if getattr(call, "arguments", {}).get("force_fail"):
            return ToolResult(tool_call_id=call.tool_call_id, name=call.name,
                              ok=False, error_message="provider 不可用",
                              retryable=True)
        return ToolResult(tool_call_id=call.tool_call_id, name=call.name, ok=True,
                          content={"items": [{"name": "华阴老腔"}],
                                   "query": dict(call.arguments)})

    async def execute_parallel(self, calls, **kwargs):
        return [await self.execute_one(call) for call in calls]


RUN = {"run_id": "run-1", "thread_id": "thread-1"}
ACTOR_RUN = {**RUN, "actor_user_id": "actor-1"}


@pytest.mark.asyncio
async def test_graph_cache_preserves_every_field_before_tool_validation():
    inner = _Inner()
    executor = CachingToolExecutor(inner)
    base = {"mode": "projects", "region": "西安市", "region_scope": "display"}
    variants = [{}, {"region": "陕西省西安市"}, {"offset": 10}, {"name": None},
                {"lookahead": True}, {"include_delisted": True}]
    for index, extra in enumerate(variants):
        await executor.execute_one(_Call("query_heritage_graph", {**base, **extra}, str(index)), **RUN)
    assert len(inner.calls) == len(variants)
    again = await executor.execute_one(_Call("query_heritage_graph", base, "again"), **RUN)
    assert again.content["cache_hit"] is True
    assert executor.cache_hits == 1


@pytest.mark.asyncio
async def test_knowledge_cache_distinguishes_context_and_invalid_arguments():
    inner = _Inner()
    executor = CachingToolExecutor(inner)
    name = "search_heritage_knowledge"
    comparison = {"query": "甲项目 乙项目"}
    variants = [{"query": "甲项目\n乙项目"}, comparison,
                {**comparison, "top_k": None}, {**comparison, "unexpected": True}]
    for index, args in enumerate(variants):
        result = await executor.execute_one(_Call(name, args, str(index)), **RUN)
        assert result.content["query"] == args
    assert len(inner.calls) == len(variants)
    again = await executor.execute_one(_Call(name, comparison, "again"), **RUN)
    assert again.content["cache_hit"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,first,corrected", [
    ("lookup_travel_location", {"place": "历史博物馆"}, {"place": "陕西历史博物馆"}),
    ("lookup_travel_route", {"origin": "西安站", "destination": "图书馆"},
     {"origin": "西安站", "destination": "陕西省图书馆"}),
    ("internet_search", {"query": "site:gov.cn 皮影"}, {"query": "site:gov.cn皮影"}),
])
async def test_corrected_search_executes_again(tool, first, corrected):
    inner = _Inner()
    executor = CachingToolExecutor(inner)
    await executor.execute_one(_Call(tool, first, "first"), **RUN)
    result = await executor.execute_one(_Call(tool, corrected, "second"), **RUN)
    assert inner.calls == ["first", "second"]
    assert result.content["query"] == corrected


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["lookup_travel_weather", "lookup_travel_route"])
async def test_resumed_run_rechecks_expired_measurements(tool):
    from Agent.domain.research.freshness import record_is_stale

    class OldMeasurement(_Inner):
        async def execute_one(self, call, **kwargs):
            result = await super().execute_one(call, **kwargs)
            result.content["queried_at"] = "2000-01-01T00:00:00Z"
            return result

    inner = OldMeasurement()
    executor = CachingToolExecutor(inner, is_stale=record_is_stale)
    args = {"place": "西安"} if tool == "lookup_travel_weather" else {"origin": "西安", "destination": "华阴"}
    for call_id in ("before", "resumed"):
        await executor.execute_one(_Call(tool, args, call_id), **RUN)
    assert inner.calls == ["before", "resumed"]


@pytest.mark.asyncio
async def test_same_query_different_wording_reuses_result():
    inner = _Inner()
    executor = CachingToolExecutor(inner)
    first = await executor.execute_one(
        _Call("amap_maps_text_search", {"city": "渭南", "keywords": "华阴老腔"}, "c1"), **RUN)
    second = await executor.execute_one(
        _Call("amap_maps_text_search", {"city": "渭南市", "keywords": "华阴老腔"}, "c2"), **RUN)
    third = await executor.execute_one(
        _Call("amap_maps_text_search", {"city": "渭南", "keywords": " 华阴 老腔 "}, "c3"), **RUN)
    # 末尾 "市" 不再折叠：避免西安/西安市被误判为同一查询而阻断纠错；
    # 空白差异仍折叠。
    assert inner.calls == ["c1", "c2"]    # "渭南市" 不再命中 "渭南" 的缓存
    assert executor.cache_hits == 1
    assert second.tool_call_id == "c2"    # 每次调用仍返回自己的 id
    assert third.content["cache_hit"] is True
    assert first.content.get("cache_hit") is None


@pytest.mark.asyncio
async def test_cache_is_scoped_to_run():
    """时效工具（天气/路线/网页）跨 Run 必须重新查，不能拿过期结果。"""
    inner = _Inner()
    executor = CachingToolExecutor(inner)
    await executor.execute_one(
        _Call("lookup_travel_weather", {"place": "延安"}, "a1"),
        run_id="run-1", thread_id="thread-1")
    await executor.execute_one(
        _Call("lookup_travel_weather", {"place": "延安"}, "a2"),
        run_id="run-2", thread_id="thread-1")
    # 第二个 Run 必须真实执行：否则会拿到上一个 Run 的 record_id / 过期天气
    assert inner.calls == ["a1", "a2"]
    assert executor.cache_hits == 0


@pytest.mark.asyncio
async def test_no_scope_means_no_cache():
    inner = _Inner()
    executor = CachingToolExecutor(inner)
    await executor.execute_one(_Call("query_heritage", {"name": "秦腔"}, "n1"))
    await executor.execute_one(_Call("query_heritage", {"name": "秦腔"}, "n2"))
    assert inner.calls == ["n1", "n2"]


@pytest.mark.asyncio
async def test_different_query_is_not_cached():
    inner = _Inner()
    executor = CachingToolExecutor(inner)
    await executor.execute_one(
        _Call("amap_maps_text_search", {"city": "延安", "keywords": "文化馆"}, "c1"), **RUN)
    # 跨城市同名关键词是合法不同查询（7 城"文化馆"不能被折叠）
    await executor.execute_one(
        _Call("amap_maps_text_search", {"city": "西安", "keywords": "文化馆"}, "c2"), **RUN)
    # 不同真实地点（含市/区/县字的地名不得被剥成同一指纹）
    await executor.execute_one(
        _Call("lookup_travel_location", {"place": "韩城市文庙"}, "c3"), **RUN)
    await executor.execute_one(
        _Call("lookup_travel_location", {"place": "泾阳县文庙"}, "c4"), **RUN)
    assert inner.calls == ["c1", "c2", "c3", "c4"]
    assert executor.cache_hits == 0


@pytest.mark.asyncio
async def test_write_tools_are_never_cached():
    inner = _Inner()
    executor = CachingToolExecutor(inner)
    await executor.execute_one(
        _Call("update_activity", {"operation": "update"}, "w1"), **RUN)
    await executor.execute_one(
        _Call("update_activity", {"operation": "update"}, "w2"), **RUN)
    assert inner.calls == ["w1", "w2"]


@pytest.mark.asyncio
async def test_failed_result_is_retried_not_cached():
    inner = _Inner()
    executor = CachingToolExecutor(inner)
    failed = await executor.execute_one(
        _Call("amap_maps_text_search", {"keywords": "华阴老腔", "force_fail": True}, "f1"), **RUN)
    assert failed.ok is False
    retried = await executor.execute_one(
        _Call("amap_maps_text_search", {"keywords": "华阴老腔", "force_fail": True}, "f2"), **RUN)
    assert retried.ok is False
    assert inner.calls == ["f1", "f2"]     # 失败没有进缓存


@pytest.mark.asyncio
async def test_parallel_batch_dedupes_same_query():
    """同批重复调用只执行一次（fake 真实让出事件循环，复现并发 miss）。"""
    inner = _Inner(delay=0.02)
    executor = CachingToolExecutor(inner)
    calls = [
        _Call("lookup_travel_route",
              {"origin": "渭南市华州区", "destination": "韩城古城",
               "transport_mode": "self_driving"}, "p1"),
        _Call("lookup_travel_route",
              {"origin": "陕西省渭南市华州区", "destination": "韩城古城",
               "transport_mode": "self_driving"}, "p2"),
        _Call("lookup_travel_route",
              {"origin": "渭南", "destination": "延安",
               "transport_mode": "self_driving"}, "p3"),
    ]
    results = await executor.execute_parallel(calls, **RUN)
    assert [item.tool_call_id for item in results] == ["p1", "p2", "p3"]
    assert sorted(inner.calls) == ["p1", "p3"]   # p2 与 p1 同指纹 → 不重复执行
    assert executor.cache_hits == 1


@pytest.mark.asyncio
async def test_static_tools_are_thread_scoped():
    """仅技能/工具目录跨 Run 复用；外部事实按 Run 隔离。"""
    inner = _Inner()
    executor = CachingToolExecutor(inner)
    await executor.execute_one(_Call("load_skill", {"name": "travel-planning"}, "s1"),
                               run_id="run-1", thread_id="thread-1")
    await executor.execute_one(_Call("load_skill", {"name": "travel-planning"}, "s2"),
                               run_id="run-2", thread_id="thread-1")
    assert inner.calls == ["s1"]              # 第二个 Run 直接复用
    # 时效工具不跨 Run 复用
    await executor.execute_one(_Call("lookup_travel_weather", {"place": "延安"}, "w1"),
                               run_id="run-1", thread_id="thread-1")
    await executor.execute_one(_Call("lookup_travel_weather", {"place": "延安"}, "w2"),
                               run_id="run-2", thread_id="thread-1")
    assert inner.calls == ["s1", "w1", "w2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name,arguments", [
    ("query_heritage_graph", {"mode": "projects", "heritage_id": "heritage-1"}),
    ("search_heritage_knowledge", {"query": "皮影戏", "top_k": 5}),
    ("get_favorites", {}),
])
async def test_mutable_knowledge_and_favorites_do_not_outlive_run(name, arguments):
    inner = _Inner()
    executor = CachingToolExecutor(inner)
    for run, call in [("r1", "first"), ("r1", "cached"), ("r2", "fresh")]:
        await executor.execute_one(_Call(name, arguments, call), run_id=run, thread_id="same-thread")
    assert inner.calls == ["first", "fresh"]
    assert executor.cache_hits == 1


@pytest.mark.asyncio
async def test_dynamic_facts_without_run_context_are_not_cached():
    inner = _Inner()
    executor = CachingToolExecutor(inner)
    for call in ("a", "b"):
        await executor.execute_one(_Call("query_heritage_graph", {"mode": "timeline"}, call), thread_id="same-thread")
    assert inner.calls == ["a", "b"]


@pytest.mark.asyncio
async def test_rag_top_k_changes_do_not_reuse_truncated_results():
    inner = _Inner()
    executor = CachingToolExecutor(inner)
    for top_k in (1, 5):
        await executor.execute_one(_Call("search_heritage_knowledge", {"query": "皮影", "top_k": top_k}, str(top_k)), **RUN)
    assert inner.calls == ["1", "5"]


class _VersionedInner:
    """按调用类型返回工作稿/研究记录；可模拟编辑与新增研究记录。"""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.revision = "rev-1"
        self.records: list[dict] = [
            {"record_id": "record-1", "source": "internet_search",
             "query": {"query": "凤翔泥塑"}, "queried_at": "2026-12-17T00:00:00Z",
             "result_summary": {"excerpt": "摘" * 500}},
        ]

    async def execute_one(self, call, **kwargs):
        self.calls.append(call.tool_call_id)
        if call.name == "read_working_draft":
            return ToolResult(call.tool_call_id, call.name, True, {
                "working_revision_id": self.revision,
                "requirements_version": 2,
                "days": [{"day_index": 1, "theme": "日报正文" * 100}],
                "delivery": {"readiness": "partial"},
            })
        if call.name == "update_activity":
            self.revision = "rev-2"
            return ToolResult(call.tool_call_id, call.name, True, {
                "working_revision_id": "rev-2", "requirements_version": 2,
                "change_summary": {"saved_statement": "已保存"}})
        if call.name == "read_thread_research":
            rows = list(self.records)
            wanted = call.arguments.get("record_ids")
            if wanted:
                rows = [row for row in rows if row.get("record_id") in set(wanted)]
            return ToolResult(call.tool_call_id, call.name, True, {
                "records": rows, "applied_filters": {},
                "next_offset": None, "projection": {"view": call.arguments.get("view", "summary")},
            })
        if call.name == "internet_search":
            record = {"record_id": "record-2", "source": "internet_search",
                      "query": {"query": call.arguments.get("query")},
                      "queried_at": "2026-12-17T00:00:01Z"}
            self.records = [record] + self.records
            return ToolResult(call.tool_call_id, call.name, True, {
                "results": [], "research_record_status": {"status": "persisted", "record_id": "record-2"}})
        return ToolResult(call.tool_call_id, call.name, True, {"ok": True})

    async def execute_parallel(self, calls, **kwargs):
        return [await self.execute_one(call, **kwargs) for call in calls]


@pytest.mark.asyncio
async def test_versioned_working_draft_repeat_returns_compact_metadata_and_force_bypasses():
    inner = _VersionedInner()
    executor = CachingToolExecutor(inner)
    first = await executor.execute_one(_Call("read_working_draft", {}, "d1"), **ACTOR_RUN)
    second = await executor.execute_one(_Call("read_working_draft", {}, "d2"), **ACTOR_RUN)
    assert inner.calls == ["d1"]
    assert first.content["days"][0]["day_index"] == 1
    assert "days" not in second.content
    assert second.content["unchanged"] is True and second.content["cache_hit"] is True
    assert second.content["working_revision_id"] == "rev-1"
    assert second.content["requirements_version"] == 2
    assert "force=true" in second.content["note"]
    assert second.tool_call_id == "d2"
    forced = await executor.execute_one(
        _Call("read_working_draft", {"force": True}, "d3"), **ACTOR_RUN)
    assert "days" in forced.content
    assert inner.calls == ["d1", "d3"]
    assert executor.cache_hits == 1


@pytest.mark.asyncio
async def test_versioned_working_draft_cache_invalidates_after_edit_success():
    inner = _VersionedInner()
    executor = CachingToolExecutor(inner)
    await executor.execute_one(_Call("read_working_draft", {}, "d1"), **ACTOR_RUN)
    await executor.execute_one(_Call("update_activity", {"activity_id": "a1"}, "e1"), **ACTOR_RUN)
    updated = await executor.execute_one(_Call("read_working_draft", {}, "d2"), **ACTOR_RUN)
    assert updated.content["working_revision_id"] == "rev-2"
    assert "days" in updated.content
    assert inner.calls == ["d1", "e1", "d2"]
    # 编辑失败不失效：旧工作稿仍可作为未变化缓存命中
    await executor.execute_one(_Call("read_working_draft", {"force": True}, "d3"), **ACTOR_RUN)
    assert inner.calls == ["d1", "e1", "d2", "d3"]


@pytest.mark.asyncio
async def test_versioned_reads_are_isolated_by_run_thread_and_actor():
    inner = _VersionedInner()
    executor = CachingToolExecutor(inner)
    kwargs = {"run_id": "r1", "thread_id": "t1", "actor_user_id": "u1"}
    await executor.execute_one(_Call("read_working_draft", {}, "d1"), **kwargs)
    await executor.execute_one(_Call("read_working_draft", {}, "d2"),
                               **{**kwargs, "run_id": "r2"})
    await executor.execute_one(_Call("read_working_draft", {}, "d3"),
                               **{**kwargs, "thread_id": "t2"})
    await executor.execute_one(_Call("read_working_draft", {}, "d4"),
                               **{**kwargs, "actor_user_id": "u2"})
    # 缺少任一作用域维度时不启用版本化缓存
    await executor.execute_one(_Call("read_working_draft", {}, "d5"),
                               run_id="r1", thread_id="t1")
    assert inner.calls == ["d1", "d2", "d3", "d4", "d5"]


@pytest.mark.asyncio
async def test_versioned_research_index_repeat_returns_compact_directory_and_invalidates_on_new_record():
    inner = _VersionedInner()
    executor = CachingToolExecutor(inner)
    call = _Call("read_thread_research", {"view": "index", "limit": 20}, "r1")
    first = await executor.execute_one(call, **ACTOR_RUN)
    second = await executor.execute_one(_Call("read_thread_research", {"view": "index", "limit": 20}, "r2"), **ACTOR_RUN)
    assert first.content["records"][0]["result_summary"]["excerpt"].startswith("摘")
    assert second.content["unchanged"] is True and second.content["cache_hit"] is True
    assert second.content["records"] == [{
        "record_id": "record-1", "source": "internet_search",
        "query": {"query": "凤翔泥塑"}, "queried_at": "2026-12-17T00:00:00Z"}]
    assert "result_summary" not in second.content["records"][0]
    # 同一查询不同参数（如 view 不同）不能复用
    summary = await executor.execute_one(
        _Call("read_thread_research", {"view": "summary", "limit": 20}, "r3"), **ACTOR_RUN)
    assert summary.content["records"][0]["result_summary"]["excerpt"].startswith("摘")
    # 非 index 视图命中只返回记录标识并明确需要 force
    again = await executor.execute_one(
        _Call("read_thread_research", {"view": "summary", "limit": 20}, "r3b"), **ACTOR_RUN)
    assert again.content.get("unchanged") is True
    assert "result_summary" not in again.content["records"][0]
    assert "force=true" in again.content["note"]
    # 新研究记录落库后，旧查询缓存失效：只返回新增记录 + 旧记录目录标识（增量）
    await executor.execute_one(_Call("internet_search", {"query": "东湖"}, "s1"), **ACTOR_RUN)
    refreshed = await executor.execute_one(
        _Call("read_thread_research", {"view": "index", "limit": 20}, "r4"), **ACTOR_RUN)
    assert refreshed.content["incremental"] is True
    assert refreshed.content["unchanged"] is False
    assert [row["record_id"] for row in refreshed.content["records"]] == ["record-2"]
    assert [row["record_id"] for row in refreshed.content["prior_records"]] == ["record-1"]
    assert "result_summary" not in refreshed.content["prior_records"][0]
    assert "force=true" in refreshed.content["note"]
    assert inner.calls == ["r1", "r3", "s1", "r4"]
    # force 重读仍可取完整目录（包含全部新老记录）
    full = await executor.execute_one(
        _Call("read_thread_research", {"view": "index", "limit": 20, "force": True}, "r4f"), **ACTOR_RUN)
    assert [row["record_id"] for row in full.content["records"]] == ["record-2", "record-1"]
    assert "result_summary" in full.content["records"][1]


@pytest.mark.asyncio
async def test_research_persisted_marks_working_draft_hit_delivery_stale():
    inner = _VersionedInner()
    executor = CachingToolExecutor(inner)
    first = await executor.execute_one(_Call("read_working_draft", {}, "d1"), **ACTOR_RUN)
    assert first.content["delivery"]["readiness"] == "partial"
    await executor.execute_one(_Call("internet_search", {"query": "东湖"}, "s1"), **ACTOR_RUN)
    second = await executor.execute_one(_Call("read_working_draft", {}, "d2"), **ACTOR_RUN)
    # 工作稿版本未变：不重读完整正文，但不能再声称交付状态未变化。
    assert inner.calls == ["d1", "s1"]
    assert second.content.get("delivery_stale") is True
    assert second.content.get("unchanged") is True
    assert "force=true" in second.content["note"]
    forced = await executor.execute_one(
        _Call("read_working_draft", {"force": True}, "d3"), **ACTOR_RUN)
    assert "days" in forced.content
    assert "delivery_stale" not in forced.content
    assert inner.calls == ["d1", "s1", "d3"]


@pytest.mark.asyncio
async def test_versioned_research_unchanged_filter_after_unrelated_new_record_returns_compact():
    inner = _VersionedInner()
    executor = CachingToolExecutor(inner)
    args = {"view": "summary", "record_ids": ["record-1"]}
    first = await executor.execute_one(_Call("read_thread_research", args, "a1"), **ACTOR_RUN)
    assert first.content["records"][0]["result_summary"]
    await executor.execute_one(_Call("internet_search", {"query": "东湖"}, "s1"), **ACTOR_RUN)
    again = await executor.execute_one(_Call("read_thread_research", args, "a2"), **ACTOR_RUN)
    assert again.content["unchanged"] is True and again.content["cache_hit"] is True
    assert "incremental" not in again.content
    assert inner.calls == ["a1", "s1", "a2"]


@pytest.mark.asyncio
async def test_weather_dates_and_transit_endpoints_do_not_share_cache():
    inner = _Inner()
    executor = CachingToolExecutor(inner)
    await executor.execute_one(_Call("lookup_travel_weather", {
        "place": "西安", "date_start": "2026-12-20"}, "w1"), **RUN)
    await executor.execute_one(_Call("lookup_travel_weather", {
        "place": "西安", "date_start": "2026-12-21"}, "w2"), **RUN)
    await executor.execute_one(_Call("lookup_travel_transit", {
        "origin": "西安", "destination": "宝鸡"}, "t1"), **RUN)
    await executor.execute_one(_Call("lookup_travel_transit", {
        "origin": "西安", "destination": "华阴"}, "t2"), **RUN)
    assert inner.calls == ["w1", "w2", "t1", "t2"]


@pytest.mark.asyncio
async def test_load_skill_resource_and_citylimit_change_cache_identity():
    inner = _Inner()
    executor = CachingToolExecutor(inner)
    await executor.execute_one(_Call("load_skill", {
        "name": "travel-planning"}, "l1"), **RUN)
    resource = await executor.execute_one(_Call("load_skill", {
        "name": "travel-planning", "resource": "report-style.md"}, "l2"), **RUN)
    assert resource.content.get("cache_hit") is None
    await executor.execute_one(_Call("amap_maps_text_search", {
        "keywords": "文化馆", "city": "西安", "citylimit": True}, "c1"), **RUN)
    await executor.execute_one(_Call("amap_maps_text_search", {
        "keywords": "文化馆", "city": "西安", "citylimit": False}, "c2"), **RUN)
    assert inner.calls == ["l1", "l2", "c1", "c2"]


@pytest.mark.asyncio
async def test_search_tools_cache_separates_allowed_tools_and_catalog_revision():
    from Agent.core.contracts import ToolDescriptor
    from Agent.runtime.tooling.tool_catalog import StaticToolCatalog

    def tool(name):
        return ToolDescriptor(name=name, description=f"{name} 测试能力",
                              input_schema={"type": "object"}, timeout_seconds=10)

    inner = _Inner()
    catalog = StaticToolCatalog([tool("a"), tool("b")], deferred=("a", "b"))
    executor = CachingToolExecutor(inner, catalog=catalog)
    first_ctx = {"execution_context": {"_allowed_tool_names": ["a"]}}
    second_ctx = {"execution_context": {"_allowed_tool_names": ["a", "b"]}}
    await executor.execute_one(_Call("search_tools", {"query": "a"}, "s1"),
                               **RUN, **first_ctx)
    hit = await executor.execute_one(_Call("search_tools", {"query": "a"}, "s2"),
                                     **RUN, **first_ctx)
    assert hit.content.get("cache_hit") is True
    other = await executor.execute_one(_Call("search_tools", {"query": "a"}, "s3"),
                                       **RUN, **second_ctx)
    assert other.content.get("cache_hit") is None
    catalog.register([tool("c")])
    after = await executor.execute_one(_Call("search_tools", {"query": "a"}, "s4"),
                                       **RUN, **first_ctx)
    assert after.content.get("cache_hit") is None
    assert inner.calls == ["s1", "s3", "s4"]
    await executor.execute_one(_Call("search_tools", {"query": "ab"}, "s5"),
                               **RUN, **first_ctx)
    split = await executor.execute_one(_Call("search_tools", {"query": "a b"}, "s6"),
                                       **RUN, **first_ctx)
    assert split.content.get("cache_hit") is None


# ── 同批相同只读调用的安全合并（描述符判据；白名单外补充覆盖） ───────────


class _Catalog:
    """最小目录替身：按名取描述符（同批合并以描述符为分类依据）。"""

    def __init__(self, *descriptors):
        self._descriptors = {descriptor.name: descriptor for descriptor in descriptors}

    def get(self, name):
        return self._descriptors.get(name)


def _read_descriptor(name):
    return ToolDescriptor(name=name, description=f"{name} 无副作用只读",
                          input_schema={"type": "object"}, timeout_seconds=10,
                          idempotent=True, recovery_safe=True)


@pytest.mark.asyncio
async def test_same_batch_duplicate_read_only_calls_execute_once():
    """白名单外的无副作用只读（回读历史原文类）：同批 name+参数完全相同的
    调用只真正执行一次，各结果保留自己的 tool_call_id 且内容一致。"""
    inner = _Inner(delay=0.02)
    executor = CachingToolExecutor(
        inner, catalog=_Catalog(_read_descriptor("read_conversation_history")))
    calls = [
        _Call("read_conversation_history", {"start_sequence": 1, "limit": 10}, "h1"),
        _Call("read_conversation_history", {"start_sequence": 1, "limit": 10}, "h2"),
        _Call("read_conversation_history", {"start_sequence": 40, "limit": 10}, "h3"),
    ]
    results = await executor.execute_parallel(calls, **RUN)
    assert sorted(inner.calls) == ["h1", "h3"]   # h2 与 h1 完全相同 → 复用
    assert [item.tool_call_id for item in results] == ["h1", "h2", "h3"]
    bare = {key: value for key, value in results[1].content.items()
            if key not in {"cache_hit", "cache_note"}}
    assert bare == results[0].content            # 相同参数拿到相同内容
    assert results[1].content["cache_hit"] is True
    assert results[0].content.get("cache_hit") is None
    assert executor.cache_hits == 1


@pytest.mark.asyncio
async def test_batch_with_write_tool_does_not_merge_reads():
    """同批含写工具（mutation_scope 声明）时读取不合并，避免同批状态依赖。"""
    inner = _Inner()
    executor = CachingToolExecutor(inner, catalog=_Catalog(
        _read_descriptor("read_conversation_history"),
        ToolDescriptor(name="update_activity", description="写工作稿",
                       input_schema={"type": "object"}, timeout_seconds=10,
                       idempotent=True, mutation_scope="working_draft")))
    calls = [
        _Call("read_conversation_history", {"start_sequence": 1}, "h1"),
        _Call("read_conversation_history", {"start_sequence": 1}, "h2"),
        _Call("update_activity", {"activity_id": "a1"}, "w1"),
    ]
    results = await executor.execute_parallel(calls, **RUN)
    assert sorted(inner.calls) == ["h1", "h2", "w1"]
    assert results[1].content.get("cache_hit") is None


@pytest.mark.asyncio
async def test_batch_with_unverified_side_effect_tool_does_not_merge():
    """幂等但未声明 recovery_safe 的写路径工具（如草稿受控更新）按可能写
    处理：同批读取保持现状，不合并。"""
    inner = _Inner()
    executor = CachingToolExecutor(inner, catalog=_Catalog(
        _read_descriptor("read_conversation_history"),
        ToolDescriptor(name="update_draft", description="受控字段更新",
                       input_schema={"type": "object"}, timeout_seconds=10,
                       idempotent=True)))
    calls = [
        _Call("read_conversation_history", {"start_sequence": 1}, "h1"),
        _Call("read_conversation_history", {"start_sequence": 1}, "h2"),
        _Call("update_draft", {"fields": {}}, "u1"),
    ]
    results = await executor.execute_parallel(calls, **RUN)
    assert sorted(inner.calls) == ["h1", "h2", "u1"]


@pytest.mark.asyncio
async def test_failed_first_read_does_not_merge_duplicates():
    """失败不合并：首查失败时同批完全相同的重复调用照常真实执行。"""
    inner = _Inner(delay=0.02)
    executor = CachingToolExecutor(
        inner, catalog=_Catalog(_read_descriptor("read_conversation_history")))
    calls = [
        _Call("read_conversation_history",
              {"start_sequence": 1, "force_fail": True}, "f1"),
        _Call("read_conversation_history",
              {"start_sequence": 1, "force_fail": True}, "f2"),
    ]
    results = await executor.execute_parallel(calls, **RUN)
    assert inner.calls == ["f1", "f2"]
    assert all(item.ok is False for item in results)


@pytest.mark.asyncio
async def test_batch_with_research_producer_keeps_reads_unmerged():
    """同批含研究生产工具（检索落库）时不做读取合并，保持现状。"""
    inner = _Inner()
    executor = CachingToolExecutor(inner, catalog=_Catalog(
        _read_descriptor("read_conversation_history"),
        _read_descriptor("internet_search")))
    calls = [
        _Call("internet_search", {"query": "华阴老腔"}, "s1"),
        _Call("read_conversation_history", {"start_sequence": 1}, "h1"),
        _Call("read_conversation_history", {"start_sequence": 1}, "h2"),
    ]
    results = await executor.execute_parallel(calls, **RUN)
    assert sorted(inner.calls) == ["h1", "h2", "s1"]
    assert results[2].content.get("cache_hit") is None


@pytest.mark.asyncio
async def test_without_catalog_same_batch_reads_stay_unmerged():
    """目录缺席时无法核对描述符：保守不合并（行为与改动前一致）。"""
    inner = _Inner()
    executor = CachingToolExecutor(inner)
    calls = [
        _Call("read_conversation_history", {"start_sequence": 1}, "h1"),
        _Call("read_conversation_history", {"start_sequence": 1}, "h2"),
    ]
    await executor.execute_parallel(calls, **RUN)
    assert inner.calls == ["h1", "h2"]


# ── 描述符显式 persists_research：合并资格以执行器侧描述符为准 ───────────


class _DescriptorInner(_Inner):
    """带描述符解析的执行体替身：模拟生产 ``ToolExecutor.get_descriptor``。"""

    def __init__(self, descriptors, delay: float = 0.0) -> None:
        super().__init__(delay)
        self._descriptors = {descriptor.name: descriptor
                             for descriptor in descriptors}

    def get_descriptor(self, name):
        return self._descriptors.get(name)


def _amap_walking_descriptor():
    """高德 walking 类工具：recovery_safe 幂等读取，但会落研究记录。"""
    return ToolDescriptor(name="amap_maps_walking", description="高德步行路线",
                          input_schema={"type": "object"}, timeout_seconds=10,
                          idempotent=True, recovery_safe=True)


@pytest.mark.asyncio
async def test_capture_marked_descriptor_via_executor_blocks_batch_merge():
    """执行器侧描述符显式 persists_research=True（capture 包装产物）时，
    同批重复调用不再合并；目录里未标记的旧描述符不能覆盖执行器事实。
    （recovery_safe 不再代理"不落研究记录"判定。）"""
    inner = _DescriptorInner(
        [_amap_walking_descriptor().model_copy(update={"persists_research": True})],
        delay=0.02)
    executor = CachingToolExecutor(inner, catalog=_Catalog(_amap_walking_descriptor()))
    calls = [
        _Call("amap_maps_walking", {"origin": "a", "destination": "b"}, "w1"),
        _Call("amap_maps_walking", {"origin": "a", "destination": "b"}, "w2"),
    ]
    results = await executor.execute_parallel(calls, **RUN)
    assert inner.calls == ["w1", "w2"]      # 各自真实执行（各自落研究记录）
    assert all(item.content.get("cache_hit") is None for item in results)
    assert executor.cache_hits == 0


@pytest.mark.asyncio
async def test_executor_descriptor_safe_read_merges_without_catalog():
    """执行器描述符声明无副作用纯读取（persists_research=False）时，无目录
    也可同批合并——描述符解析优先执行器、目录兜底。"""
    inner = _DescriptorInner([_read_descriptor("read_conversation_history")],
                             delay=0.02)
    executor = CachingToolExecutor(inner)   # catalog=None
    calls = [
        _Call("read_conversation_history", {"start_sequence": 1}, "h1"),
        _Call("read_conversation_history", {"start_sequence": 1}, "h2"),
    ]
    results = await executor.execute_parallel(calls, **RUN)
    assert inner.calls == ["h1"]
    assert results[1].tool_call_id == "h2"
    assert results[1].content["cache_hit"] is True
