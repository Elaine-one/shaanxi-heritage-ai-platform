# -*- coding: utf-8 -*-
"""Runtime Event 投影。

Harness 产生语义事件并写入 ``RuntimeEventStore``；store 分配 Run 内单调
``event_id``，事件 append-only、可通过 ``after_event_id`` 续传读取。
本模块只做语义事件到 store 的写入投影；SSE 序列化与 Last-Event-ID HTTP
处理属 ``api_v1`` adapter。
"""

from __future__ import annotations

from typing import Any

from Agent.core.contracts import EventType, HarnessRuntimeError, RuntimeEvent, RuntimeEventStore, utc_now
from Agent.core.contracts.events import project_done_once

__all__ = ["RuntimeEventProjector", "project_done_once"]


class RuntimeEventProjector:
    """把 Harness 语义事件投影进 RuntimeEventStore。"""

    def __init__(self, store: RuntimeEventStore, *, stage=None) -> None:
        self._store = store
        self._stage = dict(stage or {})

    def with_stage(self, identity, node, attempt):
        return RuntimeEventProjector(self._store, stage={"execution_stage_id": identity,
            "execution_stage": node, "execution_attempt_id": attempt})

    def emit_error(self, run_id: str, thread_id: str, exc: HarnessRuntimeError,
                   *, pre_loop: bool = False) -> RuntimeEvent:
        """终止事件只公开契约错误和允许客户端识别的恢复信息。"""
        from Agent.core.contracts.execution_archive import ARCHIVE_REASONS
        from Agent.runtime.checkpointing.stage_journal import STAGE_RECOVERY_REASONS
        from Agent.runtime.checkpointing.tool_journal import RECOVERY_REASONS

        details = exc.error.details or {}
        payload = {"code": exc.code.value, "message": exc.error.message}
        reason = details.get("reason")
        if isinstance(reason, str) and reason in (
                RECOVERY_REASONS | STAGE_RECOVERY_REASONS | ARCHIVE_REASONS | {"output_persistence_failed"}):
            payload["reason"] = reason
        elif pre_loop:
            payload["reason"] = "pre_loop_failure"
        for key in ("execution_stage_id", "execution_stage", "execution_attempt_id"):
            if key in details:
                payload[key] = details[key]
        return self.emit(run_id=run_id, thread_id=thread_id, type=EventType.ERROR, payload=payload)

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
