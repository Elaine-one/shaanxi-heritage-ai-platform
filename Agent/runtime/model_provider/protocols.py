# -*- coding: utf-8 -*-
"""协议 seam：provider 能力声明、HTTP transport 与 provider 接口。

自 ``Agent/runtime/model_provider.py`` 协议 seam 段原样迁移。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from Agent.runtime.model_provider.contracts import (
    ModelCallRequest,
    ModelCallResult,
)

__all__ = [
    "ModelProviderCapabilities",
    "ModelTransport",
    "ModelProvider",
]


# ── 协议 seam ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ModelProviderCapabilities:
    """provider 能力声明（供装配/测试断言；不承载运行语义）。"""

    streaming: bool = False
    tool_calls: bool = False
    usage_reported: bool = False


@runtime_checkable
class ModelTransport(Protocol):
    """HTTP transport seam（provider 格式序列化 + HTTP + 失败类别映射）。"""

    def build_chat_payload(self, request: ModelCallRequest) -> dict[str, Any]:
        """把 canonical 请求序列化为 provider 请求 payload（纯函数）。"""
        ...  # pragma: no cover

    async def complete(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        """执行一次非流式请求，返回 provider 原始 JSON 结构。

        任何 HTTP/网络失败必须抛 :class:`ModelProviderFailureError`（安全
        文案，不携带 URL/密钥/响应正文）。
        """
        ...  # pragma: no cover

    def stream(
        self, payload: Mapping[str, Any]
    ) -> AsyncIterator[Mapping[str, Any]]:
        """执行一次流式请求，逐帧产出 provider 原始 JSON 结构。"""
        ...  # pragma: no cover

    async def aclose(self) -> None:
        """释放持有的 HTTP client（幂等；注入 client 时交还所有权）。"""
        ...  # pragma: no cover


@runtime_checkable
class ModelProvider(Protocol):
    """模型 provider seam（规范化 + 结构校验；测试注入替身的位）。"""

    capabilities: ModelProviderCapabilities

    async def complete(self, request: ModelCallRequest) -> ModelCallResult:
        """执行一次模型调用并返回校验后的结构化结果。"""
        ...  # pragma: no cover

    def stream(
        self, request: ModelCallRequest
    ) -> AsyncIterator[Any]:
        """流式调用，逐个产出 canonical 规范化流事件。"""
        ...  # pragma: no cover

    async def aclose(self) -> None:
        """释放底层资源（幂等）。"""
        ...  # pragma: no cover
