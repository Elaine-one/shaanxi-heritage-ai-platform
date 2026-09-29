# -*- coding: utf-8 -*-
"""B03 runtime 测试替身（fake model / fake tool）。

仅用于确定性驱动受控循环测试；**绝不调用真实模型/工具**。文件名不以
``test_`` 开头，不会被 pytest 收集为测试。
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

from Agent.core.contracts import MessageReference, ToolDescriptor, new_run_id
from Agent.runtime import AsyncTool, ModelRequest, ModelResponse, RuntimeModel, ToolCallRequest
from Agent.runtime.tool_catalog import StaticToolCatalog
from Agent.runtime.tools import ToolExecutor
from Agent.threads.memory_repository import (
    InMemoryThreadRepository,
    InMemoryTranscriptRepository,
)
from Agent.threads.models import MessageRole, ThreadMetadata, TranscriptMessage

__all__ = [
    "FakeModel",
    "GatedModel",
    "make_tool",
    "make_descriptor",
    "catalog_for_executor",
    "SeededTranscriptContext",
]


def catalog_for_executor(executor: ToolExecutor) -> StaticToolCatalog:
    """构造与 executor 工具表内容一致的目录（B07-C4 接线配套替身）。

    descriptor 经 executor 公共接口镜像（``names``/``get_descriptor``），
    使目录过滤语义与可执行工具表保持同步；available=False 等元数据原样
    保留（过滤行为在 loop/catalog 层如实发生）。
    """
    return StaticToolCatalog([
        executor.get_descriptor(name) for name in executor.names()
    ])


class FakeModel(RuntimeModel):
    """确定性脚本化模型：按步数返回预设响应，供循环测试驱动。

    - ``script``：每步返回一个 ``ModelResponse``（按调用顺序消费）；
    - ``on_step``：可选的异步钩子，观察每步输入（供断言用）。
    """

    def __init__(
        self,
        script: list[ModelResponse],
        on_step: Callable[[ModelRequest], None] | None = None,
    ) -> None:
        self._script = list(script)
        self._cursor = 0
        self.on_step = on_step

    async def step(self, request: ModelRequest) -> ModelResponse:
        if self.on_step is not None:
            self.on_step(request)
        if self._cursor >= len(self._script):
            # 脚本耗尽：默认直接结束（防御，正常测试应预先给足脚本）。
            return ModelResponse(content="", done=True)
        response = self._script[self._cursor]
        self._cursor += 1
        return response

    @property
    def steps_taken(self) -> int:
        return self._cursor


class GatedModel(RuntimeModel):
    """可控阻塞模型：step 先置 ``entered`` 再在 ``gate`` 上等待，放行后才
    返回预设响应（供跨实例取消传播等并发窗口测试精确控制时序）。

    事件须在与执行循环相同的事件循环内 wait（创建可在循环外，Python 3.10+
    的 ``asyncio.Event`` 在 wait 时才绑定循环）。
    """

    def __init__(self, response: ModelResponse) -> None:
        self._response = response
        self.entered = asyncio.Event()
        self.gate = asyncio.Event()
        self.consumed = False

    async def step(self, request: ModelRequest) -> ModelResponse:
        self.entered.set()
        await self.gate.wait()
        self.consumed = True
        return self._response


def make_descriptor(
    name: str,
    *,
    available: bool = True,
    retryable: bool = False,
    idempotent: bool = False,
    timeout_seconds: int = 10,
    input_schema: dict[str, Any] | None = None,
) -> ToolDescriptor:
    return ToolDescriptor(
        name=name,
        description=f"测试工具 {name}",
        input_schema=input_schema or {"type": "object"},
        timeout_seconds=timeout_seconds,
        retryable=retryable,
        idempotent=idempotent,
        available=available,
    )


def make_tool(
    name: str,
    func: Callable[..., Awaitable[Any]],
    *,
    available: bool = True,
    retryable: bool = False,
    idempotent: bool = False,
    timeout_seconds: int = 10,
    input_schema: dict[str, Any] | None = None,
) -> AsyncTool:
    return AsyncTool(
        descriptor=make_descriptor(
            name,
            available=available,
            retryable=retryable,
            idempotent=idempotent,
            timeout_seconds=timeout_seconds,
            input_schema=input_schema,
        ),
        func=func,
    )


def tool_call(call_id: str, name: str, **arguments: Any) -> ToolCallRequest:
    return ToolCallRequest(tool_call_id=call_id, name=name, arguments=arguments)


class SeededTranscriptContext:
    """seed 同 Thread 授权历史并暴露接线好的 resolver（B07-C4 修正批次）。

    正文唯一真相源是 InMemory Transcript 仓储（owner 实现的真实路径）；
    ``refs`` 与已追加消息一一对应，供 ``ContextRequest.recent_window_refs``
    与 resolver 反例测试构造。不复制、不缓存对话正文。
    """

    def __init__(self, *, thread_id: str, actor_user_id: str = "u1") -> None:
        self.thread_id = thread_id
        self.actor_user_id = actor_user_id
        self.thread_repo = InMemoryThreadRepository()
        self.transcript_repo = InMemoryTranscriptRepository()
        self.thread_repo.create(
            ThreadMetadata(thread_id=thread_id, user_id=actor_user_id)
        )
        self.refs: list[MessageReference] = []

    def append(self, role: str, content: str) -> MessageReference:
        message = TranscriptMessage(
            message_id=f"msg-{new_run_id()}-seed",
            thread_id=self.thread_id,
            sequence=len(self.refs) + 1,
            role=MessageRole(role),
            content=content,
        )
        self.transcript_repo.append(message)
        ref = MessageReference(
            thread_id=self.thread_id, message_id=message.message_id
        )
        self.refs.append(ref)
        return ref

    def resolver(self):
        from Agent.context.transcript_resolver import OwnerBoundTranscriptResolver

        return OwnerBoundTranscriptResolver(
            thread_repo=self.thread_repo, transcript_repo=self.transcript_repo,
        )
