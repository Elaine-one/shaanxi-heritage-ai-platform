# -*- coding: utf-8 -*-
"""Run 内工具结果复用（tool result cache，借鉴主流 harness 的做法）。

**解决的真机问题**（2026-11-01 单会话 48 次工具调用、token 预算 409,600 被耗尽）：

- 同一个 ``amap_maps_text_search`` 用「渭南 / 渭南市 / 不传 city」三种写法查
  "华阴老腔"（3 次），同一路线用「华阴 / 陕西省渭南市华阴市」两种写法查（2 次）；
- 指纹归一化（``loop_detection.extract_fingerprint``）解决"认不出是同一查询"，
  本模块解决"认出来之后仍然重复花钱"：**同一次 Run 内，同一归一化查询直接复用
  上一次结果**，不再打 provider、不再落第二条研究记录、不再把同样内容塞回上下文。

边界（fail-safe）：

- 只缓存**只读幂等**工具白名单；写工具（update_draft / edit_working_draft /
  prepare_travel_report 等）永不缓存；
- 只缓存成功结果；失败结果下次照常重试（真机：地图 transient 失败要能重试）；
- 缓存键 = 工具名 + 归一化指纹（与循环检测同源），不做额外模糊匹配；
- record/replay 模式**不启用**（回放要求每次都命中录制序列，缓存会打乱）；
- 命中时返回结果副本并带 ``cache_hit`` 标记，模型能看出"这条是复用"。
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
    "lookup_travel_location", "lookup_travel_weather",
    "lookup_travel_route", "lookup_travel_transit",
    "amap_maps_text_search", "amap_maps_around_search",
    "amap_maps_search_detail",
    "internet_search", "fetch_webpage",
})

#: 缓存上限（防御无界增长；规划 Run 的工具调用上限远小于此）。
_MAX_ENTRIES = 256


class CachingToolExecutor:
    """包装 ``ToolExecutor``：同 Run 内同一归一化查询复用结果。"""

    def __init__(self, inner: Any, *, max_entries: int = _MAX_ENTRIES) -> None:
        self._inner = inner
        self._max_entries = max_entries
        self._cache: dict[tuple[str, str], Any] = {}
        self.cache_hits = 0

    @staticmethod
    def _key(call: Any) -> tuple[str, str] | None:
        name = str(getattr(call, "name", "") or "")
        if name not in CACHEABLE_TOOLS:
            return None
        arguments = getattr(call, "arguments", None) or {}
        try:
            fingerprint = extract_fingerprint(name, arguments)
        except Exception:  # noqa: BLE001 — 指纹异常时退化为"不缓存"，不影响执行
            return None
        return (name, fingerprint)

    async def execute_one(self, call: Any, **kwargs: Any):
        key = self._key(call)
        if key is None:
            return await self._inner.execute_one(call, **kwargs)
        cached = self._cache.get(key)
        if cached is not None:
            self.cache_hits += 1
            return self._mark_hit(cached, call)
        result = await self._inner.execute_one(call, **kwargs)
        if bool(getattr(result, "ok", False)) and len(self._cache) < self._max_entries:
            self._cache[key] = result
        return result

    async def execute_parallel(self, calls: list[Any], **kwargs: Any):
        """并行批次也走缓存（内层 execute_parallel 不会经过本包装器）。"""
        if not calls:
            return []
        on_result = kwargs.pop("on_result", None)

        async def _one(call: Any):
            result = await self.execute_one(call, **kwargs)
            if on_result is not None:
                on_result(result)
            return result

        return list(await asyncio.gather(*(_one(call) for call in calls)))

    def _mark_hit(self, cached: Any, call: Any):
        """返回结果副本：改 tool_call_id 并标注缓存命中。"""
        content = getattr(cached, "content", None)
        if isinstance(content, dict):
            content = copy.deepcopy(content)
            content["cache_hit"] = True
            content["cache_note"] = "同一查询在本次运行内已执行，结果复用，无需重复调用"
        try:
            return replace(cached, tool_call_id=getattr(call, "tool_call_id", ""),
                           content=content)
        except TypeError:  # 非 dataclass 结果：原样返回，放弃该次复用
            return cached

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)
