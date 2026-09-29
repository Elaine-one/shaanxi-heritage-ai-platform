# -*- coding: utf-8 -*-
"""Runtime Event 投影（正式规格 §8 / D-10）。

Harness 产生语义事件并写入 B01 ``RuntimeEventStore``；store 分配 Run 内
单调 ``event_id``，事件 append-only、可通过 ``after_event_id`` 续传读取。
本模块只做语义事件到 store 的写入投影；SSE 序列化、Last-Event-ID HTTP
处理属 B06 adapter。
"""

from __future__ import annotations

from typing import Any

from Agent.core.contracts import EventType, RuntimeEvent, RuntimeEventStore, utc_now

__all__ = ["RuntimeEventProjector"]


class RuntimeEventProjector:
    """把 Harness 语义事件投影进 RuntimeEventStore（B01 协议）。"""

    def __init__(self, store: RuntimeEventStore) -> None:
        self._store = store

    def emit(
        self,
        *,
        run_id: str,
        thread_id: str,
        type: EventType,
        payload: dict[str, Any] | None = None,
        correlation_id: str | None = None,
    ) -> RuntimeEvent:
        """写入一个语义事件并返回已分配 event_id 的不可变副本。"""
        return self._store.append(
            RuntimeEvent(
                run_id=run_id,
                thread_id=thread_id,
                type=type,
                timestamp=utc_now(),
                payload=payload or {},
                correlation_id=correlation_id,
            )
        )

    def list_after(
        self,
        run_id: str,
        after_event_id: int = 0,
    ) -> list[RuntimeEvent]:
        """按 event_id 升序返回游标之后的事件（有限续传语义，D-09）。"""
        return list(self._store.list_events(run_id, after_event_id))
