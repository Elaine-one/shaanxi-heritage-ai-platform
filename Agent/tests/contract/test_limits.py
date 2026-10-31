# -*- coding: utf-8 -*-
"""RuntimeLimitsConfig 测试（正式规格 §5 / B01 验收：缺失或非法 limit 时启动配置校验失败）。"""

import pytest
from pydantic import ValidationError

from Agent.core.contracts import (
    RUNTIME_LIMIT_ENV_KEYS,
    RuntimeLimitsConfig,
    RuntimeLimitsError,
    for_testing,
    load_runtime_limits,
    validate_runtime_limits,
)

REQUIRED_ENV_KEYS = sorted(RUNTIME_LIMIT_ENV_KEYS)


class TestConfigKeys:
    """配置键唯一归属：§5 的七项 loop 限制 + §8 事件保留窗口。"""

    def test_all_required_keys_declared(self):
        fields = {
            "max_model_steps", "max_tool_rounds", "max_planning_tool_rounds",
            "wall_clock_deadline_seconds",
            "model_token_budget", "tool_timeout_seconds", "tool_retry_limit",
            "tool_retry_backoff_seconds",
        }
        assert fields <= set(RUNTIME_LIMIT_ENV_KEYS.values())
        assert "event_retention_seconds" in RUNTIME_LIMIT_ENV_KEYS.values()

    def test_env_keys_prefixed_to_avoid_legacy_clash(self):
        """新配置键必须使用独立前缀，不得与旧 Config/memory_budget 键冲突。"""
        assert all(k.startswith("AGENT_RUN_") for k in RUNTIME_LIMIT_ENV_KEYS)


class TestProductionGuardrails:
    """生产环境不存在无限制默认值：缺失/非法必须失败。"""

    def test_missing_env_fails(self):
        with pytest.raises(RuntimeLimitsError):
            load_runtime_limits({})

    def test_partial_env_fails(self):
        env = {REQUIRED_ENV_KEYS[0]: "10"}
        with pytest.raises(RuntimeLimitsError, match="缺失键"):
            load_runtime_limits(env)

    def test_non_integer_fails(self):
        env = dict.fromkeys(REQUIRED_ENV_KEYS, "10")
        env["AGENT_RUN_MAX_MODEL_STEPS"] = "unlimited"
        with pytest.raises(RuntimeLimitsError, match="正整数"):
            load_runtime_limits(env)

    @pytest.mark.parametrize("bad", ["0", "-1"])
    def test_non_positive_fails(self, bad):
        env = dict.fromkeys(REQUIRED_ENV_KEYS, "10")
        env["AGENT_RUN_TOOL_RETRY_LIMIT"] = bad
        with pytest.raises(RuntimeLimitsError):
            load_runtime_limits(env)

    def test_zero_token_budget_fails_at_load(self):
        """token 预算 0 **不是**"不限制"：必须在加载期就失败，不留到 Run 首步。

        历史上本文件与模板注释曾写"0 = 不限制"，但执行处（graph_loop 每步
        累加后比较）从未实现该语义——填 0 会让每个 Run 在第一步即失败。这条
        守卫把语义钉在"必须为正数"上。
        """
        env = dict.fromkeys(REQUIRED_ENV_KEYS, "10")
        env["AGENT_RUN_TOKEN_BUDGET"] = "0"
        with pytest.raises(RuntimeLimitsError) as err:
            load_runtime_limits(env)
        assert "model_token_budget" in str(err.value)

    def test_valid_env_loads(self):
        env = dict.fromkeys(REQUIRED_ENV_KEYS, "10")
        config = load_runtime_limits(env)
        assert config.max_model_steps == 10
        assert config.event_retention_seconds == 10

    def test_planning_tool_rounds_has_no_hidden_default(self):
        """规划工具轮数与其他限制同权：缺键即失败，不得有静默默认值。

        该字段曾带 ``default=30``——与"所有字段必填且无默认值"的声明相悖，
        且漏配时不会失败而是静默按 30 运行。字段级与装载级各钉一次。
        """
        values = dict(
            max_model_steps=8, max_tool_rounds=8, wall_clock_deadline_seconds=300,
            model_token_budget=128000, tool_timeout_seconds=30,
            tool_retry_limit=2, tool_retry_backoff_seconds=1,
            event_retention_seconds=3600,
        )
        with pytest.raises(ValidationError):
            RuntimeLimitsConfig(**values)
        env = dict.fromkeys(REQUIRED_ENV_KEYS, "10")
        del env["AGENT_RUN_MAX_PLANNING_TOOL_ROUNDS"]
        with pytest.raises(RuntimeLimitsError, match="max_planning_tool_rounds"):
            load_runtime_limits(env)

    def test_for_testing_values_explicit(self):
        config = for_testing()
        assert config.max_model_steps > 0
        assert config.max_tool_rounds == 15
        assert config.max_planning_tool_rounds == 30
        assert config.tool_timeout_seconds > 0
        assert config.event_retention_seconds > 0


class TestDirectValidation:
    """字段级与启动校验入口。"""

    def test_zero_field_rejected_by_model(self):
        values = dict(
            max_model_steps=8, max_tool_rounds=8, wall_clock_deadline_seconds=300,
            max_planning_tool_rounds=30,
            model_token_budget=128000, tool_timeout_seconds=30,
            tool_retry_limit=2, tool_retry_backoff_seconds=1,
            event_retention_seconds=3600,
        )
        values["max_model_steps"] = 0
        with pytest.raises(ValidationError):
            RuntimeLimitsConfig(**values)

    def test_zero_token_budget_rejected_by_model(self):
        """字段级同一条语义：token 预算 0 非法（"0 = 不限制"已撤销）。"""
        values = dict(
            max_model_steps=8, max_tool_rounds=8, wall_clock_deadline_seconds=300,
            max_planning_tool_rounds=30,
            model_token_budget=0, tool_timeout_seconds=30,
            tool_retry_limit=2, tool_retry_backoff_seconds=1,
            event_retention_seconds=3600,
        )
        with pytest.raises(ValidationError):
            RuntimeLimitsConfig(**values)

    def test_validate_entry_point_accepts_valid(self):
        validate_runtime_limits(for_testing())

    def test_config_frozen(self):
        config = for_testing()
        with pytest.raises(ValidationError):
            config.max_model_steps = 99


class TestLoopDetectStringKeyAndCrossField:
    """组二审核 P1-6/P2-16/P2-b：overrides 环境链与基准阈值跨字段校验。"""

    _REQUIRED = {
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

    def test_overrides_string_key_loads_verbatim(self):
        import json

        raw = json.dumps({"query_heritage": {"warn": 6, "hard": 9}})
        config = load_runtime_limits({**self._REQUIRED,
                                      "AGENT_LOOP_DETECT_OVERRIDES": raw})
        assert config.loop_detect_overrides == raw  # 原样透传，不做数值解析

    def test_hard_below_warn_fails_startup_with_typed_error(self):
        with pytest.raises(RuntimeLimitsError):
            load_runtime_limits({**self._REQUIRED,
                                 "AGENT_LOOP_DETECT_HARD": "2"})

    def test_spill_cross_field_fails_typed(self):
        with pytest.raises(RuntimeLimitsError):
            load_runtime_limits({**self._REQUIRED,
                                 "AGENT_TOOL_SPILL_THRESHOLD_CHARS": "40000",
                                 "AGENT_TOOL_SPILL_FALLBACK_CHARS": "30000"})
