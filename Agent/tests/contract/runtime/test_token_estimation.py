# -*- coding: utf-8 -*-
""" 契约：token 估算单一入口与两口径差异表。

锁定的语义：
1. CJK 校准只有一个来源（``Agent.runtime.models.token_estimation``）——CJK 标点与
 全角字符（U+2E80 起）在**两个口径里都**按 1 token/字计价；旧实现
 （U+4E00–U+9FFF）会低估标点，已随统一修正。
2. 两个口径只在**非 CJK 部分的取整方向**上不同：wire 向上取整（保守，
 用于输入预留门），text 向下取整且至少 1（用于上下文裁剪，保持历史行为）。
3. ``Agent.runtime.model_provider.estimate_wire_tokens`` 必须仍是同一函数
 对象（19 处既有 import 面不破）。

差异表是**冻结契约**：任何一行变化都必须先在方案 里说明理由。
"""
from __future__ import annotations

import pytest

from Agent.runtime.model_provider import estimate_wire_tokens as reexported
from Agent.runtime.models.token_estimation import (
    CJK_MIN_CODEPOINT,
    count_cjk,
    estimate_text_tokens,
    estimate_wire_tokens,
    is_cjk,
    resolve_context_budgets,
)

#: (输入, wire, text, 说明)
DIFFERENCE_TABLE = [
    ("", 0, 0, "空串两口径都为 0（不得因 max(1) 兜底变 1）"),
    ("abcde", 2, 1, "非 CJK 5 字符：wire ceil(5/4)=2，text floor(5/4)=1"),
    ("abcd", 1, 1, "非 CJK 4 字符：两口径恰好一致"),
    ("陕西非遗", 4, 4, "纯 CJK 4 字：两口径一致（兜底只在有非 CJK 字符时生效）"),
    ("abc陕西", 3, 3, "3 非 CJK(1) + 2 CJK(2)：两口径一致"),
    ("，。", 2, 2, "CJK 标点按 1 token/字（统一后），无兜底加成"),
    ("ＡＢ", 2, 2, "全角字母 U+FF21 也在 CJK 域内"),
    ("a" * 100, 25, 25, "长 ASCII：100/4=25，两口径一致"),
]


def test_reexport_is_the_same_function():
    """provider 的再导出必须是同一对象，不能是第二份实现。"""
    assert reexported is estimate_wire_tokens


def test_cjk_calibration_is_single_source():
    """CJK 判定域：U+2E80 起；汉字/标点/全角/假名都算，ASCII 不算。"""
    assert CJK_MIN_CODEPOINT == 0x2E80
    for char in ("陕", "，", "。", "、", "Ａ", "あ", "㐀"):
        assert is_cjk(char), char
    for char in ("a", "Z", "0", " ", "\n", "-", "é"):
        assert not is_cjk(char), char
    assert count_cjk("abc陕西，。") == 4


@pytest.mark.parametrize("text,wire,text_tokens,why", DIFFERENCE_TABLE)
def test_difference_table_is_frozen(text, wire, text_tokens, why):
    """两口径差异表逐行冻结（数值变化必须改契约，不得静默漂移）。"""
    assert estimate_wire_tokens(text) == wire, f"wire 漂移：{why}"
    assert estimate_text_tokens(text) == text_tokens, f"text 漂移：{why}"


@pytest.mark.parametrize("text", [row[0] for row in DIFFERENCE_TABLE])
def test_wire_is_never_below_text(text):
    """保守性不变量：wire（硬门槛用）不得低于 text（裁剪用）。"""
    assert estimate_wire_tokens(text) >= estimate_text_tokens(text)


def test_cjk_punctuation_was_underestimated_before():
    """回归：旧 text 口径（U+4E00–U+9FFF）把 CJK 标点算成 0，统一后必须计价。"""
    text = "，。"
    old_chinese = sum(1 for ch in text if "一" <= ch <= "鿿")
    old_style = old_chinese + max(1, (len(text) - old_chinese) // 4)
    assert old_style == 1  # 旧口径：两个标点合计只算 1
    assert estimate_text_tokens(text) == 2  # 新口径：逐字计价


def test_pure_cjk_no_longer_gets_phantom_plus_one():
    """回归：旧实现无条件 max(1,…)，纯 CJK 文本被多加 1；统一时修正。"""
    for text in ("陕西非遗", "，。", "ＡＢ", "陕西"):
        assert estimate_text_tokens(text) == estimate_wire_tokens(text), text


def test_resolve_context_budgets_defaults_and_window_derivation():
    # 窗口未知：现行缺省上限不变。
    spec = resolve_context_budgets(None)
    assert (spec.history_tokens, spec.recent_tokens, spec.chunk_tokens,
            spec.assembly_tokens, spec.project_characters) == (16000, 4000, 24000, 32768, 24000)
    # 大窗口：各层维持缺省上限（派生只收紧、不放大）。
    spec = resolve_context_budgets(1048576)
    assert (spec.history_tokens, spec.recent_tokens, spec.chunk_tokens,
            spec.assembly_tokens, spec.project_characters) == (16000, 4000, 24000, 32768, 24000)
    # 小窗口：available = 32768-16384-4096 = 12288，各层按派生收紧。
    spec = resolve_context_budgets(32768)
    assert (spec.history_tokens, spec.recent_tokens, spec.chunk_tokens,
            spec.assembly_tokens, spec.project_characters) == (12288, 3072, 12288, 12288, 12288)
    assert spec.available_tokens == 12288
    # 配置不可能（可用量不足）fail-loud。
    with pytest.raises(ValueError):
        resolve_context_budgets(20000)


@pytest.mark.parametrize("window,reserved,available", [
    (32768, 16384, 12288),   # 保守缺省预留
    (32768, 4096, 24576),    # 小输出模型（LLM_MAX_TOKENS=4096）不再误拒
    (57344, 24576, 28672),   # 推理预留较大时按模型派生预留收紧
])
def test_resolve_context_budgets_reserved_is_single_source(window, reserved, available):
    """预留显式值（含小输出/大推理）由同一公式派生，available 冻结。"""
    spec = resolve_context_budgets(window, reserved_output_tokens=reserved)
    assert spec.available_tokens == available
    assert spec.assembly_tokens == min(32768, available)
    assert spec.history_tokens == min(16000, available)
    # 显式 0 预留按实使用（不被当作"未指定"回退到 16384）。
    assert resolve_context_budgets(32768, reserved_output_tokens=0).available_tokens == 28672
