# -*- coding: utf-8 -*-
"""UserMemory 的 BaseStore 实现。

为什么用 ``BaseStore`` 而不是自建持久化：lib 已提供 namespace 隔离、TTL、
语义检索与多后端（InMemory/Postgres/Redis）。本适配器只把
:class:`UserMemoryFact` 映射到 ``BaseStore`` 的 key-value 形状，**不改变
``UserMemory`` 协议**——既有消费者（context_binding → memory_facts）与
契约测试（``isinstance(x, UserMemory)``）都无需改动。

Namespace 约定：``("users", user_id, "memory")``——按用户隔离、跨 Thread
共享（长期记忆的定义）；Thread 删除时按 provenance 回收该 Thread 来源的
事实（``retract_thread_facts``），其余事实不随 Thread 删除。provenance
校验与删除重评估由上层负责，不在本适配器内伪造。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from .protocols import UserMemory, UserMemoryFact

_LOG = logging.getLogger(__name__)

__all__ = ["BaseStoreUserMemory"]


class BaseStoreUserMemory(UserMemory):
    """把 ``UserMemory`` 协议适配到 langgraph ``BaseStore``。

    值以 ``model_dump(mode="json")`` 存储（可跨进程/跨后端序列化）；
    读取时按 ``fact_id`` 去重并保持写入顺序（``list`` 顺序由 store 决定，
    这里按 ``created_at`` 排序保证确定性）。
    """

    def __init__(self, store: Any) -> None:
        if store is None:
            raise ValueError("BaseStoreUserMemory 需要显式 BaseStore")
        self._store = store
        # 组合根在同一事件循环内共享这个记忆实例。BaseStore 没有条件删除，
        # 扫描来源与删键之间不能让另一会话用同一键覆盖为新事实。
        self._mutation_lock = asyncio.Lock()

    @staticmethod
    def _namespace(user_id: str) -> tuple[str, str, str]:
        return ("users", str(user_id), "memory")

    async def get_facts(self, user_id: str) -> list[UserMemoryFact]:
        try:
            # 分页读取全部事实后再按 created_at 排序：旧实现先 limit=500 再
            # 排序，超过 500 条时新写入的偏好会被 store 截断而永久读不到。
            namespace = self._namespace(user_id)
            items: list[Any] = []
            offset = 0
            page = 500
            while True:
                batch = await self._store.asearch(namespace, limit=page, offset=offset)
                if not batch:
                    break
                items.extend(batch)
                if len(batch) < page:
                    break
                offset += page
        except Exception:  # noqa: BLE001 — store 不可用等于"没有可加载记忆"
            # 记忆是增强项：读取失败不得让 Run 失败（与既有 retrieval 降级
            # 语义一致），但**必须留痕**——否则后端配错会永久静默。
            _LOG.warning("user memory store 不可读，本次按无记忆继续（user=%s）",
                         user_id, exc_info=True)
            return []
        facts: list[UserMemoryFact] = []
        seen: set[str] = set()
        for item in items:
            value = getattr(item, "value", None)
            if not isinstance(value, dict):
                continue
            try:
                fact = UserMemoryFact.model_validate(value)
            except Exception:  # noqa: BLE001 — 单条损坏跳过，不污染整批
                _LOG.warning("user memory 条目损坏已跳过（fact_id=%r）",
                             value.get("fact_id"), exc_info=True)
                continue
            if fact.fact_id in seen:
                continue
            seen.add(fact.fact_id)
            facts.append(fact)
        facts.sort(key=lambda f: (f.created_at, f.fact_id))
        return facts

    async def put_fact(self, fact: UserMemoryFact) -> UserMemoryFact:
        namespace = self._namespace(fact.user_id)
        async with self._mutation_lock:
            item = await self._store.aget(namespace, fact.fact_id)
            if item is not None:
                current = UserMemoryFact.model_validate(item.value)
                if not fact.supersedes(current):
                    return current
            await self._store.aput(namespace, fact.fact_id, fact.model_dump(mode="json"))
            return fact

    async def retract_thread_facts(self, user_id: str, thread_id: str) -> int:
        """删除该用户下 provenance 指向已删除 Thread 的事实，返回删除条数。

        按用户命名空间定点回收（不遍历其他用户）：先分页 collected 全部
        命中 key 再统一删除，避免边删边分页的 offset 漂移漏项。
        """
        if not user_id or not thread_id:
            return 0
        async with self._mutation_lock:
            return await self._retract_thread_facts(user_id, thread_id)

    async def _retract_thread_facts(self, user_id: str, thread_id: str) -> int:
        namespace = self._namespace(user_id)
        keys: list[str] = []
        offset = 0
        page = 500
        while True:
            items = await self._store.asearch(namespace, limit=page, offset=offset)
            if not items:
                break
            for item in items:
                value = getattr(item, "value", None)
                if isinstance(value, dict) and value.get("source_thread_id") == thread_id:
                    keys.append(item.key)
            if len(items) < page:
                break
            offset += page
        for key in keys:
            await self._store.adelete(namespace, key)
        return len(keys)
