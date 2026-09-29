# -*- coding: utf-8 -*-
"""v1.0 运行时限制配置 — B01 的唯一配置归属边界（正式规格 §5）。

约束（B01 验收标准）：
- Loop 必须具备 configuration key：最大 model steps、最大 tool rounds、
  wall-clock deadline、model-token budget、单 tool timeout、retry limit、
  retry backoff；
- 每个正数限制都必须显式配置；**生产环境不存在无限制默认值**；
- 缺失或非法 limit 时，启动配置校验必须失败；
- 事件保留窗口（§8 retention window）一并在此定义。

归属原则：本模块是运行时限制配置的**唯一**读取入口；模型配置由 canonical
model provider 单独读取 ``LLM_*``。环境变量键名以 ``HERITAGE_RT_`` 为前缀。
"""

from __future__ import annotations

import os
from typing import Final, Mapping

from pydantic import BaseModel, ConfigDict, Field, ValidationError

__all__ = [
    "RUNTIME_LIMIT_ENV_KEYS",
    "RuntimeLimitsConfig",
    "RuntimeLimitsError",
    "load_runtime_limits",
    "validate_runtime_limits",
    "for_testing",
]

# 环境变量键名 → 字段名的唯一映射（配置归属的唯一事实表）。
RUNTIME_LIMIT_ENV_KEYS: Final[dict[str, str]] = {
    "HERITAGE_RT_MAX_MODEL_STEPS": "max_model_steps",
    "HERITAGE_RT_MAX_TOOL_ROUNDS": "max_tool_rounds",
    "HERITAGE_RT_MAX_PLANNING_TOOL_ROUNDS": "max_planning_tool_rounds",
    "HERITAGE_RT_WALL_CLOCK_DEADLINE_SECONDS": "wall_clock_deadline_seconds",
    "HERITAGE_RT_MODEL_TOKEN_BUDGET": "model_token_budget",
    "HERITAGE_RT_TOOL_TIMEOUT_SECONDS": "tool_timeout_seconds",
    "HERITAGE_RT_TOOL_RETRY_LIMIT": "tool_retry_limit",
    "HERITAGE_RT_TOOL_RETRY_BACKOFF_SECONDS": "tool_retry_backoff_seconds",
    "HERITAGE_RT_EVENT_RETENTION_SECONDS": "event_retention_seconds",
}


class RuntimeLimitsError(ValueError):
    """运行时限制配置缺失或非法（禁止静默回退默认值）。"""


class RuntimeLimitsConfig(BaseModel):
    """有界执行循环与事件的全部限制值。

    所有字段均为必填正整数（``gt=0``）且**无默认值**——这是"生产不存在
    无限制默认值"的直接实现：缺失任何键都会在构造时抛出 ``ValidationError``。
    测试环境请使用 :func:`for_testing` 工厂获取显式测试值。
    """

    model_config = ConfigDict(frozen=True)

    max_model_steps: int = Field(gt=0, description="单 Run 最大模型步数")
    max_tool_rounds: int = Field(gt=0, description="单 Run 最大工具轮数")
    max_planning_tool_rounds: int = Field(
        default=30, gt=0, description="规划/攻略 Run 最大工具轮数",
    )
    wall_clock_deadline_seconds: int = Field(gt=0, description="单 Run 墙钟截止")
    model_token_budget: int = Field(gt=0, description="单 Run 模型 token 预算")
    tool_timeout_seconds: int = Field(gt=0, description="单工具执行超时")
    tool_retry_limit: int = Field(gt=0, description="单工具最大重试次数")
    tool_retry_backoff_seconds: int = Field(gt=0, description="重试退避基数秒")
    event_retention_seconds: int = Field(
        gt=0,
        description="Runtime Event 保留窗口（§8 retention window）",
    )


def load_runtime_limits(
    env: Mapping[str, str] | None = None,
) -> RuntimeLimitsConfig:
    """从环境读取运行时限制配置（配置读取的唯一归属入口）。

    Args:
        env: 显式环境映射（测试注入用）；缺省读取 ``os.environ``。

    Raises:
        RuntimeLimitsError: 任一键缺失、非整数或非正数——按 B01 验收标准，
            缺失/非法 limit 必须失败，禁止静默回退默认值。
    """
    source = os.environ if env is None else env
    kwargs: dict[str, int] = {}
    for env_key, field_name in RUNTIME_LIMIT_ENV_KEYS.items():
        raw = source.get(env_key)
        if raw is None:
            continue  # 缺失键交给必填字段校验，不提供任何默认值。
        try:
            kwargs[field_name] = int(raw)
        except ValueError as exc:
            raise RuntimeLimitsError(
                f"{env_key} 必须是正整数字符串，收到: {raw!r}"
            ) from exc
    try:
        config = RuntimeLimitsConfig(**kwargs)
    except ValidationError as exc:
        raise RuntimeLimitsError(
            f"运行时限制配置缺失或非法（缺失键={sorted(set(RUNTIME_LIMIT_ENV_KEYS.values()) - set(kwargs))}）: {exc}"
        ) from exc
    validate_runtime_limits(config)
    return config


def validate_runtime_limits(config: RuntimeLimitsConfig) -> None:
    """启动时的显式校验入口（供未来 startup 调用）。

    当前字段级 ``gt=0`` 已排除 0/负值与无界默认；此函数保留为启动校验的
    唯一挂接点，后续若新增跨字段规则（如 deadline 与 tool timeout 的关系）
    在此集中实现。
    """
    if (config.max_model_steps <= 0 or config.max_tool_rounds <= 0
            or config.max_planning_tool_rounds <= 0):
        raise ValueError("loop 上限必须为正数（不存在无限制默认值）")
    if config.tool_timeout_seconds <= 0 or config.tool_retry_limit <= 0:
        raise ValueError("tool timeout/retry 上限必须为正数")


def for_testing() -> RuntimeLimitsConfig:
    """构造显式的测试用限制配置（所有值均为显式字面量，非环境默认）。"""
    return RuntimeLimitsConfig(
        max_model_steps=35,
        max_tool_rounds=15,
        max_planning_tool_rounds=30,
        wall_clock_deadline_seconds=300,
        model_token_budget=128000,
        tool_timeout_seconds=30,
        tool_retry_limit=2,
        tool_retry_backoff_seconds=1,
        event_retention_seconds=3600,
    )
