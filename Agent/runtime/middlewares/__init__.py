# -*- coding: utf-8 -*-
"""Harness 执行中间件包。

- ``loop_detection``：重复工具请求的纯函数检测（状态由内核持久化）；
- ``error_resilience``：provider 熔断器（连续失败、恢复窗口、半开探针）；
- ``tool_promotion``：延迟披露工具的晋升状态与未晋升调用校验。
"""

from __future__ import annotations

__all__: list[str] = []
