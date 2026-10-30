# -*- coding: utf-8 -*-
"""Token 估算的单一入口（T1-1）。

本模块是**唯一的 CJK 校准来源**：所有"这段文本大概多少 token"的判断都经
``is_cjk``/``count_cjk``，避免两套判定域各自漂移。

保留两个**口径**（用途不同，数值差异是有意的、由契约测试冻结）：

- :func:`estimate_wire_tokens`——wire payload 的保守估算，用于**输入预留门**
  （provider 调用前的硬门槛）与历史体量估算。非 CJK 部分向上取整
  （``ceil(n/4)``），宁可多算不可少算，防止预算被低估后超窗。
- :func:`estimate_text_tokens`——消息/上下文文本的估算，用于**上下文装配
  裁剪**。非 CJK 部分向下取整且至少 1（``max(1, n//4)``），与历史行为一致
  （迁移前 ``v1_context._estimate_tokens`` 的口径）。

两者只在**非 CJK 部分的取整方向**上不同；CJK 判定（``ord(char) >= 0x2E80``，
含中日韩标点与全角形式）完全一致。历史差异（旧实现用 U+4E00–U+9FFF）
已随本模块统一：CJK 标点/全角字符现在按 1 token/字计——真实分词器通常
也如此，旧口径会低估。
"""
from __future__ import annotations

__all__ = [
    "CJK_MIN_CODEPOINT",
    "count_cjk",
    "estimate_text_tokens",
    "estimate_wire_tokens",
    "is_cjk",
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

    不能拿 UTF-8 字节数当 token：中文约 3 字节/字，实测同一请求字节口径
    估算 50,163 而 provider 返回 prompt_tokens 12,854（约 4 倍），使 12 万
    普通段预算在 2–3 步内就被预留门误判为 ``RUN_LIMIT_EXCEEDED``。字符
    口径对中文模型略偏保守（真实分词常 <1 token/字），足以覆盖分词差异；
    输出上限与固定安全余量由调用方另行相加。
    """
    if not text:
        return 0
    cjk = count_cjk(text)
    other = len(text) - cjk
    return cjk + ((other + 3) // 4 if other else 0)


def estimate_text_tokens(text: str) -> int:
    """消息/上下文文本的估算（CJK 1 token/字，其余 max(1, floor(1/4))）。

    与 :func:`estimate_wire_tokens` 的唯一差异是非 CJK 部分向下取整且至少
    1——上下文装配只需要稳定的相对大小，不需要为硬门槛留保守余量；保持
    向下取整也避免同一段文本在"裁剪判定"和"历史估算"之间来回抖动。

    兜底 ``max(1, …)`` **只在存在非 CJK 字符时生效**：迁移前的实现无条件
    取 ``max(1, …)``，纯 CJK 文本会被多加 1（"陕西非遗"算 5 而非 4），既
    偏高又破坏"wire ≥ text"的保守性关系。本次统一时修正。
    """
    if not text:
        return 0
    cjk = count_cjk(text)
    other = len(text) - cjk
    return cjk + (max(1, other // 4) if other else 0)
