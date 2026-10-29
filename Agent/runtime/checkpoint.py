# -*- coding: utf-8 -*-
"""运行时执行现场 checkpoint（B07-C23：LangGraph durable interrupt）。

职责边界：本模块只负责**执行现场**的持久化后端——LangGraph
``BaseCheckpointSaver`` 的选型与打开。Run 生命周期真相（状态机、pending
interaction、Thread 守卫、执行租约）仍在各自 owner store（内存
``RunRecord`` / MySQL ``runs`` 表）；两者语义独立，不互相代理：

- 权限/状态校验一律以生命周期 owner 为准（acquire_resume 原子事务）；
- checkpoint 只回答「这一 Run 执行到哪一步、现场是什么」；
- 现场缺失（文件删除/损坏/未落盘）必须 fail-closed（``CHECKPOINT_FAILURE``），
  绝不静默回退为「重新驱动一轮」——那会让 durable 语义名不副实。

backend 选型（部署决策，2026-09-20 用户裁定）：SQLite 文件。多实例跨机
部署需换 Postgres saver，属未来项。
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping

from langgraph.checkpoint.base import BaseCheckpointSaver

__all__ = [
    "CHECKPOINT_DB_ENV",
    "checkpoint_thread_id",
    "execution_scope",
    "open_sqlite_checkpointer",
    "resolve_checkpoint_db",
]

#: SQLite checkpoint 文件路径的环境变量名（未配置 = 内存 saver，仅测试/本地）
CHECKPOINT_DB_ENV = "AGENT_CHECKPOINT_DB"


def checkpoint_thread_id(run_id: str) -> str:
    """Run 的 checkpoint 线程标识（执行现场唯一键）。

    Run 是执行单元：同一 Run 的首次执行与全部 resume 共用一个 checkpoint
    线程，因此恢复能精确回到挂起点；不同 Run 互不串场。
    """
    return f"ckpt:{run_id}"


def execution_scope(*, run_id: str, thread_id: str, actor_user_id: str,
                    journal: str | None) -> dict[str, str | None]:
    """The single execution-ownership scope used by execution and retirement.

    Execution writes this exact mapping into the checkpoint; recovery and
    retirement compare against it instead of maintaining a second shape.
    """
    return {"run_id": run_id, "thread_id": thread_id,
            "actor_user_id": actor_user_id, "journal": journal}


def resolve_checkpoint_db(env: Mapping[str, str] | None = None) -> str | None:
    """从环境读取 SQLite checkpoint 文件路径；未配置返回 ``None``。"""
    source = os.environ if env is None else env
    value = (source.get(CHECKPOINT_DB_ENV) or "").strip()
    return value or None


async def open_sqlite_checkpointer(db_path: str) -> BaseCheckpointSaver:
    """打开 durable SQLite checkpointer（WAL + busy_timeout）。

    必须在事件循环内调用（``AsyncSqliteSaver`` 的异步方法要求 async 上下文；
    同步 ``SqliteSaver`` 与 ``ainvoke`` 不兼容——已实测 NotImplementedError）。
    """
    import aiosqlite
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    conn = await aiosqlite.connect(db_path)
    try:
        await conn.execute("PRAGMA busy_timeout=5000")
        # Two harnesses may open the same site concurrently. SQLite's
        # journal-mode switch cannot always use the busy handler, so retry a
        # bounded number of times while another opener commits the switch.
        last_error = None
        for _ in range(25):
            try:
                await conn.execute("PRAGMA journal_mode=WAL")
                last_error = None
                break
            except Exception as error:
                last_error = error
                try:
                    async with conn.execute("PRAGMA journal_mode") as cursor:
                        row = await cursor.fetchone()
                    if row and str(row[0]).lower() == "wal":
                        last_error = None
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.02)
        if last_error is not None:
            raise last_error
        saver = AsyncSqliteSaver(conn)
        await saver.setup()
    except BaseException:
        await conn.close()
        raise
    return saver
