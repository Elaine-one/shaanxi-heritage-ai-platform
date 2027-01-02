# -*- coding: utf-8 -*-
"""v1.0 运行时限制配置 — 唯一配置归属边界。

约束：
- Loop 必须具备 configuration key：最大 model steps、最大 tool rounds、
  wall-clock deadline、model-token budget、单 tool timeout、retry limit、
  retry backoff；
- 安全上限（model steps / tool rounds / wall-clock / token budget /
  tool timeout / retry limit）必须显式配置；**生产环境不存在无限制默认值**；
- 缺失或非法 limit 时，启动配置校验必须失败；
- 事件保留窗口一并在此定义。

归属原则：本模块是运行时限制配置的**唯一**读取入口；模型配置由 canonical
model provider 单独读取 ``LLM_*``。环境变量键名以 ``AGENT_RUN_`` /
``AGENT_*`` 为前缀。
"""

from __future__ import annotations

import os
from typing import Final, Mapping

from pydantic import BaseModel, ConfigDict, Field, ValidationError

__all__ = [
    "CHECKPOINT_DB_ENV",
    "RUNTIME_LIMIT_ENV_KEYS",
    "RUNTIME_LIMIT_STRING_ENV_KEYS",
    "RuntimeLimitsConfig",
    "RuntimeLimitsError",
    "load_runtime_limits",
    "validate_context_window",
    "validate_runtime_limits",
    "for_testing",
]

#: SQLite checkpoint 文件路径环境变量名（组件级默认：未配置=内存 saver；
#: 持久化组合根对缺失该配置 fail-closed，必须显式配置）。
CHECKPOINT_DB_ENV = "AGENT_CHECKPOINT_DB"

# 环境变量键名 → 字段名的唯一映射（配置归属的唯一事实表）。
RUNTIME_LIMIT_ENV_KEYS: Final[dict[str, str]] = {
    "AGENT_RUN_MAX_MODEL_STEPS": "max_model_steps",
    "AGENT_RUN_MAX_TOOL_ROUNDS": "max_tool_rounds",
    "AGENT_RUN_MAX_PLANNING_TOOL_ROUNDS": "max_planning_tool_rounds",
    "AGENT_RUN_WALL_CLOCK_SECONDS": "wall_clock_deadline_seconds",
    "AGENT_RUN_TOKEN_BUDGET": "model_token_budget",
    "AGENT_RUN_PLANNING_TOKEN_BUDGET": "planning_token_budget",
    "AGENT_RUN_TOOL_TIMEOUT_SECONDS": "tool_timeout_seconds",
    "AGENT_RUN_TOOL_RETRY_LIMIT": "tool_retry_limit",
    "AGENT_RUN_TOOL_RETRY_BACKOFF_SECONDS": "tool_retry_backoff_seconds",
    "AGENT_RUN_EVENT_RETENTION_SECONDS": "event_retention_seconds",
}


#: 可选调优键（缺失时用字段的有界默认值；提供了就必须合法）。
RUNTIME_LIMIT_TUNING_ENV_KEYS: Final[dict[str, str]] = {
    "AGENT_TOOL_RETRY_FACTOR": "tool_retry_factor",
    "AGENT_TOOL_RETRY_MAX_DELAY_SECONDS": "tool_retry_max_delay_seconds",
    "AGENT_LOOP_DETECT_WARN": "loop_detect_warn",
    "AGENT_LOOP_DETECT_HARD": "loop_detect_hard",
    "AGENT_LOOP_DETECT_FREQ_WARN": "loop_detect_freq_warn",
    "AGENT_LOOP_DETECT_FREQ_HARD": "loop_detect_freq_hard",
    "AGENT_TOOL_SPILL_THRESHOLD_CHARS": "tool_spill_threshold_chars",
    "AGENT_TOOL_SPILL_FALLBACK_CHARS": "tool_spill_fallback_chars",
    # 跨 Thread 持久计数上限（四类；全 0=不启用——这些是"会话总量
    # 护栏"，不是 Run 安全上限，故允许 0 表示关闭）。
    "AGENT_THREAD_MAX_MODEL_STEPS": "thread_max_model_steps",
    "AGENT_THREAD_MAX_TOOL_ROUNDS": "thread_max_tool_rounds",
    "AGENT_THREAD_MAX_INTERACTION_ROUNDS": "thread_max_interaction_rounds",
    "AGENT_THREAD_MAX_QUESTIONS": "thread_max_questions",
    # 多问题批量 ask 的两道护栏（每批题数 / 每 Run 题数）。
    "AGENT_INTERACTION_MAX_QUESTIONS_PER_BATCH": "interaction_max_questions_per_batch",
    "AGENT_INTERACTION_MAX_QUESTIONS_PER_RUN": "interaction_max_questions_per_run",
    # 知识图谱熔断（与 provider 熔断语义相同，阈值独立）。
    "AGENT_KG_BREAKER_THRESHOLD": "kg_breaker_threshold",
    "AGENT_KG_BREAKER_OPEN_SECONDS": "kg_breaker_open_seconds",
}


#: 字符串型调优键：**不经 float 解析**、原样透传给字段（合法性由字段
#: 消费方的 fail-closed 解析器负责，如 ``parse_overrides``）；与数值键
#: 分表是加载器的分派依据。
RUNTIME_LIMIT_STRING_ENV_KEYS: Final[dict[str, str]] = {
    "AGENT_LOOP_DETECT_OVERRIDES": "loop_detect_overrides",
}


class RuntimeLimitsError(ValueError):
    """运行时限制配置缺失或非法（禁止静默回退默认值）。"""


class RuntimeLimitsConfig(BaseModel):
    """有界执行循环与事件的全部限制值。

    安全上限字段均为必填且**无默认值**——这是"生产不存在无限制默认值"的
    直接实现：缺失任何安全上限键都会在构造时抛出 ``ValidationError``。
    调优字段（退避曲线、循环检测、spill、Thread 计数、多问题批次、图谱
    熔断）带**有界默认值**，不影响"是否允许无限执行"。

    ``model_token_budget`` **必须为正数**：它由执行内核每步累加后
    与预算比较，``0`` 会让配置加载失败（不是"不限制"）。需要放宽时填一个
    足够大的正整数，不要填 0。

    ``planning_token_budget`` 是本类唯一的**可选**字段：普通对话段用
    ``model_token_budget``；一旦该 Run 出现规划/攻略工具调用
    （start_planning / update_draft / refresh_working_itinerary /
    报告保存工具），本段改用更高预算，避免普通问答被长任务的
    高额度"惯坏"，也避免长任务被问答额度砍断。缺省 ``None`` = 沿用
    ``model_token_budget``（向后兼容既有部署）。

    ``max_planning_tool_rounds`` 与其他安全上限同为必填：环境漏配时失败，
    不得静默回退到某个规划轮数默认值。

    测试环境请使用 :func:`for_testing` 工厂获取显式测试值。
    """

    model_config = ConfigDict(frozen=True)

    max_model_steps: int = Field(gt=0, description="单 Run 最大模型步数")
    max_tool_rounds: int = Field(gt=0, description="单 Run 最大工具轮数")
    max_planning_tool_rounds: int = Field(
        gt=0, description="规划/攻略 Run 最大工具轮数",
    )
    wall_clock_deadline_seconds: int = Field(gt=0, description="单 Run 墙钟截止")
    model_token_budget: int = Field(
        gt=0,
        description="单段（ask_user 恢复之间）模型 token 预算，必须为正数"
        "（0 会让 Run 首步即失败）",
    )
    planning_token_budget: int | None = Field(
        default=None,
        gt=0,
        description="出现规划/攻略工具调用后的单段 token 预算；None=沿用 "
        "model_token_budget",
    )
    context_window_tokens: int | None = Field(
        default=None,
        gt=0,
        description="模型上下文窗口（token）；None=各层用缺省上限，"
        "已知窗口时装配/压缩/投影预算由 resolve_context_budgets 派生",
    )
    tool_timeout_seconds: int = Field(gt=0, description="单工具执行超时")
    tool_retry_limit: int = Field(gt=0, description="单工具最大重试次数")
    tool_retry_backoff_seconds: int = Field(gt=0, description="重试退避基数秒")
    # 退避曲线的两个调优项。与上面的安全上限不同：**带界默认值**
    # 而不是必填——它们只影响重试节奏，不影响"是否允许无限执行"；且缺省
    # 值时行为是有限且确定的（2 倍指数、60 秒封顶），不存在"无限制默认"。
    tool_retry_factor: float = Field(default=2.0, gt=1.0, description="指数退避倍率")
    tool_retry_max_delay_seconds: float = Field(
        default=60.0, gt=0, description="单次重试等待上限（秒）")
    # 循环检测阈值。同上：带界默认值，不影响安全上限（步数/预算仍在必填
    # 字段强制校验）；阈值可按工具覆盖（AGENT_LOOP_DETECT_OVERRIDES）。
    loop_detect_warn: int = Field(default=3, ge=1, description="同一调用集警告阈值")
    loop_detect_hard: int = Field(default=5, ge=1, description="同一调用集硬停阈值")
    loop_detect_freq_warn: int = Field(default=30, ge=1, description="同工具频率警告阈值")
    loop_detect_freq_hard: int = Field(default=50, ge=1, description="同工具频率硬停阈值")
    loop_detect_overrides: str = Field(
        default="", description="按工具阈值覆盖（JSON；fail-closed 解析）")
    # 工具输出落盘外置阈值。threshold=0 表示关闭 spill（模型始终
    # 见全量，"关配置即回内联"）；fallback 只在落盘失败降级硬截断时生效。
    tool_spill_threshold_chars: int = Field(
        default=12000, ge=0,
        description="单条工具结果落盘阈值（字符）；0=关闭落盘外置")
    tool_spill_fallback_chars: int = Field(
        default=30000, ge=1,
        description="落盘失败时硬截断上限（字符）；须 ≥ threshold")
    # 跨 Thread 持久执行计数上限（0=不启用；新 Run 创建时拦截）。
    thread_max_model_steps: int = Field(
        default=0, ge=0, description="单个 Thread 累计模型步数上限（0=不启用）")
    thread_max_tool_rounds: int = Field(
        default=0, ge=0, description="单个 Thread 累计工具轮数上限（0=不启用）")
    thread_max_interaction_rounds: int = Field(
        default=0, ge=0, description="单个 Thread 累计问答轮数上限（0=不启用）")
    thread_max_questions: int = Field(
        default=0, ge=0, description="单个 Thread 累计提问数上限（0=不启用）")
    # 多问题批量 ask 的两道护栏。
    interaction_max_questions_per_batch: int = Field(
        default=4, ge=1, description="单次 ask_user 批次的题数上限（挂起前拦截）")
    interaction_max_questions_per_run: int = Field(
        default=16, ge=1, description="单个 Run 累计提问数上限（挂起前拦截）")
    # 知识图谱断路器（连续失败阈值 / 开窗秒数）。
    kg_breaker_threshold: int = Field(
        default=3, ge=1, description="图谱连续失败熔断阈值")
    kg_breaker_open_seconds: int = Field(
        default=60, ge=1, description="图谱熔断开窗秒数")
    event_retention_seconds: int = Field(
        gt=0,
        description=(
            "Runtime Event 保留窗口。"
            "**当前无自动清理消费者**：事件只增不删，本值仅作声明与运维参考。"
            "需要真正裁剪时由运维脚本按时间窗清理（不得在读取路径上静默丢弃）。"
        ),
    )


def load_runtime_limits(
    env: Mapping[str, str] | None = None,
) -> RuntimeLimitsConfig:
    """从环境读取运行时限制配置（配置读取的唯一归属入口）。

    Args:
        env: 显式环境映射（测试注入用）；缺省读取 ``os.environ``。

    Raises:
        RuntimeLimitsError: 任一键缺失、非整数或非法——缺失/非法 limit
            必须失败，禁止静默回退默认值。token 预算同样必须为正数：
            ``0`` 在配置构造期即失败，不进入 Run。
    """
    source = os.environ if env is None else env
    kwargs: dict[str, int | float] = {}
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
    # 可选调优键：允许浮点；非法值同样 fail-closed，不静默回退。
    for env_key, field_name in RUNTIME_LIMIT_TUNING_ENV_KEYS.items():
        raw = source.get(env_key)
        if raw is None:
            continue  # 缺省 = 用字段自带的有界默认值
        try:
            kwargs[field_name] = float(raw)
        except ValueError as exc:
            raise RuntimeLimitsError(
                f"{env_key} 必须是数字字符串，收到: {raw!r}"
            ) from exc
    # 字符串型调优键：原样透传，不做数值解析。
    for env_key, field_name in RUNTIME_LIMIT_STRING_ENV_KEYS.items():
        raw = source.get(env_key)
        if raw is None:
            continue
        kwargs[field_name] = raw
    # 模型窗口与 LLM 配置同源（LLM_CONTEXT_WINDOW_TOKENS）：可选键，
    # 缺省不填（None）；提供了则必须是正整数，非法 fail-closed。
    window_raw = source.get("LLM_CONTEXT_WINDOW_TOKENS")
    if window_raw is not None:
        try:
            kwargs["context_window_tokens"] = int(window_raw)
        except ValueError as exc:
            raise RuntimeLimitsError(
                f"LLM_CONTEXT_WINDOW_TOKENS 必须是正整数字符串，收到: {window_raw!r}"
            ) from exc
    try:
        config = RuntimeLimitsConfig(**kwargs)
    except ValidationError as exc:
        raise RuntimeLimitsError(
            f"运行时限制配置缺失或非法（缺失键={sorted(set(RUNTIME_LIMIT_ENV_KEYS.values()) - set(kwargs))}）: {exc}"
        ) from exc
    validate_runtime_limits(config)
    return config


#: 上下文窗口可行性常量（与 resolve_context_budgets 同口径）。
_CONTEXT_SAFETY_TOKENS = 4096
_CONTEXT_MIN_AVAILABLE_TOKENS = 8192
#: 未指定模型能力时输出预留的保守下限：按 0 预留只校验窗口能否容纳
#: "安全余量 + 可用下限"，真实预留由组合根经模型能力派生后二次校验。
_CONTEXT_RESERVED_MINIMAL_TOKENS = 0


def validate_context_window(
    window_tokens: int | None, reserved_output_tokens: int = 0, *,
    label: str = "LLM_CONTEXT_WINDOW_TOKENS",
) -> None:
    """窗口可行性单一校验：扣除输出预留与安全余量后须保留可用下限。"""
    reserved = int(reserved_output_tokens)
    if reserved < 0:
        raise RuntimeLimitsError("输出预留不得为负数")
    if window_tokens is None:
        return
    available = int(window_tokens) - reserved - _CONTEXT_SAFETY_TOKENS
    if available < _CONTEXT_MIN_AVAILABLE_TOKENS:
        raise RuntimeLimitsError(
            f"{label} 过小：扣除输出预留与安全余量后不足可用下限")


def validate_runtime_limits(
    config: RuntimeLimitsConfig, *,
    reserved_output_tokens: int | None = None,
) -> None:
    """跨字段限制的显式校验入口（``load_runtime_limits`` 末尾调用）。

    字段级约束已排除负值与"无界默认"；跨字段规则（如 spill 阈值与循环
    检测 warn/hard 的相对关系）在此集中实现，避免分散到各消费方。

    ``reserved_output_tokens`` 为模型能力派生的真实输出预留：组合根在模型
    构造后传入做一次真实能力校验（fail-loud）；配置加载阶段未指定模型时按
    ``_CONTEXT_RESERVED_MINIMAL_TOKENS`` 保守下限校验，避免小输出模型（如
    LLM_MAX_TOKENS=4096）被旧 16384 硬编码误拒，又不放宽为不校验。
    """
    if (config.max_model_steps <= 0 or config.max_tool_rounds <= 0
            or config.max_planning_tool_rounds <= 0):
        raise ValueError("loop 上限必须为正数（不存在无限制默认值）")
    if config.tool_timeout_seconds <= 0 or config.tool_retry_limit <= 0:
        raise ValueError("tool timeout/retry 上限必须为正数")
    if (config.planning_token_budget is not None
            and config.planning_token_budget <= 0):
        raise ValueError("规划 token 预算必须为正数（否则等同于不限）")
    # 窗口可行性：扣除输出预留与安全余量后可用量须 ≥ 可用下限，
    # 与 resolve_context_budgets 的 fail-loud 下限同口径。
    reserved = (_CONTEXT_RESERVED_MINIMAL_TOKENS
                if reserved_output_tokens is None
                else int(reserved_output_tokens))
    validate_context_window(config.context_window_tokens, reserved)
    if config.tool_spill_fallback_chars < config.tool_spill_threshold_chars:
        raise RuntimeLimitsError("spill 硬截断上限不得小于落盘阈值")
    # 循环检测基准阈值同理：hard < warn 会让首次重复直接硬停，越过覆盖
    # 条目的校验直接作用于基准值。抛 RuntimeLimitsError：启动入口只捕获
    # 该类型，裸 ValueError 会甩出原始 traceback。
    if (config.loop_detect_hard < config.loop_detect_warn
            or config.loop_detect_freq_hard < config.loop_detect_freq_warn):
        raise RuntimeLimitsError("循环检测 hard 阈值不得小于 warn 阈值")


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
        tool_retry_factor=2.0,
        tool_retry_max_delay_seconds=60.0,
        event_retention_seconds=3600,
    )
