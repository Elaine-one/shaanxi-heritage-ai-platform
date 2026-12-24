# -*- coding: utf-8 -*-
"""封装供应方配置、模型请求以及 OpenAI 兼容 / Responses 两种协议。

Transport 处理 HTTP 和流帧，provider 把供应方响应转换为受控的结果。
ProviderRuntimeModel 根据上下文、已配对的工具历史和允许的工具构造请求，
管理请求级限流、重试、降级及用量回执。执行内核负责 Run 的总预算和业务终态。

模型请求使用独立的服务凭据。供应方错误转换为分类和安全文案，公开事件由
Harness 投影，模型响应无法分配事件 ID 或写入规划状态。

子模块划分（依赖单向）::

    config / failures / contracts / cancellation / protocols
        ← transport_openai ← transport_responses ← provider
        ← runtime_model ← factory
"""

from __future__ import annotations

from Agent.core.llm_defaults import PROVIDER_DEFAULTS
from Agent.runtime.models.token_estimation import estimate_wire_tokens  # 单一实现，本包再导出

from Agent.runtime.model_provider.config import (
    CANONICAL_LLM_ENV_KEYS,
    SUPPORTED_LLM_PROVIDER_KIND,
    CanonicalLlmConfig,
    CanonicalLlmConfigError,
    load_canonical_llm_config,
)
from Agent.runtime.model_provider.failures import (
    ModelProviderFailureError,
    ModelProviderFailureKind,
    _QUOTA_ERROR_CODES,
    _classify_failure,
    _kind_for_status,
)
from Agent.runtime.model_provider.contracts import (
    ModelCallMessage,
    ModelCallRequest,
    ModelCallResult,
    ModelInteractionRequest,
    ModelStreamDone,
    ModelStreamTextDelta,
    ModelStreamThinkingDelta,
    ModelStreamToolCall,
    ModelTokenUsage,
    ModelToolCall,
    ModelToolSpec,
    accumulate_stream_events,
    validate_model_call_result,
)
from Agent.runtime.model_provider.protocols import (
    ModelProvider,
    ModelProviderCapabilities,
    ModelTransport,
)
from Agent.runtime.model_provider.transport_openai import (
    OpenAICompatibleTransport,
    _retry_after_seconds,
    serialize_chat_payload,
)
from Agent.runtime.model_provider.transport_responses import ResponsesTransport
from Agent.runtime.model_provider.provider import OpenAICompatibleProvider
from Agent.runtime.model_provider.runtime_model import (
    ASK_USER_TOOL_NAME,
    ProviderRuntimeModel,
)
from Agent.runtime.model_provider.factory import build_canonical_production_model

__all__ = [
    # 配置
    "CANONICAL_LLM_ENV_KEYS",
    "SUPPORTED_LLM_PROVIDER_KIND",
    "CanonicalLlmConfig",
    "CanonicalLlmConfigError",
    "load_canonical_llm_config",
    "build_canonical_production_model",
    # ask_user 工具名（描述符与 transport 拦截共用）
    "ASK_USER_TOOL_NAME",
    # 数据模型
    "ModelCallMessage",
    "ModelToolSpec",
    "ModelCallRequest",
    "ModelToolCall",
    "ModelTokenUsage",
    "ModelInteractionRequest",
    "ModelCallResult",
    # 流式协议
    "ModelStreamTextDelta",
    "ModelStreamThinkingDelta",
    "ModelStreamToolCall",
    "ModelStreamDone",
    "accumulate_stream_events",
    # 失败语义
    "ModelProviderFailureKind",
    "ModelProviderFailureError",
    # 协议与实现
    "ModelProvider",
    "ModelTransport",
    "ModelProviderCapabilities",
    "OpenAICompatibleTransport",
    "ResponsesTransport",
    "OpenAICompatibleProvider",
    "ProviderRuntimeModel",
]
