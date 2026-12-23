# -*- coding: utf-8 -*-
"""Responses API 传输（complete + SSE 流式）。

自 ``Agent/runtime/model_provider.py`` ResponsesTransport 段原样迁移。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import httpx

from Agent.core.contracts.immutable import unfreeze_json

from Agent.runtime.model_provider.contracts import ModelCallRequest
from Agent.runtime.model_provider.failures import (
    ModelProviderFailureError,
    ModelProviderFailureKind,
    _classify_failure,
    _failure_reason,
    _provider_error_code,
)
from Agent.runtime.model_provider.transport_openai import (
    _RETRY_AFTER_STATUSES,
    _response_failure_kind,
    _response_failure_reason,
    _retry_after_seconds,
    _transport_headers,
)

__all__ = [
    "ResponsesTransport",
]


class ResponsesTransport:
    """Responses API 传输（complete + SSE 流式）。

    供只接受 Responses 协议、拒绝 chat completions 工具历史转换的供应方
    （如 OpenCode Go 的部分模型）使用：请求映射为 Responses `input` 条目
    （assistant 工具调用 -> `function_call`、工具结果 -> `function_call_output`），
    响应再归一化为既有解析器认识的 chat 形状。流式沿 Responses SSE 事件
    （`response.output_text.delta` 文本增量，`response.completed` 终帧携带
    完整 tool_calls/usage/finish_reason）映射为 chat 帧。
    """

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        timeout_seconds: int,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._timeout = timeout_seconds
        self._client = client
        self._owns_client = client is None
        self._closed = False
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=float(timeout_seconds))
        self._url = (
            self._base_url if self._base_url.endswith("/responses")
            else f"{self._base_url}/responses"
        )

    def _headers(self, payload: Mapping[str, Any] | None = None) -> dict[str, str]:
        return _transport_headers(self._base_url, self._api_key, payload)

    def build_chat_payload(self, request: ModelCallRequest) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        for message in request.messages:
            if message.role == "tool":
                if not message.tool_call_id:
                    raise ModelProviderFailureError(
                        ModelProviderFailureKind.REQUEST_REJECTED
                    )
                items.append({
                    "type": "function_call_output",
                    "call_id": message.tool_call_id,
                    "output": message.content if isinstance(message.content, str) else "",
                })
            elif message.role == "assistant" and message.tool_calls:
                if isinstance(message.content, str) and message.content.strip():
                    items.append({"role": "assistant", "content": message.content})
                for call in message.tool_calls:
                    items.append({
                        "type": "function_call",
                        "call_id": call.tool_call_id,
                        "name": call.name,
                        "arguments": json.dumps(
                            unfreeze_json(call.arguments),
                            ensure_ascii=False,
                            separators=(",", ":"),
                            sort_keys=True,
                        ),
                    })
            else:
                # Responses 输入里的内联 system 紧跟在 user 之后时不会获得
                # 系统级指令优先级（模型会当成用户夹带文本拒绝遵循）；运行期
                # system_note/规划收尾/失败纠偏提示都依赖该优先级。Responses
                # 协议用 developer 角色承载系统级指令，前导/中途均有效。
                role = "developer" if message.role == "system" else message.role
                items.append({
                    "role": role,
                    "content": message.content if isinstance(message.content, str) else "",
                })
        payload: dict[str, Any] = {"input": items}
        if request.tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": unfreeze_json(spec.input_schema),
                }
                for spec in request.tools
            ]
        return payload

    @staticmethod
    def _request_body(payload: Mapping[str, Any], *, stream: bool = False) -> dict[str, Any]:
        body = dict(payload)
        # Responses API 没有顶层 thinking 参数（该字段会使部分网关以 400
        # 拒绝整次请求）；max_tokens 在 Responses 侧名为 max_output_tokens。
        body.pop("thinking", None)
        if "max_tokens" in body:
            body["max_output_tokens"] = body.pop("max_tokens")
        if stream:
            body["stream"] = True
        return body

    async def complete(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        body = self._request_body(payload)
        try:
            response = await self._client.post(
                self._url, json=body, headers=self._headers(payload)
            )
        except httpx.TimeoutException:
            raise ModelProviderFailureError(ModelProviderFailureKind.TIMEOUT) from None
        except httpx.TransportError:
            raise ModelProviderFailureError(ModelProviderFailureKind.UNAVAILABLE) from None
        if response.status_code >= 400:
            provider_code = await _provider_error_code(response)
            kind = _classify_failure(response.status_code, provider_code)
            raise ModelProviderFailureError(
                kind,
                retry_after_seconds=(
                    _retry_after_seconds(response)
                    if response.status_code in _RETRY_AFTER_STATUSES else None),
                provider_error_code=provider_code or None,
                reason=_failure_reason(
                    kind, status_code=response.status_code,
                    provider_code=provider_code),
            ) from None
        try:
            data = response.json()
        except ValueError:
            raise ModelProviderFailureError(
                ModelProviderFailureKind.MALFORMED_RESPONSE
            ) from None
        return self._to_chat_shape(data)

    @staticmethod
    def _to_chat_shape(data: Any) -> Mapping[str, Any]:
        if not isinstance(data, dict):
            raise ModelProviderFailureError(ModelProviderFailureKind.MALFORMED_RESPONSE)
        if data.get("status") == "failed":
            kind = _response_failure_kind(data)
            raise ModelProviderFailureError(
                kind, reason=_response_failure_reason(data, kind))
        texts: list[str] = []
        calls: list[dict[str, Any]] = []
        for item in data.get("output") or []:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "message":
                for part in item.get("content") or []:
                    if isinstance(part, dict) and part.get("type") in ("output_text", "text"):
                        text = part.get("text")
                        if isinstance(text, str):
                            texts.append(text)
            elif item.get("type") == "function_call":
                arguments = item.get("arguments")
                calls.append({
                    "id": item.get("call_id") or item.get("id"),
                    "type": "function",
                    "function": {
                        "name": item.get("name"),
                        "arguments": arguments if isinstance(arguments, str) else json.dumps(
                            arguments or {}, ensure_ascii=False
                        ),
                    },
                })
        if calls:
            finish_reason = "tool_calls"
        elif data.get("status") == "incomplete":
            details = data.get("incomplete_details")
            reason = details.get("reason") if isinstance(details, Mapping) else None
            finish_reason = ("content_filter"
                             if reason in {"content_filter", "safety"} else "length")
        else:
            finish_reason = "stop"
        result: dict[str, Any] = {
            "choices": [{
                "message": {"content": "".join(texts), "tool_calls": calls or None},
                "finish_reason": finish_reason,
            }]
        }
        usage = data.get("usage")
        if isinstance(usage, dict):
            mapped = {
                "prompt_tokens": usage.get("input_tokens"),
                "completion_tokens": usage.get("output_tokens"),
                "total_tokens": usage.get("total_tokens"),
            }
            input_details = usage.get("input_tokens_details")
            if (isinstance(input_details, dict)
                    and isinstance(input_details.get("cached_tokens"), int)
                    and not isinstance(input_details.get("cached_tokens"), bool)
                    and input_details.get("cached_tokens") >= 0):
                mapped["prompt_tokens_details"] = {
                    "cached_tokens": input_details["cached_tokens"]}
            output_details = usage.get("output_tokens_details")
            if (isinstance(output_details, dict)
                    and isinstance(output_details.get("reasoning_tokens"), int)
                    and not isinstance(output_details.get("reasoning_tokens"), bool)
                    and output_details.get("reasoning_tokens") >= 0):
                mapped["completion_tokens_details"] = {
                    "reasoning_tokens": output_details["reasoning_tokens"]}
            result["usage"] = mapped
        return result

    async def stream(self, payload: Mapping[str, Any]):
        """SSE 流：文本增量即时产出，终帧按 completed/incomplete 归一化。"""
        body = self._request_body(payload, stream=True)
        streamed_text: list[str] = []
        final_response: Mapping[str, Any] | None = None
        try:
            async with self._client.stream(
                "POST", self._url, json=body, headers=self._headers(payload)
            ) as response:
                if response.status_code >= 400:
                    provider_code = await _provider_error_code(response)
                    kind = _classify_failure(response.status_code, provider_code)
                    raise ModelProviderFailureError(
                        kind,
                        retry_after_seconds=(
                            _retry_after_seconds(response)
                            if response.status_code in _RETRY_AFTER_STATUSES else None
                        ),
                        provider_error_code=provider_code or None,
                        reason=_failure_reason(
                            kind, status_code=response.status_code,
                            provider_code=provider_code),
                    ) from None
                async def _iter_events():
                    buffer: list[str] = []

                    async def _decode(raw: str):
                        if raw == "[DONE]":
                            return None
                        try:
                            event = json.loads(raw)
                        except ValueError:
                            raise ModelProviderFailureError(
                                ModelProviderFailureKind.MALFORMED_RESPONSE
                            ) from None
                        if not isinstance(event, dict):
                            raise ModelProviderFailureError(
                                ModelProviderFailureKind.MALFORMED_RESPONSE
                            )
                        return event

                    async for line in response.aiter_lines():
                        if line.startswith("data:"):
                            buffer.append(line[len("data:"):].strip())
                            continue
                        if line.strip() != "" or not buffer:
                            continue
                        raw = chr(10).join(buffer)
                        buffer.clear()
                        event = await _decode(raw)
                        if event is None:
                            return
                        yield event
                    if buffer:
                        event = await _decode(chr(10).join(buffer))
                        if event is not None:
                            yield event

                async for event in _iter_events():
                    kind = event.get("type")
                    if kind == "response.output_text.delta":
                        delta = event.get("delta")
                        if not isinstance(delta, str):
                            raise ModelProviderFailureError(
                                ModelProviderFailureKind.MALFORMED_RESPONSE
                            )
                        if delta:
                            streamed_text.append(delta)
                            yield {"choices": [{"delta": {"content": delta}}]}
                    elif kind in ("response.completed", "response.incomplete"):
                        response_payload = event.get("response")
                        if not isinstance(response_payload, Mapping):
                            raise ModelProviderFailureError(
                                ModelProviderFailureKind.MALFORMED_RESPONSE
                            )
                        final_response = response_payload
                        break
                    elif kind == "response.failed":
                        failed_response = event.get("response")
                        failed_payload = (
                            failed_response
                            if isinstance(failed_response, Mapping) else {})
                        failure_kind = _response_failure_kind(failed_payload)
                        raise ModelProviderFailureError(
                            failure_kind,
                            reason=_response_failure_reason(
                                failed_payload, failure_kind))
        except httpx.TimeoutException:
            raise ModelProviderFailureError(ModelProviderFailureKind.TIMEOUT) from None
        except httpx.TransportError:
            raise ModelProviderFailureError(ModelProviderFailureKind.UNAVAILABLE) from None
        if final_response is None:
            # 提前断流/缺终帧不得伪造成完整回答。
            raise ModelProviderFailureError(ModelProviderFailureKind.MALFORMED_RESPONSE)
        result = self._to_chat_shape(dict(final_response))
        choice = result["choices"][0]
        message = choice["message"]
        final_text = message.get("content") or ""
        streamed = "".join(streamed_text)
        if not final_text.startswith(streamed):
            raise ModelProviderFailureError(ModelProviderFailureKind.MALFORMED_RESPONSE)
        remaining_text = final_text[len(streamed):]
        delta: dict[str, Any] = {}
        if remaining_text:
            delta["content"] = remaining_text
        tool_fragments: list[dict[str, Any]] = []
        for index, call in enumerate(message.get("tool_calls") or ()):
            function = call.get("function") if isinstance(call, Mapping) else None
            if not isinstance(function, Mapping):
                raise ModelProviderFailureError(
                    ModelProviderFailureKind.MALFORMED_RESPONSE
                )
            tool_fragments.append({
                "index": index,
                "id": call.get("id"),
                "type": "function",
                "function": {
                    "name": function.get("name"),
                    "arguments": function.get("arguments"),
                },
            })
        if tool_fragments:
            delta["tool_calls"] = tool_fragments
        final_frame: dict[str, Any] = {
            "choices": [{
                "delta": delta,
                "finish_reason": choice.get("finish_reason"),
            }],
        }
        if "usage" in result:
            final_frame["usage"] = result["usage"]
        yield final_frame

    async def aclose(self) -> None:
        """释放资源（幂等）；注入的 client 所有权归调用方，不代关。"""
        if self._closed:
            return
        self._closed = True
        if self._owns_client and self._client is not None:
            await self._client.aclose()
