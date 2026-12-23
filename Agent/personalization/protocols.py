# -*- coding: utf-8 -*-
"""Personalization / UserMemory 最小协议。"""
from __future__ import annotations

from typing import Protocol, runtime_checkable

from Agent.core.contracts.memory import UserMemoryFact

__all__ = ["UserMemoryFact", "UserMemory"]


@runtime_checkable
class UserMemory(Protocol):
    """长期用户记忆协议（仅 profile/偏好事实，不保存对话原文）。"""

    async def get_facts(self, user_id: str) -> list[UserMemoryFact]:
        """返回用户 profile 事实。"""
        ...  # pragma: no cover

    async def put_fact(self, fact: UserMemoryFact) -> UserMemoryFact:
        """写入一个带 provenance 的 fact。"""
        ...  # pragma: no cover

    async def retract_thread_facts(self, user_id: str, thread_id: str) -> int:
        """回收该用户下 provenance 指向已删除 Thread 的事实，返回删除条数。

        Thread 删除生命周期的一部分：不实现的存储会在删除时被跳过并
        记入删除账本，因此新实现必须提供，否则事实静默残留。
        """
        ...  # pragma: no cover
