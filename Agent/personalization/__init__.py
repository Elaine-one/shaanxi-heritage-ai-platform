# -*- coding: utf-8 -*-
"""Heritage Agent v1.0 Personalization 边界（B04）。

用户资料与带来源追溯的记忆（正式规格 §7.3 / 决策 D-17）。
依赖方向：``personalization → core.contracts`` 单向；不 import 旧业务模块。
B04 仅提供协议与内存测试实现；真实长期记忆 backend 属后续批次。
"""

from .memory_impl import InMemoryUserMemory
from .protocols import UserMemory, UserMemoryFact

__all__ = ["UserMemoryFact", "UserMemory", "InMemoryUserMemory"]
