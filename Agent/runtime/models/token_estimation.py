# -*- coding: utf-8 -*-
"""Token 估算的单一入口。

本模块是唯一的 CJK 校准来源：所有"这段文本大概多少 token"的判断都经
``is_cjk``/``count_cjk``，避免两套判定域各自漂移。

保留两个口径（用途不同，取整方向不同，由契约测试冻结）：

- :func:`estimate_wire_tokens`——wire payload 的保守估算，用于输入预留门
  （provider 调用前的硬门槛）与历史体量估算。非 CJK 部分向上取整
  （``ceil(n/4)``），宁可多算不可少算，防止预算被低估后超窗。
- :func:`estimate_text_tokens`——消息/上下文文本的估算，用于上下文装配
  裁剪。非 CJK 部分向下取整且至少 1（``max(1, n//4)``），保持裁剪判定
  稳定。

两者只差非 CJK 部分的取整方向；CJK 判定（``ord(char) >= 0x2E80``，含
中日韩标点与全角形式）完全一致。CJK 标点/全角字符按 1 token/字计。
"""
from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "CJK_MIN_CODEPOINT",
    "ContextBudgetSpec",
    "count_cjk",
    "estimate_text_tokens",
    "estimate_wire_tokens",
    "is_cjk",
    "resolve_context_budgets",
]

#: CJK 判定下界：U+2E80 起（CJK 部首补充、标点、假名、汉字、全角形式等）。
CJK_MIN_CODEPOINT = 0x2E80


def is_cjk(char: str) -> bool:
    """单个字符是否按"1 token/字"计价（CJK 及全角标点）。"""
    return bool(char) and ord(char[0]) >= CJK_MIN_CODEPOINT


def count_cjk(text: str) -> int:
    """文本中按 1 token/字计价的字符数。"""
    return sum(1 for char in text if ord(char) >= CJK_MIN_CODEPOINT)


def estimate_wire_tokens(text: str) -> int:
    """wire payload 的保守 token 估算（CJK 1 token/字，其余 ceil(1/4)）。

    不能拿 UTF-8 字节数当 token：中文约 3 字节/字，会把同一请求的规模高估
    数倍，使预留门在几步内误判 ``RUN_LIMIT_EXCEEDED``。字符口径对中文
    模型略偏保守，足以覆盖分词差异；输出上限与固定安全余量由调用方另行
    相加。
    """
    if not text:
        return 0
    cjk = count_cjk(text)
    other = len(text) - cjk
    return cjk + ((other + 3) // 4 if other else 0)


@dataclass(frozen=True)
class ContextBudgetSpec:
    """各层上下文预算的单一来源（窗口派生，缺省为现行上限）。"""

    history_tokens: int
    recent_tokens: int
    chunk_tokens: int
    assembly_tokens: int
    project_characters: int
    #: 窗口扣除输出预留与安全余量后的可用量；供压缩策略收紧输出预算，
    #: 与 window−reserved−safety 公式同源，避免各层重复计算而漂移。
    available_tokens: int


#: 输出预留缺省（未指定模型能力时的保守默认，与单步上限封顶一致）。
_DEFAULT_RESERVED_OUTPUT_TOKENS = 16384


def resolve_context_budgets(
    context_window_tokens: int | None,
    *,
    reserved_output_tokens: int | None = None,
    safety_tokens: int = 4096,
) -> ContextBudgetSpec:
    """由模型窗口派生各层预算上限（纯函数，借鉴单一推导思路）。

    窗口未知时返回现行缺省上限（行为不变）。窗口已知时：
    ``available = 窗口 − 预留输出 − 安全余量``，各层取现行上限与
    available 的较小者；available 过小（< 8192）属配置不可能，
    fail-loud 而不是默默超窗。``reserved_output_tokens`` 为 ``None`` 时
    取保守缺省 16384；显式值（含 0）按实使用，供装配/压缩/投影同口径派生。
    """
    defaults = ContextBudgetSpec(
        history_tokens=16000, recent_tokens=4000, chunk_tokens=24000,
        assembly_tokens=32768, project_characters=24000,
        available_tokens=32768)  # 窗口未知的代表值（各层取缺省上限）
    if context_window_tokens is None:
        return defaults
    reserved = (_DEFAULT_RESERVED_OUTPUT_TOKENS
                if reserved_output_tokens is None else int(reserved_output_tokens))
    available = int(context_window_tokens) - reserved - int(safety_tokens)
    if available < 8192:
        raise ValueError(
            f"上下文窗口 {context_window_tokens} 扣除预留输出与安全余量后不足 8192，配置不合法")
    history = min(defaults.history_tokens, available)
    return ContextBudgetSpec(
        history_tokens=history,
        recent_tokens=min(defaults.recent_tokens, history // 4),
        chunk_tokens=min(defaults.chunk_tokens, available),
        assembly_tokens=min(defaults.assembly_tokens, available),
        project_characters=min(defaults.project_characters, available),
        available_tokens=available,
    )


def estimate_text_tokens(text: str) -> int:
    """消息/上下文文本的估算（CJK 1 token/字，其余 max(1, floor(1/4))）。

    与 :func:`estimate_wire_tokens` 的唯一差异是非 CJK 部分向下取整且至少
    1——上下文装配只需要稳定的相对大小，不需要为硬门槛留保守余量；向下
    取整也避免同一段文本在"裁剪判定"和"历史估算"之间来回抖动。

    兜底 ``max(1, …)`` 只在存在非 CJK 字符时生效：纯 CJK 文本不会被多加
    1，同时保持 "wire ≥ text" 的保守性关系。
    """
    if not text:
        return 0
    cjk = count_cjk(text)
    other = len(text) - cjk
    return cjk + (max(1, other // 4) if other else 0)
