# -*- coding: utf-8 -*-
"""模型失败分类、限流/超时/取消与重试语义（离线契约）。"""
from __future__ import annotations

import asyncio

import httpx
import pytest

from Agent.core.contracts import ErrorCode
from Agent.runtime import ModelRequest
from Agent.runtime.models.model_accounting import ModelBudget
from Agent.runtime.model_provider import (
    ModelCallMessage,
    ModelCallRequest,
    ModelCallResult,
    ModelProviderFailureError,
    ModelProviderFailureKind,
    ModelStreamDone,
    ModelStreamTextDelta,
    ModelTokenUsage,
    OpenAICompatibleProvider,
    OpenAICompatibleTransport,
    ProviderRuntimeModel,
    ResponsesTransport,
)

_BASE_ENV = {
    "LLM_PROVIDER": "openai_compatible",
    "LLM_BASE_URL": "https://llm.example.test/v1",
    "LLM_API_KEY": "test-key",
    "LLM_MODEL": "chosen-model",
}


def _request():
    return ModelCallRequest(
        messages=(ModelCallMessage("user", "问题"),), tools=(),
        run_id="run", thread_id="thread")


async def _complete_with(responder):
    async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as client:
        transport = OpenAICompatibleTransport(
            base_url=_BASE_ENV["LLM_BASE_URL"], api_key=_BASE_ENV["LLM_API_KEY"],
            timeout_seconds=5, client=client)
        provider = OpenAICompatibleProvider(transport, model_name="chosen-model")
        try:
            await provider.complete(_request())
        finally:
            await provider.aclose()


@pytest.mark.parametrize(
    "status,payload,kind,reason,retryable,message,code,headers",
    [
        (429, {"error": {"code": "rate_limit_exceeded"}},
         ModelProviderFailureKind.UNAVAILABLE, "rate_limited", True,
         "模型服务请求繁忙，请稍后重试", ErrorCode.MODEL_PROVIDER_UNAVAILABLE,
         {"Retry-After": "3"}),
        (429, {"error": {"code": "insufficient_quota"}},
         ModelProviderFailureKind.QUOTA_EXHAUSTED, None, False,
         "模型服务额度已用尽", ErrorCode.MODEL_PROVIDER_REJECTED, {}),
        (402, {"error": {"code": "payment_required"}},
         ModelProviderFailureKind.QUOTA_EXHAUSTED, None, False,
         "模型服务额度已用尽", ErrorCode.MODEL_PROVIDER_REJECTED, {}),
        (401, {"error": {"code": "invalid_api_key"}},
         ModelProviderFailureKind.AUTH_FAILED, None, False,
         "模型服务认证失败", ErrorCode.MODEL_PROVIDER_REJECTED, {}),
        (403, {"error": {"code": "forbidden"}},
         ModelProviderFailureKind.AUTH_FAILED, None, False,
         "模型服务认证失败", ErrorCode.MODEL_PROVIDER_REJECTED, {}),
        (500, {"error": {"code": "internal_error"}},
         ModelProviderFailureKind.UNAVAILABLE, None, True,
         "模型服务暂时不可用", ErrorCode.MODEL_PROVIDER_UNAVAILABLE, {}),
        (503, {"error": {"code": "service_unavailable"}},
         ModelProviderFailureKind.UNAVAILABLE, None, True,
         "模型服务暂时不可用", ErrorCode.MODEL_PROVIDER_UNAVAILABLE, {}),
        (400, {"error": {"code": "invalid_request"}},
         ModelProviderFailureKind.REQUEST_REJECTED, None, False,
         "模型服务拒绝了本次请求", ErrorCode.MODEL_PROVIDER_REJECTED, {}),
        (400, {"error": {"code": "context_length_exceeded"}},
         ModelProviderFailureKind.CONTEXT_OVERFLOW, None, False,
         "请求超出模型上下文窗口", ErrorCode.MODEL_PROVIDER_REJECTED, {}),
    ],
)
def test_http_failures_are_classified_with_safe_messages(
    status, payload, kind, reason, retryable, message, code, headers,
):
    async def responder(request):
        return httpx.Response(status, json=payload, headers=headers)

    with pytest.raises(ModelProviderFailureError) as caught:
        asyncio.run(_complete_with(responder))
    failure = caught.value
    assert failure.kind is kind
    assert failure.reason == (reason or kind.value)
    assert failure.retryable is retryable
    assert failure.code is code
    assert message in failure.error.message
    assert "llm.example.test" not in failure.error.message
    assert "test-key" not in failure.error.message
    if reason is not None:
        assert failure.error.details == {"reason": reason}
    if status == 429 and payload["error"]["code"] == "rate_limit_exceeded":
        assert failure.retry_after_seconds == 3


def test_request_timeout_and_connect_failure_are_distinguished():
    async def timeout_responder(request):
        raise httpx.ReadTimeout("timed out", request=request)

    async def connect_responder(request):
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(ModelProviderFailureError) as timed_out:
        asyncio.run(_complete_with(timeout_responder))
    assert timed_out.value.kind is ModelProviderFailureKind.TIMEOUT
    assert timed_out.value.retryable is True
    assert "响应超时" in timed_out.value.error.message

    with pytest.raises(ModelProviderFailureError) as unavailable:
        asyncio.run(_complete_with(connect_responder))
    assert unavailable.value.kind is ModelProviderFailureKind.UNAVAILABLE
    assert unavailable.value.retryable is True
    assert "暂时不可用" in unavailable.value.error.message


def test_retry_exhaustion_preserves_rate_limit_reason_and_message():
    class AlwaysRateLimited:
        def __init__(self):
            self.calls = 0

        async def complete(self, request):
            self.calls += 1
            raise ModelProviderFailureError(
                ModelProviderFailureKind.UNAVAILABLE, reason="rate_limited")

        def stream(self, request):
            raise NotImplementedError

        async def aclose(self):
            pass

    provider = AlwaysRateLimited()
    model = ProviderRuntimeModel(
        provider, max_retries=1, retry_backoff_seconds=0.001,
        context_window_tokens=100000)
    request = ModelRequest(
        run_id="run", thread_id="thread", user_input="问题",
        budget=ModelBudget(100000, 1000, lambda _: None))
    with pytest.raises(ModelProviderFailureError) as caught:
        asyncio.run(model.step(request))
    failure = caught.value
    assert provider.calls == 2
    assert failure.kind is ModelProviderFailureKind.UNAVAILABLE
    assert failure.reason == "rate_limited"
    assert failure.retries_exhausted is True
    assert failure.error.message == "模型服务请求繁忙，请稍后重试（重试已耗尽）"
    assert failure.error.details == {"reason": "rate_limited"}


def test_cancellation_propagates_without_retry():
    class Cancelled:
        def __init__(self):
            self.calls = 0

        async def complete(self, request):
            self.calls += 1
            raise asyncio.CancelledError()

        def stream(self, request):
            raise NotImplementedError

        async def aclose(self):
            pass

    provider = Cancelled()
    model = ProviderRuntimeModel(
        provider, max_retries=2, retry_backoff_seconds=0.001,
        context_window_tokens=100000)
    request = ModelRequest(
        run_id="run", thread_id="thread", user_input="问题",
        budget=ModelBudget(100000, 1000, lambda _: None))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(model.step(request))
    assert provider.calls == 1


def test_visible_stream_delta_prevents_retry_of_failed_attempt():
    class BrokenStream:
        def __init__(self):
            self.calls = 0

        async def complete(self, request):
            raise NotImplementedError

        async def stream(self, request):
            self.calls += 1
            yield ModelStreamTextDelta("已对用户可见的片段")
            raise ModelProviderFailureError(ModelProviderFailureKind.UNAVAILABLE)

        async def aclose(self):
            pass

    provider = BrokenStream()
    model = ProviderRuntimeModel(
        provider, use_streaming=True, max_retries=2,
        retry_backoff_seconds=0.001, context_window_tokens=100000)
    emitted = []
    request = ModelRequest(
        run_id="run", thread_id="thread", user_input="问题",
        stream_sink=emitted.append,
        budget=ModelBudget(100000, 1000, lambda _: None))
    with pytest.raises(ModelProviderFailureError) as caught:
        asyncio.run(model.step(request))
    # 已投影可见增量：不得重试（避免重复投影），也不重复执行任何工具。
    assert provider.calls == 1
    assert emitted == ["已对用户可见的片段"]
    assert caught.value.retries_exhausted is True


def test_responses_failed_rate_limit_keeps_reason():
    with pytest.raises(ModelProviderFailureError) as caught:
        ResponsesTransport._to_chat_shape({
            "status": "failed",
            "error": {"code": "rate_limit_exceeded"},
        })
    assert caught.value.kind is ModelProviderFailureKind.UNAVAILABLE
    assert caught.value.reason == "rate_limited"
    assert caught.value.error.message == "模型服务请求繁忙，请稍后重试"


@pytest.mark.parametrize("stream", [False, True])
def test_missing_usage_fails_closed_with_retryable_budget_accounting(stream):
    class NoUsage:
        def __init__(self):
            self.calls = 0

        async def complete(self, request):
            self.calls += 1
            return ModelCallResult(content="完成", finish_reason="stop", usage=None)

        async def stream(self, request):
            self.calls += 1
            yield ModelStreamTextDelta("完成")
            yield ModelStreamDone(usage=None, finish_reason="stop")

        async def aclose(self):
            pass

    provider = NoUsage()
    model = ProviderRuntimeModel(
        provider, use_streaming=stream, max_retries=2,
        retry_backoff_seconds=0.001, context_window_tokens=100000)
    receipts = []
    request = ModelRequest(
        run_id="run", thread_id="thread", user_input="问题",
        budget=ModelBudget(100000, 1000, receipts.append))
    with pytest.raises(Exception) as caught:
        asyncio.run(model.step(request))
    assert getattr(caught.value, "code", None) is ErrorCode.MODEL_PROVIDER_REJECTED
    assert "用量" in caught.value.error.message
    assert provider.calls == 1
    assert receipts[-1]["phase"] == "unknown"
