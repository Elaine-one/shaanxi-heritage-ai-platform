# -*- coding: utf-8 -*-
"""重试退避曲线的单一实现（T1-2/T1-3 共用）。

工具重试（``Agent.runtime.tools``）与模型 provider 重试
（``Agent.runtime.model_provider``）必须用**同一条曲线**：指数增长、±25%
确定性抖动、硬封顶。分散实现早晚会漂移（一处改了一处忘），因此收敛到
本模块，两个调用方各自只决定 ``initial/factor/max_delay`` 的取值来源。
"""
from __future__ import annotations

import hashlib

__all__ = ["jitter_ratio", "retry_delay_seconds"]


def jitter_ratio(key: str, attempt: int) -> float:
    """由 ``(key, attempt)`` 确定性派生的抖动系数（0.75–1.25）。

    不依赖全局随机源：同一调用在测试与回放中永远得到同一序列，同时不同
    调用（不同 key）在同一次重试上错开，避免并发同频重试（惊群）。
    """
    bucket = int(hashlib.sha256(f"{key}:{attempt}".encode()).hexdigest()[:8], 16) % 501
    return 0.75 + bucket / 1000


def retry_delay_seconds(
    attempt: int, *, initial: float, factor: float, max_delay: float,
    key: str = "", jitter: bool = True,
) -> float:
    """第 ``attempt`` 次重试前的等待时长（指数 + 抖动 + 硬封顶）。

    - 指数：``initial * factor ** (attempt - 1)``（attempt 从 1 起）；
    - 抖动：0.75–1.25 倍（见 :func:`jitter_ratio`）；
    - 封顶：抖动**之后**再截断到 ``max_delay``——硬上界恰为配置值，不会
      因抖动溢出（先封顶再抖动会让实际上界变成 1.25×max_delay）。
    """
    base = initial * (factor ** max(0, attempt - 1))
    if jitter:
        base *= jitter_ratio(key, attempt)
    return min(max_delay, base)
