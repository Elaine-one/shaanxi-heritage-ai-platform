# -*- coding: utf-8 -*-
"""长期记忆的持久 BaseStore 后端（官方 AsyncSqliteStore 的懒初始化包装）。

为什么不用 ``InMemoryStore``：进程重启即丢全部用户偏好，与"长期记忆"
的定义相悖。这里以 langgraph 官方 ``AsyncSqliteStore`` 落盘到既有
``Agent/data/runtime/`` 目录（挂载卷内，与 checkpoint 同居），零新依赖。

为什么懒初始化：组合根是同步构造的，而 ``from_conn_string`` 是异步
上下文管理器。首次读写时在事件循环内建连并 ``setup()``，与既有
``SqliteToolExecutionJournal`` 的使用方式一致；``aclose`` 由组合根的
``async_closeables`` 在关服时回收。初始化失败不伪造成功——异常原样
抛出，由上层（``BaseStoreUserMemory`` 读取侧）按既有语义降级并留痕。

数据布局（与既有存储的分工）：业务库 ``heritage_db``（Django 账号与
内容）、Agent 库 ``heritage_agent_v1``（Thread/Run/事件/计划/报告）
仍是各自权威来源，不合并。本库只存 Agent 本地派生状态中的用户偏好
事实，与 checkpoint、工具日志同属 data/runtime 下的单进程文件状态：
备份随 data 目录整卷，生命周期由 Thread 删除时的 provenance 回收
约束（见 BaseStoreUserMemory.retract_thread_facts）。不单独建 MySQL
表：偏好事实是文档型 KV，低频读写，独立文件库的故障域与恢复粒度
优于给 Agent 库再加一张跨域表。
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import sqlite3

from langgraph.store.sqlite.aio import AsyncSqliteStore

from Agent.core.contracts.limits import CHECKPOINT_DB_ENV

__all__ = ["ManagedAsyncSqliteStore", "default_user_memory_db"]

_USER_MEMORY_DB_ENV = "AGENT_USER_MEMORY_DB"
_DEFAULT_DB = "Agent/data/runtime/user-memory.db"


def _enable_wal(db_path: Path) -> None:
    """用一次性连接把库切到 WAL(文件级持久属性,store 连接随后继承)。"""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.commit()
    finally:
        conn.close()


def default_user_memory_db(env: Any = None) -> str:
    """长期记忆库路径：显式环境变量优先，否则与 checkpoint 同目录固定名。

    文件名固定为 ``user-memory.db``（不从 checkpoint 名派生）：既有部署的
    数据已在该文件，派生改名会把既有事实静默孤儿化。评测/调试需要隔离
    时用 ``AGENT_USER_MEMORY_DB`` 显式指向各自的库，不要改默认文件名。
    """
    source = os.environ if env is None else env
    explicit = (source.get(_USER_MEMORY_DB_ENV) or "").strip()
    if explicit:
        return str(Path(explicit).expanduser().resolve())
    checkpoint = (source.get(CHECKPOINT_DB_ENV) or "").strip()
    if checkpoint:
        return str(Path(checkpoint).with_name("user-memory.db").resolve())
    return str(Path(_DEFAULT_DB).resolve())


class ManagedAsyncSqliteStore:
    """鸭子类型 BaseStore 门面：只提供适配器实际使用的异步方法面。"""

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._store: Any = None
        self._ctx: Any = None
        self._loop: Any = None
        self._lock = asyncio.Lock()

    async def _ensure(self) -> Any:
        # 单事件循环约束:官方 store 的连接绑首次使用的 loop,跨 loop 复用
        # 会静默降级为"无记忆";检测到变化即显式报错,不假装可用。
        loop = asyncio.get_running_loop()
        if self._store is not None:
            if self._loop is not loop:
                raise RuntimeError(
                    "ManagedAsyncSqliteStore 不支持跨事件循环复用"
                    "(检测到与初始化时不同的 loop);请在同一 loop 内使用或重建实例"
                )
            return self._store
        async with self._lock:
            if self._store is not None:
                return self._store
            # setup 成功后才置位就绪;失败退出上下文并复位,允许后续重试,
            # 不把半成品 store 交给并发协程(不依赖底层自动补 setup)。
            # 连接由官方 from_conn_string 独占(手工共享连接会与其事务管理
            # 冲突);WAL 是库文件级持久属性,用一次性连接预先设置后关闭。
            db_path = Path(self._db_path).expanduser().resolve()
            db_path.parent.mkdir(parents=True, exist_ok=True)
            _enable_wal(db_path)
            ctx = AsyncSqliteStore.from_conn_string(str(db_path))
            try:
                store = await ctx.__aenter__()
                await store.setup()
            except BaseException:
                await ctx.__aexit__(None, None, None)
                raise
            self._ctx = ctx
            self._store = store
            self._loop = loop
            return self._store

    async def asearch(self, namespace_prefix: Any, *args: Any, **kwargs: Any) -> Any:
        store = await self._ensure()
        return await store.asearch(namespace_prefix, *args, **kwargs)

    async def aput(self, namespace: Any, key: str, value: Any, *args: Any, **kwargs: Any) -> Any:
        store = await self._ensure()
        return await store.aput(namespace, key, value, *args, **kwargs)

    async def aget(self, namespace: Any, key: str, *args: Any, **kwargs: Any) -> Any:
        store = await self._ensure()
        return await store.aget(namespace, key, *args, **kwargs)

    async def adelete(self, namespace: Any, key: str, *args: Any, **kwargs: Any) -> Any:
        store = await self._ensure()
        return await store.adelete(namespace, key, *args, **kwargs)

    async def alist_namespaces(self, *args: Any, **kwargs: Any) -> Any:
        store = await self._ensure()
        return await store.alist_namespaces(*args, **kwargs)

    async def aclose(self) -> None:
        if self._ctx is not None:
            await self._ctx.__aexit__(None, None, None)
            self._ctx = None
            self._store = None
            self._loop = None
