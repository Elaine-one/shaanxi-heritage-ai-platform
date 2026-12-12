# -*- coding: utf-8 -*-
"""Run 内工具结果缓存（2026-11-01 真机：同一查询换写法重复查 3 次）。

覆盖边界（含审核 2026-11-02 的 P0/P1 回归点）：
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

from Agent.runtime.tool_cache import CachingToolExecutor
from Agent.runtime.tools import ToolResult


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
    assert inner.calls == ["c1"]          # 只真正执行一次
    assert executor.cache_hits == 2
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
        _Call("edit_working_draft", {"operation": "update"}, "w1"), **RUN)
    await executor.execute_one(
        _Call("edit_working_draft", {"operation": "update"}, "w2"), **RUN)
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
