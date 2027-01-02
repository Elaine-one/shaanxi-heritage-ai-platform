# -*- coding: utf-8 -*-
"""高德请求节流（REST 与 MCP 共用同一 key 的节奏）。

同一进程/事件循环内按最小间隔串行化请求起点，避免模型一批并行调用
瞬间打满高德 QPS（CUQPS_HAS_EXCEEDED_THE_LIMIT）。状态按事件循环隔离，
避免模块级 asyncio.Lock 绑定到已关闭的 loop。
"""
from __future__ import annotations

import asyncio
import time
import weakref
from contextlib import asynccontextmanager

__all__ = ["MIN_REQUEST_INTERVAL_SECONDS", "amap_request_slot", "throttle_state"]

MIN_REQUEST_INTERVAL_SECONDS = 0.35
_states: "weakref.WeakKeyDictionary[object, dict]" = weakref.WeakKeyDictionary()


def throttle_state() -> dict:
    loop = asyncio.get_running_loop()
    state = _states.get(loop)
    if state is None:
        state = {"lock": asyncio.Lock(), "last": 0.0}
        _states[loop] = state
    return state


@asynccontextmanager
async def amap_request_slot(interval: float = MIN_REQUEST_INTERVAL_SECONDS):
    """串行持有请求槽：等待距上次起点至少 interval 秒，执行完后更新时间。"""
    state = throttle_state()
    async with state["lock"]:
        wait = float(interval) - (time.monotonic() - state["last"])
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            yield
        finally:
            state["last"] = time.monotonic()
