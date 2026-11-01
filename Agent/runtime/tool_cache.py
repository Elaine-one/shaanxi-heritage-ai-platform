# -*- coding: utf-8 -*-
"""Run 内工具结果复用（tool result cache，借鉴主流 harness 的做法）。

**解决的真机问题**（2026-11-01 单会话 23 步、505k token，预算 409,600 被耗尽）：

- 同一个 ``amap_maps_text_search`` 用「渭南 / 渭南市」两种写法查 "华阴老腔"；
- 同一段路线用「华州区 / 陕西省渭南市华州区」两种写法各查一次。

指纹归一化（``loop_detection.extract_fingerprint``）解决"认不出是同一查询"，
本模块解决"认出来之后仍然重复花钱"：同一查询在一次 Run 内直接复用上次结果。

**生命周期（审核 2026-11-02 P0 修正）**：执行器在组合根创建一次、整个进程共用，
缓存键必须带 Run 维度——否则第二个会话会拿到上一个会话的结果，``query_heritage``
结果里还带着别人的 ``record_id``（证据链污染）、天气/网页结果跨天复用。没有
Run/Thread 上下文的调用一律不缓存。

边界（fail-safe）：

- 只缓存**只读幂等**工具白名单；写工具永不缓存；
- 只缓存成功结果；失败结果下次照常重试；
- 键 = (run_id|thread_id, 工具名, 归一化指纹)，与循环检测同源；
- record/replay 模式不启用（回放要求每次命中录制序列）；
- 同批并行里重复的调用会**等首批执行完再取缓存**（否则并发全 miss，动机场景零收益）；
- 命中返回副本并带 ``cache_hit`` 标记（dict 结果）；缓存满时整体清空而不是拒写。
"""

from __future__ import annotations

import asyncio
import copy
from dataclasses import replace
from typing import Any

from Agent.runtime.middlewares.loop_detection import extract_fingerprint

__all__ = ["CachingToolExecutor", "CACHEABLE_TOOLS"]

#: 可缓存工具：只读、幂等、单 Run 内结果不会变。
CACHEABLE_TOOLS = frozenset({
    "query_heritage", "query_nearby", "query_heritage_graph",
    "search_heritage_knowledge", "search_tools", "load_skill",
    "get_favorites",
    "lookup_travel_location", "lookup_travel_weather",
    "lookup_travel_route", "lookup_travel_transit",
    "amap_maps_text_search", "amap_maps_around_search",
    "amap_maps_search_detail",
    "internet_search", "fetch_webpage",
})

#: 跨 Run 也安全的**静态只读**工具：技能正文、工具目录、非遗库、用户收藏。
#:
#: 真机 2026-11-02（S02，5 天行程 7 个 Run、107 次工具、235 万 token）：
#: 多轮对话里每一轮修订都重新 ``load_skill``（8 次）、重查同一批项目
#: （query_heritage 5 次）——这些内容不随时间变化，按 Thread 作用域复用即可，
#: 没必要每个 Run 重买一遍。时效类（天气/路线/地图/网页）仍按 Run 隔离。
THREAD_SCOPED_TOOLS = frozenset({
    "load_skill", "search_tools", "query_heritage",
    "query_heritage_graph", "search_heritage_knowledge", "get_favorites",
})

#: 缓存上限（防御无界增长；规划 Run 的工具调用上限远小于此）。
_MAX_ENTRIES = 256


class CachingToolExecutor:
    """包装 ``ToolExecutor``：同 Run 内同一归一化查询复用结果。"""

    def __init__(self, inner: Any, *, max_entries: int = _MAX_ENTRIES) -> None:
        self._inner = inner
        self._max_entries = max_entries
        self._cache: dict[tuple[str, str, str], Any] = {}
        self.cache_hits = 0

    @staticmethod
    def _scope(tool_name: str, kwargs: dict[str, Any]) -> str:
        """缓存作用域：静态只读工具用 Thread，时效工具用 Run。"""
        run_id = str(kwargs.get("run_id") or "")
        thread_id = str(kwargs.get("thread_id") or "")
        if tool_name in THREAD_SCOPED_TOOLS and thread_id:
            return f"thread:{thread_id}"
        if run_id:
            return f"run:{run_id}"
        return f"thread:{thread_id}" if thread_id else ""

    def _key(self, call: Any, kwargs: dict[str, Any]) -> tuple[str, str, str] | None:
        name = str(getattr(call, "name", "") or "")
        if name not in CACHEABLE_TOOLS:
            return None
        scope = self._scope(name, kwargs)
        if not scope:
            return None
        arguments = getattr(call, "arguments", None) or {}
        try:
            fingerprint = extract_fingerprint(name, arguments)
        except Exception:  # noqa: BLE001 — 指纹异常退化为"不缓存"，不影响执行
            return None
        return (scope, name, fingerprint)

    async def execute_one(self, call: Any, **kwargs: Any):
        key = self._key(call, kwargs)
        if key is None:
            return await self._inner.execute_one(call, **kwargs)
        cached = self._cache.get(key)
        if cached is not None:
            self.cache_hits += 1
            return self._mark_hit(cached, call)
        result = await self._inner.execute_one(call, **kwargs)
        if bool(getattr(result, "ok", False)):
            if len(self._cache) >= self._max_entries:
                # 满则整体清空（FIFO 语义会淘汰热条目；清空简单且不会长期膨胀）。
                self._cache.clear()
            self._cache[key] = result
        return result

    async def execute_parallel(self, calls: list[Any], **kwargs: Any):
        """并行批次也走缓存，且**同批内重复调用只真正执行一次**。

        内层 ``execute_parallel`` 不经过本包装器；若直接 gather 全部调用，
        同批重复的调用会并发 miss（审核 2026-11-02 P1：动机场景就是单轮
        22 次地图搜索，全部同批）。这里先把首次出现的调用并发执行，再把
        同批重复的调用放到第二批（此时缓存已写入，直接命中）。
        """
        if not calls:
            return []
        on_result = kwargs.pop("on_result", None)
        seen: set[tuple[str, str, str]] = set()
        unique: list[tuple[int, Any]] = []
        repeated: list[tuple[int, Any]] = []
        for index, call in enumerate(calls):
            key = self._key(call, kwargs)
            if key is not None and key in seen:
                repeated.append((index, call))
                continue
            if key is not None:
                seen.add(key)
            unique.append((index, call))
        results: dict[int, Any] = {}

        async def _one(index: int, call: Any) -> None:
            result = await self.execute_one(call, **kwargs)
            if on_result is not None:
                on_result(result)
            results[index] = result

        await asyncio.gather(*(_one(index, call) for index, call in unique))
        if repeated:
            await asyncio.gather(*(_one(index, call) for index, call in repeated))
        return [results[index] for index in range(len(calls))]

    def _mark_hit(self, cached: Any, call: Any):
        """返回结果副本：改 tool_call_id 并标注缓存命中（dict 结果才标注）。"""
        content = getattr(cached, "content", None)
        if isinstance(content, dict):
            content = copy.deepcopy(content)
            content["cache_hit"] = True
            content["cache_note"] = "同一查询在本次运行内已执行，结果复用，无需重复调用"
        try:
            return replace(cached, tool_call_id=getattr(call, "tool_call_id", ""),
                           content=content)
        except TypeError:  # 非 dataclass 结果：放弃复用，走真实执行由调用方决定
            return cached

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)
