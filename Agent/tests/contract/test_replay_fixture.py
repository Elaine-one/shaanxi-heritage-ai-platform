# -*- coding: utf-8 -*-
"""冻结回放夹具的最小完整性契约（不调用模型/网络）。"""

from __future__ import annotations

import json
from pathlib import Path

FIXTURE = (Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "replay"
           / "smoke.jsonl")


def test_replay_fixture_is_parseable_and_has_both_channels():
    rows = [json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines()
            if line.strip()]
    assert rows, "夹具为空"
    kinds = {row.get("kind") for row in rows}
    assert {"model", "tool"} <= kinds, kinds
    model_rows = [row for row in rows if row.get("kind") == "model"]
    assert all("response" in row for row in model_rows)
    # 每个模型响应必须可重放的最小形状：content 为字符串
    assert all(isinstance((row["response"] or {}).get("content", ""), str)
               for row in model_rows)


def test_replay_fixture_contains_a_tool_round():
    rows = [json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines()
            if line.strip()]
    tools = [row for row in rows if row.get("kind") == "tool"]
    assert tools, "夹具缺少工具边界记录"
    assert all({"name", "result"} <= set(row) for row in tools)
