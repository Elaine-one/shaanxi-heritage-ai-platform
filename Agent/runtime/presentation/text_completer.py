# -*- coding: utf-8 -*-
"""模型纯文本调用适配器。

把既有 :class:`ModelProvider` 收窄成「给一段提示词、拿回一段文本」的最小
接口，供**不涉及工具调用**的编排内步骤使用（出发地歧义仲裁、行程叙述
撰写）。这些步骤是管线内的辅助判断，不需要 ReAct 循环，也不应该走
Harness 的 Run 生命周期。

边界：

- **零工具**（``tools=()``）：调用方拿到的只有文本，模型无法借工具产生
  副作用；
- **失败即抛**（由调用方决定降级）：本层不吞异常、不做重试——上游的
  ``ModelProvider`` 已实现有界重试；调用方必须对失败有明确的降级路径
  （歧义仲裁失败 → 如实呈现歧义；叙述失败 → 回退确定性文案）；
- **不读 env**：provider 由组合根显式注入。
"""

from __future__ import annotations

import asyncio

from Agent.runtime.models.auxiliary_model import AuxiliaryOutputUnavailable
from Agent.runtime.models.model_capabilities import resolve_provider_output_tokens
from Agent.runtime.model_provider import (
    ModelCallMessage,
    ModelCallRequest,
    ModelProvider,
    ModelStreamDone,
    ModelStreamTextDelta,
)

__all__ = ["ModelStreamTextCompleter", "ModelTextCompleter"]


class ModelTextCompleter:
    """``ModelProvider`` → 纯文本补全（无工具、单轮）。"""

    def __init__(self, provider: ModelProvider, *, content_tokens: int = 4096) -> None:
        self._provider = provider
        #: 业务可见内容预算（默认 4096）；推理预留由模型能力层叠加。
        self._content_tokens = content_tokens
        #: correlation 标识的最小占位（canonical ID 形态；本层无 Run 上下文）
        self._correlation = "planning-aux"

    @property
    def available(self) -> bool:
        return self._provider is not None

    async def __call__(self, prompt: str, *, system: str = "") -> str:
        """执行一次单轮补全并返回文本（失败抛异常，由调用方降级）。"""
        messages: list[ModelCallMessage] = []
        if system:
            messages.append(ModelCallMessage(role="system", content=system))
        messages.append(ModelCallMessage(role="user", content=prompt))
        result = await self._provider.complete(ModelCallRequest(
            messages=tuple(messages),
            tools=(),
            run_id=self._correlation,
            thread_id=self._correlation,
            max_output_tokens=resolve_provider_output_tokens(
                self._provider, self._content_tokens),
        ))
        if getattr(result, "finish_reason", None) == "length":
            raise AuxiliaryOutputUnavailable("output_truncated")
        content = getattr(result, "content", "")
        return content if isinstance(content, str) else ""

    async def aclose(self) -> None:
        """交还所有权：不关闭注入的 provider（其生命周期由组合根持有）。"""
        return None


class ModelStreamTextCompleter:
    """流式纯文本补全（长输出的叙述层专用）。

    为什么不直接复用 :class:`ModelTextCompleter`：真实 provider 对长
    输出的**解码耗时**波动大，而非流式调用的读取超时
    （``LLM_TIMEOUT_SECONDS``）约束的是「整个
    响应到达前的等待」——慢解码必然超时。流式分块持续到达，读取超时
    只约束**分块间隔**，解码再慢也不会误杀。

    其余边界与 :class:`ModelTextCompleter` 一致：零工具、单轮、失败即抛、
    不读 env。额外兜底：整体时长受 :data:`STREAM_DEADLINE_SECONDS` 约束
    （与 Run 墙钟同量级）——provider 停滞（分块间隔超读取超时）或总量
    超限都归失败，由调用方降级。
    """

    #: 流式补全的整体时长上限（秒）。正常解码远低于此值；兜住病态情况。
    STREAM_DEADLINE_SECONDS = 300.0

    def __init__(self, provider: ModelProvider, *, content_tokens: int = 4096) -> None:
        self._provider = provider
        self._content_tokens = content_tokens
        self._correlation = "planning-aux"

    @property
    def available(self) -> bool:
        return self._provider is not None

    async def __call__(self, prompt: str, *, system: str = "") -> str:
        messages: list[ModelCallMessage] = []
        if system:
            messages.append(ModelCallMessage(role="system", content=system))
        messages.append(ModelCallMessage(role="user", content=prompt))
        request = ModelCallRequest(
            messages=tuple(messages),
            tools=(),
            run_id=self._correlation,
            thread_id=self._correlation,
            max_output_tokens=resolve_provider_output_tokens(
                self._provider, self._content_tokens),
        )
        chunks: list[str] = []
        truncated = False
        async with asyncio.timeout(self.STREAM_DEADLINE_SECONDS):
            async for frame in self._provider.stream(request):
                if isinstance(frame, ModelStreamTextDelta):
                    chunks.append(frame.text)
                elif isinstance(frame, ModelStreamDone) and frame.finish_reason == "length":
                    truncated = True
        if truncated:
            raise AuxiliaryOutputUnavailable("output_truncated")
        return "".join(chunks)

    async def aclose(self) -> None:
        """交还所有权：不关闭注入的 provider（其生命周期由组合根持有）。"""
        return None
