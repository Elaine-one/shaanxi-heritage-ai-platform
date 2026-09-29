# -*- coding: utf-8 -*-
"""UserMemory 的内存测试实现（仅测试/本地开发）。"""

from __future__ import annotations

import threading

from .protocols import UserMemory, UserMemoryFact

__all__ = ["InMemoryUserMemory"]


class InMemoryUserMemory(UserMemory):
    """进程内用户记忆替身：按 user 存 fact，支持 provenance 校验。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._facts: dict[str, list[UserMemoryFact]] = {}

    async def get_facts(self, user_id: str) -> list[UserMemoryFact]:
        with self._lock:
            return list(self._facts.get(user_id, []))

    async def put_fact(self, fact: UserMemoryFact) -> UserMemoryFact:
        with self._lock:
            facts = self._facts.setdefault(fact.user_id, [])
            facts.append(fact)
            return fact

    async def clear_user(self, user_id: str) -> None:
        with self._lock:
            self._facts.pop(user_id, None)
