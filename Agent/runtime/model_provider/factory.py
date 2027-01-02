# -*- coding: utf-8 -*-
"""显式生产构造入口（唯一生产模型工厂）。

自 ``Agent/runtime/model_provider.py`` 工厂段原样迁移；langchain 限流器与
``runtime.middlewares.error_resilience`` 的 lazy import 形态保持不变。
"""

from __future__ import annotations

from collections.abc import Mapping

import httpx

from Agent.core.contracts import RuntimeLimitsConfig, ToolCatalog
from Agent.runtime.models.model_capabilities import ModelCapabilities

from Agent.runtime.model_provider.config import (
    CanonicalLlmConfigError,
    load_canonical_llm_config,
)
from Agent.runtime.model_provider.provider import OpenAICompatibleProvider
from Agent.runtime.model_provider.runtime_model import ProviderRuntimeModel
from Agent.runtime.model_provider.transport_openai import OpenAICompatibleTransport
from Agent.runtime.model_provider.transport_responses import ResponsesTransport

__all__ = [
    "build_canonical_production_model",
]

# ── 显式生产构造入口 ────────────────────────────────────────────────────

_MISSING_CONFIG_MESSAGE = (
    "canonical 模型 provider 未配置（LLM_* 全缺）；"
    "生产装配必须显式调用本工厂并提供完整配置"
)


def build_canonical_production_model(
    env: Mapping[str, str] | None = None,
    *,
    limits: RuntimeLimitsConfig,
    tool_catalog: ToolCatalog | None = None,
    client: httpx.AsyncClient | None = None,
) -> ProviderRuntimeModel:
    """唯一显式的生产模型构造入口。

    - 由显式生产装配或 dev_server 调用，统一读取 ``LLM_*``；
      import、普通组合根与 Harness 不自动创建网络 client；
    - 配置全缺 → :class:`CanonicalLlmConfigError`（不静默构造、不回退）；
    - ``limits`` 必填：单次调用超时不得超过 Run 墙钟截止
      (``RuntimeLimitsConfig`` 是 Run 级限制唯一 owner，本工厂把
      per-call 超时约束在其之下，不另起无界限制）；
    - 失败路径不留泄漏 client：注入 ``client`` 所有权归调用方；自建
      client 在构造失败时立即关闭。
    """
    config = load_canonical_llm_config(env)
    if config is None:
        raise CanonicalLlmConfigError(_MISSING_CONFIG_MESSAGE)
    if config.timeout_seconds > limits.wall_clock_deadline_seconds:
        raise CanonicalLlmConfigError(
            "单次模型调用超时不得超过 Run 墙钟截止 "
            f"（{config.timeout_seconds}s > "
            f"{limits.wall_clock_deadline_seconds}s）"
        )
    # 全部可失败校验在创建 client 之前完成：client 创建之后的所有构造步骤
    # 均为纯赋值，不存在"构造失败泄漏 client"的路径（同步工厂内不做
    # asyncio.run 等事件循环操作——调用方可能在运行中的 loop 里调用）。
    if config.max_retries < 0 or config.retry_backoff_seconds <= 0:
        raise CanonicalLlmConfigError("模型重试参数非法（已被配置层拒绝）")
    # base_url 以 /responses 结尾视为 Responses 端点：走 ResponsesTransport。
    # 两种传输都支持流式；LLM_STREAMING=0 时才关闭。
    is_responses = config.base_url.rstrip("/").endswith("/responses")
    transport_cls = ResponsesTransport if is_responses else OpenAICompatibleTransport
    effective_streaming = config.streaming
    # reasoning_effort 仅在 chat/completions wire 注入（Responses wire 的
    # reasoning 字段形状不同，未验证前不下发）。
    reasoning_effort = None if is_responses else config.reasoning_effort
    transport = transport_cls(
        base_url=config.base_url,
        api_key=config.api_key,
        timeout_seconds=config.timeout_seconds,
        client=client,
    )
    provider = OpenAICompatibleProvider(
        transport, model_name=config.model,
        temperature=config.temperature, max_tokens=config.max_tokens,
        enable_thinking=config.enable_thinking,
        reasoning_effort=reasoning_effort,
    )
    # 模型能力配置（与业务任务预算分离）：业务只给可见内容预算，能力层
    # 负责叠加隐藏推理预留、执行 provider 硬上限并供上下文预算派生使用。
    reasoning_output = (
        config.reasoning_reserve_tokens > 0
        or config.enable_thinking is True
        or (config.reasoning_effort is not None
            and config.enable_thinking is not False)
    )
    capabilities = ModelCapabilities(
        context_window_tokens=config.context_window_tokens,
        max_output_tokens=config.max_tokens,
        reasoning_output=reasoning_output,
        reasoning_reserve_tokens=config.reasoning_reserve_tokens,
        reasoning_effort=config.reasoning_effort,
        request_timeout_seconds=config.timeout_seconds,
    )
    # fallback 独立能力：缺省已由配置层继承主模型值；显式键则反映异构
    # fallback 的窗口/输出/推理口径。构造独立 ModelCapabilities 对象，绝不
    # 与主模型共享（共享会让 fallback 预检沿用主模型窗口而误放行/截断）。
    fb_max = (config.fallback_max_tokens if config.fallback_max_tokens is not None
              else config.max_tokens)
    fb_window = (config.fallback_context_window_tokens
                 if config.fallback_context_window_tokens is not None
                 else config.context_window_tokens)
    fb_effort = (config.fallback_reasoning_effort
                 if config.fallback_reasoning_effort is not None
                 else config.reasoning_effort)
    fb_reserve = (config.fallback_reasoning_reserve_tokens
                  if config.fallback_reasoning_reserve_tokens is not None
                  else config.reasoning_reserve_tokens)
    fb_reasoning_output = (
        fb_reserve > 0
        or config.enable_thinking is True
        or (fb_effort is not None and config.enable_thinking is not False)
    )
    fallback_capabilities = ModelCapabilities(
        context_window_tokens=fb_window,
        max_output_tokens=fb_max,
        reasoning_output=fb_reasoning_output,
        reasoning_reserve_tokens=fb_reserve,
        reasoning_effort=fb_effort,
        request_timeout_seconds=config.timeout_seconds,
    )
    # 仅在显式开启时构造令牌桶（默认关 = 零对象、零开销）。
    rate_limiter = None
    if config.rate_limit_enabled:
        from langchain_core.rate_limiters import InMemoryRateLimiter

        rate_limiter = InMemoryRateLimiter(
            requests_per_second=config.rate_limit_rps,
            check_every_n_seconds=0.05,
            max_bucket_size=config.rate_limit_burst,
        )
    # LLM_FALLBACK_MODEL 非空 → 同 transport（同 base_url/key/client，
    # 仅换 model 名）构造次模型（自身不带 fallback/breaker，不级联）；熔断
    # 器挂主模型（只统计可降级类别）。
    from Agent.runtime.middlewares.error_resilience import ProviderCircuitBreaker

    breaker = ProviderCircuitBreaker(
        threshold=config.breaker_threshold,
        recovery_seconds=config.breaker_recovery_seconds)
    fallback_model = None
    if config.fallback_model:
        # reasoning_effort 仅在 chat/completions wire 注入，fallback 同口径。
        fb_wire_effort = None if is_responses else fb_effort
        fallback_provider = OpenAICompatibleProvider(
            transport, model_name=config.fallback_model,
            temperature=config.temperature, max_tokens=fb_max,
            enable_thinking=config.enable_thinking,
            reasoning_effort=fb_wire_effort,
        )
        fallback_model = ProviderRuntimeModel(
            fallback_provider,
            tool_catalog=tool_catalog,
            max_questions_per_batch=int(getattr(
                limits, "interaction_max_questions_per_batch", 4)),
            max_retries=config.max_retries,
            retry_backoff_seconds=config.retry_backoff_seconds,
            retry_max_delay_seconds=config.retry_max_delay_seconds,
            retry_jitter=config.retry_jitter,
            use_streaming=effective_streaming,
            context_window_tokens=fb_window,
            # 主模型和备用模型共享同一端点及调用限额。
            rate_limiter=rate_limiter,
            capabilities=fallback_capabilities,
            observe_model_input=config.observe_model_input,
            fallback_route=True,
        )
    return ProviderRuntimeModel(
        provider,
        tool_catalog=tool_catalog,
        max_questions_per_batch=int(getattr(
            limits, "interaction_max_questions_per_batch", 4)),
        max_retries=config.max_retries,
        retry_backoff_seconds=config.retry_backoff_seconds,
        retry_max_delay_seconds=config.retry_max_delay_seconds,
        retry_jitter=config.retry_jitter,
        use_streaming=effective_streaming,
        context_window_tokens=config.context_window_tokens,
        rate_limiter=rate_limiter,
        fallback_model=fallback_model,
        breaker=breaker,
        static_prompt_reminder=config.static_prompt_reminder,
        capabilities=capabilities,
        observe_model_input=config.observe_model_input,
    )
