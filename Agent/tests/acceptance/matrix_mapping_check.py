# -*- coding: utf-8 -*-
"""校验 248 矩阵的逐条映射（``matrix_mapping/*.yaml``）。

用途（8.0.1 中档）：机器只能统计“源表有没有写测试起点”；这里校验人工映射层
是否**每条都落地**、载体文件是否真实存在、状态取值是否合法，并输出覆盖统计。

纪律（对应 ``matrix_mapping/README.md``）：
- 248 条必须全覆盖，缺一条即失败；
- ``carrier`` 属于“有文件”的类别（contract/e2e/journey/architecture）时，
 ``target`` 必须是仓库内存在的路径——防止“写了载体但文件不存在”的空映射；
- ``current=covered`` 必须给出 ``evidence``（用例名/行号/命令），否则视为不合格；
- ``evidence`` 中明确引用的测试文件/测试符号必须真实存在：``xxx.py`` /
 ``xxx.test.cjs`` / ``xxx.test.mjs`` / ``xxx.js`` 文件引用按“仓根路径 →
 ``Agent/tests`` 相对路径 → 全仓文件名索引”解析；符号引用（``::`` 后的
 ``test_*`` / ``Test*`` 与独立 ``test_*`` 标识符）在归属文件（同条 evidence
 中该符号之前最近的文件引用）或全仓 ``.py`` 中查 ``def`` / ``class``；
 JS 测试文件只做文件级检查、不查符号。保守边界：中文粘连的标识符、纯中文
 散文词、参数化后缀 ``[...]`` 与 ``::`` 后的非 test 字段名不纳入符号检查；
 ``note`` 属历史登记语义，不参与本校验。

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

# evidence 引用存在性校验（保守解析，见模块 docstring 边界）
_EVIDENCE_FILE_ROOTS = ("Agent", "backend", "frontend", "scripts")
_EVIDENCE_SKIP_DIRS = {".venv", "venv", ".git", "__pycache__",
                       "node_modules", ".pytest_cache"}
_FILE_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_/.\-])"
    r"((?:\.{1,2}/)?(?:[A-Za-z0-9_.\-]+/)*[A-Za-z0-9_.\-]+"
    r"\.(?:py|test\.cjs|test\.mjs|js))"
    r"(?![A-Za-z0-9_])"
)
_COLON_SYM_RE = re.compile(r"::((?:test_[a-z0-9_]+|Test[A-Za-z0-9_]*))(?![A-Za-z0-9_])")
_BARE_TEST_RE = re.compile(
    r"(?<![A-Za-z0-9_.\-\u4e00-\u9fff])test_[a-z0-9_]+"
    r"(?![A-Za-z0-9_.\-\u4e00-\u9fff])"
)


def _expected_ids() -> list[str]:
    from Agent.tests.acceptance.build_matrix_map import build_map

    return [entry.entry_id for entry in build_map()]


def _build_repo_file_index() -> dict[str, list[str]]:
    """仓库内 .py/.js/.cjs/.mjs 文件名 → 相对路径列表（跳过依赖/缓存目录）。"""
    index: dict[str, list[str]] = {}
    for base in _EVIDENCE_FILE_ROOTS:
        root = ROOT / base
        if not root.exists():
            continue
        for path in root.rglob("*"):
            relative = path.relative_to(ROOT)
            if any(part in _EVIDENCE_SKIP_DIRS for part in relative.parts):
                continue
            if path.is_file() and path.suffix in {".py", ".js", ".cjs", ".mjs"}:
                index.setdefault(path.name, []).append(relative.as_posix())
    return index


def _resolve_file_ref(ref: str, index: dict[str, list[str]]) -> bool:
    """按仓根 / Agent/tests 相对 / 全仓 basename 索引解析 evidence 文件引用。"""
    if ref.startswith(("Agent/", "backend/", "frontend/", "scripts/")):
        return (ROOT / ref).is_file()
    if "/" in ref:
        if (ROOT / ref).is_file() or (ROOT / "Agent" / "tests" / ref).is_file():
            return True
        name = ref.rsplit("/", 1)[-1]
        return any(hit.endswith("/" + ref) for hit in index.get(name, []))
    return bool(index.get(ref))


def _read_defined_symbols(path: Path, cache: dict[str, set[str]]) -> set[str]:
    key = path.as_posix()
    if key not in cache:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        names = set(re.findall(
            r"^\s*(?:async\s+)?def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", text, re.M))
        names.update(re.findall(
            r"^\s*class\s+([A-Za-z_][A-Za-z0-9_]*)\b", text, re.M))
        cache[key] = names
    return cache[key]


def _extract_evidence_refs(evidence: str):
    """提取 evidence 的 (文件引用列表, [(符号名, 归属文件或 None)])。"""
    file_matches = list(_FILE_REF_RE.finditer(evidence))
    file_refs = [match.group(1) for match in file_matches]
    file_spans = [(match.start(), match.end()) for match in file_matches]
    file_positions = [(match.start(), match.group(1)) for match in file_matches]

    def in_file_span(position: int) -> bool:
        return any(start <= position < end for start, end in file_spans)

    def nearest_file(position: int):
        owner = None
        for start, ref in file_positions:
            if start < position:
                owner = ref
            else:
                break
        return owner

    symbols: list[tuple[str, str | None]] = []
    seen: set[tuple[str, str | None]] = set()
    for match in _COLON_SYM_RE.finditer(evidence):
        if in_file_span(match.start()):
            continue
        item = (match.group(1), nearest_file(match.start()))
        if item not in seen:
            seen.add(item)
            symbols.append(item)
    for match in _BARE_TEST_RE.finditer(evidence):
        if in_file_span(match.start()):
            continue
        item = (match.group(0), nearest_file(match.start()))
        if item not in seen:
            seen.add(item)
            symbols.append(item)
    return file_refs, symbols


def _evidence_existence_problems(
    entry_id: str,
    evidence: str,
    index: dict[str, list[str]],
    symbol_cache: dict[str, set[str]],
    global_symbols: list[set[str] | None],
) -> list[str]:
    """检查单条 evidence 的文件/符号引用是否存在。"""
    problems: list[str] = []
    file_refs, symbols = _extract_evidence_refs(evidence)
    reported_files: set[str] = set()
    for ref in file_refs:
        if ref in reported_files:
            continue
        if not _resolve_file_ref(ref, index):
            reported_files.add(ref)
            problems.append(f"{entry_id}: evidence 引用文件不存在 {ref}")

    def owner_paths(owner: str) -> list[Path]:
        if owner.startswith(("Agent/", "backend/", "frontend/", "scripts/")):
            return [ROOT / owner]
        if "/" in owner:
            return [ROOT / owner, ROOT / "Agent" / "tests" / owner]
        return [ROOT / relative for relative in index.get(owner, [])]

    reported_symbols: set[str] = set()
    for name, owner in symbols:
        if owner is not None and owner.endswith((".js", ".cjs", ".mjs")):
            continue  # JS 测试文件只做文件级检查
        if owner is not None:
            if not _resolve_file_ref(owner, index):
                continue  # 文件问题已报，避免级联
            candidates = [path for path in owner_paths(owner) if path.is_file()]
            if not any(name in _read_defined_symbols(path, symbol_cache)
                       for path in candidates):
                if name not in reported_symbols:
                    reported_symbols.add(name)
                    problems.append(f"{entry_id}: evidence 引用符号不存在 {name}")
        else:
            if global_symbols[0] is None:
                all_names: set[str] = set()
                for relative in (
                        rel for paths in index.values() for rel in paths):
                    if relative.endswith(".py"):
                        all_names |= _read_defined_symbols(ROOT / relative, symbol_cache)
                global_symbols[0] = all_names
            if name not in global_symbols[0] and name not in reported_symbols:
                reported_symbols.add(name)
                problems.append(f"{entry_id}: evidence 引用符号不存在 {name}")
    return problems


def check() -> dict:
    expected = _expected_ids()
    files = sorted(p for p in MAPPING_DIR.glob("*.yaml"))
    problems: list[str] = []
    rows: list[dict] = []
    seen: dict[str, str] = {}
    file_index = _build_repo_file_index()
    symbol_cache: dict[str, set[str]] = {}
    global_symbols: list[set[str] | None] = [None]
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
                    # 防"evidence: 待补充"这类空证据通过（审核 ）。
                    problems.append(f"{entry_id}: evidence 未指向具体用例/步骤：{evidence[:40]}")
            evidence_text = (item.get("evidence") or "").strip()
            if evidence_text:
                problems.extend(_evidence_existence_problems(
                    entry_id, evidence_text, file_index, symbol_cache,
                    global_symbols))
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
        print("\n映射完整：248 条全部落地，载体文件与 evidence 引用均存在。")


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
