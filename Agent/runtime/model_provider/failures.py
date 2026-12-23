# -*- coding: utf-8 -*-
"""provider 侧失败语义（封闭类别 → 统一 ErrorCode 映射）。

自 ``Agent/runtime/model_provider.py`` 失败语义段原样迁移；
状态码 → 类别的 ``_kind_for_status`` 一并置于本模块
（``_classify_failure`` 依赖它，且依赖方向要求 failures 不反向依赖 transport）。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from enum import Enum

from Agent.core.contracts import ErrorCode, HarnessError, HarnessRuntimeError

__all__ = [
    "ModelProviderFailureKind",
    "ModelProviderFailureError",
]


class ModelProviderFailureKind(str, Enum):
    """provider 侧失败的封闭类别（不依赖 provider 异常文本/状态码字符串）。"""

    UNAVAILABLE = "unavailable"                # 连接失败/5xx/429（可重试）
    TIMEOUT = "timeout"                        # 连接/读取超时（可重试）
    AUTH_FAILED = "auth_failed"                # 401/403（不可重试）
    QUOTA_EXHAUSTED = "quota_exhausted"        # 402/结构化配额码（不可重试）
    REQUEST_REJECTED = "request_rejected"      # 其他 4xx（不可重试）
    MALFORMED_RESPONSE = "malformed_response"  # 畸形 JSON/结构/流帧（不可重试）
    USAGE_INVALID = "usage_invalid"            # 非法 usage（不可重试）
    TOOL_CALL_INVALID = "tool_call_invalid"    # 非法工具调用（不可重试）
    CONTEXT_OVERFLOW = "context_overflow"      # 请求超出上下文窗口（内核压缩后重试一次）


_RETRYABLE_KINDS = frozenset({
    ModelProviderFailureKind.UNAVAILABLE,
    ModelProviderFailureKind.TIMEOUT,
    # 解析失败的工具调用可以有界重试，未通过解析的参数不会执行。
    ModelProviderFailureKind.TOOL_CALL_INVALID,
})

# 只有服务不可达或超时启用备用模型。
_FALLBACK_ELIGIBLE_KINDS = frozenset({
    ModelProviderFailureKind.UNAVAILABLE,
    ModelProviderFailureKind.TIMEOUT,
})

# 失败类别 → 统一 ErrorCode（对外只暴露两类模型供应方错误码）。
_KIND_ERROR_CODES: dict[ModelProviderFailureKind, ErrorCode] = {
    ModelProviderFailureKind.UNAVAILABLE: ErrorCode.MODEL_PROVIDER_UNAVAILABLE,
    ModelProviderFailureKind.TIMEOUT: ErrorCode.MODEL_PROVIDER_UNAVAILABLE,
    ModelProviderFailureKind.AUTH_FAILED: ErrorCode.MODEL_PROVIDER_REJECTED,
    ModelProviderFailureKind.QUOTA_EXHAUSTED: ErrorCode.MODEL_PROVIDER_REJECTED,
    ModelProviderFailureKind.REQUEST_REJECTED: ErrorCode.MODEL_PROVIDER_REJECTED,
    ModelProviderFailureKind.MALFORMED_RESPONSE: ErrorCode.MODEL_PROVIDER_REJECTED,
    ModelProviderFailureKind.USAGE_INVALID: ErrorCode.MODEL_PROVIDER_REJECTED,
    ModelProviderFailureKind.TOOL_CALL_INVALID: ErrorCode.MODEL_PROVIDER_REJECTED,
    ModelProviderFailureKind.CONTEXT_OVERFLOW: ErrorCode.MODEL_PROVIDER_REJECTED,
}

# 类别 → 固定安全文案（不含 URL/密钥/状态码原文/响应正文/prompt）。
_KIND_MESSAGES: dict[ModelProviderFailureKind, str] = {
    ModelProviderFailureKind.UNAVAILABLE: "模型服务暂时不可用，请稍后重试",
    ModelProviderFailureKind.TIMEOUT: "模型服务响应超时，请稍后重试",
    ModelProviderFailureKind.AUTH_FAILED: "模型服务认证失败，已停止本次调用",
    ModelProviderFailureKind.QUOTA_EXHAUSTED: "模型服务额度已用尽，请充值或更换账号后重试",
    ModelProviderFailureKind.REQUEST_REJECTED: "模型服务拒绝了本次请求",
    ModelProviderFailureKind.MALFORMED_RESPONSE: "模型服务返回了无法解析的响应",
    ModelProviderFailureKind.USAGE_INVALID: "模型服务返回了非法的用量统计",
    ModelProviderFailureKind.TOOL_CALL_INVALID: "模型服务返回了非法的工具调用",
    ModelProviderFailureKind.CONTEXT_OVERFLOW: "请求超出模型上下文窗口，已尝试压缩后重试",
}


#: 可进一步区分的失败原因文案（仅显式提供 reason 时使用；不改变 kind 映射）。
_REASON_MESSAGES: dict[str, str] = {
    "rate_limited": "模型服务请求繁忙，请稍后重试",
    "context_overflow_preflight": "请求超出模型上下文窗口",
}


class ModelProviderFailureError(HarnessRuntimeError):
    """provider 侧失败的统一异常（携带封闭类别 + 统一 ``HarnessError``）。

    ``message`` 恒为类别对应的固定安全文案；``retryable`` 由类别唯一决定。
    ``retries_exhausted`` 标记"可重试失败已耗尽重试次数"（终态仍是原类别，
    供调用方/可观测性区分，不产生第三种错误码）。``reason`` 在不改变
    ``kind``/``ErrorCode`` 映射的前提下区分同类子因（如 429 限流 vs 5xx
    服务不可用）；显式 reason 同时写入安全 ``details.reason``。
    """

    def __init__(
        self,
        kind: ModelProviderFailureKind,
        *,
        retries_exhausted: bool = False,
        retry_after_seconds: int | None = None,
        provider_error_code: str | None = None,
        reason: str | None = None,
    ) -> None:
        self.kind = kind
        self.retries_exhausted = retries_exhausted
        self.provider_error_code = provider_error_code
        # 供应方建议的等待秒数。只带数值：不含原始头/正文/URL，
        # 不构成新的泄漏面；None = 未提供或非法。
        self.retry_after_seconds = retry_after_seconds
        self.explicit_reason = reason
        self.reason = reason or kind.value
        message = (
            _REASON_MESSAGES.get(reason, _KIND_MESSAGES[kind])
            if reason is not None else _KIND_MESSAGES[kind]
        )
        if retries_exhausted:
            message += "（重试已耗尽）"
        super().__init__(
            HarnessError(
                code=_KIND_ERROR_CODES[kind],
                message=message,
                retryable=kind in _RETRYABLE_KINDS,
                details={"reason": reason} if reason is not None else None,
            )
        )


#: 配额耗尽的**结构化**错误码 allow-list。
#:
#: 只登记厂商文档里明确表示"余额/配额不足"的码；状态码 402 本身已能判配额，
#: 此处覆盖"以 400/429 返回但 code 表明配额"的厂商。**未登记的一律按状态码
#: 归类**（fail-safe：不会把普通参数错误误判成配额）。新增厂商必须同时补
#: ``test_provider_retry_after.py`` 的映射用例。
_QUOTA_ERROR_CODES = frozenset({
    "insufficient_quota",   # OpenAI 系
    "quota_exceeded",       # 通用
    "insufficient_balance", # 通用
    "arrearage",            # DashScope（欠费）
    "1113",                 # Zhipu（账户余额不足）
})

#: 错误码读取的大小上限：只读足以容纳 ``{"error":{"code":...}}`` 的前缀，
#: 不把响应正文（可能含 prompt 回显）读进内存或日志。
_ERROR_CODE_BODY_LIMIT = 4096


async def _provider_error_code(response) -> str | None:
    """有界读取 4xx 响应里的结构化 ``error.code``（只返回码，不保留正文）。"""
    # 增量读取并在超限时**停止**（不是先全读再判断）：错误体可能包含
    # prompt 回显，既不该整包进内存，也不该进日志。
    chunks: list[bytes] = []
    total = 0
    try:
        async for chunk in response.aiter_bytes():
            total += len(chunk)
            if total > _ERROR_CODE_BODY_LIMIT:
                return None
            chunks.append(chunk)
    except Exception:  # noqa: BLE001 — 读取失败等同无码
        return None
    raw = b"".join(chunks)
    if not isinstance(raw, (bytes, bytearray)):
        return None
    try:
        data = json.loads(raw.decode("utf-8", errors="strict"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, Mapping):
        return None
    error = data.get("error")
    if not isinstance(error, Mapping):
        return None
    code = error.get("code")
    if code is None:
        # 某些厂商把语义放在 type（如 OpenAI ``{"type":"insufficient_quota",
        # "code":null}``）；仅在 code 缺失/null 时回退，不合并两个字段。
        code = error.get("type")
    if isinstance(code, bool) or not isinstance(code, (str, int)):
        return None
    text = str(code).strip().lower()
    return text or None


#: 上下文超窗专用码 allow-list（每 provider 只登记其文档的专用码；
#: 通用码如 invalid_parameter 一律不入表——防止把普通请求错误误判为超出上下文窗口。
_CONTEXT_OVERFLOW_CODES = frozenset({
    "context_length_exceeded",   # openai
    "context_length_exceeded_error",  # openai 兼容（部分网关）
})

def _classify_failure(status_code: int, provider_code: str | None) -> ModelProviderFailureKind:
    """状态码 + 结构化码 → 封闭类别（配额 allow-list 优先于状态码）。"""
    if provider_code is not None and provider_code in _QUOTA_ERROR_CODES:
        return ModelProviderFailureKind.QUOTA_EXHAUSTED
    if (provider_code is not None and provider_code in _CONTEXT_OVERFLOW_CODES
            and status_code == 400):
        return ModelProviderFailureKind.CONTEXT_OVERFLOW
    return _kind_for_status(status_code)


#: 以 429/400 等状态返回但结构化码明确表示限流的码（保持 kind=UNAVAILABLE，
#: 仅细化 reason/文案；不改变配额/认证分类）。
_RATE_LIMIT_PROVIDER_CODES = frozenset({
    "rate_limit_exceeded",
    "rate_limit_error",
    "too_many_requests",
    "requests_rate_limit_exceeded",
})


def _failure_reason(
    kind: ModelProviderFailureKind,
    *,
    status_code: int | None = None,
    provider_code: str | None = None,
) -> str | None:
    """同类失败的子因区分：目前只把限流从一般不可用中拆出。"""
    if kind is not ModelProviderFailureKind.UNAVAILABLE:
        return None
    if status_code == 429 or (
        provider_code is not None
        and provider_code.strip().lower() in _RATE_LIMIT_PROVIDER_CODES
    ):
        return "rate_limited"
    return None


_HTTP_FAILURE_KIND_BY_STATUS = {
    401: ModelProviderFailureKind.AUTH_FAILED,
    402: ModelProviderFailureKind.QUOTA_EXHAUSTED,  # Payment Required = 配额耗尽
    403: ModelProviderFailureKind.AUTH_FAILED,
    429: ModelProviderFailureKind.UNAVAILABLE,
}


def _kind_for_status(status_code: int) -> ModelProviderFailureKind:
    if status_code in _HTTP_FAILURE_KIND_BY_STATUS:
        return _HTTP_FAILURE_KIND_BY_STATUS[status_code]
    if 500 <= status_code <= 599:
        return ModelProviderFailureKind.UNAVAILABLE
    return ModelProviderFailureKind.REQUEST_REJECTED
