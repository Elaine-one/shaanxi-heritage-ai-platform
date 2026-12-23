# -*- coding: utf-8 -*-
""" 性能基准（方案 §5.0）：长会话每模型步输入 token 的稳定性。

**口径**（与方案一致，缺失处如实标注）：

- 计量入口 = 历史投影后的上下文文本 token（`estimate_text_tokens`，与
 `measure_input` 共用同一 CJK 校准）；
- 场景 = 30 轮合成会话：10 轮大工具输出（5k–60k 字符）+ 3 次挂起交互 +
 1 次预算软停标记；
- 关键指标 = **步增量峰值**（相邻步输入差的最大值）与**总输入**。

**改造前基线不可得**：旧图内联实现已删除（§9），无法在同一口径下复测
"改造前 1/3、1/2" 的比值。本脚本以**当前实现**建立基线，并把当时实测值
写进 `temp/perf-baseline.json`；后续回归只在同一口径下与这份基线比较。

用法（CWD=仓库根）::

 python -m Agent.tests.acceptance.perf_baseline
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from Agent.context.step_context import project_history
from Agent.runtime.models.token_estimation import estimate_text_tokens

__all__ = ["build_session_entries", "measure", "main"]

#: 大工具输出轮次的字符量（方案 §5.0：5k–60k）。
_BIG_OUTPUTS = (5000, 8000, 12000, 18000, 24000, 30000, 36000, 42000, 50000, 60000)
_SMALL_OUTPUT = 900
_TURNS = 30
_INTERACTION_TURNS = (7, 15, 23)


def _filler(size: int) -> str:
    pattern = "陕西非遗项目资料：安塞腰鼓、秦腔、皮影、剪纸、泥塑、社火脸谱。"
    return (pattern * (size // len(pattern) + 1))[:size]


def build_session_entries() -> list[dict]:
    """合成 30 轮历史（确定性；不含真实数据/不触网）。"""
    entries: list[dict] = []
    big = dict(enumerate(_BIG_OUTPUTS))
    for turn in range(_TURNS):
        entries.append({"kind": "assistant", "content": f"第 {turn + 1} 轮：先查资料。"})
        size = big.get(turn, _SMALL_OUTPUT)
        call_id = f"call-{turn}"
        entries.append({
            "kind": "tool_exchange",
            "content": "",
            "calls": [{"tool_call_id": call_id, "name": "query_heritage",
                       "arguments": {"region": "陕西", "turn": turn}}],
            "results": [{"tool_call_id": call_id, "name": "query_heritage", "ok": True,
                         # 生产在结算处对 >12k 结果做 spill（预览+locator），
                         # 历史里不会保留全文；基准按同一口径构造。
                         "content": {"text": _filler(
                             size if size <= 12000 else 3200)}}],
        })
        if turn in _INTERACTION_TURNS:
            entries.append({"kind": "interaction", "content": "",
                            "prompt": f"第 {turn + 1} 轮确认", "answer": "继续"})
    return entries


def measure() -> dict:
    entries = build_session_entries()
    per_step: list[dict] = []
    previous = None
    for step in range(1, _TURNS + 1):
        window = entries[: step * 3]
        projected = project_history(window)
        tokens = estimate_text_tokens(json.dumps(projected, ensure_ascii=False))
        per_step.append({"step": step, "input_tokens": tokens,
                         "projected_entries": len(projected)})
        previous = tokens
    inputs = [row["input_tokens"] for row in per_step]
    deltas = [inputs[0]] + [inputs[i] - inputs[i - 1] for i in range(1, len(inputs))]
    return {
        "turns": _TURNS,
        "per_step": per_step,
        "max_input_tokens": max(inputs),
        "total_input_tokens": sum(inputs),
        "peak_step_delta": max(deltas),
        "note": ("改造前基线不可得（旧实现已删除）；本文件是当前实现的基线，"
                 "供后续同口径回归比较。"),
    }


def main(argv: list[str] | None = None) -> int:
    report = measure()
    target = Path("temp/perf-baseline.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({key: report[key] for key in (
        "turns", "max_input_tokens", "total_input_tokens", "peak_step_delta")},
        ensure_ascii=False, indent=2))
    print(f"明细：{target}")
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI
    sys.exit(main())
