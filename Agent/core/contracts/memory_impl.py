# -*- coding: utf-8 -*-
"""v1.0 契约的内存测试替身（仅测试与本地开发；禁止生产使用）。

in-memory checkpointer 仅允许用于测试。本模块提供的实现不持久化、不跨
进程、不承担任何生产职责；生产实现位于
``Agent/infrastructure/persistence``，由组合根显式注入。

设计要点：
- ``InMemoryRuntimeEventStore`` 按 Run 维护单调 ``event_id``（从 1 开始），
  ``append`` 返回分配了 id 的不可变副本，并对 DONE 按 Run 去重；
  ``list_events`` 支持 ``after_event_id`` 游标（有限事件续传语义）；
- ``InMemoryCheckpointProvider`` 以"最后一次写入为准"保存状态，version
  单调递增；无历史栈（rollback 不在当前范围）。
"""

from __future__ import annotations

import threading
from typing import Any

from .events import RuntimeEvent, utc_now
from .enums import EventType
from .protocols import CheckpointRecord

__all__ = ["InMemoryRuntimeEventStore", "InMemoryCheckpointProvider"]


class InMemoryRuntimeEventStore:
    """线程安全的进程内事件存储（测试替身）。

    每个 ``run_id`` 拥有独立递增的 ``event_id`` 序列；与生产事件存储一致，
    DONE 事件按 Run 去重（返回已存在的 DONE，不重复分配 id），同 Run 不同
    Thread 的完成事件视为身份冲突。保留窗口语义不由本替身实现；它保存
    全部事件。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_run: dict[str, list[RuntimeEvent]] = {}
        self._counters: dict[str, int] = {}

    def append(self, event: RuntimeEvent) -> RuntimeEvent:
        """落账事件：分配 Run 内单调 ``event_id``（从 1 开始）；DONE 幂等。"""
        with self._lock:
            if event.type is EventType.DONE:
                prior = next((row for row in self._by_run.get(event.run_id, ()) if row.type is EventType.DONE), None)
                if prior is not None:
                    if prior.thread_id != event.thread_id:
                        raise ValueError("Completion event identity mismatch")
                    return prior
            counter = self._counters.get(event.run_id, 0) + 1
            self._counters[event.run_id] = counter
            stored = event.with_event_id(counter)
            self._by_run.setdefault(event.run_id, []).append(stored)
            return stored

    def list_tool_results(self, run_id: str) -> list[RuntimeEvent]:
        """只返回工具结果事件（与 MySQL 实现同一过滤语义）。"""
        with self._lock:
            events = list(self._by_run.get(run_id, ()))
        return [e for e in events if e.type is EventType.TOOL_RESULT]

    def list_events(
        self,
        run_id: str,
        after_event_id: int = 0,
    ) -> list[RuntimeEvent]:
        """按 ``event_id`` 升序返回游标之后的事件（续传语义）。"""
        with self._lock:
            events = list(self._by_run.get(run_id, ()))
        return [e for e in events if e.event_id > after_event_id]

    def clear(self) -> None:
        """清空（测试隔离用）。"""
        with self._lock:
            self._by_run.clear()
            self._counters.clear()


class InMemoryCheckpointProvider:
    """进程内"最后写入为准"的 checkpoint 存储（测试替身）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._latest: dict[str, CheckpointRecord] = {}
        self._versions: dict[str, int] = {}

    def save(self, thread_id: str, state: dict[str, Any]) -> CheckpointRecord:
        """保存状态；version 形如 ``mem-<n>`` 单调递增。"""
        with self._lock:
            version_no = self._versions.get(thread_id, 0) + 1
            self._versions[thread_id] = version_no
            record = CheckpointRecord(
                thread_id=thread_id,
                version=f"mem-{version_no}",
                state=dict(state),
                created_at=utc_now().isoformat(),
            )
            self._latest[thread_id] = record
            return record

    def load_latest(self, thread_id: str) -> CheckpointRecord | None:
        """返回最新记录；从未保存过返回 ``None``。"""
        with self._lock:
            return self._latest.get(thread_id)

    def delete(self, thread_id: str) -> None:
        """删除指定 Thread 的全部 checkpoint（Thread 删除语义的一部分）。"""
        with self._lock:
            self._latest.pop(thread_id, None)
            self._versions.pop(thread_id, None)

    def clear(self) -> None:
        """清空（测试隔离用）。"""
        with self._lock:
            self._latest.clear()
            self._versions.clear()
