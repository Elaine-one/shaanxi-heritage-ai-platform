# -*- coding: utf-8 -*-
"""Personalization 边界。

用户资料与带来源追溯的记忆。
依赖方向：``personalization → core.contracts`` 单向。
本包提供协议与内存测试实现；真实长期记忆 backend 由后续实现提供。
"""

from .memory_impl import InMemoryUserMemory
from .protocols import UserMemory, UserMemoryFact

__all__ = ["UserMemoryFact", "UserMemory", "InMemoryUserMemory"]
