# -*- coding: utf-8 -*-
"""模型能力配置：把隐藏推理开销与业务可见输出预算分开。

推理型模型的 ``max_tokens`` / ``completion_tokens`` 同时包含隐藏推理与
可见正文。业务调用方只声明可见内容预算（问答、标题、摘要、主 Agent
单步），由本模块按模型能力换算成 provider 侧输出上限与预扣口径。

能力来源是本项目显式的 ``LLM_*`` 配置（``LLM_CONTEXT_WINDOW_TOKENS``、
``LLM_MAX_TOKENS``、``LLM_REASONING_EFFORT``、``LLM_REASONING_RESERVE_TOKENS``），
不依赖 models.dev 对自定义网关模型名的识别。LangChain 的 ``ModelProfile``
当前在本地 ``create_agent`` 图里没有消费者（仅 response_format / 摘要中间件
读取），因此不做无消费方的投影，能力权威来源保持 provider 配置。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

__all__ = [
    "ModelCapabilities",
    "CONTENT_STEP_CAP_TOKENS",
    "context_reserved_output_tokens",
    "model_capabilities",
    "resolve_provider_output_tokens",
]

#: 单步可见内容预算的封顶值（上下文预留与输出派生共用同一来源）。
CONTENT_STEP_CAP_TOKENS = 16384
_CONTEXT_STEP_CAP_TOKENS = CONTENT_STEP_CAP_TOKENS


def context_reserved_output_tokens(model: Any, step_cap: int = _CONTEXT_STEP_CAP_TOKENS) -> int:
    """上下文装配/压缩/投影共用的输出预留派生（单一来源）。

    = ``resolve_provider_output_tokens(model, step_cap)``：把业务单步可见
    预算叠加模型隐藏推理预留、再受 provider 硬上限约束。窗口/能力未知的
    替身返回 ``step_cap``（保守缺省，与既有 16384 口径一致）。

    composition、build_context_request、压缩策略必须都经本函数取预留，
    避免各处重复 ``resolve_provider_output_tokens(model, 16384)`` 后口径漂移
    （曾出现装配预算比窗口策略多 8192 的实测矛盾）。
    """
    return resolve_provider_output_tokens(model, step_cap)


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
