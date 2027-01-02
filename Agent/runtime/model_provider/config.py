# -*- coding: utf-8 -*-
"""运行时模型 provider 配置（fail-closed；全缺 = 能力缺席）。

自 ``Agent/runtime/model_provider.py`` 配置段原样迁移。
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from Agent.core.contracts.limits import (
    RuntimeLimitsError,
    validate_context_window,
)
from Agent.core.llm_defaults import PROVIDER_DEFAULTS
from Agent.runtime.models.model_capabilities import CONTENT_STEP_CAP_TOKENS

__all__ = [
    "CANONICAL_LLM_ENV_KEYS",
    "SUPPORTED_LLM_PROVIDER_KIND",
    "CanonicalLlmConfig",
    "CanonicalLlmConfigError",
    "load_canonical_llm_config",
]


# ── 配置（fail-closed；全缺 = 能力缺席） ────────────────────────────────

#: 运行时模型配置的环境变量键 → 字段名（配置归属的唯一事实表）。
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
    """运行时模型 provider 配置缺失/非法（fail-closed，绝不静默回退）。"""


@dataclass(frozen=True)
class CanonicalLlmConfig:
    """运行时模型 provider 显式配置（统一 LLM_*；运行参数有明确默认值）。"""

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
    observe_model_input: bool = False


def _is_blank(value: Any) -> bool:
    return not isinstance(value, str) or not value.strip()


def load_canonical_llm_config(
    env: Mapping[str, str] | None = None,
) -> CanonicalLlmConfig | None:
    """fail-closed 解析 ``LLM_*`` 配置。

    - LLM 主配置全缺 → ``None``（运行时模型能力缺席，组合根以此判定，不构造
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
    observation = str(source.get("AGENT_OBSERVE_MODEL_INPUT", "0")).strip()
    if observation not in {"0", "1"}:
        raise CanonicalLlmConfigError("AGENT_OBSERVE_MODEL_INPUT 只能是 0 或 1")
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
        observe_model_input=observation == "1",
    )
