# -*- coding: utf-8 -*-
"""封装供应方配置、模型请求以及 OpenAI 兼容协议。

Transport 处理 HTTP 和流帧，provider 把供应方响应转换为受控的结果。
ProviderRuntimeModel 根据上下文、已配对的工具历史和允许的工具构造请求，
管理请求级限流、重试、降级及用量回执。执行内核负责 Run 的总预算和业务终态。

模型请求使用独立的服务凭据。供应方错误转换为分类和安全文案，公开事件由
Harness 投影，模型响应无法分配事件 ID 或写入规划状态。
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import json
import math
import hashlib
import logging
import time
from Agent.core.llm_defaults import PROVIDER_DEFAULTS
import os
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import (
    Any,
    AsyncIterator,
    Callable,
    Mapping,
    Protocol,
    runtime_checkable,
)
from urllib.parse import urlsplit

import httpx

from Agent.core.contracts import (
    ContextOutput,
    ErrorCode,
    HarnessError,
    RuntimeLimitsConfig,
    ToolCatalog,
    ToolDescriptor,
)
from Agent.core.contracts.limits import (
    RuntimeLimitsError,
    validate_context_window,
)
from Agent.core.contracts.immutable import freeze_immutable_value, unfreeze_json
from Agent.runtime.errors import HarnessRuntimeError, wall_clock_deadline_error
from Agent.runtime.loop.model_history import decode_history_messages
from Agent.runtime.token_estimation import estimate_wire_tokens  # 单一实现，本模块再导出
from Agent.runtime.model import (
    ModelRequest,
    ModelResponse,
    ToolCallRequest,
)
from Agent.runtime.model_capabilities import CONTENT_STEP_CAP_TOKENS, ModelCapabilities
from Agent.runtime.tools import ToolResult
from Agent.runtime.model_accounting import AttemptAccounting

__all__ = [
    # 配置
    "CANONICAL_LLM_ENV_KEYS",
    "SUPPORTED_LLM_PROVIDER_KIND",
    "CanonicalLlmConfig",
    "CanonicalLlmConfigError",
    "load_canonical_llm_config",
    "build_canonical_production_model",
    # ask_user 工具名（描述符与 transport 拦截共用）
    "ASK_USER_TOOL_NAME",
    # 数据模型
    "ModelCallMessage",
    "ModelToolSpec",
    "ModelCallRequest",
    "ModelToolCall",
    "ModelTokenUsage",
    "ModelInteractionRequest",
    "ModelCallResult",
    # 流式协议
    "ModelStreamTextDelta",
    "ModelStreamThinkingDelta",
    "ModelStreamToolCall",
    "ModelStreamDone",
    "accumulate_stream_events",
    # 失败语义
    "ModelProviderFailureKind",
    "ModelProviderFailureError",
    # 协议与实现
    "ModelProvider",
    "ModelTransport",
    "ModelProviderCapabilities",
    "OpenAICompatibleTransport",
    "ResponsesTransport",
    "OpenAICompatibleProvider",
    "ProviderRuntimeModel",
]


# ── 配置（fail-closed；全缺 = 能力缺席） ────────────────────────────────

#: canonical 模型配置的环境变量键 → 字段名（配置归属的唯一事实表）。
CANONICAL_LLM_ENV_KEYS: dict[str, str] = {
    "LLM_PROVIDER": "provider",
    "LLM_API_KEY": "api_key",
    "LLM_BASE_URL": "base_url",
    "LLM_MODEL": "model",
}

#: 支持的 provider 形态（OpenAI-compatible HTTP；Responses 由 base_url 后缀选择）。
SUPPORTED_LLM_PROVIDER_KIND = "openai_compatible"

#: 流式开关键（可选键，不进模型主键事实表——缺省开启，非法值
#: fail-closed 拒绝）。
_STREAMING_ENV_KEY = "LLM_STREAMING"

#: 思考模式键（可选三态键：缺省**不传任何思考参数**——对任何通道
#: 零副作用；"1" 按官方 DeepSeek 形态传 ``thinking: {"type": "enabled"}``；
#: "0" 发送 ``thinking: {"type": "disabled"}``；留空沿用通道默认。
#: 显式配置仅用于支持该参数的通道，不能假设所有兼容服务都会接受或忽略。
_ENABLE_THINKING_ENV_KEY = "LLM_ENABLE_THINKING"


def _parse_enable_thinking(
    source: Mapping[str, str],
) -> bool | None:
    """三态解析 ``LLM_ENABLE_THINKING``（缺省 None=不传参数）。

    仅接受 "0"/"1"（其余值 fail-closed）；"1" 映射 True、"0" 映射 False、
    缺省 None——None 不传参数，False 显式关闭；不推断供应方默认值。
    """
    raw = (source.get(_ENABLE_THINKING_ENV_KEY) or "").strip()
    if not raw:
        return None
    if raw == "1":
        return True
    if raw == "0":
        return False
    raise CanonicalLlmConfigError(
        "LLM_ENABLE_THINKING 非法（仅接受 0/1 或留空）"
    )


#: 推理努力档位键（可选；缺省**不传参数**——对任何通道零副作用）。
#: 部分兼容网关只接受 reasoning_effort，避免混用不同供应方的思考参数。
_REASONING_EFFORT_ENV_KEY = "LLM_REASONING_EFFORT"
_REASONING_EFFORT_VALUES = frozenset({"low", "medium", "high", "max"})

#: 隐藏推理输出预留（模型能力配置，不是业务内容预算）。
#: 推理型模型的 max_tokens/completion_tokens 同时包含隐藏推理与可见正文；
#: 业务调用方只声明可见内容预算，由这里按模型能力叠加推理预留。
#: 缺省按 effort 档位给有界预留；显式 LLM_REASONING_RESERVE_TOKENS 可覆盖
#: （0=不预留，仅当确认模型不产生隐藏推理时使用）。
_REASONING_RESERVE_ENV_KEY = "LLM_REASONING_RESERVE_TOKENS"
_REASONING_RESERVE_BY_EFFORT = {
    "low": 2048,
    "medium": 4096,
    "high": 8192,
    "max": 16384,
}
_DEFAULT_THINKING_RESERVE_TOKENS = 4096


def _parse_reasoning_effort(source: Mapping[str, str]) -> str | None:
    """解析 ``LLM_REASONING_EFFORT``（缺省 None=不传参数）。

    仅接受 low/medium/high/max（其余值 fail-closed）；None 不发字段，
    行为交给供应方默认——不推断、不猜测兼容性。
    """
    raw = (source.get(_REASONING_EFFORT_ENV_KEY) or "").strip().lower()
    if not raw:
        return None
    if raw in _REASONING_EFFORT_VALUES:
        return raw
    raise CanonicalLlmConfigError(
        "LLM_REASONING_EFFORT 非法（仅接受 low/medium/high/max 或留空）"
    )


def _parse_reasoning_reserve(
    source: Mapping[str, str],
    *,
    enable_thinking: bool | None,
    reasoning_effort: str | None,
) -> int:
    """解析隐藏推理输出预留（模型能力配置，非负整数）。

    显式 ``LLM_REASONING_RESERVE_TOKENS`` 优先；缺省按思考开关/努力档位
    推导（显式关闭 thinking 时为 0，未启用任何推理配置时为 0，保持普通
    模型行为不变）。
    """
    raw = source.get(_REASONING_RESERVE_ENV_KEY)
    if raw is not None and str(raw).strip() != "":
        text = str(raw).strip()
        try:
            value = int(text)
        except ValueError as exc:
            raise CanonicalLlmConfigError(
                "LLM_REASONING_RESERVE_TOKENS 必须是非负整数"
            ) from exc
        if value < 0:
            raise CanonicalLlmConfigError(
                "LLM_REASONING_RESERVE_TOKENS 不得为负数"
            )
        return value
    if enable_thinking is False:
        return 0
    if reasoning_effort is not None:
        return _REASONING_RESERVE_BY_EFFORT[reasoning_effort]
    if enable_thinking is True:
        return _DEFAULT_THINKING_RESERVE_TOKENS
    return 0


# ── fallback 独立能力（可选；缺省继承主模型，异构 fallback 用）──────────
# 主模型能力三键（max_tokens/context_window/推理）对同构 fallback 够用；异构
# fallback（窗口更小、输出上限不同、非推理模型）必须能独立声明，否则会因沿用
# 主模型窗口/输出/推理预留而在预检或截断处失败。四键全部可选，留空 = 继承主值。
_FALLBACK_MAX_TOKENS_ENV_KEY = "LLM_FALLBACK_MAX_TOKENS"
_FALLBACK_CONTEXT_WINDOW_ENV_KEY = "LLM_FALLBACK_CONTEXT_WINDOW_TOKENS"
_FALLBACK_REASONING_EFFORT_ENV_KEY = "LLM_FALLBACK_REASONING_EFFORT"
_FALLBACK_REASONING_RESERVE_ENV_KEY = "LLM_FALLBACK_REASONING_RESERVE_TOKENS"


def _parse_fallback_int(source: Mapping[str, str], key: str) -> int | None:
    """fallback 专用非负整数 env；留空/缺省返回 None（继承主模型值）。"""
    raw = source.get(key)
    if raw is None or str(raw).strip() == "":
        return None
    try:
        value = int(str(raw).strip())
    except ValueError as exc:
        raise CanonicalLlmConfigError(f"{key} 必须是非负整数") from exc
    if value < 0:
        raise CanonicalLlmConfigError(f"{key} 不得为负数")
    return value


def _parse_fallback_reasoning_effort(source: Mapping[str, str]) -> str | None:
    """fallback 推理努力档；留空=继承主模型，非法值 fail-closed。"""
    raw = (source.get(_FALLBACK_REASONING_EFFORT_ENV_KEY) or "").strip().lower()
    if not raw:
        return None
    if raw in _REASONING_EFFORT_VALUES:
        return raw
    raise CanonicalLlmConfigError(
        "LLM_FALLBACK_REASONING_EFFORT 非法（仅接受 low/medium/high/max 或留空）"
    )


# 模型名上限（防御超长输入；字符集以外的合法性由 provider 服务自行判定）。
_MODEL_NAME_MAX_CHARS = 128


class CanonicalLlmConfigError(ValueError):
    """canonical 模型 provider 配置缺失/非法（fail-closed，绝不静默回退）。"""


@dataclass(frozen=True)
class CanonicalLlmConfig:
    """canonical 模型 provider 显式配置（统一 LLM_*；运行参数有明确默认值）。"""

    provider: str
    base_url: str
    api_key: str
    model: str
    timeout_seconds: int
    max_retries: int
    retry_backoff_seconds: float
    # 退避曲线调优（可选带界默认——只影响节奏，不是安全上限）
    retry_max_delay_seconds: float = 8.0
    retry_jitter: bool = True
    # 模型级令牌桶限流（默认关；单进程语义，与 InMemoryRateLimiter 对齐）
    rate_limit_enabled: bool = False
    rate_limit_rps: float = 1.0
    rate_limit_burst: int = 1
    # 流式开关：可选键 ``LLM_STREAMING``，
    # 仅接受 "0"/"1"；缺省 "1"（流式增量是目标形态）。不属于模型主键——
    # 模型主键全缺时本键不独立触发 provider 构造。
    streaming: bool = True
    temperature: float = 0.7
    # 0=不设 provider 侧上限，单步上限由内核按剩余段预算派生
    # （derived_output_limit）；显式配置 LLM_MAX_TOKENS 时为硬上限。
    max_tokens: int = 0
    context_window_tokens: int | None = None
    # None=不传参数；True/False=显式 thinking.enabled/disabled。
    # 与公开思考投影 AGENT_STREAM_THINKING 独立。
    enable_thinking: bool | None = None
    # None=不传参数；low/medium/high/max=显式推理努力档。仅注入 chat
    # completions wire（Responses wire 的 reasoning 字段形状不同且未验证）。
    reasoning_effort: str | None = None
    # 隐藏推理输出预留（模型能力配置；见 _parse_reasoning_reserve）。
    reasoning_reserve_tokens: int = 0
    # 错误韧性：次模型（同 provider 同 base_url/key 换 model，跨厂商
    # 明确不做）与熔断参数。fallback None=不启用降级。
    fallback_model: str | None = None
    breaker_threshold: int = 5
    breaker_recovery_seconds: float = 60.0
    # fallback 独立能力（load 时已完成继承解析；构造 CanonicalLlmConfig 时留空可继承主值）。
    # 与异构 fallback 的窗口/输出/推理口径分离，避免沿用主模型能力而误判/截断。
    fallback_max_tokens: int | None = None
    fallback_context_window_tokens: int | None = None
    fallback_reasoning_effort: str | None = None
    fallback_reasoning_reserve_tokens: int | None = None
    # 静态提示 + reminder 分轨开关（默认开；关=单 system 消息旧形态）。
    static_prompt_reminder: bool = True


def _is_blank(value: Any) -> bool:
    return not isinstance(value, str) or not value.strip()


def load_canonical_llm_config(
    env: Mapping[str, str] | None = None,
) -> CanonicalLlmConfig | None:
    """fail-closed 解析 ``LLM_*`` 配置。

    - LLM 主配置全缺 → ``None``（canonical 模型能力缺席，组合根以此判定，不构造
      任何 provider/transport/client）；
    - 主配置出现 → provider/key/model 必须齐备，地址可用共享厂商默认；出现但空白、缺键、非法值均抛
      :class:`CanonicalLlmConfigError`（错误信息只含 env 键名与原因类别，
      不回显值，避免把密钥/URL 写进错误消息）；
    - 不读取旧独立模型前缀、Django ``DB_*``、``AGENT_DB_*``、
      ``AGENT_KB_*``——它们不出现在本函数的任何读取路径。
    """
    source = os.environ if env is None else env
    present = [
        key for key in CANONICAL_LLM_ENV_KEYS
        if source.get(key) is not None
    ]
    if not present:
        return None
    missing = [
        key for key in CANONICAL_LLM_ENV_KEYS
        if key not in present and key != "LLM_BASE_URL"
    ]
    if missing:
        raise CanonicalLlmConfigError(
            "canonical 模型 provider 配置不完整，缺少: " + ",".join(missing)
        )
    blank = [
        key for key in CANONICAL_LLM_ENV_KEYS
        if key != "LLM_BASE_URL" and _is_blank(source.get(key))
    ]
    if blank:
        raise CanonicalLlmConfigError(
            "canonical 模型 provider 配置存在空白值: " + ",".join(blank)
        )
    provider = source["LLM_PROVIDER"].strip().lower()
    if provider not in {*PROVIDER_DEFAULTS, SUPPORTED_LLM_PROVIDER_KIND}:
        raise CanonicalLlmConfigError(
            "LLM_PROVIDER 仅支持 "
            "已登记的 OpenAI-compatible 厂商或 custom/openai_compatible"
        )
    raw_base_url = source.get("LLM_BASE_URL", "")
    if raw_base_url is None:
        raw_base_url = ""
    if not isinstance(raw_base_url, str):
        raise CanonicalLlmConfigError("LLM_BASE_URL 非法")
    base_url = (raw_base_url.strip()
                or PROVIDER_DEFAULTS.get(provider, {}).get("base_url", ""))
    parts = urlsplit(base_url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise CanonicalLlmConfigError(
            "LLM_BASE_URL 必须是含主机名的 http(s) URL"
        )
    model = source["LLM_MODEL"].strip()
    if not model or len(model) > _MODEL_NAME_MAX_CHARS or any(
        ord(ch) < 0x20 or ord(ch) == 0x7F for ch in model
    ):
        raise CanonicalLlmConfigError("LLM_MODEL 非法")
    try:
        timeout_seconds = int(source.get("LLM_TIMEOUT_SECONDS", "120"))
    except (ValueError, TypeError) as exc:
        raise CanonicalLlmConfigError(
            "LLM_TIMEOUT_SECONDS 必须是正整数字符串"
        ) from exc
    if timeout_seconds <= 0:
        raise CanonicalLlmConfigError(
            "LLM_TIMEOUT_SECONDS 必须为正整数"
        )
    try:
        max_retries = int(source.get("LLM_MAX_RETRIES", "2"))
    except (ValueError, TypeError) as exc:
        raise CanonicalLlmConfigError(
            "LLM_MAX_RETRIES 必须是非负整数字符串"
        ) from exc
    if max_retries < 0:
        raise CanonicalLlmConfigError(
            "LLM_MAX_RETRIES 不得为负数"
        )
    try:
        backoff = float(source.get("LLM_RETRY_BACKOFF_SECONDS", "1.0"))
    except (ValueError, TypeError) as exc:
        raise CanonicalLlmConfigError(
            "LLM_RETRY_BACKOFF_SECONDS 必须是正数字符串"
        ) from exc
    if not math.isfinite(backoff) or backoff <= 0:
        raise CanonicalLlmConfigError(
            "LLM_RETRY_BACKOFF_SECONDS 必须为正数"
        )
    try:
        retry_max_delay = float(source.get("LLM_RETRY_MAX_DELAY_SECONDS", "8"))
    except (ValueError, TypeError) as exc:
        raise CanonicalLlmConfigError(
            "LLM_RETRY_MAX_DELAY_SECONDS 必须是正数字符串"
        ) from exc
    if not math.isfinite(retry_max_delay) or retry_max_delay <= 0:
        raise CanonicalLlmConfigError("LLM_RETRY_MAX_DELAY_SECONDS 必须为正数")
    retry_jitter_raw = str(source.get("LLM_RETRY_JITTER", "1")).strip()
    if retry_jitter_raw not in {"0", "1"}:
        raise CanonicalLlmConfigError("LLM_RETRY_JITTER 只能是 0 或 1")
    rate_enabled_raw = str(source.get("AGENT_MODEL_RATE_LIMIT_ENABLED", "0")).strip()
    if rate_enabled_raw not in {"0", "1"}:
        raise CanonicalLlmConfigError("AGENT_MODEL_RATE_LIMIT_ENABLED 只能是 0 或 1")
    try:
        rate_rps = float(source.get("AGENT_MODEL_RATE_LIMIT_RPS", "1"))
        rate_burst = int(source.get("AGENT_MODEL_RATE_LIMIT_BURST", "1"))
    except (ValueError, TypeError) as exc:
        raise CanonicalLlmConfigError(
            "AGENT_MODEL_RATE_LIMIT_RPS/BURST 必须是数字"
        ) from exc
    if not math.isfinite(rate_rps) or rate_rps <= 0 or rate_burst < 1:
        raise CanonicalLlmConfigError(
            "AGENT_MODEL_RATE_LIMIT_RPS 必须为正数、BURST 必须 ≥1")
    try:
        temperature = float(source.get("LLM_TEMPERATURE", "0.7"))
        max_tokens = int(source.get("LLM_MAX_TOKENS", "0"))
        window_raw = source.get("LLM_CONTEXT_WINDOW_TOKENS")
        context_window = int(window_raw) if window_raw is not None else None
    except (ValueError, TypeError):
        raise CanonicalLlmConfigError("LLM_TEMPERATURE/LLM_MAX_TOKENS 非法") from None
    if not math.isfinite(temperature) or not 0 <= temperature <= 2 or max_tokens < 0:
        raise CanonicalLlmConfigError("LLM_TEMPERATURE/LLM_MAX_TOKENS 非法")
    if context_window is not None and context_window <= max_tokens:
        raise CanonicalLlmConfigError("LLM_CONTEXT_WINDOW_TOKENS 必须大于输出上限")
    streaming_raw = source.get(_STREAMING_ENV_KEY)
    streaming = True
    if streaming_raw is not None:
        value = streaming_raw.strip()
        if value not in ("0", "1"):
            raise CanonicalLlmConfigError(
                f"{_STREAMING_ENV_KEY} 仅接受 \"0\" 或 \"1\""
            )
        streaming = value == "1"
    # LLM_FALLBACK_MODEL（空=不启用）与熔断参数（fail-closed）。
    fallback_raw = str(source.get("LLM_FALLBACK_MODEL", "") or "").strip()
    fallback_model = fallback_raw or None
    if fallback_model == model:
        raise CanonicalLlmConfigError("LLM_FALLBACK_MODEL 不得与 LLM_MODEL 相同")
    try:
        breaker_threshold = int(source.get("AGENT_LLM_BREAKER_THRESHOLD", "5"))
        breaker_recovery = float(
            source.get("AGENT_LLM_BREAKER_RECOVERY_SECONDS", "60"))
    except (ValueError, TypeError) as exc:
        raise CanonicalLlmConfigError(
            "AGENT_LLM_BREAKER_THRESHOLD/RECOVERY_SECONDS 必须是数字"
        ) from exc
    if breaker_threshold < 1 or breaker_recovery <= 0:
        raise CanonicalLlmConfigError(
            "AGENT_LLM_BREAKER_THRESHOLD 须 ≥1、RECOVERY_SECONDS 须 >0")
    reminder_raw = str(source.get("AGENT_STATIC_PROMPT_REMINDER", "1")).strip()
    if reminder_raw not in {"0", "1"}:
        raise CanonicalLlmConfigError("AGENT_STATIC_PROMPT_REMINDER 只能是 0 或 1")
    enable_thinking = _parse_enable_thinking(source)
    reasoning_effort = _parse_reasoning_effort(source)
    if enable_thinking is False:
        # 显式关闭思考优先于残留的 effort 配置：避免同时下发
        # thinking=disabled 与 reasoning_effort，造成“有隐藏推理但预留为 0”。
        reasoning_effort = None
    reasoning_reserve_tokens = _parse_reasoning_reserve(
        source,
        enable_thinking=enable_thinking,
        reasoning_effort=reasoning_effort,
    )
    if (max_tokens > 0 and reasoning_reserve_tokens > 0
            and max_tokens <= reasoning_reserve_tokens):
        raise CanonicalLlmConfigError(
            "LLM_MAX_TOKENS 必须大于推理预留，否则没有正文输出空间"
        )
    if context_window is not None and reasoning_reserve_tokens > context_window:
        raise CanonicalLlmConfigError(
            "LLM_REASONING_RESERVE_TOKENS 不得大于上下文窗口"
        )
    # fallback 独立能力：缺省继承主模型（向后兼容），显式值按主模型同口径
    # fail-closed 校验（非负整数 / effort 档位 / reserve < window 等）。
    fb_max_raw = _parse_fallback_int(source, _FALLBACK_MAX_TOKENS_ENV_KEY)
    fb_window_raw = _parse_fallback_int(source, _FALLBACK_CONTEXT_WINDOW_ENV_KEY)
    fb_effort_raw = _parse_fallback_reasoning_effort(source)
    fb_reserve_raw = _parse_fallback_int(source, _FALLBACK_REASONING_RESERVE_ENV_KEY)
    if fb_effort_raw is not None and enable_thinking is False:
        # 与主模型同口径：显式关闭 thinking 时既不下发 effort 也不推导预留。
        fb_effort: str | None = None
        fb_effort_reserve = 0
    else:
        fb_effort = fb_effort_raw
        fb_effort_reserve = (
            _REASONING_RESERVE_BY_EFFORT[fb_effort_raw]
            if fb_effort_raw is not None else 0)
    eff_max = max_tokens if fb_max_raw is None else fb_max_raw
    eff_window = context_window if fb_window_raw is None else fb_window_raw
    eff_reserve = reasoning_reserve_tokens
    if fb_reserve_raw is not None:
        eff_reserve = fb_reserve_raw
    elif fb_effort_raw is not None:
        eff_reserve = fb_effort_reserve
    eff_effort = reasoning_effort if fb_effort_raw is None else fb_effort
    if eff_window is not None and eff_window <= eff_max:
        raise CanonicalLlmConfigError(
            "LLM_FALLBACK_CONTEXT_WINDOW_TOKENS 必须大于输出上限")
    if eff_max > 0 and eff_reserve > 0 and eff_max <= eff_reserve:
        raise CanonicalLlmConfigError(
            "LLM_FALLBACK_MAX_TOKENS 必须大于推理预留，否则没有正文输出空间")
    if eff_window is not None and eff_reserve > eff_window:
        raise CanonicalLlmConfigError(
            "LLM_FALLBACK_REASONING_RESERVE_TOKENS 不得大于上下文窗口")
    if fallback_model and eff_window is not None:
        # 与组合根对主模型的运行限制校验同口径：fallback 也有独立的
        # 窗口/输出上限/推理预留，必须为真实输入保留最低可用空间，不能
        # 出现"配置合法但每次降级都必然超窗"的伪可用 fallback。
        fb_reserved = (
            min(eff_max, CONTENT_STEP_CAP_TOKENS + eff_reserve)
            if eff_max > 0 else CONTENT_STEP_CAP_TOKENS + eff_reserve)
        try:
            validate_context_window(
                eff_window, fb_reserved,
                label="LLM_FALLBACK_CONTEXT_WINDOW_TOKENS")
        except RuntimeLimitsError as exc:
            raise CanonicalLlmConfigError(str(exc)) from None
    return CanonicalLlmConfig(
        provider=provider,
        base_url=base_url,
        api_key=source["LLM_API_KEY"].strip(),
        model=model,
        timeout_seconds=timeout_seconds,
        max_retries=max_retries,
        retry_backoff_seconds=backoff,
        retry_max_delay_seconds=retry_max_delay,
        retry_jitter=retry_jitter_raw == "1",
        rate_limit_enabled=rate_enabled_raw == "1",
        rate_limit_rps=rate_rps,
        rate_limit_burst=rate_burst,
        streaming=streaming,
        temperature=temperature,
        max_tokens=max_tokens,
        context_window_tokens=context_window,
        enable_thinking=enable_thinking,
        reasoning_effort=reasoning_effort,
        reasoning_reserve_tokens=reasoning_reserve_tokens,
        fallback_model=fallback_model,
        breaker_threshold=breaker_threshold,
        breaker_recovery_seconds=breaker_recovery,
        fallback_max_tokens=eff_max,
        fallback_context_window_tokens=eff_window,
        fallback_reasoning_effort=eff_effort,
        fallback_reasoning_reserve_tokens=eff_reserve,
        static_prompt_reminder=reminder_raw == "1",
    )


# ── 失败语义（封闭类别 → 统一 ErrorCode 映射） ──────────────────────────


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


# ── 数据模型（递归不可变、JSON 安全） ───────────────────────────────────


@dataclass(frozen=True)
class ModelCallMessage:
    """进入 provider 的一条消息（role 词表：system/user/assistant/tool）。

    ``role="tool"`` 时 ``tool_call_id`` 必填（工具结果按
    ``tool_call_id`` 关联回填）；``content`` 是已渲染的安全文本；
    ``role="assistant"`` 时 ``tool_calls`` 携带完整、不可变的
    :class:`ModelToolCall` 序列。适配层只接受与 tool result 同轮、按
    ``tool_call_id`` 精确匹配的调用信封；不得以占位 arguments 伪造历史。
    """

    role: str
    content: str
    tool_call_id: str | None = None
    tool_name: str | None = None
    tool_calls: tuple[ModelToolCall, ...] = ()
    reasoning_content: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ModelToolSpec:
    """暴露给模型的工具契约（来自 :class:`ToolDescriptor`，无新增字段）。"""

    name: str
    description: str
    input_schema: Mapping[str, Any]

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "input_schema", freeze_immutable_value(self.input_schema)
        )


@dataclass(frozen=True)
class ModelCallRequest:
    """一次模型调用的 canonical 请求（provider 前已完成全部授权校验）。

    ``run_id``/``thread_id`` 是最小 correlation 标识（canonical ID 形态，
    由 Harness 生成）；除此之外不携带任何 actor/HTTP/会话信息。
    """

    messages: tuple[ModelCallMessage, ...]
    tools: tuple[ModelToolSpec, ...]
    run_id: str
    thread_id: str
    max_output_tokens: int | None = None


@dataclass(frozen=True)
class ModelToolCall:
    """provider 返回的一次类型化工具调用（进入既有 ToolExecutor）。"""

    tool_call_id: str
    name: str
    arguments: Mapping[str, Any]

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "arguments", freeze_immutable_value(self.arguments)
        )


@dataclass(frozen=True)
class ModelTokenUsage:
    """provider 用量聚合（非负整数；缺失时整个对象为 ``None``）。

    缓存用量只读取供应方明确报告的值。None 表示未报告，与零命中区分。"""

    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cached_tokens: int | None = None
    #: 输出中的推理 token（provider 上报时记录；completion_tokens 的子集）。
    reasoning_tokens: int | None = None


@dataclass(frozen=True)
class ModelInteractionRequest:
    """provider 层的结构化 interaction 请求。

    由 transport 层拦截模型的 ``ask_user`` 工具调用产出
    （模型请求交互的唯一入口）；``multi_select``/``allow_free_text``
    为前端呈现元数据（多选编码约定：答案以「、」拼接，见提示词护栏）。"""

    prompt: str
    options: tuple[str, ...] = ()
    multi_select: bool = False
    allow_free_text: bool = True
    # 本问题对应的规划字段名（模型自报，可选）。本层只做字符串
    # 透传、不做词表校验——字段合法性、答案到受控值的映射由 api_v1/domain
    # 在写入草稿时收口（runtime 不依赖 domain）。
    field: str = ""
    # 多问题批量：questions[]（空 = 单题旧形态）。每项为
    # {id, prompt, options, multi_select, allow_free_text, field}。
    questions: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class ModelCallResult:
    """一次模型调用的结构化结果（校验后进入 RuntimeModel 适配层）。"""

    content: str = ""
    tool_calls: tuple[ModelToolCall, ...] = ()
    usage: ModelTokenUsage | None = None
    finish_reason: str | None = None
    interaction: ModelInteractionRequest | None = None
    reasoning_content: str | None = field(default=None, repr=False)


# ── 流式协议（canonical 侧规范化事件） ──────────────────────────────────


@dataclass(frozen=True)
class ModelStreamTextDelta:
    """一段增量文本（provider 产出；canonical event_id 与其无关）。"""

    text: str


@dataclass(frozen=True)
class ModelStreamThinkingDelta:
    """一段思考通道增量（provider 思考字段的原生流式输出）。

    来源是 provider 思考通道（如千问/方舟 ``reasoning_content``、DeepSeek
    官方 ``thinking`` 输出）——过程/回答的分离由 provider 原生承载，服务端
    不做归属推断。聚合语义与 TextDelta 同型（拼接 == 聚合 == 持久化思考
    正文），**不计入** :class:`ModelCallResult` 的 ``content``（回答正文只含
    content 通道）。
    """

    text: str


@dataclass(frozen=True)
class ModelStreamToolCall:
    """一次完整工具调用（在流结束、参数聚合完成后发出）。"""

    tool_call_id: str
    name: str
    arguments: Mapping[str, Any]

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "arguments", freeze_immutable_value(self.arguments)
        )


@dataclass(frozen=True)
class ModelStreamDone:
    """流终止事件：usage/finish_reason 随最后一个事件给出。"""

    usage: ModelTokenUsage | None = None
    finish_reason: str | None = None


def validate_model_call_result(result: ModelCallResult) -> None:
    """校验 provider 结果结构（非法即抛对应类别的失败，不做静默修复）。

    - ``content`` 必须是 ``str``；
    - 每个工具调用必须带非空 ``tool_call_id``/``name``、dict 型且 JSON 可
      序列化的 ``arguments``、Run 内唯一 id（重复 id 无法关联）；
    - usage（若给出）必须全部是非负 int；
    - 未知额外字段在规范化层已被丢弃（数据类无 extra 字段），此处防御
      字段类型本身。
    """
    if not isinstance(result, ModelCallResult):
        raise ModelProviderFailureError(
            ModelProviderFailureKind.MALFORMED_RESPONSE
        )
    if not isinstance(result.content, str):
        raise ModelProviderFailureError(
            ModelProviderFailureKind.MALFORMED_RESPONSE
        )
    seen_ids: set[str] = set()
    for call in result.tool_calls:
        if not isinstance(call, ModelToolCall):
            raise ModelProviderFailureError(
                ModelProviderFailureKind.TOOL_CALL_INVALID
            )
        if not call.tool_call_id or not isinstance(call.tool_call_id, str):
            raise ModelProviderFailureError(
                ModelProviderFailureKind.TOOL_CALL_INVALID
            )
        if not call.name or not isinstance(call.name, str):
            raise ModelProviderFailureError(
                ModelProviderFailureKind.TOOL_CALL_INVALID
            )
        if not isinstance(call.arguments, Mapping):
            raise ModelProviderFailureError(
                ModelProviderFailureKind.TOOL_CALL_INVALID
            )
        try:
            # ``ModelToolCall`` 构造期已把 arguments 冻结（顶层
            # mappingproxy），可序列化校验须与请求侧 ``build_chat_payload``
            # 同一处理：直接 ``unfreeze_json`` 把冻结值递归转回 JSON 兼容
            # 表示。不可先 ``dict()`` 浅转换——顶层变普通 dict 后
            # ``unfreeze_json`` 不再递归，嵌套冻结值会把合法参数误判为
            # 非法工具调用。
            json.dumps(
                unfreeze_json(call.arguments), ensure_ascii=False
            )
        except (TypeError, ValueError) as exc:
            raise ModelProviderFailureError(
                ModelProviderFailureKind.TOOL_CALL_INVALID
            ) from exc
        if call.tool_call_id in seen_ids:
            raise ModelProviderFailureError(
                ModelProviderFailureKind.TOOL_CALL_INVALID
            )
        seen_ids.add(call.tool_call_id)
    if result.usage is not None:
        usage = result.usage
        for value in (
            usage.prompt_tokens, usage.completion_tokens, usage.total_tokens
        ):
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ModelProviderFailureError(
                    ModelProviderFailureKind.USAGE_INVALID
                )


async def accumulate_stream_events(
    events: AsyncIterator[Any],
    *,
    on_text_delta: Callable[[str], None] | None = None,
    on_thinking_delta: Callable[[str], None] | None = None,
) -> ModelCallResult:
    """把规范化流事件聚合为一个 :class:`ModelCallResult`。

    - 文本增量按到达顺序拼接；
    - ``on_text_delta``在每段文本增量到达时被同步调用（无
      观察者时为零开销路径）；聚合语义与回调存在与否无关；
    - 工具调用必须在 ``done`` 之前完整给出（经 ``validate_model_call_result``
      同一校验）；
    - 流必须以**恰好一个** ``ModelStreamDone`` 结束——提前终止、零事件、
      ``done`` 之后再有任何事件均判为 ``MALFORMED_RESPONSE``；
    - ``usage``/``finish_reason`` 以 ``done`` 事件携带值为准。
    """
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: list[ModelToolCall] = []
    usage: ModelTokenUsage | None = None
    finish_reason: str | None = None
    finished = False
    count = 0
    async for event in events:
        count += 1
        if finished:
            raise ModelProviderFailureError(
                ModelProviderFailureKind.MALFORMED_RESPONSE
            )
        if isinstance(event, ModelStreamThinkingDelta):
            # 思考增量只走观察回调，不进 content 聚合（回答正文不含思考）。
            if on_thinking_delta is not None:
                on_thinking_delta(event.text)
            reasoning_parts.append(event.text)
        elif isinstance(event, ModelStreamTextDelta):
            content_parts.append(event.text)
            if on_text_delta is not None:
                on_text_delta(event.text)
        elif isinstance(event, ModelStreamToolCall):
            tool_calls.append(ModelToolCall(
                tool_call_id=event.tool_call_id,
                name=event.name,
                arguments=dict(event.arguments),
            ))
        elif isinstance(event, ModelStreamDone):
            finished = True
            usage = event.usage
            finish_reason = event.finish_reason
        else:
            raise ModelProviderFailureError(
                ModelProviderFailureKind.MALFORMED_RESPONSE
            )
    if not finished or count == 0:
        raise ModelProviderFailureError(
            ModelProviderFailureKind.MALFORMED_RESPONSE
        )
    result = ModelCallResult(
        content="".join(content_parts),
        tool_calls=tuple(tool_calls),
        usage=usage,
        finish_reason=finish_reason,
        reasoning_content="".join(reasoning_parts) if reasoning_parts else None,
    )
    validate_model_call_result(result)
    return result


# ── 取消感知等待（provider 调用可阻塞数十秒） ───────────────────────────

_CANCEL_POLL_SECONDS = 0.2
# 轮询间隔之外再对 is_cancelled 回调做短 TTL 节流：persistent harness 的
# 跨实例取消检查会同步回读 MySQL，模型等待期间不能每 0.2s 查库。
_CANCEL_CHECK_TTL_SECONDS = 0.5


def _throttled_cancel_check(is_cancelled):
    if not callable(is_cancelled):
        return None
    last_checked = -1.0
    last_value = False

    def check() -> bool:
        nonlocal last_checked, last_value
        now = time.monotonic()
        if last_checked >= 0.0 and now - last_checked < _CANCEL_CHECK_TTL_SECONDS:
            return last_value
        last_checked = now
        last_value = bool(is_cancelled())
        return last_value

    return check


def _raise_if_cancelled(is_cancelled: Callable[[], bool] | None) -> None:
    if callable(is_cancelled) and is_cancelled():
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.RUN_CANCELLED, message="模型调用已取消")


async def _cancel_task_and_wait(task: "asyncio.Future[Any]") -> None:
    if not task.done():
        task.cancel()
    pending_cancel: asyncio.CancelledError | None = None
    try:
        await asyncio.wait({task}, timeout=1.0)
    except asyncio.CancelledError as exc:
        # 等待清理期间调用方自身被取消（二次取消/关服）：不能吞掉，
        # 完成对子任务的回收后继续向上传播。
        pending_cancel = exc
    except BaseException:
        pass
    if task.done() and not task.cancelled():
        try:
            task.exception()
        except BaseException:
            pass
    elif not task.done():
        logging.getLogger(__name__).warning(
            "取消上游模型任务后 1s 内未收敛，任务将继续在后台收尾")
    if pending_cancel is not None:
        raise pending_cancel


async def await_cancellable(awaitable, is_cancelled):
    """等待一次可能阻塞的 provider 调用，同时响应 Run 协作式取消。

    上游 HTTP 请求可能长时间无响应；取消请求到达时不能等它自然返回。
    轮询间隔只决定取消收敛延迟，不改变调用本身的超时/重试语义。
    """
    if not callable(is_cancelled):
        return await awaitable
    task = asyncio.ensure_future(awaitable)
    try:
        while True:
            if is_cancelled():
                await _cancel_task_and_wait(task)
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.RUN_CANCELLED, message="模型调用已取消")
            done, _ = await asyncio.wait({task}, timeout=_CANCEL_POLL_SECONDS)
            if task in done:
                return task.result()
    except BaseException:
        if not task.done():
            await _cancel_task_and_wait(task)
        raise


async def sleep_cancellable(seconds: float, is_cancelled) -> None:
    if not callable(is_cancelled):
        await asyncio.sleep(seconds)
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, float(seconds))
    while True:
        _raise_if_cancelled(is_cancelled)
        remaining = deadline - loop.time()
        if remaining <= 0:
            return
        await asyncio.sleep(min(remaining, _CANCEL_POLL_SECONDS))


async def iter_cancellable(events: AsyncIterator[Any], is_cancelled):
    """把流式事件消费变为可取消：provider 长时间不产帧时也能收敛。"""
    if not callable(is_cancelled):
        async for event in events:
            yield event
        return
    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=64)

    async def _pump() -> None:
        iterator = events.__aiter__()
        try:
            while True:
                try:
                    event = await iterator.__anext__()
                except StopAsyncIteration:
                    await queue.put(("end", None))
                    return
                await queue.put(("event", event))
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001 — 原样转交消费侧
            try:
                await queue.put(("error", exc))
            except BaseException:
                pass
        finally:
            aclose = getattr(iterator, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except BaseException:
                    pass

    pump = asyncio.ensure_future(_pump())
    try:
        while True:
            try:
                kind, payload = await asyncio.wait_for(
                    queue.get(), timeout=_CANCEL_POLL_SECONDS)
            except asyncio.TimeoutError:
                _raise_if_cancelled(is_cancelled)
                continue
            if kind == "event":
                yield payload
            elif kind == "error":
                raise payload
            else:
                return
    finally:
        await _cancel_task_and_wait(pump)


# ── 协议 seam ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ModelProviderCapabilities:
    """provider 能力声明（供装配/测试断言；不承载运行语义）。"""

    streaming: bool = False
    tool_calls: bool = False
    usage_reported: bool = False


@runtime_checkable
class ModelTransport(Protocol):
    """HTTP transport seam（provider 格式序列化 + HTTP + 失败类别映射）。"""

    def build_chat_payload(self, request: ModelCallRequest) -> dict[str, Any]:
        """把 canonical 请求序列化为 provider 请求 payload（纯函数）。"""
        ...  # pragma: no cover

    async def complete(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        """执行一次非流式请求，返回 provider 原始 JSON 结构。

        任何 HTTP/网络失败必须抛 :class:`ModelProviderFailureError`（安全
        文案，不携带 URL/密钥/响应正文）。
        """
        ...  # pragma: no cover

    def stream(
        self, payload: Mapping[str, Any]
    ) -> AsyncIterator[Mapping[str, Any]]:
        """执行一次流式请求，逐帧产出 provider 原始 JSON 结构。"""
        ...  # pragma: no cover

    async def aclose(self) -> None:
        """释放持有的 HTTP client（幂等；注入 client 时交还所有权）。"""
        ...  # pragma: no cover


@runtime_checkable
class ModelProvider(Protocol):
    """模型 provider seam（规范化 + 结构校验；测试注入替身的位）。"""

    capabilities: ModelProviderCapabilities

    async def complete(self, request: ModelCallRequest) -> ModelCallResult:
        """执行一次模型调用并返回校验后的结构化结果。"""
        ...  # pragma: no cover

    def stream(
        self, request: ModelCallRequest
    ) -> AsyncIterator[Any]:
        """流式调用，逐个产出 canonical 规范化流事件。"""
        ...  # pragma: no cover

    async def aclose(self) -> None:
        """释放底层资源（幂等）。"""
        ...  # pragma: no cover


# ── OpenAI-compatible 实现 ──────────────────────────────────────────────

_HTTP_FAILURE_KIND_BY_STATUS = {
    401: ModelProviderFailureKind.AUTH_FAILED,
    402: ModelProviderFailureKind.QUOTA_EXHAUSTED,  # Payment Required = 配额耗尽
    403: ModelProviderFailureKind.AUTH_FAILED,
    429: ModelProviderFailureKind.UNAVAILABLE,
}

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


def _kind_for_status(status_code: int) -> ModelProviderFailureKind:
    if status_code in _HTTP_FAILURE_KIND_BY_STATUS:
        return _HTTP_FAILURE_KIND_BY_STATUS[status_code]
    if 500 <= status_code <= 599:
        return ModelProviderFailureKind.UNAVAILABLE
    return ModelProviderFailureKind.REQUEST_REJECTED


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
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        endpoint = urlsplit(self._base_url)
        if endpoint.hostname == "opencode.ai":
            # 与 ResponsesTransport 同一闸门：opencode.ai 全部网关路径
            # （/zen/go/v1、/inference/go/openai/v1 等）都强制路由会话头——
            # /inference/go/openai/v1/chat/completions 缺头
            # 即 400 MissingSessionID。payload 是 OpenAICompatibleProvider
            # 包好的 _ModelHttpPayload（按 thread_id 派生 64 位哈希）；缺
            # session 必须 fail-closed、不发网络请求。
            session = getattr(payload, "session_id", None)
            if not isinstance(session, str) or not session:
                raise ModelProviderFailureError(ModelProviderFailureKind.REQUEST_REJECTED)
            headers["x-opencode-session"] = session
            headers["User-Agent"] = "heritage-travel-agent/1.0"
        return headers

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
        buffer: list[str] = []
        async for line in response.aiter_lines():
            if line.startswith("data:"):
                buffer.append(line[len("data:"):].strip())
                continue
            if line.strip() == "" and buffer:
                raw = "\n".join(buffer)
                buffer = []
                if raw == "[DONE]":
                    return
                try:
                    yield json.loads(raw)
                except ValueError:
                    raise ModelProviderFailureError(
                        ModelProviderFailureKind.MALFORMED_RESPONSE
                    ) from None

    async def aclose(self) -> None:
        """释放资源（幂等）；注入的 client 所有权归调用方，不代关。"""
        if self._closed:
            return
        self._closed = True
        if self._owns_client and self._client is not None:
            await self._client.aclose()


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
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        endpoint = urlsplit(self._base_url)
        if endpoint.hostname == "opencode.ai":
            session = getattr(payload, "session_id", None)
            if not isinstance(session, str) or not session:
                raise ModelProviderFailureError(ModelProviderFailureKind.REQUEST_REJECTED)
            headers["x-opencode-session"] = session
            headers["User-Agent"] = "heritage-travel-agent/1.0"
        return headers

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


# ── RuntimeModel 生产适配 ───────────────────────────────────────────────

_CONTEXT_INVALID_MESSAGE = "模型输入上下文非法，运行已安全终止"
# 模型侧澄清提问工具（transport 层拦截，永不进入 tool_step）。
# 公开常量：工具描述符（api_v1.agent_tools）与拦截逻辑共用同一名字真相源。
ASK_USER_TOOL_NAME = "ask_user"
_ASK_USER_TOOL_NAME = ASK_USER_TOOL_NAME
_ASK_USER_MAX_OPTIONS = 6
_TOOL_RESULT_INVALID_MESSAGE = "模型工具回填结果非法，运行已安全终止"
_TOOL_HISTORY_INVALID_MESSAGE = "模型工具调用历史非法，运行已安全终止"
_TOOL_SPEC_INVALID_MESSAGE = "模型工具契约非法，运行已安全终止"


class ProviderRuntimeModel:
    """:class:`Agent.runtime.model.RuntimeModel` 的生产适配实现。

    职责与不变量：

    - 仅接受 :class:`ContextOutput` 作为 ``ModelRequest.context``（其他
      对象一律 fail-closed）——授权 context 边界在进入 provider 前保持；
    - ``pending_tool_results`` 仅接受 :class:`ToolResult`，按 ``tool_call_id``
      回填为 tool 消息（不引入 ``pending_tool_calls``/内容匹配）；
    - 暴露给模型的工具 schema 仅来自注入的 :class:`ToolCatalog`，并按
      ``ModelRequest.allowed_tools`` 名称过滤（权限由上游决定；
      本类只做"已过滤集合 → schema 列表"的投影）；
    - 重试/backoff 在 :meth:`step` 统一控制（仅 retryable 类别；
      ``CancelledError`` 原样穿透，不重试取消）；单次调用超时由 transport
      client 承担；Run 级限制仍由 ``ControlledLoop`` 执行；
    - ``use_streaming=True`` 时经 ``provider.stream`` + 流聚合产出等价
      ``ModelResponse``（流式协议的可测试适配；默认关闭）；
    - provider 成功结果不写任何成功语义之外的状态——失败一律抛
      :class:`ModelProviderFailureError`，由 loop 既有唯一终结路径收敛，
      不产生虚假 assistant 正常完成 Transcript。
    """

    def __init__(
        self,
        provider: ModelProvider,
        *,
        tool_catalog: ToolCatalog | None = None,
        max_retries: int = 0,
        retry_backoff_seconds: float = 1.0,
        retry_max_delay_seconds: float = 8.0,
        retry_jitter: bool = True,
        rate_limiter=None,
        use_streaming: bool = False,
        context_window_tokens: int | None = None,
        fallback_model: "ProviderRuntimeModel | None" = None,
        breaker=None,
        static_prompt_reminder: bool = True,
        max_questions_per_batch: int = 4,
        capabilities: ModelCapabilities | None = None,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries 不得为负数")
        if retry_backoff_seconds <= 0:
            raise ValueError("retry_backoff_seconds 必须为正数")
        self._provider = provider
        self._tool_catalog = tool_catalog
        self._max_retries = max_retries
        self._retry_backoff_seconds = retry_backoff_seconds
        self._retry_max_delay_seconds = retry_max_delay_seconds
        self._retry_jitter = retry_jitter
        # 可选模型级限流（None=不限流）。装配层决定是否注入；
        # 单进程令牌桶，语义对齐 langchain InMemoryRateLimiter。
        self._rate_limiter = rate_limiter
        self._use_streaming = use_streaming
        self._context_window_tokens = context_window_tokens
        # 模型能力（输出预算换算/推理预留）；直接构造的测试替身缺省
        # reserve=0，保持“传入值即 provider 输出上限”的既有语义。
        self._capabilities = capabilities or ModelCapabilities(
            context_window_tokens=context_window_tokens)
        # 次模型与熔断器（None=不启用）。次模型自身不带 fallback/
        # breaker（不级联）；熔断器只统计可降级类别。
        self._fallback_model = fallback_model
        self._breaker = breaker
        # 静态提示 + reminder 分轨（AGENT_STATIC_PROMPT_REMINDER，
        # 默认开；关=退回单 system 消息的既有形态）。
        self._static_prompt_reminder = static_prompt_reminder
        # 每批提问上限由装配层注入，与内核使用同一 limits 值。
        self._max_questions_per_batch = max_questions_per_batch

    @property
    def capabilities(self) -> ModelCapabilities:
        """模型能力（输出预算/推理预留/窗口/请求超时）。"""
        return self._capabilities

    def provider_output_tokens(self, content_tokens: int) -> int:
        """业务可见内容预算 → provider 输出上限（含推理预留）。"""
        return self._capabilities.provider_output_tokens(content_tokens)

    # ── 请求组装 ────────────────────────────────────────────────────────

    @staticmethod
    def _system_section_texts(
        context: ContextOutput, *, exclude_prompt_kinds: set[str] | None = None,
    ) -> list[str]:
        """系统消息可用的段落文本（不含 USER_INPUT）。

        ``USER_INPUT`` 段是装配期的可审计投影，真正发送时已由下方第一条
        user 消息承载；再并入 system 会在每次模型调用里重复一份当前输入
        （上限 2000 token，30 步 Run 最坏约 6 万 token 纯浪费）。
        """
        excluded = exclude_prompt_kinds or set()
        texts: list[str] = []
        for section in context.sections:
            provenance = section.get("provenance", {})
            if provenance.get("prompt_kind") in excluded:
                continue
            if (provenance.get("kind") == "input"
                    or str(section.get("source") or "") == "user_input"):
                continue
            text = str(section.get("text") or "")
            if text.strip():
                texts.append(text)
        return texts

    @staticmethod
    def _split_system_messages(context: ContextOutput) -> list[ModelCallMessage]:
        """静态提示分轨：system_core 段为第一条 system 消息（逐字节
        稳定——provider 前缀缓存的计费基础），dynamic_reminder 段
        各成一条、稳定次序紧随其后；其余段并入末条 system 消息（与既有
        ordered_text 语义一致的动态尾部）。任一形态缺失时回退单消息。"""
        core_texts = [str(section.get("text") or "") for section in context.sections
                      if section.get("provenance", {}).get("prompt_kind") == "system_core"]
        reminder_texts = [str(section.get("text") or "") for section in context.sections
                          if section.get("provenance", {}).get("prompt_kind") == "dynamic_reminder"]
        if not core_texts:
            # 无静态核标记（旧装配/非规划入口）：退回单消息形态。
            text = "\n".join(ProviderRuntimeModel._system_section_texts(context))
            return [ModelCallMessage(role="system", content=text)] if text.strip() else []
        messages = [ModelCallMessage(role="system", content="\n".join(core_texts))]
        messages.extend(ModelCallMessage(role="system", content=text)
                        for text in reminder_texts if text.strip())
        rest_texts = ProviderRuntimeModel._system_section_texts(
            context, exclude_prompt_kinds={"system_core", "dynamic_reminder"})
        rest = "\n".join(rest_texts)
        if rest.strip():
            messages.append(ModelCallMessage(role="system", content=rest))
        return messages

    def _build_call_request(self, request: ModelRequest) -> ModelCallRequest:
        messages: list[ModelCallMessage] = []
        context = request.context
        if context is not None:
            if not isinstance(context, ContextOutput):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message=_CONTEXT_INVALID_MESSAGE,
                )
            if self._static_prompt_reminder:
                messages.extend(self._split_system_messages(context))
            else:
                # 旧单 system 形态同样不得重复 USER_INPUT（由 user 消息承载）。
                system_text = "\n".join(self._system_section_texts(context))
                if system_text.strip():
                    messages.append(
                        ModelCallMessage(role="system", content=system_text)
                    )
        # 第一条用户消息：多轮时取**原始输入**（``user_input`` 已被 resume
        # 答案改写，不能再用它当首条）；单轮或直接调用时回退到 ``user_input``。
        first_user = request.initial_user_input or request.user_input
        if str(first_user).strip():
            messages.append(
                ModelCallMessage(role="user", content=str(first_user))
            )
        if request.model_history is not None:
            # 新格式是完整、有序的 Run 内模型历史；旧的 recent-only 字段仅
            # 在 model_history=None 时使用，避免同一结果被兼容字段重复追加。
            specs = self._resolve_tool_specs(request.allowed_tools, request.discovered_tool_names)
            try:
                history_messages = decode_history_messages(
                    request.model_history, supplied_tools=frozenset(spec.name for spec in specs))
            except (TypeError, ValueError):
                # 对外只返回统一错误，内部保留异常位置与类型，避免泄露对话正文。
                import logging as _logging
                bad = next(({"index": i, "type": type(item).__name__,
                             "len": len(item) if isinstance(item, (str, list, dict)) else None}
                            for i, item in enumerate(request.model_history or ())
                            if not isinstance(item, Mapping)), None)
                _logging.getLogger("Agent.runtime.provider").exception(
                    "model tool history invalid run_id=%s bad_entry=%s",
                    request.run_id, json.dumps(bad, ensure_ascii=False))
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message=_TOOL_HISTORY_INVALID_MESSAGE,
                ) from None
            for item in history_messages:
                calls = tuple(
                    ModelToolCall(
                        tool_call_id=call["tool_call_id"],
                        name=call["name"],
                        arguments=call["arguments"],
                    )
                    for call in item.get("tool_calls", [])
                )
                messages.append(ModelCallMessage(
                    role=item["role"],
                    content=item["content"],
                    tool_calls=calls,
                    tool_call_id=item.get("tool_call_id"),
                    tool_name=item.get("tool_name"),
                    reasoning_content=item.get("reasoning_content"),
                ))
            return ModelCallRequest(
                messages=tuple(messages),
                tools=specs,
                run_id=request.run_id,
                thread_id=request.thread_id,
            )
        # 已完成的问答按时间序还原为 **assistant 提问 → user 回答**
        # 的消息对，接在原始输入之后，与真实对话顺序一致。
        # 角色不可写反：ask_user 是助手向用户发问，写反会让模型以为「用户
        # 在问我」，于是仍然重复追问同一条件（实测第 3 轮重复问天数）。
        # 末条 answer 即当前 ``user_input``（loop 在拿到答案后才追加），
        # 故此处不再单独追加 ``user_input``，避免同一答案出现两次。
        # 没有历史问答时只发送本轮输入。
        for question, answer in request.interaction_history:
            if not str(question).strip():
                continue
            messages.append(
                ModelCallMessage(role="assistant", content=str(question))
            )
            if str(answer).strip():
                messages.append(
                    ModelCallMessage(role="user", content=str(answer))
                )
        tool_messages: list[ModelCallMessage] = []
        prior_calls_by_id: dict[str, ToolCallRequest] = {}
        for call in request.prior_tool_calls:
            if (
                not isinstance(call, ToolCallRequest)
                or not isinstance(call.tool_call_id, str)
                or not call.tool_call_id
                or not isinstance(call.name, str)
                or not call.name
            ):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message=_TOOL_HISTORY_INVALID_MESSAGE,
                )
            if call.tool_call_id in prior_calls_by_id:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message=_TOOL_HISTORY_INVALID_MESSAGE,
                )
            prior_calls_by_id[call.tool_call_id] = call

        result_ids: set[str] = set()
        for result in request.pending_tool_results:
            if not isinstance(result, ToolResult):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message=_TOOL_RESULT_INVALID_MESSAGE,
                )
            if result.tool_call_id in result_ids:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message=_TOOL_HISTORY_INVALID_MESSAGE,
                )
            result_ids.add(result.tool_call_id)
            prior_call = prior_calls_by_id.get(result.tool_call_id)
            if prior_call is None or prior_call.name != result.name:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message=_TOOL_HISTORY_INVALID_MESSAGE,
                )
            if result.ok:
                rendered = json.dumps(
                    result.content, ensure_ascii=False, default=str
                )
            else:
                rendered = result.error_message or "工具执行失败"
            tool_messages.append(ModelCallMessage(
                role="tool",
                content=rendered,
                tool_call_id=result.tool_call_id,
                tool_name=result.name,
            ))
        if set(prior_calls_by_id) != result_ids:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message=_TOOL_HISTORY_INVALID_MESSAGE,
            )
        if tool_messages:
            # OpenAI-compatible 消息顺序约束：tool 消息前必须有带完整
            # tool_calls 的 assistant 轮。该轮仅由同一 loop 工具轮留下的
            # 精确 envelope 构造，按 tool_call_id 关联，不使用全局 pending
            # 表或内容匹配。
            messages.append(ModelCallMessage(
                role="assistant",
                content="",
                tool_calls=tuple(
                    ModelToolCall(
                        tool_call_id=prior_calls_by_id[result.tool_call_id].tool_call_id,
                        name=prior_calls_by_id[result.tool_call_id].name,
                        arguments=dict(
                            prior_calls_by_id[result.tool_call_id].arguments
                        ),
                    )
                    for result in request.pending_tool_results
                ),
            ))
            messages.extend(tool_messages)
        return ModelCallRequest(
            messages=tuple(messages),
            tools=self._resolve_tool_specs(
                request.allowed_tools, request.discovered_tool_names),
            run_id=request.run_id,
            thread_id=request.thread_id,
        )

    def _resolve_tool_specs(
        self, allowed_tools: tuple[str, ...] | None,
        discovered_tool_names: tuple[str, ...] = (),
    ) -> tuple[ModelToolSpec, ...]:
        specs: list[ModelToolSpec] = []
        entries = (
            self._tool_catalog.list_tools()
            if self._tool_catalog is not None else ()
        )
        # 空目录快速路径：不做任何迭代/类型检查，避免给后台 loop 增加
        # 启动时序抖动（时序敏感测试曾被微秒级变化击穿）。
        if entries:
            allowed_names = (
                set(allowed_tools) if allowed_tools is not None else None
            )
            discovered = set(discovered_tool_names)
            for entry in entries:
                # 延迟加载形态：目录只暴露名字，schema 经 get() 按需取（省 token）。
                # 非延迟形态直接给描述符——两种都接受，由目录的 deferred 标志决定。
                if isinstance(entry, ToolDescriptor):
                    descriptor = entry
                else:
                    descriptor = self._tool_catalog.get(entry)
                if descriptor is None:
                    raise HarnessRuntimeError.from_error(
                        code=ErrorCode.VALIDATION_ERROR,
                        message=_TOOL_SPEC_INVALID_MESSAGE,
                    )
                if not isinstance(descriptor, ToolDescriptor):
                    raise HarnessRuntimeError.from_error(
                        code=ErrorCode.VALIDATION_ERROR,
                        message=_TOOL_SPEC_INVALID_MESSAGE,
                    )
                if allowed_names is not None and descriptor.name not in allowed_names:
                    continue
                if isinstance(entry, str) and descriptor.name not in discovered:
                    continue
                specs.append(ModelToolSpec(
                    name=descriptor.name,
                    description=descriptor.description,
                    input_schema=dict(descriptor.input_schema),
                ))
        return tuple(specs)

    # ── 调用与重试 ──────────────────────────────────────────────────────

    def _measure_call_request(
        self, request: ModelCallRequest, *, output_tokens: int = 0,
    ):
        """精确序列化后的输入计量（所有预检/观测/实际调用的唯一来源）。

        ``measure_input`` 与 ``_step_primary`` 必须先得到同一个
        ``ModelCallRequest``，再由本函数序列化计量；否则上下文事件与真正
        发出的请求可能因消息/工具组装差异而口径漂移。
        """
        from .model import ModelInputFootprint
        payload = serialize_chat_payload(request)
        return ModelInputFootprint(
            input_tokens=estimate_wire_tokens(json.dumps(payload, ensure_ascii=False)) + 1024,
            window_tokens=self._context_window_tokens,
            output_tokens=output_tokens)

    def measure_input(self, request: ModelRequest):
        """One wire serializer owns preflight and transport, including schemas/reasoning."""
        return self._measure_call_request(
            self._build_call_request(request),
            output_tokens=request.budget.max_output_tokens if request.budget else 0)

    async def step(self, request: ModelRequest) -> ModelResponse:
        """模型步入口（熔断 + 降级包裹）。

        - closed：主模型照常；成功 → record_success；可降级类别失败 →
          record_failure 并转次模型（响应带 ``degraded_error_code``，
          **不抛异常**——降级答案由内核判定终态）；
        - open 且窗口未过：主模型 fast-fail（零网络调用），直接次模型，
          ``degraded_error_code`` 取最近失败类别；
        - 次模型失败按原语义抛出（降级通道自身的失败不二次包装）；
        - 非可降级类别（4xx 语义 = 服务可达）：重置熔断计数后原样抛出。
        - **探针释放**：半开探针被占用后，任何非 provider
          失败（预算预扣不足、请求非法）都不会走到 record_* ——必须显式
          放弃探针，否则 `_probe_taken` 永久为 True、状态永久 half_open，
          此后全部流量 fast-fail 前进降级，进程级不可自愈。
        """
        started = time.monotonic()
        if (self._breaker is not None and self._fallback_model is not None
                and not self._breaker.allow_probe()):
            degraded_kind = self._breaker.last_failure_kind or "unavailable"
            result = await self._degraded_call(request)
            return replace(result, degraded_error_code=str(degraded_kind))
        try:
            result = await self._step_primary(request)
        except ModelProviderFailureError as error:
            if error.kind not in _FALLBACK_ELIGIBLE_KINDS:
                if self._breaker is not None:
                    # 4xx 语义：provider 可达（探针有效）——重置计数。
                    self._breaker.record_success()
                raise
            if self._breaker is not None:
                self._breaker.record_failure(error.kind.value)
            if self._fallback_model is None:
                raise
            fallback = await self._degraded_call(
                request,
                # 把主模型及其重试耗时从剩余执行时间扣除。
                elapsed=time.monotonic() - started,
                # 给备用模型的预算检查保留主模型调用预留。
                carry_charged=self._reservation_estimate(request))
            return replace(fallback, degraded_error_code=error.kind.value)
        except BaseException:
            # 请求在预算或参数检查阶段退出时，释放已占用的半开探针。
            if self._breaker is not None:
                self._breaker.abandon_probe()
            raise
        if self._breaker is not None:
            self._breaker.record_success()
        return result

    def _reservation_estimate(self, request: ModelRequest) -> int:
        """主调用一次预留的保守估算（降级时结转给次模型预算门）。"""
        if request.budget is None:
            return 0
        try:
            return int(self.measure_input(request).input_tokens
                       + request.budget.max_output_tokens)
        except Exception:  # noqa: BLE001 — 估算失败不阻断降级
            return 0

    async def _degraded_call(
        self, request: ModelRequest, *, elapsed: float = 0.0,
        carry_charged: int = 0,
    ) -> ModelResponse:
        """降级/熔断 fast-fail 共用：按扣减后的窗口调用次模型。

        次模型是独立的 :class:`ProviderRuntimeModel`，拥有自己的窗口与输出
        能力（可与主模型异构）。发起调用前用 fallback 自身窗口 + provider
        输出硬上限预检：输入 + 输出超 fallback 窗口时直接判 CONTEXT_OVERFLOW
        （与 ``_step_primary`` 同语义），不发起网络调用、不静默截断。
        次模型失败按原语义抛出（降级通道自身的失败不二次包装）。
        """
        shaped = request
        remaining = request.remaining_wall_clock_seconds
        if remaining is not None:
            shaped = replace(shaped, remaining_wall_clock_seconds=max(
                0.0, float(remaining) - max(0.0, float(elapsed))))
        if carry_charged:
            shaped = replace(shaped, carry_charged=int(carry_charged))
        fallback = self._fallback_model
        if fallback is not None and request.budget is not None:
            caps = fallback.capabilities
            window = getattr(fallback, "_context_window_tokens", None)
            if window is None:
                window = caps.context_window_tokens
            # 输出预算不得超过 fallback 自身 provider 硬上限；据此收窄预算，
            # 使预检与 payload 都用 fallback 能力口径（主模型预算可能更大）。
            output_limit = request.budget.max_output_tokens
            if caps.max_output_tokens > 0:
                output_limit = min(output_limit, caps.max_output_tokens)
            if output_limit < request.budget.max_output_tokens:
                shaped = replace(shaped, budget=replace(
                    request.budget, max_output_tokens=output_limit))
            if window is not None:
                try:
                    input_estimate = fallback.measure_input(shaped).input_tokens
                except Exception:  # noqa: BLE001 — 估算失败交给次模型自身门控
                    input_estimate = 0
                if input_estimate + output_limit > window:
                    raise ModelProviderFailureError(
                        ModelProviderFailureKind.CONTEXT_OVERFLOW)
        return await fallback.step(shaped)

    async def _step_primary(self, request: ModelRequest) -> ModelResponse:
        call_request = self._build_call_request(request)
        accounting = None
        if request.budget is not None:
            if self._context_window_tokens is None:
                raise HarnessRuntimeError.from_error(code=ErrorCode.MODEL_PROVIDER_REJECTED,
                    message="缺少模型输入窗口配置 LLM_CONTEXT_WINDOW_TOKENS")
            # Estimate the exact canonical wire shape, including nested argument
            # escaping and tool schemas. One serializer owns both HTTP and preflight.
            # 口径是 token 而非字节（中文 3 字节/字会高估约 4 倍，见
            # ``estimate_wire_tokens``）；1024 为结构/分词差异的固定余量。
            # 先把输出上限写入同一 call_request，再对同一对象计量：预检、
            # CONTEXT_STATUS 观测与实际 HTTP payload 不得各自重建请求。
            call_request = replace(
                call_request, max_output_tokens=request.budget.max_output_tokens)
            input_estimate = self._measure_call_request(call_request).input_tokens
            if input_estimate + request.budget.max_output_tokens > self._context_window_tokens:
                # 预检超窗归类 CONTEXT_OVERFLOW：内核据此强制压缩后重试
                # 一次，而不是直接判失败（输出上限派生后此路径更常触达）。
                raise ModelProviderFailureError(
                    ModelProviderFailureKind.CONTEXT_OVERFLOW)
            accounting = AttemptAccounting(request.budget, input_estimate)
            # 结转预留参与可用额度检查，各次消费仍由调用回执确认。
            carry = int(getattr(request, "carry_charged", 0) or 0)
            if carry > 0:
                accounting.charged += carry
        remaining = request.remaining_wall_clock_seconds
        stream_sink = request.stream_sink
        thinking_sink = request.thinking_sink
        cancel_check = _throttled_cancel_check(request.is_cancelled)
        if remaining is not None:
            if (
                not isinstance(remaining, (int, float))
                or isinstance(remaining, bool)
                or not math.isfinite(remaining)
                or remaining <= 0
            ):
                # 这是 Run 的 wall-clock 截止点，不是 provider 故障：必须如实
                # 归类为执行上限，不能误导用户以为模型服务不可用。
                raise wall_clock_deadline_error()
            try:
                # 这是 Run 唯一 wall-clock deadline 的剩余预算，不是 provider
                # 自己的新限制。它包住完整重试链（请求 + backoff + 流聚合），
                # 因此任何累计耗时都不得越过 loop 传入的截止点。
                async with asyncio.timeout(float(remaining)):
                    result = await self._invoke(
                        call_request, stream_sink, thinking_sink, accounting,
                        retry_key=request.run_id or "provider",
                        is_cancelled=cancel_check)
            except TimeoutError:
                raise wall_clock_deadline_error() from None
        else:
            result = await self._invoke(call_request, stream_sink, thinking_sink,
                                        accounting, retry_key=request.run_id or "provider",
                                        is_cancelled=cancel_check)
        response = self._to_model_response(
            self._extract_ask_user(result),
            streamed=self._use_streaming,
        )
        return replace(response,
                       token_usage=(accounting.reported_tokens if accounting
                                    else response.token_usage),
                       finish_reason=result.finish_reason)

    def _extract_ask_user(self, result: ModelCallResult) -> ModelCallResult:
        """把模型的 ``ask_user`` 工具调用转成结构化 interaction。

        每轮只处理首个 ask_user，它可以包含多道题。有效提问走挂起与恢复，
        不进入外部工具执行路径。参数不合法时保留原调用，由交互中间件
        返回可供模型修正的错误。
        """
        call = next(
            (c for c in result.tool_calls if c.name == _ASK_USER_TOOL_NAME),
            None,
        )
        if call is None:
            return result
        batch = self._extract_ask_user_questions(
            call.arguments, max_questions=self._max_questions_per_batch)
        if batch is not None:
            # 批量形态（一次中断 N 题）；顶层 prompt 由第一题派生，
            # 旧消费者（SSE/Transcript 摘要）仍可读。
            return ModelCallResult(
                content=result.content,
                reasoning_content=result.reasoning_content,
                usage=result.usage,
                finish_reason=result.finish_reason,
                interaction=ModelInteractionRequest(
                    prompt=str(batch[0]["prompt"]),
                    options=tuple(batch[0].get("options") or ()),
                    multi_select=bool(batch[0].get("multi_select")),
                    allow_free_text=bool(batch[0].get("allow_free_text", True)),
                    field=str(batch[0].get("field") or ""),
                    questions=batch,
                ),
            )
        question = call.arguments.get("question")
        if not isinstance(question, str) or not question.strip():
            return result
        options = call.arguments.get("options")
        if options is None:
            options = ()
        if (
            not isinstance(options, (list, tuple))  # list 经冻结语义可能已转 tuple
            or len(options) > _ASK_USER_MAX_OPTIONS
            or any(not isinstance(o, str) or not o.strip() for o in options)
        ):
            return result
        multi_select = call.arguments.get("multi_select")
        allow_free_text = call.arguments.get("allow_free_text")
        field = call.arguments.get("field")
        return ModelCallResult(
            content=result.content,
            reasoning_content=result.reasoning_content,
            usage=result.usage,
            finish_reason=result.finish_reason,
            interaction=ModelInteractionRequest(
                prompt=question.strip(),
                options=tuple(options),
                multi_select=multi_select if isinstance(multi_select, bool) else False,
                allow_free_text=(
                    allow_free_text if isinstance(allow_free_text, bool) else True
                ),
                # 非法 field（非字符串）按「未声明」处理——可选参数不因为
                # 模型给错类型就 fail 掉整个交互（与 options 的宽松校验一致）。
                field=field.strip() if isinstance(field, str) else "",
            ),
        )

    @staticmethod
    def _extract_ask_user_questions(
        arguments: Any, *, max_questions: int = 4,
    ) -> tuple[dict[str, Any], ...] | None:
        """``ask_user`` 的 ``questions[]`` 归一化；无数组返回 None。

        任何非法（未知字段/缺 id/空正文/重复 id/超每批上限/选项非法）→
        返回 None（降级为单题路径；单题也非法则整条调用保留为普通工具
        调用，由内核 fail-closed）。

        ``arguments`` 的类型判定必须是 ``Mapping`` 而非 ``dict``：
        :class:`ModelToolCall` 在 ``__post_init__`` 里把参数
        ``freeze_immutable_value`` 成 ``mappingproxy``（生产恒为此形态），
        用 ``isinstance(..., dict)`` 会让批量形态**永远**解析失败、退化为
        普通工具调用，无法进入等待用户回答的分支。
        """
        from .interaction_batch import (
            InteractionAnswersInvalid,
            normalize_questions,
        )

        if not isinstance(arguments, Mapping):
            return None
        raw = arguments.get("questions")
        if raw is None:
            return None
        try:
            # 使用装配时传入的批量上限，内核在写入挂起状态前独立复核。
            specs = normalize_questions(raw, max_questions=max_questions)
        except InteractionAnswersInvalid as error:
            # 记录结构和原因，便于区分字段错误和批量上限，避免记录问题正文。
            _LOG.warning(
                "ask_user questions 归一化失败（reason=%s，题数=%s，"
                "首题键=%s）——已降级为普通调用",
                error.reason,
                len(raw) if isinstance(raw, (list, tuple)) else "非数组",
                sorted(raw[0]) if isinstance(raw, (list, tuple)) and raw
                and isinstance(raw[0], Mapping) else "非对象")
            return None
        return tuple(spec.to_payload() for spec in specs)

    async def _invoke(
        self, call_request: ModelCallRequest,
        stream_sink: Callable[[str], None] | None = None,
        thinking_sink: Callable[[str], None] | None = None,
        accounting=None,
        retry_key: str = "provider",
        is_cancelled: Callable[[], bool] | None = None,
    ) -> ModelCallResult:
        if self._use_streaming:
            return await self._stream_call(call_request, stream_sink,
                                           thinking_sink, accounting, retry_key,
                                           is_cancelled=is_cancelled)
        return await self._complete_with_retries(
            call_request, accounting, retry_key, is_cancelled=is_cancelled)

    async def _acquire_rate_slot(
        self, is_cancelled: Callable[[], bool] | None = None
    ) -> None:
        """模型级限流：每次真实 provider 调用前取一个令牌。

        未注入限流器时零开销；注入时由 ``InMemoryRateLimiter`` 的令牌桶
        阻塞等待（单进程语义，跨进程限流不在本期范围）。取消穿透：等待
        期间若 Run 被取消，``asyncio.CancelledError`` 原样向上传播。
        """
        if self._rate_limiter is None:
            return
        await await_cancellable(
            self._rate_limiter.aacquire(blocking=True), is_cancelled)

    def _retry_delay(self, exc: ModelProviderFailureError, attempt: int,
                     key: str) -> float:
        """重试前等待：供应方 ``Retry-After`` 优先，否则共享退避曲线。

        ``Retry-After`` 只在数值合法（1..3600 秒）时采信；其余情况按指数
        退避（初始 ``LLM_RETRY_BACKOFF_SECONDS``、倍率 2、上限
        ``LLM_RETRY_MAX_DELAY_SECONDS`` 默认 8 秒）+ 可选抖动。
        """
        from .retry import retry_delay_seconds

        hinted = getattr(exc, "retry_after_seconds", None)
        if isinstance(hinted, int) and hinted > 0:
            return float(min(hinted, self._retry_max_delay_seconds))
        return retry_delay_seconds(
            attempt, initial=self._retry_backoff_seconds, factor=2.0,
            max_delay=self._retry_max_delay_seconds, key=key,
            jitter=self._retry_jitter,
        )

    @staticmethod
    def _reserve_retry(accounting, last_failure: ModelProviderFailureError | None) -> None:
        """重试前预留：若因上次失败已占用的保守预留而额度不足，应保留真实的
        供应商失败语义（retries_exhausted），不能把预算短路伪装成执行上限。"""
        if not accounting:
            return
        try:
            accounting.reserve()
        except HarnessRuntimeError:
            if last_failure is not None:
                raise ModelProviderFailureError(
                    last_failure.kind, retries_exhausted=True,
                    reason=last_failure.explicit_reason,
                ) from last_failure
            raise

    async def _complete_with_retries(
        self, call_request: ModelCallRequest, accounting=None,
        retry_key: str = "provider",
        is_cancelled: Callable[[], bool] | None = None,
    ) -> ModelCallResult:
        attempt = 0
        last_failure: ModelProviderFailureError | None = None
        while True:
            _raise_if_cancelled(is_cancelled)
            self._reserve_retry(accounting, last_failure)
            try:
                await self._acquire_rate_slot(is_cancelled)
                result = await await_cancellable(
                    self._provider.complete(call_request), is_cancelled)
                if accounting:
                    accounting.settle(result.usage)
            except ModelProviderFailureError as exc:
                last_failure = exc
                if accounting:
                    accounting.unknown()
                # 可重试类别且有剩余次数 → 退避后重试：供应方 Retry-After
                # 优先，否则指数（initial×2^(n-1)）+ ±25% 确定性抖动 + 硬封顶
                # （``_retry_delay`` / ``runtime/retry.py``，与工具重试同一实现）。
                # CancelledError（取消）不在本 except 内，原样穿透。
                if not exc.retryable or attempt >= self._max_retries:
                    if exc.retryable:
                        raise ModelProviderFailureError(
                            exc.kind, retries_exhausted=True,
                            reason=exc.explicit_reason,
                        ) from exc
                    raise
                delay = self._retry_delay(exc, attempt + 1, retry_key)
                attempt += 1
                await sleep_cancellable(delay, is_cancelled)
                continue
            except BaseException:
                if accounting:
                    accounting.unknown()
                raise
            return result

    async def _stream_call(
        self, call_request: ModelCallRequest,
        stream_sink: Callable[[str], None] | None = None,
        thinking_sink: Callable[[str], None] | None = None,
        accounting=None,
        retry_key: str = "provider",
        is_cancelled: Callable[[], bool] | None = None,
    ) -> ModelCallResult:
        async def _events() -> AsyncIterator[Any]:
            await self._acquire_rate_slot(is_cancelled)
            async for event in self._provider.stream(call_request):
                yield event

        # 流聚合内的失败同样适用重试语义（生成器在聚合前完整消费）；
        # 但已对外发出 delta 的尝试不得重试——delta 投影是外部可见
        # 副作用，重试会产生重复投影。
        return await self._complete_with_retries_stream(
            _events, stream_sink, thinking_sink, accounting, retry_key,
            is_cancelled=is_cancelled)

    async def _complete_with_retries_stream(
        self, events_factory,
        on_text_delta: Callable[[str], None] | None = None,
        on_thinking_delta: Callable[[str], None] | None = None,
        accounting=None,
        retry_key: str = "provider",
        is_cancelled: Callable[[], bool] | None = None,
    ) -> ModelCallResult:
        attempt = 0
        last_failure: ModelProviderFailureError | None = None
        while True:
            _raise_if_cancelled(is_cancelled)
            self._reserve_retry(accounting, last_failure)
            emitted = 0

            def _sink(text: str, *, _thinking: bool = False) -> None:
                # 只有**真正对外发出**的 delta 才算外部可见副作用：报告任务
                # 等场景 stream_sink=None，解析到的增量从未投影给用户——把它们
                # 误记成"已输出"会让一次瞬时失败直接失去重试。
                nonlocal emitted
                if _thinking:
                    if on_thinking_delta is not None:
                        emitted += 1
                        on_thinking_delta(text)
                elif on_text_delta is not None:
                    emitted += 1
                    on_text_delta(text)

            def _thinking_sink(text: str) -> None:
                _sink(text, _thinking=True)

            try:
                result = await accumulate_stream_events(
                    iter_cancellable(events_factory(), is_cancelled),
                    on_text_delta=_sink,
                    on_thinking_delta=_thinking_sink,
                )
                if accounting:
                    accounting.settle(result.usage)
                return result
            except ModelProviderFailureError as exc:
                last_failure = exc
                if accounting:
                    accounting.unknown()
                if (
                    emitted > 0
                    or not exc.retryable
                    or attempt >= self._max_retries
                ):
                    if exc.retryable:
                        raise ModelProviderFailureError(
                            exc.kind, retries_exhausted=True,
                            reason=exc.explicit_reason,
                        ) from exc
                    raise
                delay = self._retry_delay(exc, attempt + 1, retry_key)
                attempt += 1
                await sleep_cancellable(delay, is_cancelled)
            except BaseException:
                if accounting:
                    accounting.unknown()
                raise

    # ── 结果收窄 ────────────────────────────────────────────────────────

    def _to_model_response(
        self, result: ModelCallResult, *, streamed: bool = False,
    ) -> ModelResponse:
        token_usage = result.usage.total_tokens if result.usage else 0
        if result.interaction is not None:
            return ModelResponse(
                content=result.content,
                request_interaction=True,
                interaction_prompt=result.interaction.prompt,
                interaction_options=list(result.interaction.options),
                interaction_multi_select=result.interaction.multi_select,
                interaction_allow_free_text=result.interaction.allow_free_text,
                interaction_field=result.interaction.field,
            # 批量题目透传（空元组=单题旧形态）。
            interaction_questions=tuple(
                dict(item) for item in result.interaction.questions),
                done=False,
                token_usage=token_usage,
                streamed=streamed,
                continuation={"reasoning_content": result.reasoning_content} if result.reasoning_content is not None else None,
            )
        if result.tool_calls:
            # 文本与工具调用并存时维持 loop 既有语义（工具轮次优先，
            # 中间文本不投影）；done=False 由 loop 继续调度。
            return ModelResponse(
                content=result.content,
                tool_calls=[
                    ToolCallRequest(
                        tool_call_id=call.tool_call_id,
                        name=call.name,
                        arguments=dict(call.arguments),
                    )
                    for call in result.tool_calls
                ],
                done=False,
                token_usage=token_usage,
                streamed=streamed,
                continuation={"reasoning_content": result.reasoning_content} if result.reasoning_content is not None else None,
            )
        return ModelResponse(
            content=result.content, done=True, token_usage=token_usage,
            streamed=streamed,
            continuation={"reasoning_content": result.reasoning_content} if result.reasoning_content is not None else None,
        )

    def _preflight_request_window(self, request: ModelCallRequest) -> None:
        """直通出口的上下文预检（与 ``step`` 同一口径；无窗口配置时跳过）。"""
        if self._context_window_tokens is None:
            return
        output_tokens = request.max_output_tokens or 0
        input_estimate = self._measure_call_request(
            request, output_tokens=output_tokens).input_tokens
        if input_estimate + output_tokens > self._context_window_tokens:
            raise ModelProviderFailureError(
                ModelProviderFailureKind.CONTEXT_OVERFLOW,
                reason="context_overflow_preflight")

    async def complete(self, request: ModelCallRequest) -> ModelCallResult:
        """单轮补全直通（管线内辅助步的显式出口）。

        供 ``ModelTextCompleter``（出发地歧义仲裁 / 行程叙述撰写）使用：
        复用 provider 的有界重试链，但**不经** ``step``——不带 Run 级
        wall-clock 预算、不做工具历史构造（请求方自带 ``tools=()``）。
        仍做上下文窗口预检；调用方对失败自有降级路径（仲裁回落"如实呈现
        歧义"、叙述回落确定性呈现），本方法不吞异常。
        """
        self._preflight_request_window(request)
        return await self._complete_with_retries(
            request, retry_key=request.run_id or "provider")

    def stream(self, request: ModelCallRequest):
        """流式单轮直通（叙述层：长输出的分块读取语义）。

        与 :meth:`complete` 同边界——不经 ``step``、不做工具历史构造；
        逐帧产出内层 provider 的规范化流事件（``ModelStreamTextDelta``/
        ``ModelStreamToolCall``/``ModelStreamDone``）。流式下读取超时只
        约束**分块间隔**而非整体解码时长，慢解码不再被误杀；终止校验
        （finish_reason 缺失 fail-closed）仍由 provider 承担。
        """
        async def _frames():
            self._preflight_request_window(request)
            async for frame in self._provider.stream(request):
                yield frame

        return _frames()

    async def aclose(self) -> None:
        """释放 provider 底层资源（幂等；所有权归构造方/工厂的调用方）。"""
        await self._provider.aclose()


# ── 显式生产构造入口 ────────────────────────────────────────────────────

_LOG = logging.getLogger(__name__)

_MISSING_CONFIG_MESSAGE = (
    "canonical 模型 provider 未配置（LLM_* 全缺）；"
    "生产装配必须显式调用本工厂并提供完整配置"
)


def build_canonical_production_model(
    env: Mapping[str, str] | None = None,
    *,
    limits: RuntimeLimitsConfig,
    tool_catalog: ToolCatalog | None = None,
    client: httpx.AsyncClient | None = None,
) -> ProviderRuntimeModel:
    """唯一显式的 canonical 生产模型构造入口。

    - 由显式生产装配或 dev_server 调用，统一读取 ``LLM_*``；
      import、普通组合根与 Harness 不自动创建网络 client；
    - 配置全缺 → :class:`CanonicalLlmConfigError`（不静默构造、不回退）；
    - ``limits`` 必填：单次调用超时不得超过 Run 墙钟截止
      （``RuntimeLimitsConfig`` 是 Run 级限制唯一 owner，本工厂把
      per-call 超时约束在其之下，不另起无界限制）；
    - 失败路径不留泄漏 client：注入 ``client`` 所有权归调用方；自建
      client 在构造失败时立即关闭。
    """
    config = load_canonical_llm_config(env)
    if config is None:
        raise CanonicalLlmConfigError(_MISSING_CONFIG_MESSAGE)
    if config.timeout_seconds > limits.wall_clock_deadline_seconds:
        raise CanonicalLlmConfigError(
            "单次模型调用超时不得超过 Run 墙钟截止 "
            f"（{config.timeout_seconds}s > "
            f"{limits.wall_clock_deadline_seconds}s）"
        )
    # 全部可失败校验在创建 client 之前完成：client 创建之后的所有构造步骤
    # 均为纯赋值，不存在"构造失败泄漏 client"的路径（同步工厂内不做
    # asyncio.run 等事件循环操作——调用方可能在运行中的 loop 里调用）。
    if config.max_retries < 0 or config.retry_backoff_seconds <= 0:
        raise CanonicalLlmConfigError("模型重试参数非法（已被配置层拒绝）")
    # base_url 以 /responses 结尾视为 Responses 端点：走 ResponsesTransport。
    # 两种传输都支持流式；LLM_STREAMING=0 时才关闭。
    is_responses = config.base_url.rstrip("/").endswith("/responses")
    transport_cls = ResponsesTransport if is_responses else OpenAICompatibleTransport
    effective_streaming = config.streaming
    # reasoning_effort 仅在 chat/completions wire 注入（Responses wire 的
    # reasoning 字段形状不同，未验证前不下发）。
    reasoning_effort = None if is_responses else config.reasoning_effort
    transport = transport_cls(
        base_url=config.base_url,
        api_key=config.api_key,
        timeout_seconds=config.timeout_seconds,
        client=client,
    )
    provider = OpenAICompatibleProvider(
        transport, model_name=config.model,
        temperature=config.temperature, max_tokens=config.max_tokens,
        enable_thinking=config.enable_thinking,
        reasoning_effort=reasoning_effort,
    )
    # 模型能力配置（与业务任务预算分离）：业务只给可见内容预算，能力层
    # 负责叠加隐藏推理预留、执行 provider 硬上限并供上下文预算派生使用。
    reasoning_output = (
        config.reasoning_reserve_tokens > 0
        or config.enable_thinking is True
        or (config.reasoning_effort is not None
            and config.enable_thinking is not False)
    )
    capabilities = ModelCapabilities(
        context_window_tokens=config.context_window_tokens,
        max_output_tokens=config.max_tokens,
        reasoning_output=reasoning_output,
        reasoning_reserve_tokens=config.reasoning_reserve_tokens,
        reasoning_effort=config.reasoning_effort,
        request_timeout_seconds=config.timeout_seconds,
    )
    # fallback 独立能力：缺省已由配置层继承主模型值；显式键则反映异构
    # fallback 的窗口/输出/推理口径。构造独立 ModelCapabilities 对象，绝不
    # 与主模型共享（共享会让 fallback 预检沿用主模型窗口而误放行/截断）。
    fb_max = (config.fallback_max_tokens if config.fallback_max_tokens is not None
              else config.max_tokens)
    fb_window = (config.fallback_context_window_tokens
                 if config.fallback_context_window_tokens is not None
                 else config.context_window_tokens)
    fb_effort = (config.fallback_reasoning_effort
                 if config.fallback_reasoning_effort is not None
                 else config.reasoning_effort)
    fb_reserve = (config.fallback_reasoning_reserve_tokens
                  if config.fallback_reasoning_reserve_tokens is not None
                  else config.reasoning_reserve_tokens)
    fb_reasoning_output = (
        fb_reserve > 0
        or config.enable_thinking is True
        or (fb_effort is not None and config.enable_thinking is not False)
    )
    fallback_capabilities = ModelCapabilities(
        context_window_tokens=fb_window,
        max_output_tokens=fb_max,
        reasoning_output=fb_reasoning_output,
        reasoning_reserve_tokens=fb_reserve,
        reasoning_effort=fb_effort,
        request_timeout_seconds=config.timeout_seconds,
    )
    # 仅在显式开启时构造令牌桶（默认关 = 零对象、零开销）。
    rate_limiter = None
    if config.rate_limit_enabled:
        from langchain_core.rate_limiters import InMemoryRateLimiter

        rate_limiter = InMemoryRateLimiter(
            requests_per_second=config.rate_limit_rps,
            check_every_n_seconds=0.05,
            max_bucket_size=config.rate_limit_burst,
        )
    # LLM_FALLBACK_MODEL 非空 → 同 transport（同 base_url/key/client，
    # 仅换 model 名）构造次模型（自身不带 fallback/breaker，不级联）；熔断
    # 器挂主模型（只统计可降级类别）。
    from .middlewares.error_resilience import ProviderCircuitBreaker

    breaker = ProviderCircuitBreaker(
        threshold=config.breaker_threshold,
        recovery_seconds=config.breaker_recovery_seconds)
    fallback_model = None
    if config.fallback_model:
        # reasoning_effort 仅在 chat/completions wire 注入，fallback 同口径。
        fb_wire_effort = None if is_responses else fb_effort
        fallback_provider = OpenAICompatibleProvider(
            transport, model_name=config.fallback_model,
            temperature=config.temperature, max_tokens=fb_max,
            enable_thinking=config.enable_thinking,
            reasoning_effort=fb_wire_effort,
        )
        fallback_model = ProviderRuntimeModel(
            fallback_provider,
            tool_catalog=tool_catalog,
            max_questions_per_batch=int(getattr(
                limits, "interaction_max_questions_per_batch", 4)),
            max_retries=config.max_retries,
            retry_backoff_seconds=config.retry_backoff_seconds,
            retry_max_delay_seconds=config.retry_max_delay_seconds,
            retry_jitter=config.retry_jitter,
            use_streaming=effective_streaming,
            context_window_tokens=fb_window,
            # 主模型和备用模型共享同一端点及调用限额。
            rate_limiter=rate_limiter,
            capabilities=fallback_capabilities,
        )
    return ProviderRuntimeModel(
        provider,
        tool_catalog=tool_catalog,
        max_questions_per_batch=int(getattr(
            limits, "interaction_max_questions_per_batch", 4)),
        max_retries=config.max_retries,
        retry_backoff_seconds=config.retry_backoff_seconds,
        retry_max_delay_seconds=config.retry_max_delay_seconds,
        retry_jitter=config.retry_jitter,
        use_streaming=effective_streaming,
        context_window_tokens=config.context_window_tokens,
        rate_limiter=rate_limiter,
        fallback_model=fallback_model,
        breaker=breaker,
        static_prompt_reminder=config.static_prompt_reminder,
        capabilities=capabilities,
    )
