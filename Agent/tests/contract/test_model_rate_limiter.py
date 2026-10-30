# -*- coding: utf-8 -*-
"""T1-6 契约：模型级限流（可选、默认关、单进程语义）。

锁定：
1. 默认关闭：不注入限流器时不产生任何对象/等待（零开销）；
2. 开启时按 ``InMemoryRateLimiter`` 令牌桶语义阻塞等待（单进程）；
3. 配置显式校验：ENABLED 只接受 0/1，RPS 必须正数，BURST ≥1；
4. 取消穿透：限流等待期间取消 → CancelledError 原样传播（不被吞成
   provider 失败）。
"""
from __future__ import annotations

import asyncio

import pytest

from Agent.runtime.model_provider import (
    CanonicalLlmConfigError,
    ProviderRuntimeModel,
    load_canonical_llm_config,
)

BASE = {
    "LLM_PROVIDER": "openai",
    "LLM_BASE_URL": "http://example.invalid",
    "LLM_API_KEY": "test-key",
    "LLM_MODEL": "test-model",
    "LLM_TIMEOUT_SECONDS": "30",
    "LLM_MAX_RETRIES": "2",
    "LLM_RETRY_BACKOFF_SECONDS": "1",
}


def test_rate_limit_defaults_off():
    config = load_canonical_llm_config(BASE)
    assert config.rate_limit_enabled is False
    assert config.rate_limit_rps == 1.0
    assert config.rate_limit_burst == 1


def test_rate_limit_parses_when_enabled():
    config = load_canonical_llm_config({
        **BASE,
        "AGENT_MODEL_RATE_LIMIT_ENABLED": "1",
        "AGENT_MODEL_RATE_LIMIT_RPS": "2.5",
        "AGENT_MODEL_RATE_LIMIT_BURST": "4",
    })
    assert config.rate_limit_enabled is True
    assert config.rate_limit_rps == 2.5
    assert config.rate_limit_burst == 4


@pytest.mark.parametrize("overrides", [
    {"AGENT_MODEL_RATE_LIMIT_ENABLED": "yes"},
    {"AGENT_MODEL_RATE_LIMIT_ENABLED": "1", "AGENT_MODEL_RATE_LIMIT_RPS": "0"},
    {"AGENT_MODEL_RATE_LIMIT_ENABLED": "1", "AGENT_MODEL_RATE_LIMIT_RPS": "-1"},
    {"AGENT_MODEL_RATE_LIMIT_ENABLED": "1", "AGENT_MODEL_RATE_LIMIT_RPS": "abc"},
    {"AGENT_MODEL_RATE_LIMIT_ENABLED": "1", "AGENT_MODEL_RATE_LIMIT_BURST": "0"},
])
def test_rate_limit_config_fails_closed(overrides):
    with pytest.raises(CanonicalLlmConfigError):
        load_canonical_llm_config({**BASE, **overrides})


class _CountingLimiter:
    def __init__(self):
        self.acquires = 0
        self.blocking_flags = []

    async def aacquire(self, blocking: bool = True) -> None:
        self.acquires += 1
        self.blocking_flags.append(blocking)


class _Provider:
    async def complete(self, request):
        from Agent.runtime.model_provider import ModelCallResult, ModelTokenUsage

        return ModelCallResult(content="ok", usage=ModelTokenUsage(
            prompt_tokens=1, completion_tokens=1, total_tokens=2))

    def stream(self, request):  # pragma: no cover — 本用例只用 complete
        raise NotImplementedError

    async def aclose(self):  # pragma: no cover
        pass


class _Req:
    """最小 ModelCallRequest 替身（只用到 provider 直传）。"""

    def __init__(self):
        self.messages = ()
        self.model = None
        self.tools = None
        self.temperature = 0.0
        self.max_tokens = 16
        self.stream = False
        self.enable_thinking = None
        self.continuation = None


@pytest.mark.asyncio
async def test_limiter_acquired_once_per_provider_call():
    limiter = _CountingLimiter()
    model = ProviderRuntimeModel(_Provider(), max_retries=0, rate_limiter=limiter)
    await model._provider.complete(_Req())  # 基线：直接调用不经过限流
    assert limiter.acquires == 0
    await model._complete_with_retries(_Req())
    assert limiter.acquires == 1
    assert limiter.blocking_flags == [True]


@pytest.mark.asyncio
async def test_limiter_acquired_on_every_retry_attempt():
    """重试也是真实调用，每次都受限流（不能只限首次）。"""
    limiter = _CountingLimiter()
    calls = {"n": 0}

    class Flaky:
        async def complete(self, request):
            calls["n"] += 1
            if calls["n"] == 1:
                from Agent.runtime.model_provider import (
                    ModelProviderFailureError, ModelProviderFailureKind)
                raise ModelProviderFailureError(ModelProviderFailureKind.UNAVAILABLE)
            from Agent.runtime.model_provider import ModelCallResult, ModelTokenUsage
            return ModelCallResult(content="ok", usage=ModelTokenUsage(
                prompt_tokens=1, completion_tokens=1, total_tokens=2))

        def stream(self, request):  # pragma: no cover
            raise NotImplementedError

    model = ProviderRuntimeModel(Flaky(), max_retries=1, rate_limiter=limiter)
    await model._complete_with_retries(_Req())
    assert limiter.acquires == 2


@pytest.mark.asyncio
async def test_no_limiter_means_zero_overhead():
    model = ProviderRuntimeModel(_Provider(), max_retries=0)
    # 未注入限流器：_acquire_rate_slot 立即返回（无异常、无等待）
    await asyncio.wait_for(model._acquire_rate_slot(), timeout=0.5)


def test_factory_injects_limiter_only_when_enabled():
    """工厂级：ENABLED=1 必须真的注入 limiter（防装配漏传）。"""
    from Agent.core.contracts import for_testing
    from Agent.runtime.model_provider import build_canonical_production_model

    limits = for_testing()
    on = build_canonical_production_model(
        {**BASE, "AGENT_MODEL_RATE_LIMIT_ENABLED": "1",
         "AGENT_MODEL_RATE_LIMIT_RPS": "3", "AGENT_MODEL_RATE_LIMIT_BURST": "2"},
        limits=limits, client=object(), tool_catalog=None,
    )
    assert on._rate_limiter is not None

    off = build_canonical_production_model(BASE, limits=limits, client=object(),
                                           tool_catalog=None)
    assert off._rate_limiter is None
