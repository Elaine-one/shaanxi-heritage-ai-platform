# -*- coding: utf-8 -*-
"""Responses 传输契约测试（MockTransport，零真实网络）。

覆盖：chat 历史 -> Responses input 的条目映射（function_call /
function_call_output）、tools 扁平化、thinking 剔除与 max_tokens 翻译、
响应归一化为 chat 形状（content / tool_calls / finish_reason / usage），
以及工厂按 `/responses` 后缀选择传输并沿用流式配置。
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
    build_canonical_production_model,
)
from Agent.runtime.model_provider.provider import _ModelHttpPayload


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
        # Responses 入参的系统级指令用 developer 角色（内联 system 在
        # user 之后会被模型降级为普通文本，不受系统指令优先级约束）。
        assert items[0] == {"role": "developer", "content": "你是助手。"}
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

    def test_system_note_after_user_maps_to_developer_role(self):
        transport = _transport(lambda req: httpx.Response(200, json={}))
        request = ModelCallRequest(
            messages=(
                ModelCallMessage(role="system", content="系统设定"),
                ModelCallMessage(role="user", content="用户消息"),
                ModelCallMessage(role="system", content="先落稿再补查"),
            ),
            tools=(), run_id="r", thread_id="t",
        )
        payload = transport.build_chat_payload(request)
        assert [item.get("role") for item in payload["input"]] == [
            "developer", "user", "developer"]
        assert payload["input"][-1]["content"] == "先落稿再补查"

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

    async def test_usage_details_cache_and_reasoning_are_preserved(self):
        transport = _transport(lambda req: httpx.Response(200, json={
            "status": "completed", "output": [], "usage": {
                "input_tokens": 120, "output_tokens": 30, "total_tokens": 150,
                "input_tokens_details": {"cached_tokens": 96},
                "output_tokens_details": {"reasoning_tokens": 12},
            }}))
        result = await transport.complete(_ModelHttpPayload({"input": []}, "t"))
        assert result["usage"] == {
            "prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150,
            "prompt_tokens_details": {"cached_tokens": 96},
            "completion_tokens_details": {"reasoning_tokens": 12},
        }

    async def test_incomplete_maps_to_length(self):
        transport = _transport(lambda req: httpx.Response(200, json={
            "status": "incomplete",
            "output": [{"type": "message", "content": [
                {"type": "output_text", "text": "未完"}]}],
        }))
        result = await transport.complete(_ModelHttpPayload({"input": []}, "t"))
        assert result["choices"][0]["finish_reason"] == "length"

    async def test_http_error_classified(self):
        transport = _transport(lambda req: httpx.Response(
            400, json={"error": {"code": "invalid_request_error"}}))
        with pytest.raises(ModelProviderFailureError) as caught:
            await transport.complete(_ModelHttpPayload({"input": []}, "t"))
        assert caught.value.kind is ModelProviderFailureKind.REQUEST_REJECTED

    async def test_stream_maps_text_deltas_tool_calls_usage_and_finish(self):
        sse = "\n\n".join([
            "event: response.created\ndata: " + json.dumps({
                "type": "response.created", "response": {"status": "in_progress"}}),
            "event: response.output_text.delta\ndata: " + json.dumps({
                "type": "response.output_text.delta", "delta": "皮影"}),
            "event: response.output_text.delta\ndata: " + json.dumps({
                "type": "response.output_text.delta", "delta": "戏。"}),
            "event: response.completed\ndata: " + json.dumps({
                "type": "response.completed", "response": {
                    "status": "completed",
                    "output": [
                        {"type": "message", "content": [
                            {"type": "output_text", "text": "皮影戏。"}]},
                        {"type": "function_call", "call_id": "call_7",
                         "name": "lookup", "arguments": '{"q": "皮影"}'},
                    ],
                    "usage": {"input_tokens": 10, "output_tokens": 5,
                              "total_tokens": 15},
                }}),
        ])
        captured = {}

        def handler(request):
            captured["body"] = json.loads(request.content.decode())
            return httpx.Response(200, text=sse,
                                  headers={"content-type": "text/event-stream"})

        transport = _transport(handler)
        frames = [frame async for frame in transport.stream(
            _ModelHttpPayload({"input": [], "thinking": {"type": "disabled"},
                               "max_tokens": 100}, "t"))]
        assert captured["body"]["stream"] is True
        assert captured["body"]["max_output_tokens"] == 100
        assert "thinking" not in captured["body"]
        assert [frame["choices"][0]["delta"].get("content") for frame in frames[:-1]] == [
            "皮影", "戏。"]
        final = frames[-1]
        choice = final["choices"][0]
        assert choice["finish_reason"] == "tool_calls"
        assert choice["delta"]["tool_calls"][0]["id"] == "call_7"
        assert choice["delta"]["tool_calls"][0]["function"]["name"] == "lookup"
        assert final["usage"] == {
            "prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}

    async def test_provider_stream_yields_text_tool_call_and_done(self):
        from Agent.runtime.model_provider import (
            ModelStreamDone, ModelStreamTextDelta, ModelStreamToolCall,
            OpenAICompatibleProvider,
        )

        nl = chr(10)
        sse = "".join([
            "event: response.output_text.delta" + nl + "data: " + json.dumps({
                "type": "response.output_text.delta", "delta": "皮影"}) + nl + nl,
            "event: response.completed" + nl + "data: " + json.dumps({
                "type": "response.completed", "response": {
                    "status": "completed",
                    "output": [
                        {"type": "message", "content": [
                            {"type": "output_text", "text": "皮影"}]},
                        {"type": "function_call", "call_id": "call_7",
                         "name": "lookup", "arguments": '{"q": "皮影"}'},
                    ],
                    "usage": {"input_tokens": 10, "output_tokens": 5,
                              "total_tokens": 15},
                }}) + nl + nl,
        ])
        transport = _transport(lambda req: httpx.Response(
            200, text=sse, headers={"content-type": "text/event-stream"}))
        provider = OpenAICompatibleProvider(transport, model_name="m")
        request = ModelCallRequest(
            messages=(ModelCallMessage(role="user", content="查一下"),),
            tools=(), run_id="r", thread_id="t",
        )
        events = [event async for event in provider.stream(request)]
        deltas = [e for e in events if isinstance(e, ModelStreamTextDelta)]
        calls = [e for e in events if isinstance(e, ModelStreamToolCall)]
        done = [e for e in events if isinstance(e, ModelStreamDone)]
        assert [d.text for d in deltas] == ["皮影"]
        assert [(c.tool_call_id, c.name, c.arguments) for c in calls] == [
            ("call_7", "lookup", {"q": "皮影"})]
        assert len(done) == 1 and done[0].finish_reason == "tool_calls"
        assert done[0].usage.total_tokens == 15

    async def test_incomplete_content_filter_is_not_treated_as_length(self):
        transport = _transport(lambda req: httpx.Response(200, json={
            "status": "incomplete",
            "incomplete_details": {"reason": "content_filter"},
            "output": [{"type": "message", "content": [
                {"type": "output_text", "text": "部分"}]}],
        }))
        result = await transport.complete(_ModelHttpPayload({"input": []}, "t"))
        assert result["choices"][0]["finish_reason"] == "content_filter"

    async def test_response_failed_stream_classifies_retryable_provider_error(self):
        def sse_for(code):
            return "\n\n".join([
                "event: response.failed\ndata: " + json.dumps({
                    "type": "response.failed",
                    "response": {"status": "failed", "error": {"code": code}},
                }),
            ])
        for code, expected in (("rate_limit_exceeded", ModelProviderFailureKind.UNAVAILABLE),
                               ("server_error", ModelProviderFailureKind.UNAVAILABLE),
                               ("invalid_api_key", ModelProviderFailureKind.AUTH_FAILED),
                               ("unknown_error", ModelProviderFailureKind.REQUEST_REJECTED)):
            transport = _transport(lambda req, code=code: httpx.Response(
                200, text=sse_for(code), headers={"content-type": "text/event-stream"}))
            with pytest.raises(ModelProviderFailureError) as caught:
                async for _ in transport.stream(_ModelHttpPayload({"input": []}, "t")):
                    pass
            assert caught.value.kind is expected

    async def test_stream_prefix_mismatch_fails_closed(self):
        sse = "\n\n".join([
            "event: response.output_text.delta\ndata: " + json.dumps({
                "type": "response.output_text.delta", "delta": "皮影"}),
            "event: response.completed\ndata: " + json.dumps({
                "type": "response.completed", "response": {
                    "status": "completed",
                    "output": [{"type": "message", "content": [
                        {"type": "output_text", "text": "完全不同的终帧"}]}],
                }}),
        ])
        transport = _transport(lambda req: httpx.Response(
            200, text=sse, headers={"content-type": "text/event-stream"}))
        with pytest.raises(ModelProviderFailureError) as caught:
            async for _ in transport.stream(_ModelHttpPayload({"input": []}, "t")):
                pass
        assert caught.value.kind is ModelProviderFailureKind.MALFORMED_RESPONSE

    async def test_stream_without_final_event_fails_closed(self):
        def handler(request):
            return httpx.Response(200, text=(
                "event: response.created\ndata: " + json.dumps({
                    "type": "response.created"}) + "\n\n"),
                headers={"content-type": "text/event-stream"})

        transport = _transport(handler)
        with pytest.raises(ModelProviderFailureError) as caught:
            async for _ in transport.stream(_ModelHttpPayload({"input": []}, "t")):
                pass
        assert caught.value.kind is ModelProviderFailureKind.MALFORMED_RESPONSE


class TestFactorySelection:
    async def test_responses_base_selects_transport_and_keeps_streaming_config(self):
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
        assert model._use_streaming is True
        await model.aclose()

    async def test_responses_streaming_can_be_disabled_by_config(self):
        env = {
            "LLM_PROVIDER": "openai_compatible",
            "LLM_BASE_URL": "https://opencode.ai/inference/go/openai/v1/responses",
            "LLM_API_KEY": "test-key",
            "LLM_MODEL": "some-model",
            "LLM_STREAMING": "0",
        }
        model = build_canonical_production_model(env, limits=for_testing())
        assert model._use_streaming is False
        await model.aclose()
