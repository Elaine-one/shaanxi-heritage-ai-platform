# -*- coding: utf-8 -*-
"""canonical 模型 provider 边界契约测试（B07-C7）。

覆盖（全部使用 MockTransport / 脚本化替身，**零真实网络、零真实模型**）：

1. ``LLM_*`` 配置矩阵：统一 LLM_*；主键全缺=能力缺席；半配置/空白/
   非法值 fail-closed；统一读取 ``LLM_*``，不读``DB_*``/``AGENT_DB_*``/
   ``AGENT_KB_*``；
2. ``build_canonical_production_model`` 显式工厂边界与默认路径不自动启用；
3. 请求安全：请求头白名单、payload 字段登记制、未知响应字段丢弃、
   递归不可变数据模型；
4. 完成/流式成功映射与失败矩阵（状态码→封闭类别→统一错误码）；
5. 重试/退避/取消语义；
6. ``ProviderRuntimeModel`` 对 ``RuntimeModel`` 协议的适配与类型收窄；
7. 生命周期（client 所有权、幂等关闭）。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import FrozenInstanceError
from types import MappingProxyType

import httpx
import pytest

from Agent.core.contracts import (
    ContextOutput,
    ContextSource,
    ErrorCode,
    ToolDescriptor,
    for_testing,
    new_run_id,
    new_thread_id,
)
from Agent.core.contracts.errors import http_status_for
from Agent.runtime import ModelRequest, ToolCallRequest
from Agent.runtime.model import TURN_CLAIM_TOOL_NAME, TurnClaim, parse_turn_claim
from Agent.runtime.errors import HarnessRuntimeError
from Agent.runtime.model_provider import (
    ModelStreamThinkingDelta,
    CANONICAL_LLM_ENV_KEYS,
    CanonicalLlmConfig,
    CanonicalLlmConfigError,
    ModelCallMessage,
    ModelCallRequest,
    ModelCallResult,
    ModelInteractionRequest,
    ModelProviderFailureError,
    ModelProviderFailureKind,
    ModelStreamDone,
    ModelStreamTextDelta,
    ModelStreamToolCall,
    ModelTokenUsage,
    ModelToolCall,
    ModelToolSpec,
    OpenAICompatibleProvider,
    OpenAICompatibleTransport,
    ProviderRuntimeModel,
    accumulate_stream_events,
    build_canonical_production_model,
    load_canonical_llm_config,
    validate_model_call_result,
)
from Agent.runtime.tools import ToolResult

pytestmark = pytest.mark.asyncio

# 合法配置基样例（非敏感占位值，仅测试内存使用）。
_VALID_ENV = {
    "LLM_PROVIDER": "openai_compatible",
    "LLM_API_KEY": "test-key-not-real",
    "LLM_BASE_URL": "https://llm.example.internal/v1",
    "LLM_MODEL": "test-model",
    "LLM_TIMEOUT_SECONDS": "30",
    "LLM_MAX_RETRIES": "2",
    "LLM_RETRY_BACKOFF_SECONDS": "0.01",
}


def _env(**overrides: str) -> dict[str, str]:
    env = dict(_VALID_ENV)
    env.update(overrides)
    return env


class CapturingTransport(OpenAICompatibleTransport):
    """OpenAICompatibleTransport + 请求捕获（供断言 header/payload）。"""

    def __init__(self, responder):
        self.requests: list[httpx.Request] = []
        client = httpx.AsyncClient(transport=httpx.MockTransport(
            self._capture(responder)))
        super().__init__(
            base_url="https://llm.example.internal/v1",
            api_key="test-key-not-real",
            timeout_seconds=30,
            client=client,
        )

    def _capture(self, responder):
        async def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return await responder(request)
        return handler


def _json_responder(payload: dict, status: int = 200):
    async def responder(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=payload)
    return responder


def _sse_responder(frames: list[str], status: int = 200):
    body = "".join(f"{f}\n\n" for f in frames).encode("utf-8")

    async def responder(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status, content=body,
            headers={"content-type": "text/event-stream"},
        )
    return responder


def _make_transport(env: dict[str, str], handler) -> OpenAICompatibleTransport:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OpenAICompatibleTransport(
        base_url=env["LLM_BASE_URL"],
        api_key=env["LLM_API_KEY"],
        timeout_seconds=int(env["LLM_TIMEOUT_SECONDS"]),
        client=client,
    )


async def _shutdown(transport: OpenAICompatibleTransport) -> None:
    """测试收尾：显式关闭底层 client（测试注入了 client，transport 不代关）。"""
    await transport.aclose()
    if not transport._client.is_closed:
        await transport._client.aclose()


def _call_request(**overrides) -> ModelCallRequest:
    fields = dict(
        messages=(ModelCallMessage(role="user", content="你好"),),
        tools=(),
        run_id=new_run_id(),
        thread_id=new_thread_id(),
    )
    fields.update(overrides)
    return ModelCallRequest(**fields)


_COMPLETION = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "choices": [{
        "index": 0,
        "message": {"role": "assistant", "content": "回答"},
        "finish_reason": "stop",
    }],
    "usage": {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8},
    # 未知额外字段：实现必须安全丢弃。
    "system_fingerprint": "fp-x",
    "internal_debug": {"secret": "should-not-leak"},
}


# ── 1. 配置矩阵 ─────────────────────────────────────────────────────────


class TestCanonicalLlmConfig:
    def test_all_missing_means_capability_absent(self):
        assert load_canonical_llm_config({}) is None

    def test_full_valid_config_parses(self):
        config = load_canonical_llm_config(_env())
        assert isinstance(config, CanonicalLlmConfig)
        assert config.provider == "openai_compatible"
        assert config.model == "test-model"
        assert config.timeout_seconds == 30
        assert config.max_retries == 2
        assert config.retry_backoff_seconds == 0.01

    @pytest.mark.parametrize("missing", sorted(set(CANONICAL_LLM_ENV_KEYS) - {"LLM_BASE_URL"}))
    def test_any_missing_key_fails_closed(self, missing):
        env = _env()
        del env[missing]
        with pytest.raises(CanonicalLlmConfigError) as excinfo:
            load_canonical_llm_config(env)
        assert missing in str(excinfo.value)

    @pytest.mark.parametrize(
        "key", sorted(CANONICAL_LLM_ENV_KEYS) + ["LLM_MODEL"]
    )
    def test_blank_value_fails_closed(self, key):
        env = _env(**{key: "   "})
        with pytest.raises(CanonicalLlmConfigError):
            load_canonical_llm_config(env)

    def test_unknown_provider_rejected(self):
        with pytest.raises(CanonicalLlmConfigError):
            load_canonical_llm_config(_env(LLM_PROVIDER="anthropic"))

    @pytest.mark.parametrize("url", [
        "ftp://x.example.internal/v1", "llm.example.internal/v1",
        "https:///no-host", "",
    ])
    def test_invalid_base_url_rejected(self, url):
        with pytest.raises(CanonicalLlmConfigError):
            load_canonical_llm_config(
                _env(LLM_BASE_URL=url)
            )

    @pytest.mark.parametrize("value", ["0", "-5", "abc", "1.5"])
    def test_invalid_timeout_rejected(self, value):
        with pytest.raises(CanonicalLlmConfigError):
            load_canonical_llm_config(
                _env(LLM_TIMEOUT_SECONDS=value)
            )

    @pytest.mark.parametrize("value", ["-1", "abc", "1.5"])
    def test_invalid_max_retries_rejected(self, value):
        with pytest.raises(CanonicalLlmConfigError):
            load_canonical_llm_config(
                _env(LLM_MAX_RETRIES=value)
            )

    @pytest.mark.parametrize("value", ["0", "-1", "abc"])
    def test_invalid_backoff_rejected(self, value):
        with pytest.raises(CanonicalLlmConfigError):
            load_canonical_llm_config(
                _env(LLM_RETRY_BACKOFF_SECONDS=value)
            )

    def test_blank_model_name_rejected(self):
        with pytest.raises(CanonicalLlmConfigError):
            load_canonical_llm_config(_env(LLM_MODEL=" \t "))

    def test_overlong_model_name_rejected(self):
        with pytest.raises(CanonicalLlmConfigError):
            load_canonical_llm_config(
                _env(LLM_MODEL="m" * 129)
            )

    def test_model_control_char_rejected(self):
        with pytest.raises(CanonicalLlmConfigError):
            load_canonical_llm_config(
                _env(LLM_MODEL="model\nname")
            )

    def test_error_message_never_echoes_values(self):
        env = _env()
        del env["LLM_MODEL"]
        env["LLM_API_KEY"] = "sk-super-secret-value"
        with pytest.raises(CanonicalLlmConfigError) as excinfo:
            load_canonical_llm_config(env)
        assert "sk-super-secret-value" not in str(excinfo.value)

    def test_shared_llm_env_is_authoritative(self):
        env = {
            "LLM_PROVIDER": "dashscope",
            "LLM_API_KEY": "legacy-key",
            "LLM_BASE_URL": "https://legacy.example.internal/v1",
            "LLM_MODEL": "legacy-model",
        }
        config = load_canonical_llm_config(env)
        assert config.model == "legacy-model"
        assert config.provider == "dashscope"

    def test_never_reads_django_or_agent_db_or_kb_env(self):
        env = {
            "DB_HOST": "localhost", "DB_PASSWORD": "x",
            "AGENT_DB_HOST": "localhost",
            "AGENT_DB_PASSWORD": "x",
            "AGENT_KB_CHROMA_DIR": "./data/chromadb",
            "AGENT_KB_COLLECTION": "kb",
        }
        assert load_canonical_llm_config(env) is None

    def test_none_env_reads_process_environ(self, monkeypatch):
        for key in CANONICAL_LLM_ENV_KEYS:
            monkeypatch.delenv(key, raising=False)
        assert load_canonical_llm_config() is None
        for key, value in _VALID_ENV.items():
            monkeypatch.setenv(key, value)
        assert load_canonical_llm_config() is not None


# ── 2. 显式工厂边界与默认路径不自动启用 ─────────────────────────────────


class TestProductionFactoryBoundary:
    def test_missing_config_fails_closed(self):
        with pytest.raises(CanonicalLlmConfigError):
            build_canonical_production_model({}, limits=for_testing())

    async def test_explicit_factory_builds_runtime_model(self):
        model = build_canonical_production_model(_env(), limits=for_testing())
        assert isinstance(model, ProviderRuntimeModel)
        # 自有 client：aclose 幂等。
        await model.aclose()
        await model.aclose()

    def test_timeout_must_respect_wall_clock_deadline(self):
        env = _env(LLM_TIMEOUT_SECONDS="99999")
        with pytest.raises(CanonicalLlmConfigError):
            build_canonical_production_model(env, limits=for_testing())

    async def test_injected_client_ownership_stays_with_caller(self):
        client = httpx.AsyncClient()
        model = build_canonical_production_model(
            _env(), limits=for_testing(), client=client
        )
        await model.aclose()
        await model.aclose()  # 幂等
        assert not client.is_closed  # 注入 client 归调用方，不代关
        await client.aclose()

    def test_default_composition_never_constructs_provider(self):
        """canonical env 齐备时，默认组合根仍无自动 provider 路径。"""
        import inspect

        from Agent.bootstrap.composition import build_canonical_persistent_composition

        signature = inspect.signature(build_canonical_persistent_composition)
        assert "model" in signature.parameters
        assert signature.parameters["model"].default is inspect.Parameter.empty
        assert signature.parameters["executor"].default is inspect.Parameter.empty

    def test_dev_server_canonical_provider_path_still_requires_limits(self):
        """C8 本地入口可显式用 canonical 七键，但运行时限制仍 fail-closed。"""
        from Agent.bootstrap.dev_server import _load_dev_model_and_verify_url
        from Agent.core.contracts import RuntimeLimitsError

        env = {
            **_VALID_ENV,
            "AGENT_DEV_IDENTITY_VERIFY_URL": "http://127.0.0.1:8000/profile/me/",
        }
        with pytest.raises(RuntimeLimitsError) as excinfo:
            _load_dev_model_and_verify_url(env)
        assert "max_model_steps" in str(excinfo.value)


# ── 3. 请求安全 ─────────────────────────────────────────────────────────


class TestRequestSafety:
    async def test_headers_are_allowlisted(self):
        transport = CapturingTransport(_json_responder(_COMPLETION))
        provider = OpenAICompatibleProvider(transport, model_name="test-model")
        await provider.complete(_call_request())
        headers = dict(transport.requests[0].headers)
        # 敏感 header 一概不进入 provider 请求（白名单外全拒绝）。
        for forbidden in ("cookie", "sessionid", "x-csrftoken",
                          "x-actor-user-id", "referer", "origin"):
            assert forbidden not in headers
        assert headers["authorization"] == "Bearer test-key-not-real"
        assert headers["content-type"] == "application/json"
        await _shutdown(transport)

    async def test_payload_contains_only_registered_fields(self):
        transport = CapturingTransport(_json_responder(_COMPLETION))
        provider = OpenAICompatibleProvider(transport, model_name="m1")
        request = _call_request(
            messages=(
                ModelCallMessage(role="system", content="系统"),
                ModelCallMessage(role="user", content="问题"),
            ),
            tools=(ModelToolSpec(
                name="t1", description="工具",
                input_schema={"type": "object", "properties": {}},
            ),),
        )
        await provider.complete(request)
        payload = json.loads(transport.requests[0].content)
        assert set(payload) == {"model", "messages", "stream", "tools", "temperature", "max_tokens"}
        assert payload["model"] == "m1"
        assert payload["stream"] is False
        assert [m["role"] for m in payload["messages"]] == ["system", "user"]
        assert payload["tools"][0]["type"] == "function"
        assert payload["tools"][0]["function"]["name"] == "t1"
        await _shutdown(transport)

    async def test_tool_message_carries_tool_call_id(self):
        transport = CapturingTransport(_json_responder(_COMPLETION))
        provider = OpenAICompatibleProvider(transport, model_name="m1")
        request = _call_request(messages=(
            ModelCallMessage(role="tool", content="{}",
                             tool_call_id="call-1", tool_name="t1"),
        ))
        await provider.complete(request)
        payload = json.loads(transport.requests[0].content)
        assert payload["messages"][0]["tool_call_id"] == "call-1"
        await _shutdown(transport)

    def test_tool_message_without_id_rejected(self):
        transport = CapturingTransport(_json_responder(_COMPLETION))
        request = _call_request(messages=(
            ModelCallMessage(role="tool", content="{}"),
        ))
        with pytest.raises(ModelProviderFailureError):
            transport.build_chat_payload(request)

    async def test_unknown_response_fields_dropped(self):
        transport = _make_transport(_VALID_ENV, _json_responder(_COMPLETION))
        provider = OpenAICompatibleProvider(transport, model_name="m1")
        result = await provider.complete(_call_request())
        assert result.content == "回答"
        assert result.finish_reason == "stop"
        assert result.usage.total_tokens == 8
        # 未知字段不进入任何 canonical 结果字段（数据类封闭）。
        assert result.interaction is None
        assert result.tool_calls == ()
        await _shutdown(transport)

    def test_immutable_data_models(self):
        spec = ModelToolSpec(name="t", description="d",
                             input_schema={"a": {"b": [1, 2]}})
        assert isinstance(spec.input_schema, MappingProxyType)
        assert isinstance(spec.input_schema["a"]["b"], tuple)
        with pytest.raises(TypeError):
            spec.input_schema["a"]["x"] = 1  # type: ignore[index]

        call = ModelToolCall(tool_call_id="c1", name="t",
                             arguments={"k": [1, {"z": 2}]})
        assert isinstance(call.arguments, MappingProxyType)
        assert isinstance(call.arguments["k"][1], MappingProxyType)
        with pytest.raises(TypeError):
            call.arguments["k"][0] = 2  # type: ignore[index]

    def test_model_call_request_frozen(self):
        request = _call_request()
        with pytest.raises(FrozenInstanceError):
            request.run_id = new_run_id()  # type: ignore[misc]


# ── 4. 完成映射与失败矩阵 ────────────────────────────────────────────────


class TestCompletionAndFailures:
    async def test_completion_with_tool_calls(self):
        payload = {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call-9",
                        "type": "function",
                        "function": {
                            "name": "t1",
                            "arguments": "{\"x\": 1}",
                        },
                    }],
                },
                "finish_reason": "tool_calls",
            }],
        }
        transport = _make_transport(_VALID_ENV, _json_responder(payload))
        provider = OpenAICompatibleProvider(transport, model_name="m1")
        result = await provider.complete(_call_request())
        assert result.content == ""
        assert result.finish_reason == "tool_calls"
        assert len(result.tool_calls) == 1
        assert result.tool_calls[0].tool_call_id == "call-9"
        assert dict(result.tool_calls[0].arguments) == {"x": 1}
        assert result.usage is None
        await _shutdown(transport)

    async def test_non_json_response_is_malformed(self):
        async def responder(request):
            return httpx.Response(200, content=b"not-json")
        transport = _make_transport(_VALID_ENV, responder)
        provider = OpenAICompatibleProvider(transport, model_name="m1")
        with pytest.raises(ModelProviderFailureError) as excinfo:
            await provider.complete(_call_request())
        assert excinfo.value.kind is ModelProviderFailureKind.MALFORMED_RESPONSE
        await _shutdown(transport)

    async def test_empty_choices_is_malformed(self):
        transport = _make_transport(_VALID_ENV, _json_responder({"choices": []}))
        provider = OpenAICompatibleProvider(transport, model_name="m1")
        with pytest.raises(ModelProviderFailureError) as excinfo:
            await provider.complete(_call_request())
        assert excinfo.value.kind is ModelProviderFailureKind.MALFORMED_RESPONSE
        await _shutdown(transport)

    @pytest.mark.parametrize("usage", [
        {"prompt_tokens": -1, "completion_tokens": 0, "total_tokens": 0},
        {"prompt_tokens": "3", "completion_tokens": 0, "total_tokens": 3},
        {"prompt_tokens": 1.5, "completion_tokens": 0, "total_tokens": 3},
        {"prompt_tokens": True, "completion_tokens": 0, "total_tokens": 3},
        {"prompt_tokens": 1, "completion_tokens": 2},
        "not-a-dict",
    ])
    async def test_invalid_usage_rejected(self, usage):
        payload = {
            "choices": [{"message": {"content": "x"}, "finish_reason": "stop"}],
            "usage": usage,
        }
        transport = _make_transport(_VALID_ENV, _json_responder(payload))
        provider = OpenAICompatibleProvider(transport, model_name="m1")
        with pytest.raises(ModelProviderFailureError) as excinfo:
            await provider.complete(_call_request())
        assert excinfo.value.kind is ModelProviderFailureKind.USAGE_INVALID
        await _shutdown(transport)

    @pytest.mark.parametrize("raw_calls", [
        "not-a-list",
        [{"id": "c", "function": None}],
        [{"id": "", "function": {"name": "t", "arguments": "{}"}}],
        [{"id": "c", "function": {"name": "", "arguments": "{}"}}],
        [{"id": "c", "function": {"name": "t", "arguments": "{broken"}}],
        [{"id": "c", "function": {"name": "t", "arguments": "[1,2]"}}],
        ["not-a-dict"],
    ])
    async def test_invalid_tool_calls_rejected(self, raw_calls):
        payload = {
            "choices": [{
                "message": {"content": "", "tool_calls": raw_calls},
                "finish_reason": "tool_calls",
            }],
        }
        transport = _make_transport(_VALID_ENV, _json_responder(payload))
        provider = OpenAICompatibleProvider(transport, model_name="m1")
        with pytest.raises(ModelProviderFailureError) as excinfo:
            await provider.complete(_call_request())
        assert excinfo.value.kind is ModelProviderFailureKind.TOOL_CALL_INVALID
        await _shutdown(transport)

    def test_duplicate_tool_call_ids_rejected(self):
        result = ModelCallResult(tool_calls=(
            ModelToolCall(tool_call_id="dup", name="t", arguments={}),
            ModelToolCall(tool_call_id="dup", name="t", arguments={}),
        ))
        with pytest.raises(ModelProviderFailureError) as excinfo:
            validate_model_call_result(result)
        assert excinfo.value.kind is ModelProviderFailureKind.TOOL_CALL_INVALID

    def test_frozen_nested_arguments_pass_validation(self):
        """冻结语义的嵌套 arguments 是合法工具调用（B07-C22 二期冒烟回归）。

        ``ModelToolCall.__post_init__`` 把 arguments 冻结为映射代理（嵌套
        dict → mappingproxy、list → tuple）；可序列化校验必须与请求侧
        ``build_chat_payload`` 同一处理（先 ``unfreeze_json`` 递归转回
        JSON 兼容表示），不得因顶层 ``dict()`` 浅转换不触及嵌套值而把
        合法参数误判为 ``TOOL_CALL_INVALID``。
        """
        from Agent.core.contracts.immutable import freeze_immutable_value

        result = ModelCallResult(tool_calls=(
            ModelToolCall(
                tool_call_id="call-1", name="update_draft",
                arguments=freeze_immutable_value({
                    "draft_id": "draft-1",
                    "fields": {"departure_location": "西安市"},
                    "options": ["西安市", "宝鸡市"],
                }),
            ),
        ))
        # 不抛即通过：嵌套 mappingproxy/tuple 均为 JSON 兼容值语义。
        validate_model_call_result(result)
        # 反例（构造期已 fail-closed）：不可序列化对象在 ModelToolCall
        # 构造时即被冻结语义拒绝，validate 的序列化校验是纵深防御层。
        with pytest.raises(TypeError):
            ModelToolCall(
                tool_call_id="call-2", name="t",
                arguments={"bad": object()},
            )

    @pytest.mark.parametrize("status,kind,code,retryable", [
        (401, ModelProviderFailureKind.AUTH_FAILED,
         ErrorCode.MODEL_PROVIDER_REJECTED, False),
        (403, ModelProviderFailureKind.AUTH_FAILED,
         ErrorCode.MODEL_PROVIDER_REJECTED, False),
        (429, ModelProviderFailureKind.UNAVAILABLE,
         ErrorCode.MODEL_PROVIDER_UNAVAILABLE, True),
        (500, ModelProviderFailureKind.UNAVAILABLE,
         ErrorCode.MODEL_PROVIDER_UNAVAILABLE, True),
        (503, ModelProviderFailureKind.UNAVAILABLE,
         ErrorCode.MODEL_PROVIDER_UNAVAILABLE, True),
        (400, ModelProviderFailureKind.REQUEST_REJECTED,
         ErrorCode.MODEL_PROVIDER_REJECTED, False),
        (404, ModelProviderFailureKind.REQUEST_REJECTED,
         ErrorCode.MODEL_PROVIDER_REJECTED, False),
        (422, ModelProviderFailureKind.REQUEST_REJECTED,
         ErrorCode.MODEL_PROVIDER_REJECTED, False),
    ])
    async def test_http_status_failure_matrix(self, status, kind, code, retryable):
        transport = _make_transport(_VALID_ENV, _json_responder({"e": "boom"}, status))
        provider = OpenAICompatibleProvider(transport, model_name="m1")
        with pytest.raises(ModelProviderFailureError) as excinfo:
            await provider.complete(_call_request())
        failure = excinfo.value
        assert failure.kind is kind
        assert failure.code is code
        assert failure.retryable is retryable
        await _shutdown(transport)

    async def test_network_errors_map_to_unavailable(self):
        from httpx import ConnectError

        async def responder(request):
            raise ConnectError("connection refused to secret-host")
        transport = _make_transport(_VALID_ENV, responder)
        provider = OpenAICompatibleProvider(transport, model_name="m1")
        with pytest.raises(ModelProviderFailureError) as excinfo:
            await provider.complete(_call_request())
        assert excinfo.value.kind is ModelProviderFailureKind.UNAVAILABLE
        assert excinfo.value.retryable is True
        await _shutdown(transport)

    async def test_timeout_maps_to_timeout_kind(self):
        async def responder(request):
            raise httpx.TimeoutException("timed out connecting to secret-host")
        transport = _make_transport(_VALID_ENV, responder)
        provider = OpenAICompatibleProvider(transport, model_name="m1")
        with pytest.raises(ModelProviderFailureError) as excinfo:
            await provider.complete(_call_request())
        assert excinfo.value.kind is ModelProviderFailureKind.TIMEOUT
        assert excinfo.value.retryable is True
        await _shutdown(transport)

    @pytest.mark.parametrize("kind", list(ModelProviderFailureKind))
    def test_failure_messages_are_safe_and_fixed(self, kind):
        failure = ModelProviderFailureError(kind)
        # 恒为固定安全文案：不含 URL/密钥/异常正文痕迹。
        assert "example.internal" not in failure.error.message
        assert "test-key" not in failure.error.message
        assert failure.error.code in (
            ErrorCode.MODEL_PROVIDER_UNAVAILABLE, ErrorCode.MODEL_PROVIDER_REJECTED
        )
        assert failure.error.retryable == (failure.kind in (
            ModelProviderFailureKind.UNAVAILABLE,
            ModelProviderFailureKind.TIMEOUT,
            # 2026-11-01：畸形/截断 tool_call 允许有界重采样（报告大 payload
            # 的真机故障）；重试上限仍由 LLM_MAX_RETRIES 约束。
            ModelProviderFailureKind.TOOL_CALL_INVALID,
        ))

    def test_http_status_mapping_for_provider_codes(self):
        assert http_status_for(ErrorCode.MODEL_PROVIDER_UNAVAILABLE) == 503
        assert http_status_for(ErrorCode.MODEL_PROVIDER_REJECTED) == 502

    async def test_no_url_or_body_leak_in_error_messages(self):
        """失败矩阵全量：异常消息不泄露 base_url/api_key/响应正文。"""
        cases = [
            _json_responder({"error": "secret-body-leak"}, 401),
            _json_responder({"error": "secret-body-leak"}, 500),
        ]
        for responder in cases:
            transport = _make_transport(_VALID_ENV, responder)
            provider = OpenAICompatibleProvider(transport, model_name="m1")
            with pytest.raises(ModelProviderFailureError) as excinfo:
                await provider.complete(_call_request())
            message = str(excinfo.value)
            assert "llm.example.internal" not in message
            assert "test-key" not in message
            assert "secret-body-leak" not in message
            await _shutdown(transport)


# ── 5. 重试 / 退避 / 取消 ────────────────────────────────────────────────


class TestRetryAndCancellation:
    def _model(self, provider, **overrides) -> ProviderRuntimeModel:
        return ProviderRuntimeModel(
            provider,
            max_retries=overrides.pop("max_retries", 2),
            retry_backoff_seconds=overrides.pop("retry_backoff_seconds", 0.001),
            **overrides,
        )

    async def test_retryable_failure_then_success(self):
        class FlakyProvider:
            def __init__(self):
                self.calls = 0

            async def complete(self, request):
                self.calls += 1
                if self.calls < 3:
                    raise ModelProviderFailureError(
                        ModelProviderFailureKind.UNAVAILABLE)
                return ModelCallResult(content="ok", finish_reason="stop")

            def stream(self, request):
                raise NotImplementedError

            async def aclose(self):
                pass

        provider = FlakyProvider()
        model = self._model(provider, max_retries=3)
        response = await model.step(ModelRequest(
            thread_id=new_thread_id(), run_id=new_run_id(), user_input="hi"))
        assert response.content == "ok"
        assert response.done is True
        assert provider.calls == 3

    async def test_retries_exhausted_marks_error(self):
        delays: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            delays.append(seconds)

        class AlwaysUnavailable:
            calls = 0

            async def complete(self, request):
                AlwaysUnavailable.calls += 1
                raise ModelProviderFailureError(
                    ModelProviderFailureKind.UNAVAILABLE)

            def stream(self, request):
                raise NotImplementedError

            async def aclose(self):
                pass

        monkey = pytest.MonkeyPatch()
        try:
            monkey.setattr(asyncio, "sleep", fake_sleep)
            model = self._model(AlwaysUnavailable(), max_retries=2)
            with pytest.raises(ModelProviderFailureError) as excinfo:
                await model.step(ModelRequest(
                    thread_id=new_thread_id(), run_id=new_run_id(),
                    user_input="hi"))
        finally:
            monkey.undo()
        assert excinfo.value.retries_exhausted is True
        assert excinfo.value.kind is ModelProviderFailureKind.UNAVAILABLE
        assert AlwaysUnavailable.calls == 3  # 首次 + 2 次重试
        # T1-3：线性退避 → 指数退避 + ±25% 抖动（硬封顶 8s）。
        # 抖动是确定性的（按 run_id+attempt 派生），因此这里断言包络而非精确值。
        assert len(delays) == 2
        assert 0.00075 <= delays[0] <= 0.00125, delays
        assert 0.0015 <= delays[1] <= 0.0025, delays

    async def test_non_retryable_never_retried(self):
        class AuthFailed:
            calls = 0

            async def complete(self, request):
                AuthFailed.calls += 1
                raise ModelProviderFailureError(
                    ModelProviderFailureKind.AUTH_FAILED)

            def stream(self, request):
                raise NotImplementedError

            async def aclose(self):
                pass

        model = self._model(AuthFailed(), max_retries=5)
        with pytest.raises(ModelProviderFailureError) as excinfo:
            await model.step(ModelRequest(
                thread_id=new_thread_id(), run_id=new_run_id(), user_input="hi"))
        assert excinfo.value.retries_exhausted is False
        assert AuthFailed.calls == 1

    async def test_complete_passthrough_reuses_retry_chain(self):
        """B07-C21 辅助步出口：``complete`` 直通底层 provider，仍走
        有界重试链（不吞异常，降级由调用方承担）。"""
        class FlakyProvider:
            def __init__(self):
                self.calls = 0

            async def complete(self, request):
                self.calls += 1
                if self.calls < 2:
                    raise ModelProviderFailureError(
                        ModelProviderFailureKind.UNAVAILABLE)
                return ModelCallResult(content="ok", finish_reason="stop")

            def stream(self, request):
                raise NotImplementedError

            async def aclose(self):
                pass

        provider = FlakyProvider()
        model = self._model(provider, max_retries=3)
        result = await model.complete(ModelCallRequest(
            messages=(ModelCallMessage(role="user", content="hi"),),
            tools=(), run_id=new_run_id(), thread_id=new_thread_id(),
        ))
        assert result.content == "ok"
        assert provider.calls == 2

    async def test_stream_passthrough_yields_provider_frames(self):
        """B07-C21 叙述层出口：``stream`` 直通底层 provider 的流事件，
        不经 step 聚合（终止校验由 provider 承担，降级由调用方承担）。"""
        from Agent.runtime.model_provider import ModelStreamTextDelta

        class StreamingProvider:
            def __init__(self):
                self.seen = None

            async def complete(self, request):
                raise NotImplementedError

            def stream(self, request):
                self.seen = request
                return self._frames()

            async def _frames(self):
                yield ModelStreamTextDelta(text="你")
                yield ModelStreamTextDelta(text="好")

            async def aclose(self):
                pass

        provider = StreamingProvider()
        model = self._model(provider, max_retries=2)
        request = ModelCallRequest(
            messages=(ModelCallMessage(role="user", content="hi"),),
            tools=(), run_id=new_run_id(), thread_id=new_thread_id(),
        )
        chunks = [frame async for frame in model.stream(request)]
        assert [frame.text for frame in chunks] == ["你", "好"]
        assert provider.seen is request  # 原请求直通，不改写

    async def test_cancellation_propagates_unchanged(self):
        class CancellingProvider:
            async def complete(self, request):
                raise asyncio.CancelledError()

            def stream(self, request):
                raise NotImplementedError

            async def aclose(self):
                pass

        model = self._model(CancellingProvider(), max_retries=3)
        with pytest.raises(asyncio.CancelledError):
            await model.step(ModelRequest(
                thread_id=new_thread_id(), run_id=new_run_id(), user_input="hi"))

    async def test_remaining_wall_clock_bounds_full_retry_chain(self):
        class SlowUnavailable:
            calls = 0

            async def complete(self, request):
                SlowUnavailable.calls += 1
                await asyncio.sleep(0.05)
                raise ModelProviderFailureError(
                    ModelProviderFailureKind.UNAVAILABLE)

            def stream(self, request):
                raise NotImplementedError

            async def aclose(self):
                pass

        model = self._model(SlowUnavailable(), max_retries=5)
        with pytest.raises(ModelProviderFailureError) as excinfo:
            await model.step(ModelRequest(
                thread_id=new_thread_id(), run_id=new_run_id(), user_input="hi",
                remaining_wall_clock_seconds=0.01,
            ))
        assert excinfo.value.kind is ModelProviderFailureKind.TIMEOUT
        assert SlowUnavailable.calls == 1

    async def test_exhausted_wall_clock_does_not_reach_provider(self):
        class NeverCalled:
            calls = 0

            async def complete(self, request):
                NeverCalled.calls += 1
                return ModelCallResult(content="unexpected")

            def stream(self, request):
                raise NotImplementedError

            async def aclose(self):
                pass

        with pytest.raises(ModelProviderFailureError) as excinfo:
            await self._model(NeverCalled()).step(ModelRequest(
                thread_id=new_thread_id(), run_id=new_run_id(), user_input="hi",
                remaining_wall_clock_seconds=0,
            ))
        assert excinfo.value.kind is ModelProviderFailureKind.TIMEOUT
        assert NeverCalled.calls == 0

    async def test_streaming_retryable_failure_then_success(self):
        # B07-C16 D-1：流失败发生在首个 delta 之前才可重试（delta 是
        # 外部可见投影，emitted>0 后重试会重复投影——见
        # test_retry_stops_after_delta_emitted）。本用例锁定零 delta
        # 失败的可重试语义：首次空流失败，重试成功聚合。
        class FlakyStream:
            def __init__(self):
                self.calls = 0

            def stream(self, request):
                self.calls += 1
                return self._events()

            async def _events(self):
                if self.calls < 2:
                    raise ModelProviderFailureError(
                        ModelProviderFailureKind.TIMEOUT)
                yield ModelStreamTextDelta(text="par")
                yield ModelStreamTextDelta(text="tial")
                yield ModelStreamDone(finish_reason="stop")

            async def complete(self, request):
                raise NotImplementedError

            async def aclose(self):
                pass

        model = ProviderRuntimeModel(
            FlakyStream(), max_retries=2, retry_backoff_seconds=0.001,
            use_streaming=True,
        )
        response = await model.step(ModelRequest(
            thread_id=new_thread_id(), run_id=new_run_id(), user_input="hi"))
        assert response.content == "partial"
        assert response.done is True
        assert response.streamed is True
        assert model._provider.calls == 2


# ── 6. 流式协议 ─────────────────────────────────────────────────────────


class TestStreamingProtocol:
    async def test_text_deltas_accumulate(self):
        async def events():
            yield ModelStreamTextDelta(text="你")
            yield ModelStreamTextDelta(text="好")
            yield ModelStreamDone(finish_reason="stop")
        result = await accumulate_stream_events(events())
        assert result.content == "你好"
        assert result.finish_reason == "stop"
        assert result.tool_calls == ()

    async def test_tool_call_before_done(self):
        async def events():
            yield ModelStreamToolCall(
                tool_call_id="c1", name="t1", arguments={"x": 1})
            yield ModelStreamDone(finish_reason="tool_calls")
        result = await accumulate_stream_events(events())
        assert len(result.tool_calls) == 1
        assert result.tool_calls[0].name == "t1"

    async def test_stream_without_done_is_malformed(self):
        async def events():
            yield ModelStreamTextDelta(text="x")
        with pytest.raises(ModelProviderFailureError) as excinfo:
            await accumulate_stream_events(events())
        assert excinfo.value.kind is ModelProviderFailureKind.MALFORMED_RESPONSE

    async def test_empty_stream_is_malformed(self):
        async def events():
            return
            yield  # pragma: no cover
        with pytest.raises(ModelProviderFailureError):
            await accumulate_stream_events(events())

    async def test_event_after_done_is_malformed(self):
        async def events():
            yield ModelStreamDone(finish_reason="stop")
            yield ModelStreamTextDelta(text="late")
        with pytest.raises(ModelProviderFailureError):
            await accumulate_stream_events(events())

    async def test_unknown_stream_event_is_malformed(self):
        async def events():
            yield {"rogue": True}
        with pytest.raises(ModelProviderFailureError):
            await accumulate_stream_events(events())

    def _provider(self, handler) -> OpenAICompatibleProvider:
        transport = _make_transport(_VALID_ENV, handler)
        return OpenAICompatibleProvider(transport, model_name="m1")

    async def test_thinking_deltas_route_to_callback_not_content(self):
        """B07-D22：思考增量走 on_thinking_delta 回调，**不进 content 聚合**。"""
        events = []
        async def gen():
            yield ModelStreamThinkingDelta(text="思考一")
            yield ModelStreamThinkingDelta(text="思考二")
            yield ModelStreamTextDelta(text="回答")
            yield ModelStreamDone(finish_reason="stop")
        seen: list[str] = []
        result = await accumulate_stream_events(
            gen(), on_thinking_delta=seen.append,
        )
        assert seen == ["思考一", "思考二"]
        assert result.content == "回答"

    async def test_openai_reasoning_content_frames_to_thinking_delta(self):
        """SSE 的 reasoning_content 增量映射为 ModelStreamThinkingDelta，
        不与 content 混流（真机：方舟/千问通道实测 298 个思考 delta）。"""
        frames = [
            'data: {"choices":[{"delta":{"reasoning_content":"思考中"}}]}',
            'data: {"choices":[{"delta":{"content":"回答"}}]}',
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
            'data: [DONE]',
        ]
        provider = self._provider(_sse_responder(frames))
        events = [event async for event in provider.stream(_call_request())]
        thinking = [
            e for e in events if isinstance(e, ModelStreamThinkingDelta)
        ]
        texts = [e for e in events if isinstance(e, ModelStreamTextDelta)]
        assert [t.text for t in thinking] == ["思考中"]
        assert [t.text for t in texts] == ["回答"]

    async def test_openai_stream_frames_to_canonical_events(self):
        frames = [
            'data: {"choices":[{"delta":{"role":"assistant","content":"你"}}]}',
            'data: {"choices":[{"delta":{"content":"好"}}]}',
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
            '"id":"call-1","function":{"name":"t1","arguments":""}}]}}]}',
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
            '"function":{"arguments":"{\\"x\\": 1}"}}]}}]}',
            'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}',
            'data: {"usage":{"prompt_tokens":2,"completion_tokens":3,"total_tokens":5}}',
            'data: [DONE]',
        ]
        provider = self._provider(_sse_responder(frames))
        events = [
            event async for event in provider.stream(_call_request())
        ]
        deltas = [e for e in events if isinstance(e, ModelStreamTextDelta)]
        assert [d.text for d in deltas] == ["你", "好"]
        tool_events = [
            e for e in events if isinstance(e, ModelStreamToolCall)
        ]
        assert len(tool_events) == 1
        assert tool_events[0].tool_call_id == "call-1"
        assert dict(tool_events[0].arguments) == {"x": 1}
        assert isinstance(events[-1], ModelStreamDone)
        assert events[-1].finish_reason == "tool_calls"
        assert events[-1].usage.total_tokens == 5

    async def test_openai_stream_via_runtime_model_streaming(self):
        frames = [
            'data: {"choices":[{"delta":{"content":"完成"}}]}',
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
            'data: [DONE]',
        ]
        transport = _make_transport(_VALID_ENV, _sse_responder(frames))
        provider = OpenAICompatibleProvider(transport, model_name="m1")
        model = ProviderRuntimeModel(provider, use_streaming=True)
        response = await model.step(ModelRequest(
            thread_id=new_thread_id(), run_id=new_run_id(), user_input="hi"))
        assert response.content == "完成"
        assert response.done is True
        await _shutdown(transport)

    async def test_stream_missing_finish_reason_is_malformed(self):
        frames = [
            'data: {"choices":[{"delta":{"content":"x"}}]}',
            'data: [DONE]',
        ]
        provider = self._provider(_sse_responder(frames))
        with pytest.raises(ModelProviderFailureError) as excinfo:
            async for _ in provider.stream(_call_request()):
                pass
        assert excinfo.value.kind is ModelProviderFailureKind.MALFORMED_RESPONSE

    async def test_stream_malformed_json_frame_is_malformed(self):
        frames = ['data: {broken', 'data: [DONE]']
        provider = self._provider(_sse_responder(frames))
        with pytest.raises(ModelProviderFailureError) as excinfo:
            async for _ in provider.stream(_call_request()):
                pass
        assert excinfo.value.kind is ModelProviderFailureKind.MALFORMED_RESPONSE

    async def test_stream_http_error_maps_to_kind(self):
        frames = ['data: {}']
        provider = self._provider(_sse_responder(frames, status=401))
        with pytest.raises(ModelProviderFailureError) as excinfo:
            async for _ in provider.stream(_call_request()):
                pass
        assert excinfo.value.kind is ModelProviderFailureKind.AUTH_FAILED

    async def test_stream_disconnect_maps_to_unavailable(self):
        from httpx import RemoteProtocolError

        async def responder(request):
            raise RemoteProtocolError("peer closed")
        provider = self._provider(responder)
        with pytest.raises(ModelProviderFailureError) as excinfo:
            async for _ in provider.stream(_call_request()):
                pass
        assert excinfo.value.kind is ModelProviderFailureKind.UNAVAILABLE

    async def test_stream_tool_call_invalid_arguments(self):
        frames = [
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
            '"id":"c1","function":{"name":"t1","arguments":"{bad"}}]}}]}',
            'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}',
            'data: [DONE]',
        ]
        provider = self._provider(_sse_responder(frames))
        with pytest.raises(ModelProviderFailureError) as excinfo:
            async for _ in provider.stream(_call_request()):
                pass
        assert excinfo.value.kind is ModelProviderFailureKind.TOOL_CALL_INVALID


# ── 6.1 流式 delta 上抛（B07-C16 D-1：经 loop 进 RuntimeEvent，非直通） ──


class TestStreamingSinkForwarding:
    """流式路径的文本 delta 上抛（B07-C16）。

    - ``stream_sink`` 仅在 ``use_streaming=True`` 且请求携带 sink 时被逐
      delta 调用（per-call 注入，随 ``ModelRequest`` 传递，无跨 Run 全局
      观察者）；
    - 已对外发出 delta 的流尝试失败后**不得重试**（重试会产生重复投影；
      delta 投影即外部可见副作用）；
    - 零 delta 的失败保持既有可重试语义；
    - 聚合结果与 sink 无关（Transcript 唯一正文真相不受过程投影影响）。
    """

    def _streaming_model(self, frames, *, use_streaming=True, max_retries=0):
        transport = _make_transport(_VALID_ENV, _sse_responder(frames))
        provider = OpenAICompatibleProvider(transport, model_name="m1")
        return (
            ProviderRuntimeModel(
                provider, use_streaming=use_streaming,
                max_retries=max_retries, retry_backoff_seconds=0.01,
            ),
            transport,
        )

    async def test_streaming_forwards_text_deltas_to_sink(self):
        frames = [
            'data: {"choices":[{"delta":{"content":"你"}}]}',
            'data: {"choices":[{"delta":{"content":"好"}}]}',
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
            'data: [DONE]',
        ]
        model, transport = self._streaming_model(frames)
        seen: list[str] = []
        response = await model.step(ModelRequest(
            thread_id=new_thread_id(), run_id=new_run_id(), user_input="hi",
            stream_sink=seen.append,
        ))
        assert seen == ["你", "好"]
        assert response.content == "你好"
        assert response.streamed is True
        await _shutdown(transport)

    async def test_streaming_without_sink_still_aggregates(self):
        frames = [
            'data: {"choices":[{"delta":{"content":"完成"}}]}',
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
            'data: [DONE]',
        ]
        model, transport = self._streaming_model(frames)
        response = await model.step(ModelRequest(
            thread_id=new_thread_id(), run_id=new_run_id(), user_input="hi",
        ))
        assert response.content == "完成"
        await _shutdown(transport)

    async def test_streaming_disabled_ignores_sink(self):
        transport = _make_transport(_VALID_ENV, _json_responder(_COMPLETION))
        provider = OpenAICompatibleProvider(transport, model_name="m1")
        model = ProviderRuntimeModel(provider, use_streaming=False)
        seen: list[str] = []
        response = await model.step(ModelRequest(
            thread_id=new_thread_id(), run_id=new_run_id(), user_input="hi",
            stream_sink=seen.append,
        ))
        assert seen == []  # 非流式：整块路径，sink 不被调用
        assert response.streamed is False
        await _shutdown(transport)

    async def test_retry_stops_after_delta_emitted(self):
        # 第一次流发出 2 个 delta 后失败（retryable）；即使还有重试额度
        # 也不得重试——重试会重复投影已发出的 delta。
        class ScriptedStreamProvider:
            def __init__(self):
                self.stream_calls = 0

            async def complete(self, request):
                raise NotImplementedError

            async def stream(self, request):
                self.stream_calls += 1
                if self.stream_calls == 1:
                    yield ModelStreamTextDelta(text="你")
                    yield ModelStreamTextDelta(text="好")
                    raise ModelProviderFailureError(
                        ModelProviderFailureKind.UNAVAILABLE)
                yield ModelStreamTextDelta(text="重来")
                yield ModelStreamDone(finish_reason="stop")

            async def aclose(self):
                pass

        scripted = ScriptedStreamProvider()
        model = ProviderRuntimeModel(
            scripted, use_streaming=True,
            max_retries=2, retry_backoff_seconds=0.01,
        )
        seen: list[str] = []
        with pytest.raises(ModelProviderFailureError) as excinfo:
            await model.step(ModelRequest(
                thread_id=new_thread_id(), run_id=new_run_id(),
                user_input="hi", stream_sink=seen.append,
            ))
        assert seen == ["你", "好"]  # delta 已对外投影
        assert excinfo.value.retryable is True
        assert scripted.stream_calls == 1  # 未重试

    async def test_retry_kept_when_no_delta_emitted(self):
        class ScriptedStreamProvider:
            def __init__(self):
                self.stream_calls = 0

            async def complete(self, request):
                raise NotImplementedError

            async def stream(self, request):
                self.stream_calls += 1
                if self.stream_calls == 1:
                    # 零 delta 即失败：无外部投影，保持可重试语义。
                    raise ModelProviderFailureError(
                        ModelProviderFailureKind.UNAVAILABLE)
                yield ModelStreamTextDelta(text="成功")
                yield ModelStreamDone(finish_reason="stop")

            async def aclose(self):
                pass

        scripted = ScriptedStreamProvider()
        model = ProviderRuntimeModel(
            scripted, use_streaming=True,
            max_retries=2, retry_backoff_seconds=0.01,
        )
        seen: list[str] = []
        response = await model.step(ModelRequest(
            thread_id=new_thread_id(), run_id=new_run_id(),
            user_input="hi", stream_sink=seen.append,
        ))
        assert response.content == "成功"
        assert seen == ["成功"]
        assert scripted.stream_calls == 2

    async def test_retry_allowed_when_deltas_parsed_but_never_projected(self):
        # 报告任务形态：stream_sink=None——解析到的 delta 从未投影给用户，
        # 不构成外部可见副作用；一次瞬时失败后仍应重试（此前被误判为
        # "已输出"而直接失去重试）。
        class ScriptedStreamProvider:
            def __init__(self):
                self.stream_calls = 0

            async def complete(self, request):
                raise NotImplementedError

            async def stream(self, request):
                self.stream_calls += 1
                if self.stream_calls == 1:
                    yield ModelStreamTextDelta(text="只解析")
                    yield ModelStreamTextDelta(text="未投影")
                    raise ModelProviderFailureError(
                        ModelProviderFailureKind.UNAVAILABLE)
                yield ModelStreamTextDelta(text="重试成功")
                yield ModelStreamDone(finish_reason="stop")

            async def aclose(self):
                pass

        scripted = ScriptedStreamProvider()
        model = ProviderRuntimeModel(
            scripted, use_streaming=True,
            max_retries=2, retry_backoff_seconds=0.01,
        )
        response = await model.step(ModelRequest(
            thread_id=new_thread_id(), run_id=new_run_id(),
            user_input="hi", stream_sink=None,
        ))
        assert response.content == "重试成功"
        assert scripted.stream_calls == 2


class TestProductionFactoryStreamingEnv:
    """流式开关 env 键（B07-C16 D-1）：缺省开启；非法值 fail-closed。"""

    async def test_default_streaming_enabled(self):
        model = build_canonical_production_model(_env(), limits=for_testing())
        assert model._use_streaming is True
        await model.aclose()

    async def test_streaming_env_zero_disables(self):
        model = build_canonical_production_model(
            _env(LLM_STREAMING="0"), limits=for_testing())
        assert model._use_streaming is False
        await model.aclose()

    async def test_streaming_env_one_enables(self):
        model = build_canonical_production_model(
            _env(LLM_STREAMING="1"), limits=for_testing())
        assert model._use_streaming is True
        await model.aclose()

    def test_streaming_env_invalid_value_fails_closed(self):
        with pytest.raises(CanonicalLlmConfigError) as excinfo:
            build_canonical_production_model(
                _env(LLM_STREAMING="yes"),
                limits=for_testing(),
            )
        assert "LLM_STREAMING" in str(excinfo.value)


# ── 7. ProviderRuntimeModel 适配（RuntimeModel 协议收窄） ────────────────


class ScriptedProvider:
    """脚本化 ModelProvider 替身：捕获请求并返回预设结果/异常。"""

    def __init__(self, script):
        self._script = list(script)
        self.requests: list[ModelCallRequest] = []

    async def complete(self, request):
        self.requests.append(request)
        item = self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def stream(self, request):
        raise NotImplementedError

    async def aclose(self):
        pass


class _FakeCatalog:
    """最小 ToolCatalog 替身（固定描述符序列）。"""

    def __init__(self, descriptors):
        self._descriptors = list(descriptors)

    def list_tools(self):
        return list(self._descriptors)


class TestProviderRuntimeModelAdapter:
    def _descriptor(self, name):
        return ToolDescriptor(
            name=name, description=f"{name} 工具",
            input_schema={"type": "object"},
            timeout_seconds=5,
        )

    def _context(self, thread_id: str) -> ContextOutput:
        return ContextOutput(
            thread_id=thread_id,
            sections=[{
                "source": ContextSource.SYSTEM_INSTRUCTION.value,
                "text": "系统指令",
                "provenance": {},
            }],
            total_tokens=3,
        )

    def _model_request(self, **overrides) -> ModelRequest:
        fields = dict(
            thread_id=new_thread_id(), run_id=new_run_id(),
            context=self._context(new_thread_id()), user_input="用户输入",
            pending_tool_results=[], allowed_tools=None,
        )
        fields.update(overrides)
        return ModelRequest(**fields)

    async def test_context_becomes_system_and_user_messages(self):
        provider = ScriptedProvider([
            ModelCallResult(content="ok", finish_reason="stop")])
        model = ProviderRuntimeModel(provider)
        request = self._model_request()
        await model.step(request)
        call = provider.requests[0]
        assert call.run_id == request.run_id
        assert call.thread_id == request.thread_id
        assert [m.role for m in call.messages] == ["system", "user"]
        assert call.messages[0].content == "系统指令"
        assert call.messages[1].content == "用户输入"

    async def test_interaction_history_becomes_ordered_qa_messages(self):
        """B07-C26：问答历史还原为「助手提问 → 用户回答」，接在原始输入之后。

        角色不可写反：``ask_user`` 是助手向用户发问。写反会让模型以为
        「用户在问我」，于是仍然重复追问同一条件（实测修复后第 3 轮重复
        问天数——正是角色与顺序都写反的结果）。
        """
        provider = ScriptedProvider([
            ModelCallResult(content="ok", finish_reason="stop")])
        model = ProviderRuntimeModel(provider)
        request = self._model_request(
            user_input="3天",
            initial_user_input="帮我规划陕西旅游",
            interaction_history=(("出发地是哪里？", "西安市"), ("玩几天？", "3天")),
        )
        await model.step(request)
        call = provider.requests[0]
        assert [m.role for m in call.messages] == [
            "system", "user", "assistant", "user", "assistant", "user",
        ]
        assert call.messages[1].content == "帮我规划陕西旅游"
        assert call.messages[2].content == "出发地是哪里？"  # 助手问
        assert call.messages[3].content == "西安市"          # 用户答
        assert call.messages[4].content == "玩几天？"
        # 末条 answer 即当前 user_input，只出现一次（不重复追加）。
        assert call.messages[5].content == "3天"

    async def test_empty_interaction_history_keeps_single_user_message(self):
        """空历史 = 单轮行为不变（不产生多余消息）。"""
        provider = ScriptedProvider([
            ModelCallResult(content="ok", finish_reason="stop")])
        model = ProviderRuntimeModel(provider)
        await model.step(self._model_request(user_input="你好"))
        assert [m.role for m in provider.requests[0].messages] == ["system", "user"]
        assert provider.requests[0].messages[1].content == "你好"

    async def test_multiturn_first_message_is_initial_input(self):
        """多轮时首条 user 消息必须是**原始输入**：``user_input`` 已被答案改写。

        若拿 ``user_input`` 当首条，用户的原始诉求从第 2 轮起整个丢失
        （实测中「帮我规划一趟陕西旅游」就是这样消失的）。
        """
        provider = ScriptedProvider([
            ModelCallResult(content="ok", finish_reason="stop")])
        model = ProviderRuntimeModel(provider)
        await model.step(self._model_request(
            user_input="西安市",
            initial_user_input="帮我规划陕西旅游",
            interaction_history=(("出发地？", "西安市"),),
        ))
        messages = provider.requests[0].messages
        assert [m.role for m in messages] == [
            "system", "user", "assistant", "user",
        ]
        assert messages[1].content == "帮我规划陕西旅游"
        assert messages[2].content == "出发地？"   # 助手提问
        assert messages[3].content == "西安市"     # 用户回答（唯一一次）

    async def test_non_context_output_rejected(self):
        provider = ScriptedProvider([ModelCallResult(content="x")])
        model = ProviderRuntimeModel(provider)
        with pytest.raises(HarnessRuntimeError) as excinfo:
            await model.step(self._model_request(context={"rogue": True}))
        assert excinfo.value.code is ErrorCode.VALIDATION_ERROR
        assert provider.requests == []  # 未到达 provider

    async def test_non_tool_result_rejected(self):
        provider = ScriptedProvider([ModelCallResult(content="x")])
        model = ProviderRuntimeModel(provider)
        with pytest.raises(HarnessRuntimeError) as excinfo:
            await model.step(self._model_request(
                pending_tool_results=[{"rogue": True}]))
        assert excinfo.value.code is ErrorCode.VALIDATION_ERROR

    async def test_tool_results_backfill_by_id(self):
        provider = ScriptedProvider([
            ModelCallResult(content="done", finish_reason="stop")])
        model = ProviderRuntimeModel(provider)
        ok_result = ToolResult(tool_call_id="c1", name="t1", ok=True,
                               content={"answer": 1})
        fail_result = ToolResult(tool_call_id="c2", name="t2", ok=False,
                                 error_message="工具失败")
        await model.step(self._model_request(
            context=None, user_input="",
            pending_tool_results=[ok_result, fail_result],
            prior_tool_calls=(
                ToolCallRequest("c1", "t1", {"query": "皮影"}),
                ToolCallRequest("c2", "t2", {"region": "西安"}),
            ),
        ))
        messages = provider.requests[0].messages
        # assistant tool_calls 轮合成（OpenAI-compatible 消息顺序约束）。
        assert [m.role for m in messages] == ["assistant", "tool", "tool"]
        assert [call.tool_call_id for call in messages[0].tool_calls] == ["c1", "c2"]
        assert [dict(call.arguments) for call in messages[0].tool_calls] == [
            {"query": "皮影"}, {"region": "西安"},
        ]
        assert messages[1].tool_call_id == "c1"
        assert json.loads(messages[1].content) == {"answer": 1}
        assert messages[2].tool_call_id == "c2"
        assert messages[2].content == "工具失败"

    async def test_payload_orders_assistant_tool_calls_before_tool(self):
        transport = CapturingTransport(_json_responder(_COMPLETION))
        provider = OpenAICompatibleProvider(transport, model_name="m1")
        request = _call_request(messages=(
            ModelCallMessage(role="assistant", content="",
                             tool_calls=(ModelToolCall(
                                 tool_call_id="c1", name="t1",
                                 arguments={"query": "皮影"},
                             ),)),
            ModelCallMessage(role="tool", content="{}",
                             tool_call_id="c1", tool_name="t1"),
        ))
        await provider.complete(request)
        payload = json.loads(transport.requests[0].content)
        assistant = payload["messages"][0]
        tool = payload["messages"][1]
        assert assistant["role"] == "assistant"
        assert assistant["tool_calls"] == [{
            "id": "c1", "type": "function",
            "function": {
                "name": "t1", "arguments": '{"query":"皮影"}',
            },
        }]
        assert tool["role"] == "tool"
        assert tool["tool_call_id"] == "c1"
        await _shutdown(transport)

    async def test_tool_result_without_exact_prior_call_is_rejected(self):
        provider = ScriptedProvider([ModelCallResult(content="unexpected")])
        model = ProviderRuntimeModel(provider)
        result = ToolResult(tool_call_id="c1", name="t1", ok=True, content={})
        with pytest.raises(HarnessRuntimeError) as excinfo:
            await model.step(self._model_request(
                context=None, user_input="", pending_tool_results=[result],
            ))
        assert excinfo.value.code is ErrorCode.VALIDATION_ERROR
        assert provider.requests == []

    async def test_mismatched_prior_tool_name_is_rejected(self):
        provider = ScriptedProvider([ModelCallResult(content="unexpected")])
        model = ProviderRuntimeModel(provider)
        result = ToolResult(tool_call_id="c1", name="t1", ok=True, content={})
        with pytest.raises(HarnessRuntimeError) as excinfo:
            await model.step(self._model_request(
                context=None, user_input="", pending_tool_results=[result],
                prior_tool_calls=(ToolCallRequest("c1", "other", {}),),
            ))
        assert excinfo.value.code is ErrorCode.VALIDATION_ERROR
        assert provider.requests == []

    async def test_allowed_tools_filter_catalog(self):
        provider = ScriptedProvider([
            ModelCallResult(content="x", finish_reason="stop")])
        catalog = _FakeCatalog([
            self._descriptor("t1"), self._descriptor("t2")])
        model = ProviderRuntimeModel(provider, tool_catalog=catalog)
        await model.step(self._model_request(allowed_tools=("t2",)))
        specs = provider.requests[0].tools
        assert [s.name for s in specs] == ["t2"]

    async def test_no_catalog_means_no_tool_specs(self):
        provider = ScriptedProvider([
            ModelCallResult(content="x", finish_reason="stop")])
        model = ProviderRuntimeModel(provider)
        await model.step(self._model_request(allowed_tools=("t1",)))
        assert provider.requests[0].tools == ()

    async def test_result_mapping_tool_calls(self):
        provider = ScriptedProvider([ModelCallResult(
            content="中间文本",
            tool_calls=(ModelToolCall(
                tool_call_id="c1", name="t1", arguments={"a": 1}),),
            usage=ModelTokenUsage(1, 2, 3),
        )])
        model = ProviderRuntimeModel(provider)
        response = await model.step(self._model_request())
        assert response.done is False
        assert len(response.tool_calls) == 1
        assert response.tool_calls[0].tool_call_id == "c1"
        assert response.tool_calls[0].arguments == {"a": 1}
        assert response.token_usage == 3

    async def test_result_mapping_text_completion(self):
        provider = ScriptedProvider([
            ModelCallResult(content="最终回答", finish_reason="stop")])
        model = ProviderRuntimeModel(provider)
        response = await model.step(self._model_request())
        assert response.done is True
        assert response.content == "最终回答"
        assert response.token_usage == 0  # usage 缺失 → 0

    async def test_result_mapping_interaction(self):
        provider = ScriptedProvider([ModelCallResult(
            content="请确认",
            interaction=ModelInteractionRequest(
                prompt="需要确认", options=("是", "否")),
        )])
        model = ProviderRuntimeModel(provider)
        response = await model.step(self._model_request())
        assert response.request_interaction is True
        assert response.done is False
        assert response.interaction_prompt == "需要确认"
        assert response.interaction_options == ["是", "否"]

    # ── B07-C22 二期：ask_user 工具调用拦截 ────────────────────────────

    async def test_ask_user_tool_call_becomes_interaction(self):
        provider = ScriptedProvider([ModelCallResult(
            tool_calls=(ModelToolCall(
                tool_call_id="c1", name="ask_user",
                arguments={
                    "question": "从哪座城市出发？",
                    "options": ["西安市", "宝鸡市"],
                    "multi_select": False,
                    "allow_free_text": True,
                },
            ),),
        )])
        model = ProviderRuntimeModel(provider)
        response = await model.step(self._model_request())
        assert response.request_interaction is True
        assert response.interaction_prompt == "从哪座城市出发？"
        assert response.interaction_options == ["西安市", "宝鸡市"]
        assert response.interaction_multi_select is False
        assert response.interaction_allow_free_text is True
        # ask_user 不进工具调度（不回工具结果——挂起等答）。
        assert response.tool_calls == []
        # B07-C28：未声明 field（开放问题）→ 空串，服务端据此不写草稿。
        assert response.interaction_field == ""

    # ── B07-C28：ask_user 的 field 参数（规划字段声明） ─────────────────

    async def test_ask_user_field_is_carried_to_response(self):
        provider = ScriptedProvider([ModelCallResult(
            tool_calls=(ModelToolCall(
                tool_call_id="c1", name="ask_user",
                arguments={
                    "question": "打算怎么去？",
                    "options": ["自驾", "公共交通"],
                    "field": "travel_mode",
                },
            ),),
        )])
        model = ProviderRuntimeModel(provider)
        response = await model.step(self._model_request())
        assert response.request_interaction is True
        assert response.interaction_field == "travel_mode"

    async def test_ask_user_field_whitespace_is_stripped(self):
        provider = ScriptedProvider([ModelCallResult(
            tool_calls=(ModelToolCall(
                tool_call_id="c1", name="ask_user",
                arguments={"question": "几天？", "field": "  travel_days  "},
            ),),
        )])
        model = ProviderRuntimeModel(provider)
        response = await model.step(self._model_request())
        assert response.interaction_field == "travel_days"

    async def test_ask_user_non_string_field_treated_as_undeclared(self):
        # 模型给了非法类型：按「未声明」处理而非 fail 交互——挂起问询
        # 本身是有效行为，不能因可选元数据畸形而丢失。
        provider = ScriptedProvider([ModelCallResult(
            tool_calls=(ModelToolCall(
                tool_call_id="c1", name="ask_user",
                arguments={"question": "几天？", "field": 3},
            ),),
        )])
        model = ProviderRuntimeModel(provider)
        response = await model.step(self._model_request())
        assert response.request_interaction is True
        assert response.interaction_field == ""

    async def test_ask_user_invalid_arguments_kept_as_tool_call(self):
        # question 空：非法调用不转 interaction，保留为普通工具调用——
        # tool_step 返回「工具不存在」，模型自我纠正，不 fail 整个 Run。
        provider = ScriptedProvider([ModelCallResult(
            tool_calls=(ModelToolCall(
                tool_call_id="c1", name="ask_user", arguments={"question": "  "},
            ),),
        )])
        model = ProviderRuntimeModel(provider)
        response = await model.step(self._model_request())
        assert response.request_interaction is False
        assert len(response.tool_calls) == 1

    async def test_ask_user_options_over_limit_kept_as_tool_call(self):
        provider = ScriptedProvider([ModelCallResult(
            tool_calls=(ModelToolCall(
                tool_call_id="c1", name="ask_user",
                arguments={"question": "选城市", "options": ["a", "b", "c", "d", "e", "f", "g"]},
            ),),
        )])
        model = ProviderRuntimeModel(provider)
        response = await model.step(self._model_request())
        assert response.request_interaction is False

    # ── T3 批量形态（真实参数容器：ModelToolCall 冻结成 mappingproxy） ──

    async def test_ask_user_batch_questions_become_interaction(self):
        """批量题在**生产参数形态**下必须被识别为交互。

        回归（真机 2026-10-31）：``ModelToolCall.__post_init__`` 把 arguments
        冻结成 ``mappingproxy``，解析器旧判定 ``isinstance(arguments, dict)``
        恒为 False → 合法 4 题批量卡被降级成普通工具调用 → 内核回"参数
        不合法" → 模型误判"提问卡不可用"，全程改用正文列问题。这里用
        ``ModelToolCall`` 构造（而非直接传 dict）锁住真实形态。
        """
        batch = [
            {"id": "departure", "prompt": "你从哪座城市出发？",
             "field": "departure_location", "options": ["西安市", "宝鸡市"],
             "allow_free_text": True},
            {"id": "days", "prompt": "打算玩几天？", "field": "travel_days",
             "options": ["3", "4", "5", "6"]},
            {"id": "mode", "prompt": "在陕西境内怎么走？",
             "field": "travel_mode", "options": ["公共交通", "自驾", "包车"]},
            {"id": "group", "prompt": "几个人一起？",
             "field": "companion_group", "options": ["一个人", "两人同行"]},
        ]
        call = ModelToolCall(tool_call_id="c1", name="ask_user",
                             arguments={"questions": batch})
        assert not isinstance(call.arguments, dict)  # 生产形态：冻结映射
        provider = ScriptedProvider([ModelCallResult(tool_calls=(call,))])
        model = ProviderRuntimeModel(provider)
        response = await model.step(self._model_request())
        assert response.request_interaction is True
        assert [item["id"] for item in response.interaction_questions] == [
            "departure", "days", "mode", "group"]
        # 顶层 prompt 由第一题派生（旧消费者兼容）。
        assert response.interaction_prompt == "你从哪座城市出发？"
        assert response.interaction_field == "departure_location"
        assert response.tool_calls == []

    async def test_ask_user_batch_limit_follows_configured_limit(self):
        """批量上限与内核同源：装配上限调到 6 时，6 题批量不得被 provider
        侧固定值 4 挡掉（否则模型收到"参数不合法"，永远无法修正）。"""
        six = [{"id": f"q{index}", "prompt": f"问题{index}"} for index in range(6)]
        provider = ScriptedProvider([ModelCallResult(
            tool_calls=(ModelToolCall(tool_call_id="c1", name="ask_user",
                                      arguments={"questions": six}),),
        )])
        model = ProviderRuntimeModel(provider, max_questions_per_batch=6)
        response = await model.step(self._model_request())
        assert response.request_interaction is True
        assert len(response.interaction_questions) == 6

    async def test_ask_user_batch_invalid_item_degrades_to_tool_call(self):
        # 题项含未知字段：整批拒绝（不猜），无单题 question 时保留为普通
        # 工具调用，由内核回可修正工具错误。
        provider = ScriptedProvider([ModelCallResult(
            tool_calls=(ModelToolCall(
                tool_call_id="c1", name="ask_user",
                arguments={"questions": [{"id": "a", "prompt": "p", "bogus": 1}]},
            ),),
        )])
        model = ProviderRuntimeModel(provider)
        response = await model.step(self._model_request())
        assert response.request_interaction is False
        assert len(response.tool_calls) == 1

    async def test_ask_user_takes_priority_over_other_tool_calls(self):
        # 与其他工具调用并存时 ask_user 优先（挂起问询先于执行）；其余
        # 调用丢弃——resume 后模型按新输入重新决定。
        provider = ScriptedProvider([ModelCallResult(
            tool_calls=(
                ModelToolCall(tool_call_id="c1", name="search", arguments={"q": "x"}),
                ModelToolCall(
                    tool_call_id="c2", name="ask_user",
                    arguments={"question": "几天行程？", "options": ["2 天", "3 天"]},
                ),
            ),
        )])
        model = ProviderRuntimeModel(provider)
        response = await model.step(self._model_request())
        assert response.request_interaction is True
        assert response.interaction_prompt == "几天行程？"
        assert response.tool_calls == []

    async def test_ask_user_absent_leaves_tool_calls_untouched(self):
        provider = ScriptedProvider([ModelCallResult(
            tool_calls=(ModelToolCall(
                tool_call_id="c1", name="search", arguments={"q": "x"}),
            ),
        )])
        model = ProviderRuntimeModel(provider)
        response = await model.step(self._model_request())
        assert response.request_interaction is False
        assert len(response.tool_calls) == 1


# ── 8. 生命周期 ─────────────────────────────────────────────────────────


class TestLifecycle:
    async def test_stream_requests_usage_tail_without_mutating_the_call_payload(self):
        seen = []
        def handler(request):
            body = json.loads(request.content)
            seen.append(body)
            assert body['stream_options']['include_usage'] is True
            return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                  text='data: [DONE]\n\n')
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            transport = OpenAICompatibleTransport(base_url='https://example.org/v1',
                api_key='test-only', timeout_seconds=5, client=client)
            payload = {'model': 'example', 'messages': []}
            assert [frame async for frame in transport.stream(payload)] == []
            assert 'stream_options' not in payload
            assert len(seen) == 1

    async def test_owned_client_closed_idempotently(self):
        transport = OpenAICompatibleTransport(
            base_url="https://llm.example.internal/v1",
            api_key="k", timeout_seconds=5,
        )
        client = transport._client
        await transport.aclose()
        await transport.aclose()  # 幂等
        assert client.is_closed

    async def test_injected_client_not_closed_by_transport(self):
        client = httpx.AsyncClient()
        transport = OpenAICompatibleTransport(
            base_url="https://llm.example.internal/v1",
            api_key="k", timeout_seconds=5, client=client,
        )
        await transport.aclose()
        assert not client.is_closed  # 注入 client 所有权归调用方
        await client.aclose()
        assert client.is_closed

    def test_invalid_retry_params_rejected(self):
        provider = ScriptedProvider([])
        with pytest.raises(ValueError):
            ProviderRuntimeModel(provider, max_retries=-1)
        with pytest.raises(ValueError):
            ProviderRuntimeModel(provider, retry_backoff_seconds=0)


# ── 8. 终答声明协议（按请求显式启用） ──────────────────────────────────


class _StreamingClaimProvider:
    """按预设 canonical 流事件产出的 provider 替身（零网络）。"""

    def __init__(self, events):
        self._events = tuple(events)
        self.requests: list[ModelCallRequest] = []

    async def complete(self, request):
        raise AssertionError("终答声明流式用例不应走 complete")

    def stream(self, request):
        self.requests.append(request)

        async def generate():
            for event in self._events:
                yield event

        return generate()

    async def aclose(self):
        pass


class TestTurnClaimProtocol:
    def _request(self, **overrides):
        fields = dict(
            thread_id=new_thread_id(), run_id=new_run_id(),
            user_input="本轮输入", turn_claim_enabled=True,
        )
        fields.update(overrides)
        return ModelRequest(**fields)

    def _claim_call(self, **arguments):
        return ModelToolCall(
            tool_call_id="claim-1", name=TURN_CLAIM_TOOL_NAME,
            arguments=arguments,
        )

    async def test_enabled_exposes_tool_and_accepts_changed(self):
        provider = ScriptedProvider([ModelCallResult(
            content="已保存",
            tool_calls=(self._claim_call(
                mode="changed", revision_id="rev-1", summary="已更新第二天"),),
            finish_reason="stop",
        )])
        response = await ProviderRuntimeModel(provider).step(self._request())
        assert [spec.name for spec in provider.requests[0].tools] == [
            TURN_CLAIM_TOOL_NAME]
        assert response.done is True
        assert response.tool_calls == []
        assert response.turn_claim == TurnClaim("changed", "rev-1", summary="已更新第二天")

    async def test_disabled_never_interprets_same_named_call(self):
        provider = ScriptedProvider([ModelCallResult(
            content="",
            tool_calls=(self._claim_call(mode="answer_only"),),
            finish_reason="tool_calls",
        )])
        response = await ProviderRuntimeModel(provider).step(
            self._request(turn_claim_enabled=False))
        assert [spec.name for spec in provider.requests[0].tools] == []
        assert response.turn_claim is None
        assert [call.name for call in response.tool_calls] == [TURN_CLAIM_TOOL_NAME]
        assert response.done is False

    async def test_enabled_payload_serializes_internal_tool(self):
        transport = CapturingTransport(_json_responder(_COMPLETION))
        model = ProviderRuntimeModel(
            OpenAICompatibleProvider(transport, model_name="m1"))
        await model.step(self._request())
        payload = json.loads(transport.requests[0].content)
        names = [tool["function"]["name"] for tool in payload["tools"]]
        assert TURN_CLAIM_TOOL_NAME in names
        await _shutdown(transport)

    async def test_disabled_payload_omits_internal_tool(self):
        transport = CapturingTransport(_json_responder(_COMPLETION))
        model = ProviderRuntimeModel(
            OpenAICompatibleProvider(transport, model_name="m1"))
        await model.step(self._request(turn_claim_enabled=False))
        payload = json.loads(transport.requests[0].content)
        assert "tools" not in payload
        await _shutdown(transport)

    async def test_catalog_name_collision_is_rejected(self):
        catalog = _FakeCatalog([ToolDescriptor(
            name=TURN_CLAIM_TOOL_NAME, description="冲突",
            input_schema={"type": "object"}, timeout_seconds=5)])
        provider = ScriptedProvider([
            ModelCallResult(content="x", finish_reason="stop")])
        model = ProviderRuntimeModel(provider, tool_catalog=catalog)
        with pytest.raises(HarnessRuntimeError) as excinfo:
            await model.step(self._request())
        assert excinfo.value.code is ErrorCode.VALIDATION_ERROR
        assert provider.requests == []

    async def test_tool_calls_finish_is_terminal_for_claim(self):
        provider = ScriptedProvider([ModelCallResult(
            content="回答",
            tool_calls=(self._claim_call(mode="answer_only"),),
            finish_reason="tool_calls",
        )])
        response = await ProviderRuntimeModel(provider).step(self._request())
        assert response.turn_claim == TurnClaim("answer_only")
        assert response.tool_calls == []
        assert response.done is True

    @pytest.mark.parametrize("finish_reason", [None, "length", "content_filter"])
    async def test_non_terminal_finish_reason_never_claims(self, finish_reason):
        provider = ScriptedProvider([ModelCallResult(
            content="不完整",
            tool_calls=(self._claim_call(
                mode="changed", revision_id="rev-1"),),
            finish_reason=finish_reason,
        )])
        response = await ProviderRuntimeModel(provider).step(self._request())
        assert response.turn_claim is None
        assert response.turn_claim_issue == "nonterminal_finish"
        assert response.tool_calls == []

    async def test_mixed_tool_continuation_has_no_orphan_claim_call(self):
        provider = ScriptedProvider([
            ModelCallResult(
                content="继续查",
                tool_calls=(
                    self._claim_call(mode="answer_only"),
                    ModelToolCall(
                        tool_call_id="c1", name="search_heritage",
                        arguments={"q": "x"}),
                ),
                finish_reason="tool_calls",
            ),
            ModelCallResult(content="完成", finish_reason="stop"),
        ])
        model = ProviderRuntimeModel(provider)
        first = await model.step(self._request())
        assert first.turn_claim is None
        assert first.turn_claim_issue == "mixed_with_tools"
        second = await model.step(self._request(
            pending_tool_results=[ToolResult(
                tool_call_id="c1", name="search_heritage", ok=True, content={})],
            prior_tool_calls=(ToolCallRequest("c1", "search_heritage", {}),),
        ))
        assert second.content == "完成"
        messages = provider.requests[1].messages
        assistant_calls = [
            call for message in messages if message.role == "assistant"
            for call in message.tool_calls
        ]
        assert [(call.tool_call_id, call.name) for call in assistant_calls] == [
            ("c1", "search_heritage")]
        tool_messages = [m for m in messages if m.role == "tool"]
        assert [m.tool_call_id for m in tool_messages] == ["c1"]

    async def test_no_change_accepts_closed_reason(self):
        provider = ScriptedProvider([ModelCallResult(
            content="现有行程已满足",
            tool_calls=(self._claim_call(
                mode="no_change", reason="already_satisfied"),),
            finish_reason="stop",
        )])
        response = await ProviderRuntimeModel(provider).step(self._request())
        assert response.turn_claim == TurnClaim(
            "no_change", reason="already_satisfied")

    @pytest.mark.parametrize("arguments", [
        {"mode": "changed"},                                   # 缺来源 revision
        {"mode": "no_change"},                                 # 缺 reason
        {"mode": "no_change", "reason": "unknown"},            # 非封闭 reason
        {"mode": "answer_only", "extra": "x"},                 # 额外字段
        {"mode": "answer_only", "revision_id": "rev-1"},       # 冒充写入
        {"reason": "blocked"},                                 # 缺 mode
    ])
    async def test_invalid_declarations_do_not_become_claim(self, arguments):
        provider = ScriptedProvider([ModelCallResult(
            content="文本终答",
            tool_calls=(self._claim_call(**arguments),),
            finish_reason="stop",
        )])
        response = await ProviderRuntimeModel(provider).step(self._request())
        assert response.turn_claim is None
        assert response.turn_claim_issue == "invalid_arguments"
        assert response.tool_calls == []
        assert response.done is True

    async def test_deferred_catalog_never_hides_internal_claim_tool(self):
        """内部声明工具不按“已发现”过滤：它不属于业务目录发现逻辑。"""
        descriptor = ToolDescriptor(
            name="read_working_draft", description="读取工作稿",
            input_schema={"type": "object"}, timeout_seconds=5)

        class DeferredCatalog:
            def list_tools(self):
                return ["read_working_draft"]  # 延迟披露：尚未 discovered

            def get(self, name):
                return descriptor if name == descriptor.name else None

        provider = ScriptedProvider([ModelCallResult(
            content="已保存", tool_calls=(self._claim_call(
                mode="changed", revision_id="rev-1"),),
            finish_reason="stop",
        )])
        response = await ProviderRuntimeModel(
            provider, tool_catalog=DeferredCatalog()).step(self._request())
        assert [spec.name for spec in provider.requests[0].tools] == [
            TURN_CLAIM_TOOL_NAME]
        assert response.turn_claim == TurnClaim("changed", "rev-1")

    async def test_multiple_declarations_are_invalid_and_removed(self):
        provider = ScriptedProvider([ModelCallResult(
            content="终答",
            tool_calls=(
                ModelToolCall(tool_call_id="claim-1",
                              name=TURN_CLAIM_TOOL_NAME,
                              arguments={"mode": "answer_only"}),
                ModelToolCall(tool_call_id="claim-2",
                              name=TURN_CLAIM_TOOL_NAME,
                              arguments={"mode": "changed",
                                         "revision_id": "rev-1"}),
            ),
            finish_reason="tool_calls",
        )])
        response = await ProviderRuntimeModel(provider).step(self._request())
        assert response.turn_claim is None
        assert response.turn_claim_issue == "invalid_arguments"
        assert response.tool_calls == []
        assert response.done is True

    async def test_real_tool_with_claim_keeps_pairing_and_drops_claim(self):
        provider = ScriptedProvider([ModelCallResult(
            content="继续查",
            tool_calls=(
                self._claim_call(mode="answer_only"),
                ModelToolCall(
                    tool_call_id="c1", name="search_heritage", arguments={"q": "x"}),
            ),
            finish_reason="tool_calls",
        )])
        response = await ProviderRuntimeModel(provider).step(self._request())
        assert response.turn_claim is None
        assert response.turn_claim_issue == "mixed_with_tools"
        assert [(call.name, call.tool_call_id) for call in response.tool_calls] == [
            ("search_heritage", "c1")]
        assert response.done is False

    async def test_ask_user_precedes_claim(self):
        provider = ScriptedProvider([ModelCallResult(
            content="请确认",
            tool_calls=(
                self._claim_call(mode="answer_only"),
                ModelToolCall(
                    tool_call_id="ask-1", name="ask_user",
                    arguments={"question": "玩几天？", "options": ["3天"]}),
            ),
            finish_reason="tool_calls",
        )])
        response = await ProviderRuntimeModel(provider).step(self._request())
        assert response.request_interaction is True
        assert response.turn_claim is None

    async def test_length_finish_never_produces_claim(self):
        provider = ScriptedProvider([ModelCallResult(
            content="被截断",
            tool_calls=(self._claim_call(
                mode="changed", revision_id="rev-1"),),
            finish_reason="length",
        )])
        response = await ProviderRuntimeModel(provider).step(self._request())
        assert response.turn_claim is None
        assert response.tool_calls == []

    async def test_streaming_and_non_streaming_share_claim(self):
        provider = _StreamingClaimProvider([
            ModelStreamTextDelta(text="已保存"),
            ModelStreamToolCall(
                tool_call_id="claim-1", name=TURN_CLAIM_TOOL_NAME,
                arguments={"mode": "changed", "revision_id": "rev-1"}),
            ModelStreamDone(finish_reason="stop"),
        ])
        response = await ProviderRuntimeModel(
            provider, use_streaming=True).step(self._request())
        assert response.turn_claim == TurnClaim("changed", "rev-1")
        assert response.tool_calls == []
        assert response.done is True
        assert response.streamed is True

    def test_turn_claim_is_immutable_and_parser_has_single_rule_source(self):
        claim = parse_turn_claim({"mode": "no_change", "reason": "blocked"})
        assert claim == TurnClaim("no_change", reason="blocked")
        with pytest.raises(FrozenInstanceError):
            claim.mode = "answer_only"  # type: ignore[misc]
