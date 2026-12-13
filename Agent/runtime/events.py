# -*- coding: utf-8 -*-
"""Runtime Event 投影。

Harness 产生语义事件并写入 ``RuntimeEventStore``；store 分配 Run 内单调
``event_id``，事件 append-only、可通过 ``after_event_id`` 续传读取。
本模块只做语义事件到 store 的写入投影；SSE 序列化与 Last-Event-ID HTTP
处理属 ``api_v1`` adapter。
"""

from __future__ import annotations

from typing import Any

from Agent.core.contracts import EventType, RuntimeEvent, RuntimeEventStore, utc_now

__all__ = ["RuntimeEventProjector"]


def project_done_once(projector, *, run_id, thread_id, payload=None):
    """Completion projection belongs after its owner has committed success."""
    return projector.emit(run_id=run_id, thread_id=thread_id, type=EventType.DONE, payload=payload or {})


class RuntimeEventProjector:
    """把 Harness 语义事件投影进 RuntimeEventStore。"""

    def __init__(self, store: RuntimeEventStore, *, stage=None) -> None:
        self._store = store
        self._stage = dict(stage or {})

    def with_stage(self, identity, node, attempt):
        return RuntimeEventProjector(self._store, stage={"execution_stage_id": identity,
            "execution_stage": node, "execution_attempt_id": attempt})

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
                payload={**(payload or {}), **self._stage} if type in {
                    EventType.MODEL_USAGE, EventType.CONTEXT_STATUS, EventType.CONTENT_DELTA,
                    EventType.TOOL_CALL, EventType.TOOL_RESULT} else payload or {},
                correlation_id=correlation_id,
            )
        )

    def list_after(
        self,
        run_id: str,
        after_event_id: int = 0,
    ) -> list[RuntimeEvent]:
        """按 event_id 升序返回游标之后的事件（有限续传语义）。"""
        return list(self._store.list_events(run_id, after_event_id))
