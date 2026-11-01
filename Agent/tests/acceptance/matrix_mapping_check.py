# -*- coding: utf-8 -*-
"""校验 248 矩阵的逐条映射（``matrix_mapping/*.yaml``）。

用途（8.0.1 中档）：机器只能统计“源表有没有写测试起点”；这里校验人工映射层
是否**每条都落地**、载体文件是否真实存在、状态取值是否合法，并输出覆盖统计。

纪律（对应 ``matrix_mapping/README.md``）：
- 248 条必须全覆盖，缺一条即失败；
- ``carrier`` 属于“有文件”的类别（contract/e2e/journey/architecture）时，
  ``target`` 必须是仓库内存在的路径——防止“写了载体但文件不存在”的空映射；
- ``current=covered`` 必须给出 ``evidence``（用例名/行号/命令），否则视为不合格。

用法（CWD=仓库根）::

    python -m Agent.tests.acceptance.matrix_mapping_check [--json]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

import yaml

__all__ = ["check", "main"]

ROOT = Path(__file__).resolve().parents[3]
MAPPING_DIR = Path(__file__).resolve().parent / "matrix_mapping"
CARRIERS = {"contract", "e2e", "journey", "holdout", "live", "review",
            "architecture", "manual"}
FILE_CARRIERS = {"contract", "e2e", "journey", "architecture"}
STATES = {"covered", "partial", "missing", "manual"}


def _expected_ids() -> list[str]:
    from Agent.tests.acceptance.build_matrix_map import build_map

    return [entry.entry_id for entry in build_map()]


def check() -> dict:
    expected = _expected_ids()
    files = sorted(p for p in MAPPING_DIR.glob("*.yaml"))
    problems: list[str] = []
    rows: list[dict] = []
    seen: dict[str, str] = {}
    for path in files:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        group = data.get("group") or path.stem
        if group != path.stem:
            problems.append(f"{path.name}: group={group} 与文件名不一致")
        for item in data.get("entries") or []:
            entry_id = item.get("id")
            if not entry_id:
                problems.append(f"{path.name}: 有缺少 id 的条目")
                continue
            if entry_id in seen:
                problems.append(f"{entry_id}: 在 {seen[entry_id]} 与 {path.name} 重复")
                continue
            seen[entry_id] = path.name
            carrier = item.get("carrier") or data.get("carrier_default")
            target = item.get("target") or ""
            current = item.get("current")
            if carrier not in CARRIERS:
                problems.append(f"{entry_id}: carrier 非法 {carrier!r}")
            if current not in STATES:
                problems.append(f"{entry_id}: current 非法 {current!r}")
            if not (item.get("assertion") or "").strip():
                problems.append(f"{entry_id}: 缺 assertion（判定口径）")
            if carrier in FILE_CARRIERS:
                if not target:
                    problems.append(f"{entry_id}: carrier={carrier} 但缺 target")
                elif not (ROOT / target).exists():
                    problems.append(f"{entry_id}: target 不存在 {target}")
            if current == "covered":
                evidence = (item.get("evidence") or "").strip()
                if not evidence:
                    problems.append(f"{entry_id}: current=covered 但缺 evidence")
                elif not re.search(
                        r"test_[a-z0-9_]+|步骤|scenario|--name|Test[A-Z]"
                        r"|\.test\.(js|cjs|py)|pytest|passed", evidence):
                    # 防"evidence: 待补充"这类空证据通过（审核 2026-11-01 P2）。
                    problems.append(f"{entry_id}: evidence 未指向具体用例/步骤：{evidence[:40]}")
            if carrier == "manual" and not (item.get("note") or "").strip():
                problems.append(f"{entry_id}: carrier=manual 但缺 note（写清抽检方式）")
            rows.append({"id": entry_id, "group": entry_id.split("-")[0],
                         "carrier": carrier, "target": target,
                         "current": current, "note": item.get("note", "")})
    missing = [entry_id for entry_id in expected if entry_id not in seen]
    unknown = [entry_id for entry_id in seen if entry_id not in expected]
    if missing:
        problems.append(f"缺少 {len(missing)} 条映射：{', '.join(missing[:10])}"
                        + ("…" if len(missing) > 10 else ""))
    if unknown:
        problems.append(f"多出 {len(unknown)} 条不存在的编号：{', '.join(unknown[:10])}")
    by_current = Counter(row["current"] for row in rows)
    by_carrier = Counter(row["carrier"] for row in rows)
    by_group: dict[str, Counter] = {}
    for row in rows:
        by_group.setdefault(row["group"], Counter())[row["current"]] += 1
    return {
        "expected": len(expected),
        "mapped": len(rows),
        "by_current": dict(by_current),
        "by_carrier": dict(by_carrier),
        "by_group": {key: dict(value) for key, value in sorted(by_group.items())},
        "problems": problems,
        "files": [path.name for path in files],
    }


def _print(report: dict) -> None:
    print(f"矩阵条目 {report['expected']}；已映射 {report['mapped']}")
    print("状态分布：" + json.dumps(report["by_current"], ensure_ascii=False))
    print("载体分布：" + json.dumps(report["by_carrier"], ensure_ascii=False))
    print("\n分组：")
    for group, counts in report["by_group"].items():
        print(f"  {group}: " + json.dumps(counts, ensure_ascii=False))
    if report["problems"]:
        print(f"\n问题 {len(report['problems'])} 条：")
        for problem in report["problems"]:
            print("  - " + problem)
    else:
        print("\n映射完整：248 条全部落地，载体文件均存在。")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验 248 矩阵逐条映射")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)
    report = check()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print(report)
    return 0 if not report["problems"] else 1


if __name__ == "__main__":  # pragma: no cover - CLI
    sys.exit(main())
