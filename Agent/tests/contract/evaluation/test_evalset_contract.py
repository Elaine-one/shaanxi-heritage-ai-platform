# -*- coding: utf-8 -*-
"""意图评估集（intent_v1）默认门结构契约：格式、计数与覆盖不变量。

只验证资产结构与覆盖（可解析、案数下限、字段齐备、族覆盖、冻结时间
锚点），**不做语义断言、不调用模型**——期望语义的正确性由独立构建
（见 schema.md 来源说明）与独立的真实模型评估负责，不在此重复。
"""

from __future__ import annotations

import json
from pathlib import Path

EVALSET_DIR = (
    Path(__file__).resolve().parents[2] / "evaluation" / "evalsets" / "intent_v1"
)

# 冻结锚点：评估集 today 只能取这些北京日历日（覆盖平日/周末参照/
# 跨年边界/已过期月日等表达场景），新增锚点须显式扩展本集合。
TODAY_ANCHORS = {"2026-12-19", "2027-01-15", "2026-06-30", "2027-03-05"}

MIN_SINGLE = 179
MIN_MULTI = 24
MIN_REPORT = 15

SINGLE_FAMILIES = set(range(1, 12))  # single 的 11 个表达族
MIN_CASES_PER_FAMILY = 12


def _load_jsonl(name: str) -> list[dict]:
    path = EVALSET_DIR / name
    assert path.is_file(), f"缺少评估集文件: {path}"
    rows: list[dict] = []
    with path.open(encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:  # noqa: TRY300 - 逐行定位
                raise AssertionError(
                    f"{name} 第 {line_no} 行不是合法 JSON: {exc}"
                ) from exc
    assert rows, f"{name} 为空"
    return rows


def _assert_frozen_anchors(todays: set[str], label: str) -> None:
    unknown = todays - TODAY_ANCHORS
    assert not unknown, f"{label} 出现冻结锚点之外的 today: {sorted(unknown)}"


def _assert_unique_ids(rows: list[dict], label: str) -> None:
    ids = [row["id"] for row in rows]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    assert not duplicates, f"{label} 存在重复 id: {duplicates}"


def test_single_jsonl_structure_and_coverage():
    rows = _load_jsonl("single.jsonl")
    assert len(rows) >= MIN_SINGLE

    for row in rows:
        assert isinstance(row.get("id"), str) and row["id"], f"缺 id: {row}"
        assert isinstance(row.get("utterance"), str) and row["utterance"].strip()
        assert isinstance(row.get("today"), str)
        assert isinstance(row.get("family"), int)
        expected = row.get("expected")
        assert isinstance(expected, dict), f"{row['id']} 缺 expected"
        propositions = expected.get("propositions")
        assert isinstance(propositions, list), f"{row['id']} propositions 非列表"
        assert isinstance(expected.get("failure_class_hint"), str) \
            and expected["failure_class_hint"], f"{row['id']} 缺 failure_class_hint"

    _assert_unique_ids(rows, "single")

    family_counts: dict[int, int] = {}
    for row in rows:
        family_counts[row["family"]] = family_counts.get(row["family"], 0) + 1
    missing = SINGLE_FAMILIES - set(family_counts)
    assert not missing, f"single 缺少表达族覆盖: {sorted(missing)}"
    thin = {f: n for f, n in family_counts.items() if n < MIN_CASES_PER_FAMILY}
    assert not thin, f"single 每族须 ≥{MIN_CASES_PER_FAMILY} 案，不足: {thin}"

    _assert_frozen_anchors({row["today"] for row in rows}, "single")
    # 冻结锚点不是摆设：四个锚点都必须实际出现在用例中。
    used = {row["today"] for row in rows}
    assert used == TODAY_ANCHORS, f"single 未覆盖全部冻结锚点，缺: {TODAY_ANCHORS - used}"


def test_multi_jsonl_structure():
    rows = _load_jsonl("multi.jsonl")
    assert len(rows) >= MIN_MULTI

    for row in rows:
        assert isinstance(row.get("id"), str) and row["id"]
        turns = row.get("turns")
        assert isinstance(turns, list) and turns, f"{row['id']} 缺 turns"
        for index, turn in enumerate(turns):
            assert isinstance(turn.get("user"), str) and turn["user"].strip(), \
                f"{row['id']} 第 {index + 1} 轮缺 user"
            after = turn.get("after_turn_expected")
            assert isinstance(after, dict), \
                f"{row['id']} 第 {index + 1} 轮缺 after_turn_expected"
            assert isinstance(after.get("fields"), dict), \
                f"{row['id']} 第 {index + 1} 轮 after_turn_expected 缺 fields"
            assert isinstance(after.get("must_retain"), list), \
                f"{row['id']} 第 {index + 1} 轮 after_turn_expected 缺 must_retain"
        # 每条链至少一处跨轮保留期望（多轮资产的核心结构价值）。
        retained = any(turn["after_turn_expected"]["must_retain"] for turn in turns)
        assert retained, f"{row['id']} 全链无 must_retain 期望"
        assert isinstance(row.get("expected_final"), dict) and row["expected_final"], \
            f"{row['id']} 缺 expected_final"

    _assert_unique_ids(rows, "multi")
    _assert_frozen_anchors({row["today"] for row in rows}, "multi")


def test_report_jsonl_readiness_and_generation_quality():
    rows = _load_jsonl("report.jsonl")
    assert len(rows) >= MIN_REPORT

    kinds = {row.get("kind") for row in rows}
    assert "readiness" in kinds, "report 缺就绪类案例"
    assert "generation_quality" in kinds, "report 缺生成质量类案例"

    for row in rows:
        assert isinstance(row.get("id"), str) and row["id"]
        assert isinstance(row.get("request"), str) and row["request"].strip()
        if row["kind"] == "readiness":
            expected = row.get("expected")
            assert isinstance(expected, dict), f"{row['id']}（readiness）缺 expected"
            assert isinstance(expected.get("readiness"), str) and expected["readiness"], \
                f"{row['id']} 缺 readiness 判定"
            assert isinstance(expected.get("blocking_reasons"), list), \
                f"{row['id']} 缺 blocking_reasons"
        else:
            # 生成质量类以检查点表达（无 expected.readiness）。
            checkpoints = row.get("checkpoints")
            assert isinstance(checkpoints, list) and checkpoints, \
                f"{row['id']}（{row.get('kind')}）缺 checkpoints"
            for checkpoint in checkpoints:
                assert isinstance(checkpoint.get("type"), str) and checkpoint["type"], \
                    f"{row['id']} 检查点缺 type"
                assert isinstance(checkpoint.get("description"), str) \
                    and checkpoint["description"].strip(), \
                    f"{row['id']} 检查点缺 description"

    _assert_unique_ids(rows, "report")
    _assert_frozen_anchors({row["today"] for row in rows}, "report")
