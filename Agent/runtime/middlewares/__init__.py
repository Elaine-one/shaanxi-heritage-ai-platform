# -*- coding: utf-8 -*-
"""T2 借鉴件中间件包（方案 §0.12 ②：每个机制独立文件）。

- ``loop_detection`` —— 循环检测（T2-1，deer-flow loop_detection + dsh
  repeat-tool-reminder 重写）；状态由内核持久通道承载，本模块提供纯函数。
- 后续：tool_spill（T2-2 挂载层）/ error_resilience（T2-3）/
  static_prompt（T2-4）/ tool_promotion（T2-5）。
"""

from __future__ import annotations

__all__: list[str] = []
