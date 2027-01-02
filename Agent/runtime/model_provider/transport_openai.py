# -*- coding: utf-8 -*-
"""OpenAI-compatible HTTP transport（chat/completions wire）。

自 ``Agent/runtime/model_provider.py`` OpenAI-compatible 实现段原样迁移；
``_kind_for_status`` 随失败分类归入 ``failures.py``。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping
from typing import Any
from urllib.parse import urlsplit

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

__all__ = [
    "OpenAICompatibleTransport",
    "serialize_chat_payload",
]


# ── OpenAI-compatible 实现 ──────────────────────────────────────────────

#: 携带 ``Retry-After`` 才有意义的状态码（限流/暂时不可用）。
_RETRY_AFTER_STATUSES = frozenset({429, 503})

#: ``Retry-After`` 的接受上界（秒）。超界视为非法头，不采信。
_RETRY_AFTER_MAX_SECONDS = 3600


def _retry_after_seconds(response) -> int | None:
    """从响应头解析 ``Retry-After`` 的**整数秒**；其余形态一律不采信。

    只接受纯数字秒（HTTP-date 形态不解析——需要时钟与时区假设，收益低且
    易错）。返回值仅数字，不携带原始头/正文，泄漏面不扩大。
    """
    try:
        raw = response.headers.get("Retry-After")
    except Exception:  # noqa: BLE001 — 头读取失败等同无头
        return None
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    # 必须 ASCII 十进制：``"²".isdigit()`` 为 True 但 ``int("²")`` 抛
    # ValueError——那会让任意外部响应头突破"provider 失败一律固定文案"
    # 的边界。
    if not (text.isascii() and text.isdigit()):
        return None
    value = int(text)
    if value < 0 or value > _RETRY_AFTER_MAX_SECONDS:
        return None
    return value


_RESPONSE_FAILURE_KIND_BY_CODE = {
    "rate_limit_exceeded": ModelProviderFailureKind.UNAVAILABLE,
    "rate_limit_error": ModelProviderFailureKind.UNAVAILABLE,
    "server_error": ModelProviderFailureKind.UNAVAILABLE,
    "internal_error": ModelProviderFailureKind.UNAVAILABLE,
    "service_unavailable": ModelProviderFailureKind.UNAVAILABLE,
    "overloaded": ModelProviderFailureKind.UNAVAILABLE,
    "api_error": ModelProviderFailureKind.UNAVAILABLE,
    "insufficient_quota": ModelProviderFailureKind.QUOTA_EXHAUSTED,
    "quota_exceeded": ModelProviderFailureKind.QUOTA_EXHAUSTED,
    "invalid_api_key": ModelProviderFailureKind.AUTH_FAILED,
    "authentication_error": ModelProviderFailureKind.AUTH_FAILED,
    "context_length_exceeded": ModelProviderFailureKind.CONTEXT_OVERFLOW,
}


def _response_failure_kind(payload: Any) -> ModelProviderFailureKind:
    """把 Responses 的 response.failed.error 映射回既有封闭失败类别。"""
    error = payload.get("error") if isinstance(payload, Mapping) else None
    code = None
    if isinstance(error, Mapping):
        code = error.get("code") or error.get("type")
    if isinstance(code, str):
        mapped = _RESPONSE_FAILURE_KIND_BY_CODE.get(code.strip().lower())
        if mapped is not None:
            return mapped
    return ModelProviderFailureKind.REQUEST_REJECTED


def _response_failure_reason(
    payload: Any, kind: ModelProviderFailureKind,
) -> str | None:
    """Responses 失败事件的子因（目前仅区分限流）。"""
    error = payload.get("error") if isinstance(payload, Mapping) else None
    code = None
    if isinstance(error, Mapping):
        code = error.get("code") or error.get("type")
    return _failure_reason(
        kind, provider_code=code if isinstance(code, str) else None)


def serialize_chat_payload(request: ModelCallRequest) -> dict[str, Any]:
    """序列化为 ``/chat/completions`` payload（仅登记字段，未知字段不透传）。

    不含 ``model`` 字段——模型名由 provider 层依据 ``CanonicalLlmConfig``
    统一注入（请求不携带模型名，避免调用方注入任意目标模型）。
    """
    messages: list[dict[str, Any]] = []
    for message in request.messages:
        item: dict[str, Any] = {
            "role": message.role,
            "content": message.content,
        }
        if message.role == "assistant" and message.reasoning_content is not None:
            item["reasoning_content"] = message.reasoning_content
        if message.role == "tool":
            if not message.tool_call_id:
                raise ModelProviderFailureError(
                    ModelProviderFailureKind.REQUEST_REJECTED
                )
            item["tool_call_id"] = message.tool_call_id
        elif message.role == "assistant" and message.tool_calls:
            # OpenAI-compatible 消息顺序约束：role=tool 消息必须跟在
            # 带完整 tool_calls 的 assistant 轮之后。arguments 必须是
            # 原始 canonical 调用参数，禁止用 {} 占位伪造历史。
            item["tool_calls"] = [
                {
                    "id": call.tool_call_id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(
                            unfreeze_json(call.arguments),
                            ensure_ascii=False,
                            separators=(",", ":"),
                            sort_keys=True,
                        ),
                    },
                }
                for call in message.tool_calls
            ]
        messages.append(item)
    payload: dict[str, Any] = {
        "messages": messages,
        "stream": False,
    }
    if request.tools:
        payload["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": unfreeze_json(spec.input_schema),
                },
            }
            for spec in request.tools
        ]
    return payload


def _transport_headers(base_url: str, api_key: str,
                       payload: Any = None) -> dict[str, str]:
    """Chat/Responses 传输共用的认证头与 opencode.ai 会话头闸门。"""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if urlsplit(base_url).hostname == "opencode.ai":
        session = getattr(payload, "session_id", None)
        if not isinstance(session, str) or not session:
            raise ModelProviderFailureError(ModelProviderFailureKind.REQUEST_REJECTED)
        headers["x-opencode-session"] = session
        headers["User-Agent"] = "heritage-travel-agent/1.0"
    return headers


async def _sse_payloads(response: httpx.Response, *, flush_eof: bool) -> AsyncIterator[Any]:
    """保持两种上游的收尾约定。是否具备有效终帧由各协议层判断。"""
    def decode(lines: list[str]) -> Any:
        try:
            return json.loads("\n".join(lines))
        except ValueError:
            raise ModelProviderFailureError(ModelProviderFailureKind.MALFORMED_RESPONSE) from None

    buffer: list[str] = []
    async for line in response.aiter_lines():
        if line.startswith("data:"):
            buffer.append(line[5:].strip())
        elif not line.strip() and buffer:
            if buffer == ["[DONE]"]:
                return
            yield decode(buffer)
            buffer.clear()
    if flush_eof and buffer and buffer != ["[DONE]"]:
        yield decode(buffer)


class OpenAICompatibleTransport:
    """通用 OpenAI-compatible HTTP transport（第一版 provider seam）。

    - ``client`` 显式注入（测试用 ``httpx.MockTransport``，零真实网络）或
      由本类创建并自持有；不在 import 时创建、不做网络探测；
    - 请求头仅 ``Authorization``（Bearer <注入 api_key>）与
      ``Content-Type``；不携带/不转发任何 Cookie、Session、CSRF、
      ``X-Actor-User-Id`` 或浏览器头；
    - 全部失败映射为 :class:`ModelProviderFailureError` 固定安全文案
      （``from None`` 切断内部异常链，不泄露 URL/密钥/响应正文）。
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
            # 自有 client 最后创建：其后任何失败路径都必须经 aclose 释放。
            self._client = httpx.AsyncClient(timeout=float(timeout_seconds))
        self._url = f"{self._base_url}/chat/completions"

    def _headers(self, payload: Mapping[str, Any] | None = None) -> dict[str, str]:
        return _transport_headers(self._base_url, self._api_key, payload)

    def build_chat_payload(self, request: ModelCallRequest) -> dict[str, Any]:
        return serialize_chat_payload(request)

    async def complete(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        try:
            response = await self._client.post(
                self._url, json=dict(payload), headers=self._headers(payload)
            )
        except httpx.TimeoutException:
            raise ModelProviderFailureError(
                ModelProviderFailureKind.TIMEOUT
            ) from None
        except httpx.TransportError:
            raise ModelProviderFailureError(
                ModelProviderFailureKind.UNAVAILABLE
            ) from None
        if response.status_code >= 400:
            provider_code = await _provider_error_code(response)
            kind = _classify_failure(response.status_code, provider_code)
            raise ModelProviderFailureError(
                kind,
                retry_after_seconds=(
                    _retry_after_seconds(response)
                    if response.status_code in _RETRY_AFTER_STATUSES else None),
                # 专用码随异常携带（只带码不带正文），
                # 超窗恢复的 allow-list 命中依赖它可达。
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
        return data

    async def stream(
        self, payload: Mapping[str, Any]
    ) -> AsyncIterator[Mapping[str, Any]]:
        streaming_payload = dict(payload)
        streaming_payload["stream"] = True
        # OpenAI 兼容服务（如 DashScope）需要显式请求尾帧用量；缺少它会
        # 使已成功输出的回复因无法结算而被拒绝，不能靠放宽账单校验解决。
        streaming_payload["stream_options"] = {
            **streaming_payload.get("stream_options", {}), "include_usage": True,
        }
        try:
            async with self._client.stream(
                "POST", self._url, json=streaming_payload,
                headers=self._headers(payload),
            ) as response:
                if response.status_code >= 400:
                    provider_code = await _provider_error_code(response)
                    kind = _classify_failure(response.status_code, provider_code)
                    raise ModelProviderFailureError(
                        kind,
                        retry_after_seconds=(
                            _retry_after_seconds(response)
                            if response.status_code in _RETRY_AFTER_STATUSES else None),
                        # 专用码随异常携带（同 complete 路径）。
                        provider_error_code=provider_code or None,
                        reason=_failure_reason(
                            kind, status_code=response.status_code,
                            provider_code=provider_code),
                    ) from None
                async for frame in self._iter_sse_frames(response):
                    yield frame
        except httpx.TimeoutException:
            raise ModelProviderFailureError(
                ModelProviderFailureKind.TIMEOUT
            ) from None
        except httpx.TransportError:
            raise ModelProviderFailureError(
                ModelProviderFailureKind.UNAVAILABLE
            ) from None

    async def _iter_sse_frames(
        self, response: httpx.Response
    ) -> AsyncIterator[Mapping[str, Any]]:
        """解析 SSE ``data:`` 帧；``data: [DONE]`` 终止；畸形帧 fail-closed。"""
        async for frame in _sse_payloads(response, flush_eof=False):
            yield frame

    async def aclose(self) -> None:
        """释放资源（幂等）；注入的 client 所有权归调用方，不代关。"""
        if self._closed:
            return
        self._closed = True
        if self._owns_client and self._client is not None:
            await self._client.aclose()
