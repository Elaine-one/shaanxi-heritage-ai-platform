"""OpenCode Go routing metadata is request-local and absent from JSON."""
import asyncio
import json
from urllib.parse import urlsplit

import httpx
import pytest

from Agent.runtime.model_provider import (
    ModelCallRequest, OpenAICompatibleProvider, OpenAICompatibleTransport,
    ModelProviderFailureError,
)


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("base_url", [
    "https://opencode.ai/zen/go/v1", "https://opencode.ai/inference/go/openai/v1",
    "https://example.test/v1",
    "https://opencode.ai.evil.test/zen/go/v1",
])
def test_headers_are_scoped_stable_and_isolated(base_url, streaming):
    seen = []

    def handler(request):
        seen.append(request)
        if streaming:
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  text='data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"},
                                                     "finish_reason": "stop"}]})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            transport = OpenAICompatibleTransport(base_url=base_url, api_key="test-only",
                                                  timeout_seconds=5, client=client)
            provider = OpenAICompatibleProvider(transport, model_name="test-model")
            async def call(thread, run):
                request = ModelCallRequest(messages=(), tools=(), run_id=run, thread_id=thread)
                if streaming:
                    return [item async for item in provider.stream(request)]
                return await provider.complete(request)
            await asyncio.gather(call("thread-a", "run-1"), call("thread-b", "run-2"))
            await call("thread-a", "run-3")

    asyncio.run(scenario())
    for request in seen:
        body = json.loads(request.content)
        assert "session_id" not in body and "thread_id" not in body
        assert "x-opencode-session" not in body
    if urlsplit(base_url).hostname == "opencode.ai":
        sessions = [request.headers["x-opencode-session"] for request in seen]
        assert sessions[0] == sessions[2] and sessions[0] != sessions[1]
        assert len(sessions[0]) == 64 and "thread-a" not in sessions[0]
        assert all(request.headers["user-agent"] == "heritage-travel-agent/1.0"
                   for request in seen)
    else:
        assert all("x-opencode-session" not in request.headers for request in seen)


@pytest.mark.parametrize("streaming", [False, True])
def test_missing_session_rejected_before_network(streaming):
    def handler(request):
        pytest.fail("missing routing session must fail before HTTP")

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            transport = OpenAICompatibleTransport(base_url="https://opencode.ai/zen/go/v1",
                                                  api_key="test-only", timeout_seconds=5,
                                                  client=client)
            with pytest.raises(ModelProviderFailureError):
                if streaming:
                    [item async for item in transport.stream({"messages": []})]
                else:
                    await transport.complete({"messages": []})
    asyncio.run(scenario())
