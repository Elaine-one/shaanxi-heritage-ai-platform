# -*- coding: utf-8 -*-
"""T2-3 错误韧性契约：熔断器状态机 + 次模型降级 + 降级终态 FAILED。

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
from Agent.runtime.model import ModelRequest
from Agent.runtime.model_provider import (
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


class TestKernelDegradedTerminal:
    def test_degraded_response_fails_run_preserving_content(self):
        """内核：降级标记 → MODEL_PROVIDER_UNAVAILABLE → Run FAILED；
        已产出正文保留（既有唯一 FAILED 终结路径，无新增状态机）。"""
        from langgraph.checkpoint.memory import InMemorySaver

        from Agent.core.contracts import InMemoryRuntimeEventStore
        from Agent.runtime import ModelResponse, RuntimeEventProjector, ToolExecutor
        from Agent.runtime.errors import HarnessRuntimeError
        from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
        from Agent.runtime.loop.agent_state import initial_agent_state
        from Agent.runtime.loop.graph_loop import LoopRuntimeContext
        from _runtime_fakes import FakeModel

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
