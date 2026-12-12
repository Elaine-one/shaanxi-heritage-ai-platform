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

import asyncio
import json
from dataclasses import asdict
from typing import Any, AsyncIterator

from fastapi import Request

from Agent.core.contracts import HarnessRuntimeError, RuntimeEvent
from Agent.orchestration.knowledge_answer import KnowledgeAnswerService

__all__ = ["LastEventId", "knowledge_answer_events", "sse_events"]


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
    return f"id: {event.event_id}\n" + _encode_frame(event.type.value, data)


def _encode_frame(event_type: str, data: dict[str, Any]) -> str:
    return f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def knowledge_answer_events(
    service: KnowledgeAnswerService, question: str, previous_turns: tuple[tuple[str, str], ...],
) -> AsyncIterator[str]:
    """Project one anonymous answer. The request owns the model task and its cancellation."""
    deltas: asyncio.Queue[str | None] = asyncio.Queue()

    async def produce():
        try:
            return await service.answer(question=question, previous_turns=previous_turns,
                                        on_delta=deltas.put_nowait)
        finally:
            deltas.put_nowait(None)

    task = asyncio.create_task(produce())
    try:
        while (delta := await deltas.get()) is not None:
            yield _encode_frame("content_delta", {"delta": delta})
        answer = await task
        yield _encode_frame("done", asdict(answer))
    except HarnessRuntimeError as exc:
        yield _encode_frame("error", exc.error.model_dump(mode="json"))
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def sse_events(
    harness,
    run_id: str,
    after_event_id: int,
    *,
    heartbeat_interval: float = 20.0,
) -> AsyncIterator[str]:
    """从 harness.stream_events 产出 SSE 文本流；terminal/连接取消时终止。

    run 存在性已在路由层预校验（未知 Run → 统一 HTTP 404），generator 内
    不再抛 HTTPException（避免 response 已启动后无法改状态码）。

    **空闲心跳（P4 真机修正）**：Run 挂起等用户 / 长思考 / 慢工具期间，
    SSE 可能长时间零字节——任何中间代理都会按读超时掐断连接（真机
    2026-10-16：nginx `proxy_read_timeout 300s` 掐断等待中的 SSE，用户
    迟些回答后 run 服务端正常恢复，但前端订阅已死，"正在继续…"永久
    空转）。这里每 ``heartbeat_interval`` 秒发一条 SSE 注释行（``: ping``），
    EventSource 按规范忽略注释，但连接上始终有数据，代理不再掐断。
    """
    queue: asyncio.Queue[Any] = asyncio.Queue()

    async def _pump() -> None:
        try:
            async for event in harness.stream_events(run_id, after_event_id):
                queue.put_nowait(event)
        except BaseException as exc:  # noqa: BLE001 — 原样转交消费端语义
            queue.put_nowait(exc)
        finally:
            queue.put_nowait(None)  # 结束哨兵：tail 终止（terminal/不可达）

    pump = asyncio.ensure_future(_pump())
    try:
        while True:
            try:
                item = await asyncio.wait_for(
                    queue.get(), timeout=heartbeat_interval,
                )
            except asyncio.TimeoutError:
                yield ": ping\n\n"
                continue
            if isinstance(item, BaseException):
                raise item
            if item is None:
                return
            if not harness.is_thread_active(item.thread_id):
                return  # revocation wins over already-queued frames
            yield _sse_frame(item)
            if item.type.value == "done":
                return
            if item.type.value == "error":
                return
    finally:
        pump.cancel()
