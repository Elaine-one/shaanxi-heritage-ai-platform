# -*- coding: utf-8 -*-
"""Personalization 边界。

用户资料与带来源追溯的记忆。
依赖方向：``personalization → core.contracts`` 单向。
本包提供用户记忆协议与内存测试替身，生产实现归 Agent 持久层管理。
"""

from .memory_impl import InMemoryUserMemory
from .protocols import UserMemory, UserMemoryFact

__all__ = ["UserMemoryFact", "UserMemory", "InMemoryUserMemory"]
