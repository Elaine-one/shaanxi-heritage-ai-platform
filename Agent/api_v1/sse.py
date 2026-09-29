# -*- coding: utf-8 -*-
"""Runtime Event → SSE adapter（B06）。

- ``id:`` 使用 event_id（Run 内单调）；
- ``event:`` 使用稳定 event type；
- ``data:`` 只传安全、可 JSON 序列化 payload（附 run/thread identity，供适配层）；
- Last-Event-ID / after_event_id 续传；同 Run 严格升序、无重复、无内容匹配；
- 正常完成 / 错误 / interaction / tool 事件映射；
- 不把 SSE 作为完整 Transcript 或 Recovery State 的 owner。

durable 边界（如实）：基于 B03 内存 RuntimeEventStore 做有限保留窗口内
replay；不宣称跨进程/跨重启可靠续传。live tail 在 Run 到达 terminal 或
连接取消时终止并释放资源。
"""

from __future__ import annotations

import json
from typing import Any, AsyncIterator

from fastapi import Request

from Agent.core.contracts import RuntimeEvent

__all__ = ["LastEventId", "sse_events"]


_MAX_EVENT_ID = 2**31 - 1  # 安全整数范围上界（事件 ID 远小于此）


async def LastEventId(request: Request) -> int:
    """从 Last-Event-ID header 或 after_event_id 查询参数解析游标（严格校验）。

    规则：
    - 必须是**非负整数**；
    - header 优先于 query（SSE 标准）；两者都提供且不一致 → 422 冲突；
    - 非整数 / 负数 / 空白 / 超出安全整数范围 → 422 VALIDATION_ERROR，
      **不静默回放为 0**；
    - 合法 0 与合法正数保持 replay 语义（仅返回 event_id > cursor）。
    """
    from Agent.core.contracts import ErrorCode
    from Agent.runtime import HarnessRuntimeError

    def _parse(raw: str, source: str) -> int:
        text = raw.strip()
        if not text:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message=f"Last-Event-ID/{source} 为空",
            )
        try:
            value = int(text)
        except ValueError:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message=f"Last-Event-ID/{source} 必须是非负整数",
            )
        if value < 0 or value > _MAX_EVENT_ID:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message=f"Last-Event-ID/{source} 超出有效范围",
            )
        return value

    header_raw = request.headers.get("Last-Event-ID")
    query_raw = request.query_params.get("after_event_id")
    if header_raw is not None and query_raw is not None:
        header_value = _parse(header_raw, "header")
        query_value = _parse(query_raw, "query")
        if header_value != query_value:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="Last-Event-ID header 与 after_event_id query 冲突",
            )
        return header_value  # 一致则取之
    if header_raw is not None:
        return _parse(header_raw, "header")
    if query_raw is not None:
        return _parse(query_raw, "query")
    return 0


def _sse_frame(event: RuntimeEvent) -> str:
    """把 RuntimeEvent 序列化为单条 SSE 帧（安全 payload + run/thread identity）。"""
    data: dict[str, Any] = dict(event.payload or {})
    data.setdefault("run_id", event.run_id)
    data.setdefault("thread_id", event.thread_id)
    lines = [
        f"id: {event.event_id}",
        f"event: {event.type.value}",
        f"data: {json.dumps(data, ensure_ascii=False)}",
    ]
    return "\n".join(lines) + "\n\n"


async def sse_events(
    harness,
    run_id: str,
    after_event_id: int,
) -> AsyncIterator[str]:
    """从 harness.stream_events 产出 SSE 文本流；terminal/连接取消时终止。

    run 存在性已在路由层预校验（未知 Run → 统一 HTTP 404），generator 内
    不再抛 HTTPException（避免 response 已启动后无法改状态码）。
    """
    async for event in harness.stream_events(run_id, after_event_id):
        yield _sse_frame(event)
        if event.type.value == "done":
            return
        if event.type.value == "error":
            return
