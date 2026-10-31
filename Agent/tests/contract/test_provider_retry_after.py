# -*- coding: utf-8 -*-
"""T1-3 契约：provider 错误分类、Retry-After 与退避接线。

锁定：
1. 402 → QUOTA_EXHAUSTED（不可重试、定向文案）；401/403 → AUTH_FAILED；
2. 配额结构化码 allow-list 优先于状态码（429+insufficient_quota → 配额）；
   未登记码按状态码归类（fail-safe，绝不错判配额）；
3. ``Retry-After`` 只采信纯数字秒（0–3600），其余形态忽略；只带数值，
   不携带原始头/正文；
4. 重试等待：Retry-After 优先（并受 LLM_RETRY_MAX_DELAY_SECONDS 截断），
   否则指数退避 + 可选抖动 + 硬封顶；
5. 流式在已对外发出 delta 后不得重试（既有语义，回归保护）。
"""
from __future__ import annotations

import pytest

from Agent.runtime.model_provider import (
    _QUOTA_ERROR_CODES,
    ModelProviderFailureError,
    ModelProviderFailureKind,
    ProviderRuntimeModel,
    _classify_failure,
    _kind_for_status,
    _retry_after_seconds,
)


class _Headers(dict):
    pass


class _Response:
    def __init__(self, status: int, headers: dict | None = None):
        self.status_code = status
        self.headers = _Headers(headers or {})


class _DelayHost:
    """只承载 _retry_delay 需要的字段。"""

    def __init__(self, *, backoff=1.0, cap=8.0, jitter=True):
        self._retry_backoff_seconds = backoff
        self._retry_max_delay_seconds = cap
        self._retry_jitter = jitter


def test_quota_status_and_codes():
    assert _kind_for_status(402) is ModelProviderFailureKind.QUOTA_EXHAUSTED
    assert _kind_for_status(401) is ModelProviderFailureKind.AUTH_FAILED
    assert _kind_for_status(403) is ModelProviderFailureKind.AUTH_FAILED
    assert _kind_for_status(429) is ModelProviderFailureKind.UNAVAILABLE
    # 配额码优先于状态码
    assert _classify_failure(429, "insufficient_quota") is ModelProviderFailureKind.QUOTA_EXHAUSTED
    assert _classify_failure(400, "insufficient_quota") is ModelProviderFailureKind.QUOTA_EXHAUSTED
    # 未登记码不得误判（fail-safe）
    # T2-7：context_length_exceeded 已登记为专用超窗码（不再属于未登记）
    for code in ("invalid_parameter", "rate_limit_exceeded", None, ""):
        assert _classify_failure(400, code) is ModelProviderFailureKind.REQUEST_REJECTED, code
    assert _classify_failure(429, "rate_limit_exceeded") is ModelProviderFailureKind.UNAVAILABLE


def test_quota_kind_is_terminal_and_has_directed_copy():
    """配额耗尽不可重试，且文案指向"充值/换账号"而不是"认证失败"。"""
    exc = ModelProviderFailureError(ModelProviderFailureKind.QUOTA_EXHAUSTED)
    assert exc.retryable is False
    assert exc.code.value == "MODEL_PROVIDER_REJECTED"
    assert "额度" in exc.error.message


def test_retry_after_header_parsing():
    assert _retry_after_seconds(_Response(429, {"Retry-After": "7"})) == 7
    assert _retry_after_seconds(_Response(429, {"Retry-After": " 0 "})) == 0
    # HTTP-date 形态不解析（需要时钟假设）
    assert _retry_after_seconds(_Response(429, {"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"})) is None
    # 负值/超界/非数字一律不采信
    assert _retry_after_seconds(_Response(429, {"Retry-After": "-5"})) is None
    assert _retry_after_seconds(_Response(429, {"Retry-After": "99999"})) is None
    assert _retry_after_seconds(_Response(429, {})) is None


def test_retry_after_only_carries_a_number():
    """错误对象只暴露数字秒，不携带头/正文（泄漏面不扩大）。"""
    exc = ModelProviderFailureError(
        ModelProviderFailureKind.UNAVAILABLE, retry_after_seconds=3)
    assert exc.retry_after_seconds == 3
    assert not hasattr(exc, "headers")
    assert "3" not in exc.error.message  # 文案仍是固定类别文案


def test_retry_delay_prefers_retry_after_and_caps_it():
    host = _DelayHost(backoff=1.0, cap=8.0)
    err = ModelProviderFailureError(
        ModelProviderFailureKind.UNAVAILABLE, retry_after_seconds=5)
    assert ProviderRuntimeModel._retry_delay(host, err, 1, "k") == 5.0
    # 超过 cap 的提示被截断（避免供应方给出离谱等待）
    big = ModelProviderFailureError(
        ModelProviderFailureKind.UNAVAILABLE, retry_after_seconds=3600)
    assert ProviderRuntimeModel._retry_delay(host, big, 1, "k") == 8.0
    # 0/None 忽略提示，回落到指数
    zero = ModelProviderFailureError(
        ModelProviderFailureKind.UNAVAILABLE, retry_after_seconds=0)
    assert 0.75 <= ProviderRuntimeModel._retry_delay(host, zero, 1, "k") <= 1.25


def test_retry_delay_exponential_and_hard_cap():
    host = _DelayHost(backoff=1.0, cap=8.0)
    err = ModelProviderFailureError(ModelProviderFailureKind.UNAVAILABLE)
    delays = [ProviderRuntimeModel._retry_delay(host, err, a, "k") for a in (1, 2, 3, 4, 5)]
    assert delays[0] <= 1.25
    assert 1.5 <= delays[1] <= 2.5
    assert 3.0 <= delays[2] <= 5.0
    assert all(d <= 8.0 for d in delays), delays  # 硬封顶


def test_jitter_can_be_disabled():
    host = _DelayHost(backoff=1.0, cap=8.0, jitter=False)
    err = ModelProviderFailureError(ModelProviderFailureKind.UNAVAILABLE)
    assert ProviderRuntimeModel._retry_delay(host, err, 1, "k") == 1.0
    assert ProviderRuntimeModel._retry_delay(host, err, 2, "k") == 2.0


def test_retry_curve_is_discriminative_without_jitter():
    """可判别性：关抖动后 attempt=3 必须是 4.0（指数），线性会得 3.0。

    审核指出原断言在 attempt 1/2 上线性与指数数值重合、无判别力；这条
    钉死"指数"本身，防止回退到线性而测试仍绿。
    """
    host = _DelayHost(backoff=1.0, cap=8.0, jitter=False)
    err = ModelProviderFailureError(ModelProviderFailureKind.UNAVAILABLE)
    assert ProviderRuntimeModel._retry_delay(host, err, 1, "k") == 1.0
    assert ProviderRuntimeModel._retry_delay(host, err, 2, "k") == 2.0
    assert ProviderRuntimeModel._retry_delay(host, err, 3, "k") == 4.0  # 线性会是 3.0
    assert ProviderRuntimeModel._retry_delay(host, err, 4, "k") == 8.0  # 触顶


def test_retry_after_rejects_non_ascii_digits():
    """P1 回归：'²'.isdigit() 为 True 但 int() 会抛 ValueError。"""
    assert _retry_after_seconds(_Response(429, {"Retry-After": "²"})) is None
    assert _retry_after_seconds(_Response(429, {"Retry-After": "½"})) is None


def test_quota_code_falls_back_to_type_when_code_is_null():
    """OpenAI 形态：{"type":"insufficient_quota","code":null} 必须仍判配额。"""
    import asyncio

    from Agent.runtime.model_provider import _provider_error_code

    class _Resp:
        def __init__(self, payload: bytes):
            self._payload = payload

        async def aiter_bytes(self):
            yield self._payload

    raw = b'{"error":{"message":"x","type":"insufficient_quota","code":null}}'
    assert asyncio.run(_provider_error_code(_Resp(raw))) == "insufficient_quota"
    # 超限错误体一律不解析（有界读取）
    big = b'{"error":{"code":"insufficient_quota"}}' + b" " * 5000
    assert asyncio.run(_provider_error_code(_Resp(big))) is None


def test_quota_codes_are_lowercase_allow_list():
    """allow-list 必须是小写规范化后的码；新增厂商要同时补测试。"""
    assert _QUOTA_ERROR_CODES == frozenset({
        "insufficient_quota", "quota_exceeded", "insufficient_balance",
        "arrearage", "1113",
    })
