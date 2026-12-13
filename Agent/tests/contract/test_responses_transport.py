# -*- coding: utf-8 -*-
"""Responses 传输契约测试（MockTransport，零真实网络）。

覆盖：chat 历史 -> Responses input 的条目映射（function_call /
function_call_output）、tools 扁平化、thinking 剔除与 max_tokens 翻译、
响应归一化为 chat 形状（content / tool_calls / finish_reason / usage），
以及工厂按 `/responses` 后缀选择传输并强制非流式。
"""

from __future__ import annotations

import json

import httpx
import pytest

from Agent.core.contracts import for_testing
from Agent.runtime.model_provider import (
    ModelCallMessage,
    ModelCallRequest,
    ModelProviderFailureError,
    ModelProviderFailureKind,
    ModelToolCall,
    ModelToolSpec,
    ProviderRuntimeModel,
    ResponsesTransport,
    _ModelHttpPayload,
    build_canonical_production_model,
)


pytestmark = pytest.mark.asyncio


def _request() -> ModelCallRequest:
    return ModelCallRequest(
        messages=(
            ModelCallMessage(role="system", content="你是助手。"),
            ModelCallMessage(
                role="assistant", content="我查一下。",
                tool_calls=(
                    ModelToolCall(tool_call_id="call_1", name="lookup", arguments={"q": "皮影"}),
                    ModelToolCall(tool_call_id="call_2", name="lookup", arguments={"q": "秦腔"}),
                ),
            ),
            ModelCallMessage(role="tool", content='{"hits": 1}', tool_call_id="call_1"),
            ModelCallMessage(role="tool", content='{"hits": 2}', tool_call_id="call_2"),
            ModelCallMessage(role="user", content="继续回答。"),
        ),
        tools=(
            ModelToolSpec(
                name="lookup", description="查询",
                input_schema={"type": "object", "properties": {"q": {"type": "string"}}},
            ),
        ),
        run_id="run-1", thread_id="thread-1",
    )


def _transport(handler) -> ResponsesTransport:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return ResponsesTransport(
        base_url="https://opencode.ai/inference/go/openai/v1/responses",
        api_key="test-key", timeout_seconds=10, client=client,
    )


class TestResponsesPayloadMapping:
    def test_tool_history_maps_to_function_items(self):
        transport = _transport(lambda req: httpx.Response(200, json={}))
        payload = transport.build_chat_payload(_request())
        items = payload["input"]
        assert items[0] == {"role": "system", "content": "你是助手。"}
        assert items[1] == {"role": "assistant", "content": "我查一下。"}
        assert items[2]["type"] == "function_call"
        assert items[2]["call_id"] == "call_1"
        assert json.loads(items[2]["arguments"]) == {"q": "皮影"}
        assert items[3]["type"] == "function_call"
        assert items[4] == {
            "type": "function_call_output", "call_id": "call_1", "output": '{"hits": 1}',
        }
        assert items[6] == {"role": "user", "content": "继续回答。"}
        # tools 扁平化（无 function 包裹层）
        assert payload["tools"] == [{
            "type": "function", "name": "lookup", "description": "查询",
            "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
        }]

    def test_tool_message_without_call_id_fails_closed(self):
        transport = _transport(lambda req: httpx.Response(200, json={}))
        bad = ModelCallRequest(
            messages=(ModelCallMessage(role="tool", content="x"),),
            tools=(), run_id="r", thread_id="t",
        )
        with pytest.raises(ModelProviderFailureError):
            transport.build_chat_payload(bad)


class TestResponsesComplete:
    async def test_parses_message_and_function_call_and_translates_body(self):
        captured = {}

        def handler(request):
            captured["body"] = json.loads(request.content.decode())
            captured["session"] = request.headers.get("x-opencode-session")
            return httpx.Response(200, json={
                "status": "completed",
                "output": [
                    {"type": "message", "content": [
                        {"type": "output_text", "text": "皮影戏以牛皮雕镂见长。"}]},
                    {"type": "function_call", "call_id": "call_9", "name": "lookup",
                     "arguments": '{"q": "碗碗腔"}'},
                ],
                "usage": {"input_tokens": 120, "output_tokens": 30, "total_tokens": 150},
            })

        transport = _transport(handler)
        payload = _ModelHttpPayload(
            {"input": [], "thinking": {"type": "disabled"}, "max_tokens": 8192},
            thread_id="thread-1",
        )
        result = await transport.complete(payload)
        assert "thinking" not in captured["body"]
        assert captured["body"]["max_output_tokens"] == 8192
        assert "max_tokens" not in captured["body"]
        assert captured["session"]
        choice = result["choices"][0]
        assert choice["finish_reason"] == "tool_calls"
        assert choice["message"]["content"] == "皮影戏以牛皮雕镂见长。"
        assert choice["message"]["tool_calls"] == [{
            "id": "call_9", "type": "function",
            "function": {"name": "lookup", "arguments": '{"q": "碗碗腔"}'},
        }]
        assert result["usage"] == {
            "prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150,
        }

    async def test_incomplete_maps_to_length(self):
        transport = _transport(lambda req: httpx.Response(200, json={
            "status": "incomplete",
            "output": [{"type": "message", "content": [
                {"type": "output_text", "text": "未完"}]}],
        }))
        result = await transport.complete(_ModelHttpPayload({"input": []}, "t"))
        assert result["choices"][0]["finish_reason"] == "length"

    async def test_http_error_classified_and_stream_rejected(self):
        transport = _transport(lambda req: httpx.Response(
            400, json={"error": {"code": "invalid_request_error"}}))
        with pytest.raises(ModelProviderFailureError) as caught:
            await transport.complete(_ModelHttpPayload({"input": []}, "t"))
        assert caught.value.kind is ModelProviderFailureKind.REQUEST_REJECTED
        with pytest.raises(ModelProviderFailureError):
            async for _ in transport.stream({}):
                pass


class TestFactorySelection:
    async def test_responses_base_selects_transport_and_disables_streaming(self):
        env = {
            "LLM_PROVIDER": "openai_compatible",
            "LLM_BASE_URL": "https://opencode.ai/inference/go/openai/v1/responses",
            "LLM_API_KEY": "test-key",
            "LLM_MODEL": "some-model",
            "LLM_STREAMING": "1",
        }
        model = build_canonical_production_model(env, limits=for_testing())
        assert isinstance(model, ProviderRuntimeModel)
        assert isinstance(model._provider._transport, ResponsesTransport)
        assert model._use_streaming is False
        await model.aclose()
