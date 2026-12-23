# -*- coding: utf-8 -*-
"""OpenAI-compatible 响应规范化 + 结构校验（不经手 HTTP）。

自 ``Agent/runtime/model_provider.py`` provider 段原样迁移。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Mapping
from typing import Any

from Agent.runtime.model_provider.contracts import (
    ModelCallRequest,
    ModelCallResult,
    ModelStreamDone,
    ModelStreamTextDelta,
    ModelStreamThinkingDelta,
    ModelStreamToolCall,
    ModelTokenUsage,
    ModelToolCall,
    validate_model_call_result,
)
from Agent.runtime.model_provider.failures import (
    ModelProviderFailureError,
    ModelProviderFailureKind,
)
from Agent.runtime.model_provider.protocols import (
    ModelProviderCapabilities,
    ModelTransport,
)

__all__ = [
    "OpenAICompatibleProvider",
]


class _ModelHttpPayload(dict):
    """Request-local routing metadata, never a JSON body field or global state."""

    def __init__(self, values, thread_id: str):
        super().__init__(values)
        self.session_id = (
            hashlib.sha256(("heritage-thread:" + thread_id).encode("utf-8")).hexdigest()
            if isinstance(thread_id, str) and thread_id.strip() else None
        )


class OpenAICompatibleProvider:
    """OpenAI-compatible 响应规范化 + 结构校验（不经手 HTTP）。"""

    capabilities = ModelProviderCapabilities(
        streaming=True, tool_calls=True, usage_reported=True
    )

    def __init__(self, transport: ModelTransport, *, model_name: str,
                 temperature: float = 0.7, max_tokens: int = 4096,
                 enable_thinking: bool | None = None,
                 reasoning_effort: str | None = None) -> None:
        self._transport = transport
        self._model_name = model_name
        self._temperature = temperature
        self._max_tokens = max_tokens
        self._enable_thinking = enable_thinking
        # 仅 chat/completions wire 注入（Responses 的 reasoning 字段形状
        # 不同且未验证；工厂按端点类别决定是否下发）。
        self._reasoning_effort = reasoning_effort

    def _payload(self, request: ModelCallRequest) -> dict[str, Any]:
        payload = _ModelHttpPayload(
            self._transport.build_chat_payload(request), request.thread_id
        )
        payload["model"] = self._model_name
        payload["temperature"] = self._temperature
        output_limit = request.max_output_tokens
        if output_limit is not None:
            payload["max_tokens"] = min(self._max_tokens, output_limit) if self._max_tokens else output_limit
        elif self._max_tokens:
            payload["max_tokens"] = self._max_tokens
        if self._enable_thinking is not None:
            payload["thinking"] = {"type": "enabled" if self._enable_thinking else "disabled"}
        if self._reasoning_effort:
            payload["reasoning_effort"] = self._reasoning_effort
        return payload

    async def complete(self, request: ModelCallRequest) -> ModelCallResult:
        raw = await self._transport.complete(self._payload(request))
        return self._parse_completion(raw)

    async def stream(self, request: ModelCallRequest) -> AsyncIterator[Any]:
        accumulated_tool_calls: dict[int, dict[str, Any]] = {}
        finish_reason: str | None = None
        usage: ModelTokenUsage | None = None
        async for frame in self._transport.stream(self._payload(request)):
            # 未知额外字段安全丢弃：只读取已登记的 choices/usage。
            if not isinstance(frame, dict):
                raise ModelProviderFailureError(
                    ModelProviderFailureKind.MALFORMED_RESPONSE
                )
            raw_usage = frame.get("usage")
            if raw_usage is not None:
                usage = self._parse_usage(raw_usage)
            choices = frame.get("choices")
            if choices is None:
                continue  # 仅含 usage 的尾帧（OpenAI stream_options 约定）
            if not isinstance(choices, list):
                raise ModelProviderFailureError(
                    ModelProviderFailureKind.MALFORMED_RESPONSE
                )
            for choice in choices:
                if not isinstance(choice, dict):
                    raise ModelProviderFailureError(
                        ModelProviderFailureKind.MALFORMED_RESPONSE
                    )
                delta = choice.get("delta")
                if isinstance(delta, dict):
                    thinking = delta.get("reasoning_content")
                    if isinstance(thinking, str) and thinking:
                        # provider 思考通道原生增量（方舟/千问
                        # reasoning_content、DeepSeek thinking 输出）。独立
                        # 规范化事件，不混入 content。
                        yield ModelStreamThinkingDelta(text=thinking)
                    text = delta.get("content")
                    if isinstance(text, str) and text:
                        yield ModelStreamTextDelta(text=text)
                    raw_tool_calls = delta.get("tool_calls")
                    if raw_tool_calls is not None:
                        if not isinstance(raw_tool_calls, list):
                            raise ModelProviderFailureError(
                                ModelProviderFailureKind.MALFORMED_RESPONSE
                            )
                        for fragment in raw_tool_calls:
                            self._accumulate_tool_fragment(
                                fragment, accumulated_tool_calls
                            )
                raw_finish = choice.get("finish_reason")
                if raw_finish is not None:
                    if not isinstance(raw_finish, str):
                        raise ModelProviderFailureError(
                            ModelProviderFailureKind.MALFORMED_RESPONSE
                        )
                    finish_reason = raw_finish
        # 流终止：finish_reason 缺失 = 提前终止（fail-closed，不猜完成）。
        if finish_reason is None:
            raise ModelProviderFailureError(
                ModelProviderFailureKind.MALFORMED_RESPONSE
            )
        for index in sorted(accumulated_tool_calls):
            fragment = accumulated_tool_calls[index]
            # 长度截断时参数 JSON 往往不完整；保留为明确的截断占位，交给
            # 内核按“未执行工具调用”安全处理，而不是伪装成协议畸形。
            arguments = self._parse_arguments(
                fragment.get("arguments_buffer", ""),
                allow_incomplete=finish_reason == "length")
            yield ModelStreamToolCall(
                tool_call_id=fragment["tool_call_id"],
                name=fragment["name"],
                arguments=arguments,
            )
        yield ModelStreamDone(usage=usage, finish_reason=finish_reason)

    def _accumulate_tool_fragment(
        self, fragment: Any, accumulated: dict[int, dict[str, Any]]
    ) -> None:
        if not isinstance(fragment, dict):
            raise ModelProviderFailureError(
                ModelProviderFailureKind.MALFORMED_RESPONSE
            )
        raw_index = fragment.get("index")
        if not isinstance(raw_index, int) or isinstance(raw_index, bool):
            raise ModelProviderFailureError(
                ModelProviderFailureKind.MALFORMED_RESPONSE
            )
        entry = accumulated.setdefault(raw_index, {
            "tool_call_id": "", "name": "", "arguments_buffer": "",
        })
        fragment_id = fragment.get("id")
        if isinstance(fragment_id, str) and fragment_id:
            entry["tool_call_id"] = (
                entry["tool_call_id"] or fragment_id
            )
        function = fragment.get("function")
        if function is not None:
            if not isinstance(function, dict):
                raise ModelProviderFailureError(
                    ModelProviderFailureKind.MALFORMED_RESPONSE
                )
            name = function.get("name")
            if isinstance(name, str) and name:
                entry["name"] = entry["name"] or name
            arguments_delta = function.get("arguments")
            if isinstance(arguments_delta, str):
                entry["arguments_buffer"] += arguments_delta

    def _parse_arguments(self, buffer: str, *, allow_incomplete: bool = False) -> dict[str, Any]:
        if not buffer.strip():
            return {}
        try:
            parsed = json.loads(buffer)
        except (ValueError, TypeError) as exc:
            if allow_incomplete:
                return {
                    "__truncated_arguments__": True,
                    "__truncated_preview__": str(buffer)[:120],
                }
            raise ModelProviderFailureError(
                ModelProviderFailureKind.TOOL_CALL_INVALID
            ) from exc
        if not isinstance(parsed, dict):
            if allow_incomplete:
                return {
                    "__truncated_arguments__": True,
                    "__truncated_preview__": str(buffer)[:120],
                }
            raise ModelProviderFailureError(
                ModelProviderFailureKind.TOOL_CALL_INVALID
            )
        return parsed

    def _parse_usage(self, raw: Any) -> ModelTokenUsage:
        if not isinstance(raw, dict):
            raise ModelProviderFailureError(
                ModelProviderFailureKind.USAGE_INVALID
            )
        values: list[int] = []
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = raw.get(key)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ModelProviderFailureError(
                    ModelProviderFailureKind.USAGE_INVALID
                )
            values.append(value)
        # 缓存命中按白名单键读取（可缺）；为负/非整数即 USAGE_INVALID。
        cached: int | None = None
        details = raw.get("prompt_tokens_details")
        if isinstance(details, dict):
            cached = self._cached_tokens_value(details.get("cached_tokens"))
        if cached is None:
            cached = self._cached_tokens_value(raw.get("prompt_cache_hit_tokens"))
        if cached is not None and cached > values[0]:
            raise ModelProviderFailureError(
                ModelProviderFailureKind.USAGE_INVALID
            )
        reasoning: int | None = None
        completion_details = raw.get("completion_tokens_details")
        if isinstance(completion_details, dict):
            reasoning = self._cached_tokens_value(
                completion_details.get("reasoning_tokens"))
        if reasoning is not None and reasoning > values[1]:
            raise ModelProviderFailureError(
                ModelProviderFailureKind.USAGE_INVALID
            )
        return ModelTokenUsage(
            prompt_tokens=values[0],
            completion_tokens=values[1],
            total_tokens=values[2],
            cached_tokens=cached,
            reasoning_tokens=reasoning,
        )

    @staticmethod
    def _cached_tokens_value(raw: Any) -> int | None:
        if raw is None:
            return None
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            raise ModelProviderFailureError(
                ModelProviderFailureKind.USAGE_INVALID
            )
        return raw

    def _parse_completion(self, raw: Any) -> ModelCallResult:
        if not isinstance(raw, dict):
            raise ModelProviderFailureError(
                ModelProviderFailureKind.MALFORMED_RESPONSE
            )
        choices = raw.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ModelProviderFailureError(
                ModelProviderFailureKind.MALFORMED_RESPONSE
            )
        first = choices[0]
        if not isinstance(first, dict) or not isinstance(
            first.get("message"), dict
        ):
            raise ModelProviderFailureError(
                ModelProviderFailureKind.MALFORMED_RESPONSE
            )
        message = first["message"]
        content = message.get("content")
        if content is None:
            content = ""
        if not isinstance(content, str):
            raise ModelProviderFailureError(
                ModelProviderFailureKind.MALFORMED_RESPONSE
            )
        finish_reason = first.get("finish_reason")
        if finish_reason is not None and not isinstance(finish_reason, str):
            raise ModelProviderFailureError(
                ModelProviderFailureKind.MALFORMED_RESPONSE
            )
        tool_calls = self._parse_tool_calls(
            message.get("tool_calls"),
            allow_incomplete=finish_reason == "length")
        raw_usage = raw.get("usage")
        usage = (
            None if raw_usage is None else self._parse_usage(raw_usage)
        )
        result = ModelCallResult(
            content=content,
            tool_calls=tool_calls,
            usage=usage,
            finish_reason=finish_reason,
            reasoning_content=message.get("reasoning_content") if isinstance(message.get("reasoning_content"), str) else None,
        )
        validate_model_call_result(result)
        return result

    def _parse_tool_calls(self, raw: Any, *, allow_incomplete: bool = False) -> tuple[ModelToolCall, ...]:
        if raw is None:
            return ()
        if not isinstance(raw, list):
            raise ModelProviderFailureError(
                ModelProviderFailureKind.TOOL_CALL_INVALID
            )
        calls: list[ModelToolCall] = []
        for item in raw:
            if not isinstance(item, dict):
                raise ModelProviderFailureError(
                    ModelProviderFailureKind.TOOL_CALL_INVALID
                )
            tool_call_id = item.get("id")
            function = item.get("function")
            if (
                not isinstance(tool_call_id, str) or not tool_call_id
                or not isinstance(function, dict)
            ):
                raise ModelProviderFailureError(
                    ModelProviderFailureKind.TOOL_CALL_INVALID
                )
            name = function.get("name")
            if not isinstance(name, str) or not name:
                raise ModelProviderFailureError(
                    ModelProviderFailureKind.TOOL_CALL_INVALID
                )
            arguments = self._parse_arguments(
                function.get("arguments") or "",
                allow_incomplete=allow_incomplete,
            )
            calls.append(ModelToolCall(
                tool_call_id=tool_call_id, name=name, arguments=arguments
            ))
        return tuple(calls)

    async def aclose(self) -> None:
        await self._transport.aclose()
