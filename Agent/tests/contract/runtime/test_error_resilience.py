# -*- coding: utf-8 -*-
""" 错误韧性契约：熔断器状态机 + 次模型降级 + 降级终态 FAILED。

锁定：
1. 熔断器：closed --连续失败达阈值--> open（零网络调用 fast-fail）-->
 恢复窗口 --> half-open 单探针 --> 成功 closed / 失败再 open；
2. 降级响应：主模型可降级类别失败 → 次模型接管（不抛异常），响应带
 ``degraded_error_code``（主失败类别）；非可降级类别（4xx 语义）不降级
 且重置熔断计数；
3. 降级终态：内核 model_step 检测 degraded 标记 → MODEL_PROVIDER_UNAVAILABLE
 → Run FAILED（既有唯一终结路径），已产出正文保留；
4. 配置：``LLM_FALLBACK_MODEL``（空=不启用、不得与主模型相同）与
 ``AGENT_LLM_BREAKER_*``（fail-closed 解析）；
5. ``ModelResponse.degraded_error_code`` 尾部字段位置参数兼容。
"""

from __future__ import annotations

import asyncio

import pytest

from Agent.core.contracts import ErrorCode, for_testing
from Agent.runtime.middlewares.error_resilience import (
    BREAKER_STATE_CLOSED,
    BREAKER_STATE_HALF_OPEN,
    BREAKER_STATE_OPEN,
    ProviderCircuitBreaker,
)
from Agent.runtime.models.model import ModelRequest
from Agent.runtime.model_provider import (
    CanonicalLlmConfigError,
    ModelProviderFailureError,
    ModelProviderFailureKind,
    load_canonical_llm_config,
)


class TestCircuitBreaker:
    def _clock(self):
        self.now = 1000.0
        return lambda: self.now

    def test_opens_after_consecutive_threshold(self):
        breaker = ProviderCircuitBreaker(threshold=3, recovery_seconds=60,
                                         clock=self._clock())
        for _ in range(2):
            breaker.record_failure("unavailable")
            assert breaker.state == BREAKER_STATE_CLOSED
            assert breaker.allow_probe() is True
        breaker.record_failure("unavailable")
        assert breaker.state == BREAKER_STATE_OPEN
        assert breaker.allow_probe() is False
        assert breaker.last_failure_kind == "unavailable"

    def test_success_resets_consecutive_count(self):
        breaker = ProviderCircuitBreaker(threshold=3, recovery_seconds=60,
                                         clock=self._clock())
        breaker.record_failure("unavailable")
        breaker.record_failure("timeout")
        breaker.record_success()
        assert breaker.consecutive_failures == 0
        breaker.record_failure("unavailable")
        breaker.record_failure("unavailable")
        assert breaker.state == BREAKER_STATE_CLOSED  # 未达阈值

    def test_recovery_window_half_open_single_probe(self):
        breaker = ProviderCircuitBreaker(threshold=2, recovery_seconds=60,
                                         clock=self._clock())
        breaker.record_failure("unavailable")
        breaker.record_failure("unavailable")
        assert breaker.allow_probe() is False
        self.now += 61  # 恢复窗口已过
        assert breaker.state == BREAKER_STATE_HALF_OPEN
        assert breaker.allow_probe() is True
        assert breaker.allow_probe() is False  # 半开单探针：占用即拒绝
        breaker.record_success()
        assert breaker.state == BREAKER_STATE_CLOSED

    def test_half_open_probe_failure_reopens(self):
        breaker = ProviderCircuitBreaker(threshold=2, recovery_seconds=60,
                                         clock=self._clock())
        breaker.record_failure("unavailable")
        breaker.record_failure("unavailable")
        self.now += 61
        assert breaker.allow_probe() is True
        breaker.record_failure("timeout")
        assert breaker.state == BREAKER_STATE_OPEN
        self.now += 61
        assert breaker.allow_probe() is True  # 新恢复窗口

    def test_invalid_params_fail_closed(self):
        with pytest.raises(ValueError):
            ProviderCircuitBreaker(threshold=0)
        with pytest.raises(ValueError):
            ProviderCircuitBreaker(recovery_seconds=0)


def _ok(content):
    """归一化后的成功结果（与真实 OpenAICompatibleProvider.complete 同型）。"""
    from Agent.runtime.model_provider import ModelCallResult, ModelTokenUsage

    return ModelCallResult(
        content=content,
        usage=ModelTokenUsage(prompt_tokens=5, completion_tokens=3,
                              total_tokens=8),
        finish_reason="stop")


class _FakeProvider:
    """provider 协议最小替身：脚本化 complete 结果/异常。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    async def complete(self, payload):
        self.calls += 1
        item = self.script[min(self.calls - 1, len(self.script) - 1)]
        if isinstance(item, Exception):
            raise item
        return item

    async def stream(self, payload):  # pragma: no cover - 非流式测试路径
        raise AssertionError("替身未启用流式")


def _request(**kwargs):
    return ModelRequest(thread_id="t", run_id="r", actor_user_id="owner",
                        **kwargs)


class TestFallbackDegrade:
    def _model(self, primary_script, fallback_script=None, *, threshold=2):
        from Agent.runtime.model_provider import ProviderRuntimeModel

        breaker = ProviderCircuitBreaker(threshold=threshold,
                                         recovery_seconds=60)
        fallback = None
        if fallback_script is not None:
            fallback = ProviderRuntimeModel(
                _FakeProvider(fallback_script), max_retries=0)
        return ProviderRuntimeModel(
            _FakeProvider(primary_script),
            max_retries=0, fallback_model=fallback, breaker=breaker)

    def test_primary_failure_degrades_to_fallback_response(self):
        ok = _ok("次模型回答")
        model = self._model(
            [ModelProviderFailureError(ModelProviderFailureKind.UNAVAILABLE)],
            [ok])
        response = asyncio.run(model.step(_request(user_input="你好")))
        assert response.content == "次模型回答"
        assert response.degraded_error_code == "unavailable"  # 不抛异常

    def test_non_eligible_kind_never_degrades(self):
        model = self._model(
            [ModelProviderFailureError(ModelProviderFailureKind.REQUEST_REJECTED)],
            [_ok("不应到达")])
        with pytest.raises(ModelProviderFailureError) as exc:
            asyncio.run(model.step(_request(user_input="你好")))
        assert exc.value.kind is ModelProviderFailureKind.REQUEST_REJECTED

    def test_circuit_open_fast_fails_to_fallback(self):
        ok = _ok("降")
        primary = _FakeProvider([
            ModelProviderFailureError(ModelProviderFailureKind.UNAVAILABLE),
            ModelProviderFailureError(ModelProviderFailureKind.UNAVAILABLE),
        ])
        from Agent.runtime.model_provider import ProviderRuntimeModel

        breaker = ProviderCircuitBreaker(threshold=2, recovery_seconds=60)
        fallback = ProviderRuntimeModel(_FakeProvider([ok]), max_retries=0)
        model = ProviderRuntimeModel(primary, max_retries=0,
                                     fallback_model=fallback, breaker=breaker)
        for _ in range(2):  # 两次失败 → open
            response = asyncio.run(model.step(_request(user_input="x")))
            assert response.degraded_error_code == "unavailable"
        assert primary.calls == 2  # 每次都真调了（closed）
        # 第三次：open → 主模型零调用，直接次模型
        response = asyncio.run(model.step(_request(user_input="x")))
        assert primary.calls == 2
        assert response.content == "降"
        assert response.degraded_error_code == "unavailable"

    def test_normal_response_has_no_degraded_marker(self):
        ok = _ok("正常")
        model = self._model([ok])
        response = asyncio.run(model.step(_request(user_input="你好")))
        assert response.degraded_error_code is None

    def test_fallback_smaller_window_preflight_rejects_without_call(self):
        """fallback 独立窗口更小：主模型可用、主调用失败后 fallback 预检拒绝，
        不发起 fallback 网络请求（按 CONTEXT_OVERFLOW 语义，不静默截断）。"""
        from dataclasses import replace as _replace

        from Agent.runtime.models.model_accounting import ModelBudget
        from Agent.runtime.models.model_capabilities import ModelCapabilities
        from Agent.runtime.model_provider import ProviderRuntimeModel

        fallback_provider = _FakeProvider([_ok("不应到达")])
        # fallback 窗口 2000，主模型窗口 100000（异构）。
        fallback = ProviderRuntimeModel(
            fallback_provider, max_retries=0, context_window_tokens=2000,
            capabilities=ModelCapabilities(context_window_tokens=2000))
        primary = _FakeProvider([
            ModelProviderFailureError(ModelProviderFailureKind.UNAVAILABLE)])
        model = ProviderRuntimeModel(
            primary, max_retries=0, context_window_tokens=100000,
            capabilities=ModelCapabilities(context_window_tokens=100000),
            fallback_model=fallback)
        # 输入估算远超 fallback 窗口，但主模型窗口足够。
        request = _replace(
            _request(user_input="陕西非遗" * 2000),
            budget=ModelBudget(100000, 100, lambda _receipt: None))
        with pytest.raises(ModelProviderFailureError) as exc:
            asyncio.run(model.step(request))
        assert exc.value.kind is ModelProviderFailureKind.CONTEXT_OVERFLOW
        assert primary.calls == 1        # 主模型确实被调用
        assert fallback_provider.calls == 0  # fallback 预检拦截，零网络调用


class TestKernelDegradedTerminal:
    def test_degraded_response_fails_run_preserving_content(self):
        """内核：降级标记 → MODEL_PROVIDER_UNAVAILABLE → Run FAILED；
 已产出正文保留（既有唯一 FAILED 终结路径，无新增状态机）。"""
        from langgraph.checkpoint.memory import InMemorySaver

        from Agent.core.contracts import InMemoryRuntimeEventStore
        from Agent.runtime import ModelResponse, RuntimeEventProjector, ToolExecutor
        from Agent.runtime.execution.errors import HarnessRuntimeError
        from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
        from Agent.runtime.loop.agent_state import initial_agent_state
        from Agent.runtime.loop.support import LoopRuntimeContext
        from Agent.tests.contract._runtime_fakes import FakeModel

        model = FakeModel([
            ModelResponse(content="先说结论", token_usage=2),
            ModelResponse(content="降级答案", done=True, token_usage=3,
                          degraded_error_code="unavailable"),
        ])
        projector = RuntimeEventProjector(InMemoryRuntimeEventStore())
        rt = LoopRuntimeContext(model=model,
            executor=ToolExecutor([], default_timeout_seconds=10),
            projector=projector, limits=for_testing(),
            is_cancelled=lambda: False)
        ctx = KernelContext(rt=rt, run_id="r-deg", thread_id="t-deg")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(graph.ainvoke(
                initial_agent_state(user_input="查", deadline_seconds=600),
                {"configurable": {"thread_id": "ckpt:r-deg"}},
                context=ctx, durability="sync"))
        assert exc.value.code is ErrorCode.MODEL_PROVIDER_UNAVAILABLE
        assert exc.value.error.details["degraded_error_code"] == "unavailable"

    def test_degraded_marker_survives_checkpoint_message(self):
        """降级标记随 AIMessage checkpoint 持久（适配器元数据透传）。"""
        from Agent.runtime import ModelResponse
        from Agent.runtime.loop.agent_kernel.adapter import (
            response_to_ai_message,
        )

        message = response_to_ai_message(ModelResponse(
            content="降级答案", degraded_error_code="unavailable"))
        # wrap 的检测读 _pack_response 的 response_metadata（LC 原生元数据）
        assert message.response_metadata["heritage_degraded_error_code"] == (
            "unavailable")
        # 正常响应不携带标记
        assert "heritage_degraded_error_code" not in (
            response_to_ai_message(ModelResponse(content="正常")).response_metadata)


class TestConfig:
    def test_fallback_model_and_breaker_defaults(self):
        env = {
            "LLM_PROVIDER": "openai", "LLM_BASE_URL": "https://api.example.com/v1",
            "LLM_API_KEY": "k", "LLM_MODEL": "m1",
            "LLM_CONTEXT_WINDOW_TOKENS": "100000",
        }
        config = load_canonical_llm_config(env)
        assert config is not None
        assert config.fallback_model is None
        assert config.breaker_threshold == 5
        assert config.breaker_recovery_seconds == 60.0

    def test_fallback_model_loads(self):
        env = {
            "LLM_PROVIDER": "openai", "LLM_BASE_URL": "https://api.example.com/v1",
            "LLM_API_KEY": "k", "LLM_MODEL": "m1",
            "LLM_FALLBACK_MODEL": "m2",
            "AGENT_LLM_BREAKER_THRESHOLD": "3",
            "AGENT_LLM_BREAKER_RECOVERY_SECONDS": "30",
        }
        config = load_canonical_llm_config(env)
        assert config is not None
        assert config.fallback_model == "m2"
        assert config.breaker_threshold == 3
        assert config.breaker_recovery_seconds == 30.0

    def test_fallback_same_as_model_rejected(self):
        env = {
            "LLM_PROVIDER": "openai", "LLM_BASE_URL": "https://api.example.com/v1",
            "LLM_API_KEY": "k", "LLM_MODEL": "m1",
            "LLM_FALLBACK_MODEL": "m1",
        }
        with pytest.raises(Exception) as exc:
            load_canonical_llm_config(env)
        assert "不得与 LLM_MODEL 相同" in str(exc.value)

    def test_invalid_breaker_params_fail_closed(self):
        env = {
            "LLM_PROVIDER": "openai", "LLM_BASE_URL": "https://api.example.com/v1",
            "LLM_API_KEY": "k", "LLM_MODEL": "m1",
            "AGENT_LLM_BREAKER_THRESHOLD": "0",
        }
        with pytest.raises(Exception):
            load_canonical_llm_config(env)

    def test_fallback_capabilities_default_inherit_primary(self):
        """fallback 能力四键缺省继承主模型，向后兼容。"""
        env = {
            "LLM_PROVIDER": "openai", "LLM_BASE_URL": "https://api.example.com/v1",
            "LLM_API_KEY": "k", "LLM_MODEL": "m1",
            "LLM_FALLBACK_MODEL": "m2",
            "LLM_CONTEXT_WINDOW_TOKENS": "100000",
            "LLM_MAX_TOKENS": "16384",
            "LLM_REASONING_EFFORT": "high",
        }
        config = load_canonical_llm_config(env)
        assert config.fallback_max_tokens == 16384
        assert config.fallback_context_window_tokens == 100000
        assert config.fallback_reasoning_effort == "high"
        assert config.fallback_reasoning_reserve_tokens == 8192

    def test_fallback_capabilities_explicit_override(self):
        env = {
            "LLM_PROVIDER": "openai", "LLM_BASE_URL": "https://api.example.com/v1",
            "LLM_API_KEY": "k", "LLM_MODEL": "m1",
            "LLM_FALLBACK_MODEL": "m2",
            "LLM_CONTEXT_WINDOW_TOKENS": "100000",
            "LLM_REASONING_EFFORT": "high",
            "LLM_FALLBACK_MAX_TOKENS": "4096",
            "LLM_FALLBACK_CONTEXT_WINDOW_TOKENS": "32768",
            "LLM_FALLBACK_REASONING_EFFORT": "low",
        }
        config = load_canonical_llm_config(env)
        assert config.fallback_max_tokens == 4096
        assert config.fallback_context_window_tokens == 32768
        assert config.fallback_reasoning_effort == "low"
        # effort 显式改为 low → 预留按 low 档推导（未显式给 reserve）。
        assert config.fallback_reasoning_reserve_tokens == 2048

    @pytest.mark.parametrize("overrides", [
        {"LLM_FALLBACK_MAX_TOKENS": "-1"},
        {"LLM_FALLBACK_MAX_TOKENS": "abc"},
        {"LLM_FALLBACK_CONTEXT_WINDOW_TOKENS": "1.5"},
        {"LLM_FALLBACK_REASONING_EFFORT": "extreme"},
        {"LLM_FALLBACK_REASONING_RESERVE_TOKENS": "-1"},
        {"LLM_FALLBACK_CONTEXT_WINDOW_TOKENS": "512",
         "LLM_FALLBACK_MAX_TOKENS": "512"},
        {"LLM_FALLBACK_MAX_TOKENS": "1024",
         "LLM_FALLBACK_REASONING_RESERVE_TOKENS": "2048"},
        {"LLM_FALLBACK_CONTEXT_WINDOW_TOKENS": "4096",
         "LLM_FALLBACK_REASONING_RESERVE_TOKENS": "8192"},
    ])
    def test_fallback_capabilities_invalid_fail_closed(self, overrides):
        env = {
            "LLM_PROVIDER": "openai", "LLM_BASE_URL": "https://api.example.com/v1",
            "LLM_API_KEY": "k", "LLM_MODEL": "m1",
            "LLM_FALLBACK_MODEL": "m2",
            **overrides,
        }
        with pytest.raises(CanonicalLlmConfigError):
            load_canonical_llm_config(env)


class TestModelResponseCompat:
    def test_degraded_field_positional_compat(self):
        from Agent.runtime import ModelResponse

        # 既有位置参数构造不受尾部新字段影响（content..token_usage 共 10 位）
        response = ModelResponse("内容", [], False, "", [], False, False,
                                 "", True, 7)
        assert response.done is True and response.token_usage == 7
        assert response.degraded_error_code is None
        assert ModelResponse(content="x",
                             degraded_error_code="timeout").degraded_error_code == (
            "timeout")


class TestProbeRelease:
    """半开探针被非 provider 异常退出时必须释放，
 否则熔断器永久 half_open、全部流量降级、进程级不可自愈。"""

    def test_abandon_probe_releases_marker(self):
        now = [1000.0]
        breaker = ProviderCircuitBreaker(threshold=1, recovery_seconds=10,
                                         clock=lambda: now[0])
        breaker.record_failure("unavailable")   # → open
        now[0] += 11                            # 窗口过 → half_open
        assert breaker.allow_probe() is True
        assert breaker.allow_probe() is False    # 探针已占用
        breaker.abandon_probe()                  # 非 provider 异常
        assert breaker.allow_probe() is True     # 可再探（未卡死）
        assert breaker.state == BREAKER_STATE_HALF_OPEN

    def test_non_provider_exception_during_probe_releases(self):
        """端到端：探针期间抛非 provider 异常（模拟预算预扣不足）→ 不卡死。"""
        from Agent.runtime.model_provider import ProviderRuntimeModel

        class RaisingProvider:
            def __init__(self, exc):
                self.exc = exc
                self.calls = 0

            async def complete(self, payload):
                self.calls += 1
                raise self.exc

        breaker = ProviderCircuitBreaker(threshold=1, recovery_seconds=10)
        breaker.record_failure("unavailable")   # open
        breaker._open_until = 0.0               # 立即过期 → half_open
        provider = RaisingProvider(RuntimeError("budget shortfall"))
        model = ProviderRuntimeModel(provider, max_retries=0, breaker=breaker)
        for _ in range(3):
            with pytest.raises(RuntimeError):
                asyncio.run(model.step(_request(user_input="x")))
        # 每次探针都被释放并重试真调用（而非永久 fast-fail）
        assert provider.calls == 3
        assert breaker.state == BREAKER_STATE_HALF_OPEN


class TestDegradeBudgetAndClock:
    """降级路径的时间窗口、预算门与限流器。"""

    def test_degraded_call_shrinks_remaining_window(self):
        """降级调用把主模型已耗时从次模型窗口扣减。

 用捕获型次模型断言**真实传给次模型的** remaining 小于原始窗口、
 且随主模型耗时缩短（不在测试内自算扣减值，否则对扣减逻辑零覆盖）。
 """
        from dataclasses import replace as _replace

        from Agent.runtime.model_provider import ProviderRuntimeModel

        captured: dict[str, float | None] = {}

        class Capturing:
            async def complete(self, payload):
                return _ok("次模型")

        class CapturingModel(ProviderRuntimeModel):
            async def step(self, request):
                captured["remaining"] = request.remaining_wall_clock_seconds
                return await super().step(request)

        fallback = CapturingModel(Capturing(), max_retries=0)
        model = ProviderRuntimeModel(Capturing(), max_retries=0,
                                     fallback_model=fallback)
        base = _replace(_request(user_input="x"),
                        remaining_wall_clock_seconds=40.0)
        # 主模型耗 35s → 次模型只见剩余 5s
        asyncio.run(model._degraded_call(base, elapsed=35.0))
        assert captured["remaining"] == pytest.approx(5.0)
        # 主模型耗 10s → 30s（随耗时单调缩短）
        asyncio.run(model._degraded_call(base, elapsed=10.0))
        assert captured["remaining"] == pytest.approx(30.0)
        # 无耗时 → 原窗口
        asyncio.run(model._degraded_call(base, elapsed=0.0))
        assert captured["remaining"] == pytest.approx(40.0)
        # 超出窗口 → 钳到 0，次模型零网络调用即按 Run 执行上限失败（不越截止）
        from Agent.core.contracts import ErrorCode
        from Agent.runtime.execution.errors import HarnessRuntimeError

        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(model._degraded_call(base, elapsed=60.0))
        assert exc.value.code is ErrorCode.RUN_LIMIT_EXCEEDED
        assert captured["remaining"] == 0.0

    def test_carry_charged_counts_toward_reservation(self):
        """结转预留计入预算门：剩余额度不足时 reserve 被拦截（而非放行）。"""
        from Agent.core.contracts import ErrorCode
        from Agent.runtime.models.model_accounting import (
            RESERVATION_SHORTFALL_MESSAGE,
            ModelBudget,
        )
        from Agent.runtime.model_provider import ProviderRuntimeModel
        from Agent.runtime.execution.errors import HarnessRuntimeError

        class Ok:
            async def complete(self, payload):
                return _ok("次模型")

        # 预算门需要窗口配置（否则先撞"缺少窗口"校验）
        model = ProviderRuntimeModel(Ok(), max_retries=0,
                                     context_window_tokens=100000)
        request = _request(user_input="x",
                           budget=ModelBudget(1500, 200, lambda r: None),
                           carry_charged=1241)
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(model.step(request))
        # 预扣门拦截：carry(1241) + 本次预留 > 1500
        assert exc.value.error.message == RESERVATION_SHORTFALL_MESSAGE
        assert exc.value.code is ErrorCode.RUN_LIMIT_EXCEEDED
        # 对照：无结转时同一预算可放行（证明拦截来自 carry）
        ok = asyncio.run(model.step(_request(
            user_input="x", budget=ModelBudget(1500, 200, lambda r: None))))
        assert ok.content == "次模型"

    def test_retry_reservation_shortfall_preserves_provider_failure(self):
        """重试因预留不足无法发起时，保留供应商失败语义而非误报执行上限。"""
        from Agent.runtime.models.model_accounting import ModelBudget
        from Agent.runtime.model_provider import ProviderRuntimeModel

        provider = _FakeProvider([
            ModelProviderFailureError(ModelProviderFailureKind.UNAVAILABLE),
            ModelProviderFailureError(ModelProviderFailureKind.UNAVAILABLE),
            _ok("不会调用"),
        ])
        model = ProviderRuntimeModel(
            provider, max_retries=2, retry_backoff_seconds=0.001,
            retry_jitter=False, context_window_tokens=100000)
        request = _request(
            user_input="x",
            budget=ModelBudget(5000, 1000, lambda receipt: None))
        with pytest.raises(ModelProviderFailureError) as exc:
            asyncio.run(model.step(request))
        assert exc.value.kind is ModelProviderFailureKind.UNAVAILABLE
        assert exc.value.retries_exhausted is True
        assert exc.value.code is not ErrorCode.RUN_LIMIT_EXCEEDED
        # 两次真实尝试后，第三次预留不足直接以供应商失败收尾，不再发网络调用。
        assert provider.calls == 2

    def test_fallback_shares_rate_limiter(self):
        """接线断言：工厂为次模型传入同一 rate_limiter（构造源码级）。"""
        import inspect

        from Agent.runtime import model_provider as mp

        source = inspect.getsource(mp.build_canonical_production_model)
        fallback_block = source.split("if config.fallback_model:")[1]
        assert "rate_limiter=rate_limiter" in fallback_block
