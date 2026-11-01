# -*- coding: utf-8 -*-
"""Run 内工具结果缓存（2026-11-01 真机：同一查询换写法重复查 3 次）。

覆盖四个边界：
- 同一归一化查询只真正执行一次，第二次带 cache_hit；
- 不同查询（换了关键词）各自执行；
- 写工具永不缓存（编辑/报告每次都必须真实执行）；
- 失败结果不缓存（transient 失败要能重试）。
"""

from __future__ import annotations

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
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def execute_one(self, call, **kwargs):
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


@pytest.mark.asyncio
async def test_same_query_different_wording_reuses_result():
    inner = _Inner()
    executor = CachingToolExecutor(inner)
    first = await executor.execute_one(_Call("amap_maps_text_search",
                                             {"city": "渭南", "keywords": "华阴老腔"}, "c1"))
    second = await executor.execute_one(_Call("amap_maps_text_search",
                                              {"city": "渭南市", "keywords": "华阴老腔"}, "c2"))
    third = await executor.execute_one(_Call("amap_maps_text_search",
                                             {"city": "渭南", "keywords": " 华阴 老腔 "}, "c3"))
    assert inner.calls == ["c1"]          # 只真正执行一次
    assert executor.cache_hits == 2
    assert second.tool_call_id == "c2"    # 每次调用仍返回自己的 id
    assert third.content["cache_hit"] is True
    assert first.content.get("cache_hit") is None


@pytest.mark.asyncio
async def test_different_query_is_not_cached():
    inner = _Inner()
    executor = CachingToolExecutor(inner)
    await executor.execute_one(_Call("amap_maps_text_search",
                                     {"keywords": "华阴老腔"}, "c1"))
    await executor.execute_one(_Call("amap_maps_text_search",
                                     {"keywords": "合阳提线木偶"}, "c2"))
    assert inner.calls == ["c1", "c2"]
    assert executor.cache_hits == 0


@pytest.mark.asyncio
async def test_write_tools_are_never_cached():
    inner = _Inner()
    executor = CachingToolExecutor(inner)
    call = _Call("edit_working_draft", {"operation": "update"}, "w1")
    await executor.execute_one(call)
    await executor.execute_one(_Call("edit_working_draft", {"operation": "update"}, "w2"))
    assert inner.calls == ["w1", "w2"]


@pytest.mark.asyncio
async def test_failed_result_is_retried_not_cached():
    inner = _Inner()
    executor = CachingToolExecutor(inner)
    failed = await executor.execute_one(_Call("amap_maps_text_search",
                                              {"keywords": "华阴老腔", "force_fail": True}, "f1"))
    assert failed.ok is False
    retried = await executor.execute_one(_Call("amap_maps_text_search",
                                               {"keywords": "华阴老腔", "force_fail": True}, "f2"))
    assert retried.ok is False
    assert inner.calls == ["f1", "f2"]     # 失败没有进缓存


@pytest.mark.asyncio
async def test_parallel_batch_goes_through_cache():
    inner = _Inner()
    executor = CachingToolExecutor(inner)
    calls = [
        _Call("lookup_travel_route",
              {"origin": "渭南市华州区", "destination": "韩城古城",
               "transport_mode": "self_driving"}, "p1"),
        _Call("lookup_travel_route",
              {"origin": "陕西省渭南市华州区",
               "destination": "陕西省渭南市韩城市韩城古城",
               "transport_mode": "self_driving"}, "p2"),
    ]
    results = await executor.execute_parallel(calls)
    assert [item.tool_call_id for item in results] == ["p1", "p2"]
    assert len(inner.calls) == 1
    assert executor.cache_hits == 1
