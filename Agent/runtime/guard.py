# -*- coding: utf-8 -*-
"""单 Thread 并发守卫（正式规格 §4/§11 / D-11）。

同一 Thread 同时只允许一个 nonterminal Run；并发请求返回 ``THREAD_BUSY``。
守卫以 ``thread_id`` 为键，内存实现仅测试用；生产持久化协调元数据
（run_id/state/lease/stale detection）属 B06，本模块不伪装 durable。
"""

from __future__ import annotations

import threading

from Agent.core.contracts import ErrorCode

from .errors import HarnessRuntimeError

__all__ = ["ThreadRunGuard"]


class ThreadRunGuard:
    """进程内 thread → 占用 run_id 的守卫（测试实现）。

    语义：
    - ``acquire(thread_id, run_id)``：若已被占用，抛 ``THREAD_BUSY``；
    - ``release(thread_id)``：幂等释放；
    - 若 thread 已被删除（B02 ThreadStatus.DELETED），拒绝新 Run 由
      harness 层在 start_run 检查（guard 只管并发，不管理生命周期）。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._owner: dict[str, str] = {}

    def acquire(self, thread_id: str, run_id: str) -> None:
        """登记 run_id 为 thread 的占用者；已被占用则抛 THREAD_BUSY。"""
        with self._lock:
            existing = self._owner.get(thread_id)
            if existing is not None and existing != run_id:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.THREAD_BUSY,
                    # message 固定文案：不回显请求标识原文；占用 Run 经
                    # details.active_run_id（服务端生成标识）传递（B07-C3.3）
                    message="对话正被另一个运行占用",
                    details={"thread_id": thread_id, "active_run_id": existing},
                )
            self._owner[thread_id] = run_id

    def release(self, thread_id: str, run_id: str | None = None) -> None:
        """释放占用；幂等。``run_id`` 非空时仅当 owner 匹配才释放。"""
        with self._lock:
            owner = self._owner.get(thread_id)
            if owner is None:
                return
            if run_id is not None and owner != run_id:
                return  # 非本人占用，不越权释放
            self._owner.pop(thread_id, None)

    def is_occupied(self, thread_id: str) -> bool:
        with self._lock:
            return thread_id in self._owner

    def owner_run(self, thread_id: str) -> str | None:
        with self._lock:
            return self._owner.get(thread_id)

    def clear(self) -> None:
        """清空（测试隔离用）。"""
        with self._lock:
            self._owner.clear()
