# -*- coding: utf-8 -*-
"""模型能力配置：把隐藏推理开销与业务可见输出预算分开。

推理型模型的 ``max_tokens`` / ``completion_tokens`` 同时包含隐藏推理与
可见正文。业务调用方只声明可见内容预算（问答、标题、摘要、主 Agent
单步），由本模块按模型能力换算成 provider 侧输出上限与预扣口径。

能力来源是本项目显式的 ``LLM_*`` 配置（``LLM_CONTEXT_WINDOW_TOKENS``、
``LLM_MAX_TOKENS``、``LLM_REASONING_EFFORT``、``LLM_REASONING_RESERVE_TOKENS``），
不依赖 models.dev 对自定义网关模型名的识别。LangChain 的 ``ModelProfile``
是 beta TypedDict，这里只做字段投影（供 ``RuntimeModelChatAdapter.profile``），
权威来源仍是 provider 配置。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

__all__ = [
    "ModelCapabilities",
    "langchain_model_profile",
    "model_capabilities",
    "resolve_provider_output_tokens",
]


@dataclass(frozen=True)
class ModelCapabilities:
    """单模型的输出/上下文能力（与业务任务预算分离）。"""

    context_window_tokens: int | None = None
    #: provider 侧硬上限（LLM_MAX_TOKENS）；0 = 未配置，不截断。
    max_output_tokens: int = 0
    #: 模型是否可能产生隐藏推理输出（配置了 effort / thinking / 预留）。
    reasoning_output: bool = False
    #: 每次调用为隐藏推理额外保留的输出 token（由能力配置决定，不是业务放大）。
    reasoning_reserve_tokens: int = 0
    reasoning_effort: str | None = None
    #: 单次 HTTP 请求超时（transport 读取/等待上限，用于对齐任务截止）。
    request_timeout_seconds: int = 120

    def provider_output_tokens(self, content_tokens: int) -> int:
        """把业务可见内容预算换算为 provider 侧输出上限。

        ``content_tokens`` 必须为正整数；推理预留只在配置了能力时叠加，
        ``max_output_tokens`` 作为 provider 硬上限仍然生效。
        """
        if (
            isinstance(content_tokens, bool)
            or not isinstance(content_tokens, int)
            or content_tokens <= 0
        ):
            raise ValueError("content_tokens 必须为正整数")
        total = content_tokens + max(0, int(self.reasoning_reserve_tokens))
        if self.max_output_tokens > 0:
            total = min(total, int(self.max_output_tokens))
        return total

    def langchain_profile(self) -> dict[str, Any]:
        """投影为 langchain-core ``ModelProfile`` 已声明字段（避免未知键告警）。"""
        profile: dict[str, Any] = {
            "tool_calling": True,
            "text_outputs": True,
        }
        if self.context_window_tokens is not None:
            profile["max_input_tokens"] = int(self.context_window_tokens)
        if self.max_output_tokens > 0:
            profile["max_output_tokens"] = int(self.max_output_tokens)
        if self.reasoning_output:
            profile["reasoning_output"] = True
            if self.reasoning_effort:
                profile["reasoning_effort_default"] = self.reasoning_effort
        return profile


def model_capabilities(model: Any) -> ModelCapabilities | None:
    """读取模型能力；没有能力声明的测试替身返回 ``None``（按原值处理）。"""
    if model is None:
        return None
    caps = getattr(model, "capabilities", None)
    if isinstance(caps, ModelCapabilities):
        return caps
    inner = getattr(model, "_inner", None)
    if inner is not None and inner is not model:
        return model_capabilities(inner)
    return None


def resolve_provider_output_tokens(model: Any, content_tokens: int) -> int:
    """业务内容预算 → provider 输出上限（无能力声明的替身保持原值）。"""
    resolver = getattr(model, "provider_output_tokens", None)
    if callable(resolver):
        return int(resolver(content_tokens))
    caps = model_capabilities(model)
    if caps is not None:
        return caps.provider_output_tokens(content_tokens)
    if (
        isinstance(content_tokens, bool)
        or not isinstance(content_tokens, int)
        or content_tokens <= 0
    ):
        raise ValueError("content_tokens 必须为正整数")
    return content_tokens


def langchain_model_profile(model: Any) -> dict[str, Any] | None:
    """模型能力 → LangChain ``ModelProfile`` 字典；未知模型返回 ``None``。"""
    caps = model_capabilities(model)
    return caps.langchain_profile() if caps is not None else None
