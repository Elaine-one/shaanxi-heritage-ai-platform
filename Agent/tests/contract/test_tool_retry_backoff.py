# -*- coding: utf-8 -*-
"""T1-2 契约：工具重试退避曲线（指数 + 确定性抖动 + 硬封顶）。

锁定的语义：
1. 指数增长：第 n 次重试等待 ``initial * factor ** (n-1)``（抖动前）；
2. 抖动范围 0.75–1.25，且**同一 (key, attempt) 恒定**（不依赖全局 RNG，
   测试与回放可复现）；
3. 抖动后截断到 ``max_delay``——硬上界恰为配置值；
4. 指数退避只在 ``descriptor.retryable`` 时生效（非 retryable 工具不重试，
   由既有 ``limit = retry_limit if retryable else 0`` 保证）。
"""
from __future__ import annotations

import pytest

from Agent.core.contracts.limits import RuntimeLimitsConfig, for_testing, load_runtime_limits
from Agent.runtime.tools import retry_delay_seconds


def test_exponential_growth_before_jitter():
    """无抖动包络：第 n 次等待落在 0.75–1.25 × initial×factor^(n-1)。"""
    for attempt in (1, 2, 3, 4):
        base = 1.0 * (2.0 ** (attempt - 1))
        got = retry_delay_seconds(attempt, initial=1.0, factor=2.0,
                                  max_delay=600.0, key="call-1")
        assert base * 0.75 <= got <= base * 1.25, (attempt, got, base)


def test_delay_is_deterministic_per_call():
    """同一调用 + 同一 attempt 必须得到同一延迟（可复现，不受全局随机影响）。"""
    first = [retry_delay_seconds(a, initial=1.0, factor=2.0, max_delay=60.0,
                                 key="call-abc") for a in range(1, 6)]
    second = [retry_delay_seconds(a, initial=1.0, factor=2.0, max_delay=60.0,
                                  key="call-abc") for a in range(1, 6)]
    assert first == second


def test_jitter_spreads_different_calls():
    """不同调用在同一 attempt 上应错开（避免并发工具同频重试）。"""
    values = {retry_delay_seconds(3, initial=1.0, factor=2.0, max_delay=60.0,
                                  key=f"call-{i}") for i in range(20)}
    assert len(values) > 5, values


def test_hard_cap_is_exactly_the_configured_value():
    """抖动后截断：任何 attempt 都不得超过 max_delay（硬上界）。"""
    for attempt in (8, 12, 20, 50):
        got = retry_delay_seconds(attempt, initial=1.0, factor=2.0,
                                  max_delay=60.0, key="call-cap")
        assert got <= 60.0, (attempt, got)


def test_attempt_zero_uses_initial():
    """attempt=0（理论上不 sleep）也返回有限值，不抛异常。"""
    got = retry_delay_seconds(0, initial=1.0, factor=2.0, max_delay=60.0, key="k")
    assert 0.75 <= got <= 1.25


def test_limits_expose_tuning_with_bounded_defaults():
    """两个调优键是**可选带界默认**（不是必填安全上限），且默认值有限。"""
    config = for_testing()
    assert config.tool_retry_factor == 2.0
    assert config.tool_retry_max_delay_seconds == 60.0
    # 缺省不填也能构造（必填校验只覆盖安全上限）
    fields = RuntimeLimitsConfig.model_fields
    assert fields["tool_retry_factor"].is_required() is False
    assert fields["tool_retry_max_delay_seconds"].is_required() is False
    assert fields["tool_retry_limit"].is_required() is True


def test_tuning_env_keys_parse_floats_and_fail_closed():
    """环境键支持浮点；非法值 fail-closed，不静默回退。"""
    base_env = {
        "AGENT_RUN_MAX_MODEL_STEPS": "35",
        "AGENT_RUN_MAX_TOOL_ROUNDS": "15",
        "AGENT_RUN_MAX_PLANNING_TOOL_ROUNDS": "30",
        "AGENT_RUN_WALL_CLOCK_SECONDS": "300",
        "AGENT_RUN_TOKEN_BUDGET": "128000",
        "AGENT_RUN_TOOL_TIMEOUT_SECONDS": "30",
        "AGENT_RUN_TOOL_RETRY_LIMIT": "2",
        "AGENT_RUN_TOOL_RETRY_BACKOFF_SECONDS": "1",
        "AGENT_RUN_EVENT_RETENTION_SECONDS": "3600",
    }
    config = load_runtime_limits({**base_env,
                                  "AGENT_TOOL_RETRY_FACTOR": "1.5",
                                  "AGENT_TOOL_RETRY_MAX_DELAY_SECONDS": "8"})
    assert config.tool_retry_factor == 1.5
    assert config.tool_retry_max_delay_seconds == 8.0

    from Agent.core.contracts.limits import RuntimeLimitsError
    with pytest.raises(RuntimeLimitsError):
        load_runtime_limits({**base_env, "AGENT_TOOL_RETRY_FACTOR": "abc"})
    with pytest.raises(RuntimeLimitsError):
        load_runtime_limits({**base_env, "AGENT_TOOL_RETRY_FACTOR": "0.5"})  # 必须 >1
