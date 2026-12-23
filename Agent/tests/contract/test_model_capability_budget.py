# -*- coding: utf-8 -*-
"""模型能力配置与业务内容预算分离（离线契约）。

覆盖：
- LLM_REASONING_RESERVE_TOKENS 解析/缺省推导/校验；
- 业务内容预算 → provider 输出上限换算（含推理预留与硬上限）；
- 辅助网关 / 主 Agent 内核 / 标题 / 摘要 / 纯文本补全的输出预算换算；
- 直通出口上下文预检与截断语义；
- 流式与非流式下推理输出计入输出上限与预留结算。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from Agent.core.contracts import (
    ContextOutput,
    ErrorCode,
    InMemoryRuntimeEventStore,
    for_testing,
)
from Agent.runtime import (
    ControlledLoop,
    HarnessRuntimeError,
    ModelRequest,
    ModelResponse,
    RuntimeEventProjector,
    ToolExecutor,
)
from Agent.runtime.models.auxiliary_model import (
    AuxiliaryOutputUnavailable,
    AuxiliaryUsage,
    BoundedAuxiliaryGateway,
)
from Agent.runtime.session.conversation_titles import ConversationTitleGenerator
from Agent.runtime.models.model_accounting import ModelBudget
from Agent.runtime.models.model_capabilities import (
    ModelCapabilities,
    context_reserved_output_tokens,
    resolve_provider_output_tokens,
)
from Agent.runtime.model_provider import (
    CanonicalLlmConfigError,
    ModelCallMessage,
    ModelCallResult,
    ModelCallRequest,
    ModelProviderFailureKind,
    ModelStreamDone,
    ModelStreamTextDelta,
    ModelTokenUsage,
    ProviderRuntimeModel,
    build_canonical_production_model,
    load_canonical_llm_config,
)
from Agent.threads.memory_repository import (
    InMemoryThreadRepository,
    InMemoryTranscriptRepository,
)
from Agent.threads.models import ThreadMetadata, TranscriptMessage


def _env(**overrides):
    return {
        "LLM_PROVIDER": "openai_compatible",
        "LLM_BASE_URL": "https://model.example.test/v1",
        "LLM_API_KEY": "test-only",
        "LLM_MODEL": "chosen-model",
        **overrides,
    }


# ── 配置解析与能力换算 ────────────────────────────────────────────────────


def test_reasoning_reserve_defaults_follow_model_capability_config():
    assert load_canonical_llm_config(_env()).reasoning_reserve_tokens == 0
    assert load_canonical_llm_config(
        _env(LLM_REASONING_EFFORT="low")).reasoning_reserve_tokens == 2048
    assert load_canonical_llm_config(
        _env(LLM_REASONING_EFFORT="high")).reasoning_reserve_tokens == 8192
    assert load_canonical_llm_config(
        _env(LLM_ENABLE_THINKING="1")).reasoning_reserve_tokens == 4096
    # 显式关闭 thinking 时不叠加推理预留；显式值覆盖档位推导。
    assert load_canonical_llm_config(
        _env(LLM_REASONING_EFFORT="high", LLM_ENABLE_THINKING="0")
    ).reasoning_reserve_tokens == 0
    assert load_canonical_llm_config(
        _env(LLM_REASONING_EFFORT="high", LLM_REASONING_RESERVE_TOKENS="1234")
    ).reasoning_reserve_tokens == 1234
    assert load_canonical_llm_config(
        _env(LLM_REASONING_RESERVE_TOKENS="0")
    ).reasoning_reserve_tokens == 0


@pytest.mark.parametrize("value", ["-1", "abc", "1.5"])
def test_invalid_reasoning_reserve_is_rejected(value):
    with pytest.raises(CanonicalLlmConfigError, match="LLM_REASONING_RESERVE_TOKENS"):
        load_canonical_llm_config(_env(LLM_REASONING_RESERVE_TOKENS=value))


def test_reasoning_reserve_larger_than_context_window_is_rejected():
    with pytest.raises(CanonicalLlmConfigError, match="LLM_REASONING_RESERVE_TOKENS"):
        load_canonical_llm_config(_env(
            LLM_REASONING_EFFORT="high", LLM_CONTEXT_WINDOW_TOKENS="4096"))


def test_thinking_disabled_suppresses_reasoning_effort_and_reserve():
    config = load_canonical_llm_config(
        _env(LLM_REASONING_EFFORT="high", LLM_ENABLE_THINKING="0"))
    assert config.reasoning_effort is None
    assert config.reasoning_reserve_tokens == 0


def test_max_tokens_must_leave_visible_content_after_reasoning_reserve():
    with pytest.raises(CanonicalLlmConfigError, match="LLM_MAX_TOKENS"):
        load_canonical_llm_config(_env(
            LLM_REASONING_EFFORT="high", LLM_MAX_TOKENS="8192"))
    config = load_canonical_llm_config(_env(
        LLM_REASONING_EFFORT="high", LLM_MAX_TOKENS="8193"))
    assert config.reasoning_reserve_tokens == 8192


def test_provider_output_tokens_separates_content_and_reasoning_reserve():
    caps = ModelCapabilities(reasoning_output=True, reasoning_reserve_tokens=8192)
    assert caps.provider_output_tokens(3264) == 3264 + 8192
    assert caps.provider_output_tokens(512) == 512 + 8192
    # provider 硬上限仍然生效（LLM_MAX_TOKENS 是包含推理的输出硬上限）。
    capped = ModelCapabilities(
        max_output_tokens=10000, reasoning_reserve_tokens=8192)
    assert capped.provider_output_tokens(3264) == 10000
    # 无能力声明的测试替身保持原值（既有契约不变）。
    assert resolve_provider_output_tokens(object(), 512) == 512
    assert resolve_provider_output_tokens(None, 512) == 512
    for bad in (0, -1, True, "512"):
        with pytest.raises(ValueError):
            caps.provider_output_tokens(bad)


def test_build_factory_exposes_capabilities():
    model = build_canonical_production_model(
        _env(
            LLM_REASONING_EFFORT="high",
            LLM_CONTEXT_WINDOW_TOKENS="960000",
        ),
        limits=for_testing(),
        client=object(),
    )
    caps = model.capabilities
    assert caps.reasoning_output is True
    assert caps.reasoning_reserve_tokens == 8192
    assert caps.request_timeout_seconds == 120
    assert model.provider_output_tokens(512) == 512 + 8192


def test_fallback_uses_independent_capability_objects():
    """fallback 与主模型能力对象相互独立（不共享），缺省值继承主模型。"""
    model = build_canonical_production_model(
        _env(LLM_FALLBACK_MODEL="fallback-m",
             LLM_CONTEXT_WINDOW_TOKENS="100000",
             LLM_REASONING_EFFORT="high"),
        limits=for_testing(), client=object(),
    )
    fb = model._fallback_model
    assert fb is not None
    assert fb.capabilities is not model.capabilities
    assert fb.capabilities.context_window_tokens == 100000
    assert fb.capabilities.max_output_tokens == model.capabilities.max_output_tokens
    assert fb.capabilities.reasoning_reserve_tokens == 8192
    assert fb._context_window_tokens == 100000


def test_fallback_independent_output_cap_is_effective():
    """fallback 专用输出上限生效：provider 硬上限与能力上限都用 fallback 值。"""
    model = build_canonical_production_model(
        _env(LLM_FALLBACK_MODEL="fallback-m",
             LLM_CONTEXT_WINDOW_TOKENS="32768",
             LLM_MAX_TOKENS="4096",
             LLM_FALLBACK_MAX_TOKENS="512",
             LLM_FALLBACK_CONTEXT_WINDOW_TOKENS="16384"),
        limits=for_testing(), client=object(),
    )
    fb = model._fallback_model
    assert model.capabilities.max_output_tokens == 4096
    assert fb.capabilities.max_output_tokens == 512
    assert fb.capabilities.context_window_tokens == 16384
    assert fb.provider_output_tokens(3264) == 512  # 硬上限生效，不放大到主值
    assert fb._provider._max_tokens == 512


def test_fallback_reasoning_effort_independent_from_primary():
    model = build_canonical_production_model(
        _env(LLM_FALLBACK_MODEL="fallback-m",
             LLM_REASONING_EFFORT="high",
             LLM_FALLBACK_REASONING_EFFORT="low",
             LLM_CONTEXT_WINDOW_TOKENS="960000"),
        limits=for_testing(), client=object(),
    )
    assert model.capabilities.reasoning_effort == "high"
    assert model._fallback_model.capabilities.reasoning_effort == "low"
    assert model._fallback_model.capabilities.reasoning_reserve_tokens == 2048


def test_fallback_window_validation_uses_fallback_output_reserve():
    """fallback 也须为真实输入保留可用空间，不能配置成每次降级必超窗。"""
    with pytest.raises(CanonicalLlmConfigError):
        load_canonical_llm_config(_env(
            LLM_FALLBACK_MODEL="fallback-m",
            LLM_CONTEXT_WINDOW_TOKENS="960000",
            LLM_MAX_TOKENS="32000",
            LLM_REASONING_EFFORT="high",
            LLM_FALLBACK_MAX_TOKENS="32000",
            LLM_FALLBACK_CONTEXT_WINDOW_TOKENS="32768",
            LLM_FALLBACK_REASONING_RESERVE_TOKENS="8192",
        ))
    valid = load_canonical_llm_config(_env(
        LLM_FALLBACK_MODEL="fallback-m",
        LLM_CONTEXT_WINDOW_TOKENS="960000",
        LLM_MAX_TOKENS="32000",
        LLM_REASONING_EFFORT="high",
        LLM_FALLBACK_MAX_TOKENS="32000",
        LLM_FALLBACK_CONTEXT_WINDOW_TOKENS="65536",
        LLM_FALLBACK_REASONING_RESERVE_TOKENS="8192",
    ))
    assert valid.fallback_context_window_tokens == 65536


def test_context_reserved_output_tokens_is_single_source():
    """装配/压缩共用的输出预留派生：缺省保守 16384，含推理预留并受硬上限。"""
    assert context_reserved_output_tokens(None) == 16384
    assert context_reserved_output_tokens(object()) == 16384
    caps = ModelCapabilities(reasoning_output=True, reasoning_reserve_tokens=8192)
    assert context_reserved_output_tokens(type("M", (), {"capabilities": caps})()) == 16384 + 8192
    capped = ModelCapabilities(
        reasoning_output=True, reasoning_reserve_tokens=8192, max_output_tokens=20000)
    assert context_reserved_output_tokens(
        type("M", (), {"capabilities": capped})()) == 20000
    assert context_reserved_output_tokens(None, step_cap=4096) == 4096


# ── 辅助网关：预算换算、截断、超时、取消 ─────────────────────────────────


class _GatewayModel:
    def __init__(self, *, response=None, delay=0.0, error=None, capabilities=None):
        self.capabilities = capabilities or ModelCapabilities(
            reasoning_output=True, reasoning_reserve_tokens=8192,
            request_timeout_seconds=120)
        self.response = response
        self.delay = delay
        self.error = error
        self.requests = []

    async def step(self, request):
        self.requests.append(request)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.response or ModelResponse(
            content="回答", done=True, token_usage=7, finish_reason="stop")


def _gateway(model, *, remaining_tokens=20000, remaining_seconds=10.0, ledger=None):
    return BoundedAuxiliaryGateway(
        model=model, ledger=ledger or AuxiliaryUsage(),
        run_id="run", thread_id="thread", actor_user_id=None,
        remaining_tokens=remaining_tokens,
        remaining_wall_clock_seconds=remaining_seconds,
        record=lambda receipt: None,
    )


def test_auxiliary_gateway_adds_reasoning_reserve_to_provider_budget():
    model = _GatewayModel()
    ledger = AuxiliaryUsage()
    response = asyncio.run(_gateway(model, ledger=ledger).call(
        purpose="test", instruction="系统", payload="输入",
        completion_tokens=512, max_response_characters=200))
    assert response.content == "回答"
    request = model.requests[0]
    assert request.budget.max_output_tokens == 512 + 8192
    assert request.remaining_wall_clock_seconds == 10.0
    assert ledger.drain() == (7, 1)


def test_auxiliary_gateway_maps_truncation_to_distinct_reason():
    model = _GatewayModel(response=ModelResponse(
        content="部分", done=True, finish_reason="length", token_usage=3))
    with pytest.raises(AuxiliaryOutputUnavailable) as caught:
        asyncio.run(_gateway(model).call(
            purpose="test", instruction="系统", payload="输入",
            completion_tokens=512))
    assert caught.value.reason == "output_truncated"


def test_auxiliary_gateway_parent_deadline_degrades_without_provider_error():
    model = _GatewayModel(delay=0.2)
    with pytest.raises(AuxiliaryOutputUnavailable) as caught:
        asyncio.run(_gateway(model, remaining_seconds=0.05).call(
            purpose="test", instruction="系统", payload="输入",
            completion_tokens=512))
    assert caught.value.reason == "deadline"


def test_auxiliary_cap_seconds_scales_with_model_request_timeout():
    from Agent.runtime.models.auxiliary_model import _auxiliary_cap_seconds

    assert _auxiliary_cap_seconds(_GatewayModel(
        capabilities=ModelCapabilities(request_timeout_seconds=60))) == 90.0
    assert _auxiliary_cap_seconds(_GatewayModel(
        capabilities=ModelCapabilities(request_timeout_seconds=120))) == 150.0
    assert _auxiliary_cap_seconds(_GatewayModel(
        capabilities=ModelCapabilities(request_timeout_seconds=300))) == 330.0


def test_auxiliary_gateway_own_timeout_degrades_without_provider_error(monkeypatch):
    from Agent.runtime.models import auxiliary_model

    monkeypatch.setattr(auxiliary_model, "_auxiliary_cap_seconds", lambda _m: 0.05)
    model = _GatewayModel(delay=0.2)
    with pytest.raises(AuxiliaryOutputUnavailable) as caught:
        asyncio.run(_gateway(model, remaining_seconds=None).call(
            purpose="test", instruction="系统", payload="输入",
            completion_tokens=512))
    assert caught.value.reason == "timeout"


def test_auxiliary_gateway_exhausted_parent_time_degrades_without_call():
    model = _GatewayModel()
    with pytest.raises(AuxiliaryOutputUnavailable) as caught:
        asyncio.run(_gateway(model, remaining_seconds=0.0).call(
            purpose="test", instruction="系统", payload="输入",
            completion_tokens=512))
    assert caught.value.reason == "deadline"
    assert model.requests == []


def test_auxiliary_gateway_cancellation_propagates_without_retry():
    model = _GatewayModel(error=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_gateway(model).call(
            purpose="test", instruction="系统", payload="输入",
            completion_tokens=512))
    assert len(model.requests) == 1


def test_auxiliary_gateway_honours_pre_cancelled_flag():
    model = _GatewayModel()
    gateway = BoundedAuxiliaryGateway(
        model=model, ledger=AuxiliaryUsage(), run_id="run", thread_id="thread",
        actor_user_id=None, remaining_tokens=20000,
        remaining_wall_clock_seconds=10.0, record=lambda receipt: None,
        is_cancelled=lambda: True)
    with pytest.raises(HarnessRuntimeError) as caught:
        asyncio.run(gateway.call(
            purpose="test", instruction="系统", payload="输入",
            completion_tokens=512))
    assert caught.value.code is ErrorCode.RUN_CANCELLED
    assert model.requests == []


# ── ProviderRuntimeModel：流式/非流式下的推理预算与用量结算 ─────────────


class _RecordingProvider:
    def __init__(self, results):
        self.results = iter(results)
        self.calls = []

    def take(self, request):
        self.calls.append(request)
        result = next(self.results)
        if isinstance(result, BaseException):
            raise result
        return result

    async def complete(self, request):
        return self.take(request)

    async def stream(self, request):
        result = self.take(request)
        yield ModelStreamTextDelta(result.content)
        yield ModelStreamDone(usage=result.usage, finish_reason="stop")

    async def aclose(self):
        pass


def test_preflight_measurement_and_transport_use_the_exact_same_call_request():
    """上下文计量与实际 HTTP 请求必须共用同一个 ModelCallRequest 对象。"""
    measured = []

    class _SameSourceModel(ProviderRuntimeModel):
        def _measure_call_request(self, request, *, output_tokens=0):
            measured.append(request)
            return super()._measure_call_request(
                request, output_tokens=output_tokens)

    provider = _RecordingProvider([ModelCallResult(
        content="ok", usage=ModelTokenUsage(10, 2, 12), finish_reason="stop")])
    model = _SameSourceModel(
        provider, max_retries=0, context_window_tokens=100000)
    request = ModelRequest(
        run_id="run", thread_id="thread", user_input="问题",
        budget=ModelBudget(100000, 2048, lambda _: None))
    asyncio.run(model.step(request))

    assert measured and provider.calls
    assert measured[-1] is provider.calls[0]
    assert measured[-1].max_output_tokens == 2048


@pytest.mark.parametrize("stream", [False, True])
def test_reasoning_usage_is_accepted_when_provider_budget_includes_reserve(stream):
    caps = ModelCapabilities(
        context_window_tokens=100000, reasoning_output=True,
        reasoning_reserve_tokens=8192)
    usage = ModelTokenUsage(
        prompt_tokens=100, completion_tokens=3264 + 8192 - 100,
        total_tokens=3264 + 8192, reasoning_tokens=8000)
    provider = _RecordingProvider([ModelCallResult(
        content="可见回答", usage=usage, finish_reason="stop")])
    model = ProviderRuntimeModel(
        provider, use_streaming=stream, max_retries=0,
        context_window_tokens=100000, capabilities=caps)
    receipts = []
    request = ModelRequest(
        run_id="run", thread_id="thread", user_input="问题",
        budget=ModelBudget(
            remaining_tokens=100000,
            max_output_tokens=model.provider_output_tokens(3264),
            record=receipts.append))
    response = asyncio.run(model.step(request))
    assert response.content == "可见回答"
    assert provider.calls[0].max_output_tokens == 3264 + 8192
    assert receipts[0]["output_limit"] == 3264 + 8192
    settled = [row for row in receipts if row["phase"] == "settled"][-1]
    assert settled["reasoning_tokens"] == 8000
    assert settled["completion_tokens"] == 3264 + 8192 - 100


@pytest.mark.parametrize("stream", [False, True])
def test_visible_only_budget_still_rejects_completion_over_provider_limit(stream):
    provider = _RecordingProvider([ModelCallResult(
        content="截断", usage=ModelTokenUsage(10, 2049, 2059),
        finish_reason="length")])
    model = ProviderRuntimeModel(
        provider, use_streaming=stream, max_retries=0,
        context_window_tokens=100000)
    receipts = []
    request = ModelRequest(
        run_id="run", thread_id="thread", user_input="问题",
        budget=ModelBudget(100000, 2048, receipts.append))
    with pytest.raises(HarnessRuntimeError) as caught:
        asyncio.run(model.step(request))
    assert caught.value.code is ErrorCode.RUN_LIMIT_EXCEEDED
    assert any(row["phase"] == "exceeded" for row in receipts)


def test_reasoning_reserve_is_included_in_context_window_preflight():
    caps = ModelCapabilities(
        context_window_tokens=10000, reasoning_output=True,
        reasoning_reserve_tokens=8192)
    provider = _RecordingProvider([])
    model = ProviderRuntimeModel(
        provider, max_retries=0, context_window_tokens=10000, capabilities=caps)
    request = ModelRequest(
        run_id="run", thread_id="thread", user_input="问题",
        budget=ModelBudget(100000, model.provider_output_tokens(4096), lambda _: None))
    with pytest.raises(Exception) as caught:
        asyncio.run(model.step(request))
    # 预检在 provider 调用前失败（CONTEXT_OVERFLOW → MODEL_PROVIDER_REJECTED）。
    assert getattr(caught.value, "code", None) is ErrorCode.MODEL_PROVIDER_REJECTED
    assert provider.calls == []


# ── 主 Agent 内核 / 标题 / 摘要 / 纯文本补全的预算换算 ──────────────────


class _CapabilityLoopModel:
    capabilities = ModelCapabilities(
        context_window_tokens=960000, reasoning_output=True,
        reasoning_reserve_tokens=8192, reasoning_effort="high",
        request_timeout_seconds=120)

    def __init__(self):
        self.seen = []

    async def step(self, request):
        self.seen.append(request.budget.max_output_tokens)
        return ModelResponse(content="收尾回答", done=True, token_usage=4)


def test_main_loop_converts_derived_content_budget_with_reasoning_reserve():
    model = _CapabilityLoopModel()
    loop = ControlledLoop(
        model=model, executor=ToolExecutor([], 10),
        projector=RuntimeEventProjector(InMemoryRuntimeEventStore()),
        limits=for_testing(), is_cancelled=lambda: False)
    result = asyncio.run(loop.run(
        run_id="run", thread_id="thread", user_input="你好",
        context=ContextOutput(thread_id="thread", sections=[], total_tokens=0)))
    assert result.error is None and result.content == "收尾回答"
    # derived_output_limit(128000) = 16384（可见内容预算）+ 8192 推理预留。
    assert model.seen == [16384 + 8192]


def test_loop_without_capability_keeps_plain_provider_budget():
    class PlainModel:
        async def step(self, request):
            return ModelResponse(content="回答", done=True, token_usage=1)

    loop = ControlledLoop(
        model=PlainModel(), executor=ToolExecutor([], 10),
        projector=RuntimeEventProjector(InMemoryRuntimeEventStore()),
        limits=for_testing(), is_cancelled=lambda: False)
    result = asyncio.run(loop.run(
        run_id="run", thread_id="thread", user_input="你好",
        context=ContextOutput(thread_id="thread", sections=[], total_tokens=0)))
    assert result.error is None and result.content == "回答"


def test_title_admission_and_budget_include_reasoning_reserve():
    threads, transcript = InMemoryThreadRepository(), InMemoryTranscriptRepository()
    tid = "thread-title"
    threads.create(ThreadMetadata(thread_id=tid, user_id="owner"))
    transcript.append(TranscriptMessage(
        thread_id=tid, message_id="m1", sequence=1, role="user", content="你好"))

    class TitleModel:
        capabilities = ModelCapabilities(
            reasoning_output=True, reasoning_reserve_tokens=8192)

        def __init__(self):
            self.calls = []

        async def step(self, request):
            self.calls.append(request)
            return ModelResponse(content="陕西皮影历史与艺术", done=True, token_usage=5)

    def request_with_budget(remaining):
        return ModelRequest(
            thread_id=tid, run_id="run", actor_user_id="owner",
            user_input="陕西皮影有哪些艺术特点？",
            context=ContextOutput(thread_id=tid, sections=[], total_tokens=0),
            budget=ModelBudget(remaining, 1000, lambda _: None),
            auxiliary_usage=AuxiliaryUsage(), remaining_model_steps=5,
            context_checkpoint={})

    generator = ConversationTitleGenerator(threads, transcript)
    skipped = TitleModel()
    asyncio.run(generator.generate(
        request_with_budget(9000),
        ModelResponse(content="皮影以雕刻、透光色彩和影戏表演见长。", done=True),
        skipped))
    assert skipped.calls == []  # 512 + 8192 预留 + 输入已超 9000，不发起调用

    called = TitleModel()
    asyncio.run(generator.generate(
        request_with_budget(20000),
        ModelResponse(content="皮影以雕刻、透光色彩和影戏表演见长。", done=True),
        called))
    assert called.calls[0].budget.max_output_tokens == 512 + 8192


def test_run_summary_budget_includes_reasoning_reserve():
    from Agent.runtime.loop.model_history import assistant_entry, interaction_entry
    from Agent.runtime.execution.run_context import RunContextManager, RunContextPolicy

    class SummaryModel:
        capabilities = ModelCapabilities(
            reasoning_output=True, reasoning_reserve_tokens=8192)

        def __init__(self):
            self.calls = []

        def measure_input(self, request):
            from types import SimpleNamespace
            return SimpleNamespace(
                input_tokens=len(request.context.ordered_text), window_tokens=100000,
                output_tokens=1024)

        async def step(self, request):
            self.calls.append(request)
            return ModelResponse(
                content=json.dumps({"items": [{
                    "kind": "user_constraint", "text": "第6天返程",
                    "source_entries": [0]}]}),
                token_usage=20)

    entries = [interaction_entry(content="", prompt="返程？", answer="第6天返程")]
    entries += [assistant_entry("旧内容" * 100) for _ in range(10)]
    request = ModelRequest(
        thread_id="thread", run_id="run", actor_user_id="owner", user_input="继续",
        context=ContextOutput(thread_id="thread", sections=[], total_tokens=0),
        model_history=tuple(entries), raw_history_length=len(entries),
        context_checkpoint={}, allowed_tools=("read_execution_history",),
        remaining_model_steps=20, auxiliary_usage=AuxiliaryUsage(),
        budget=ModelBudget(200000, 1024, lambda _: None))
    model = SummaryModel()
    manager = RunContextManager(
        model, policy=RunContextPolicy(history_tokens=1200, retain_tokens=600))
    asyncio.run(manager.prepare(request))
    assert model.calls[0].budget.max_output_tokens == 8192 + 8192


def test_text_completers_apply_capability_output_budget():
    from Agent.runtime.presentation.text_completer import ModelStreamTextCompleter, ModelTextCompleter

    class Provider:
        capabilities = ModelCapabilities(
            reasoning_output=True, reasoning_reserve_tokens=8192)

        def __init__(self):
            self.requests = []

        async def complete(self, request):
            self.requests.append(request)
            return ModelCallResult(content="文本")

        async def stream(self, request):
            self.requests.append(request)
            yield ModelStreamTextDelta(text="文本")
            yield ModelStreamDone(usage=None, finish_reason="stop")

    provider = Provider()
    assert asyncio.run(ModelTextCompleter(provider)("问题")) == "文本"
    assert provider.requests[-1].max_output_tokens == 4096 + 8192
    assert asyncio.run(ModelTextCompleter(provider, content_tokens=512)("问题")) == "文本"
    assert provider.requests[-1].max_output_tokens == 512 + 8192
    assert asyncio.run(ModelStreamTextCompleter(provider)("问题")) == "文本"
    assert provider.requests[-1].max_output_tokens == 4096 + 8192


@pytest.mark.parametrize("stream", [False, True])
def test_text_completers_reject_truncated_output(stream):
    from Agent.runtime.presentation.text_completer import ModelStreamTextCompleter, ModelTextCompleter

    class TruncatedProvider:
        capabilities = ModelCapabilities(
            reasoning_output=True, reasoning_reserve_tokens=8192)

        async def complete(self, request):
            return ModelCallResult(content="部分", finish_reason="length")

        async def stream(self, request):
            yield ModelStreamTextDelta(text="部分")
            yield ModelStreamDone(usage=None, finish_reason="length")

    provider = TruncatedProvider()
    completer = (
        ModelStreamTextCompleter(provider) if stream
        else ModelTextCompleter(provider))
    with pytest.raises(AuxiliaryOutputUnavailable) as caught:
        asyncio.run(completer("问题"))
    assert caught.value.reason == "output_truncated"


@pytest.mark.parametrize("stream", [False, True])
def test_direct_completer_preflight_rejects_context_overflow(stream):
    class UnusedProvider:
        async def complete(self, request):
            raise AssertionError("预检失败不得到达 provider")

        def stream(self, request):
            raise AssertionError("预检失败不得到达 provider")

        async def aclose(self):
            pass

    model = ProviderRuntimeModel(
        UnusedProvider(), max_retries=0, context_window_tokens=1000)
    request = ModelCallRequest(
        messages=(ModelCallMessage("user", "很长的问题" * 100),),
        tools=(), run_id="run", thread_id="thread", max_output_tokens=100)

    async def run():
        if stream:
            async for _ in model.stream(request):
                pass
        else:
            await model.complete(request)

    with pytest.raises(HarnessRuntimeError) as caught:
        asyncio.run(run())
    assert caught.value.code is ErrorCode.MODEL_PROVIDER_REJECTED
    assert caught.value.error.details == {"reason": "context_overflow_preflight"}
    assert "已尝试压缩" not in caught.value.error.message


def test_conversation_summary_budget_includes_reasoning_reserve():
    from uuid import uuid4

    from Agent.runtime.models.auxiliary_model import AuxiliaryUsage
    from Agent.runtime.session.conversation_context import (
        ConversationContextModel,
        ConversationContextPolicy,
    )
    from Agent.threads.context_checkpoint import InMemoryConversationSummaryStore

    class SummaryModel:
        capabilities = ModelCapabilities(
            reasoning_output=True, reasoning_reserve_tokens=8192)

        def __init__(self):
            self.calls = []

        def measure_input(self, request):
            from types import SimpleNamespace
            return SimpleNamespace(
                input_tokens=len(request.context.ordered_text) // 2 + 200,
                window_tokens=32000, output_tokens=1024)

        async def step(self, request):
            self.calls.append(request)
            return ModelResponse(
                content=json.dumps({"items": [{
                    "kind": "constraint", "text": "第6天回西安，第7天休息。",
                    "source_sequences": [1]}]}),
                token_usage=50)

    threads, transcript = InMemoryThreadRepository(), InMemoryTranscriptRepository()
    tid, actor = str(uuid4()), "owner"
    threads.create(ThreadMetadata(thread_id=tid, user_id=actor))
    for i in range(1, 15):
        transcript.append(TranscriptMessage(
            thread_id=tid, message_id=str(uuid4()), sequence=i,
            role="user" if i % 2 else "assistant",
            content=("第6天回西安，第7天休息。" if i == 1 else f"讨论{i}。") + "原文" * 100))
    store = InMemoryConversationSummaryStore(threads, transcript)
    model = SummaryModel()
    manager = ConversationContextModel(
        model, thread_repo=threads, transcript_repo=transcript,
        summary_store=store,
        policy=ConversationContextPolicy(
            history_tokens=1800, recent_tokens=600, chunk_tokens=8000))
    assert resolve_provider_output_tokens(manager, 512) == 512 + 8192
    request = ModelRequest(
        thread_id=tid, run_id=str(uuid4()), actor_user_id=actor,
        user_input="现在生成攻略",
        context=ContextOutput(thread_id=tid, sections=[], total_tokens=0),
        model_history=(), allowed_tools=(),
        budget=ModelBudget(100000, 1024, lambda _: None),
        auxiliary_usage=AuxiliaryUsage(), remaining_model_steps=10)
    asyncio.run(manager.step(request))
    isolated = [call for call in model.calls if call.context_mode == "isolated"]
    assert isolated[0].budget.max_output_tokens == 8192 + 8192
