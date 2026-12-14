# -*- coding: utf-8 -*-
"""测试资产盘点（只读，不删任何文件）。

回答三个问题（供人工决定清理范围）：

1. **每个测试文件覆盖的生产模块**：从 import 提取 `Agent.*` 模块，并检查这些
 模块是否仍被**非测试代码**引用（生产可达性）。
2. **疑似过期**：被测模块在生产代码中零引用（仅测试与被测模块自身引用），
 或该模块被标注为"仅迁移读取器/兼容投影"。
3. **替身风险**：测试内直接构造 store/executor/替身而非经生产装配的比例
 （启发式：出现 `object.__new__` / `SimpleNamespace` / 手写 `class Fake`/
 `_Stub` 的文件），这类是审核反复抓出"测试绿但生产不可达"的高发区。

**不自动删除任何东西**——输出 JSON + Markdown 供人工评审。

用法（CWD=仓库根）::

 python -m Agent.tests.acceptance.audit_tests # 打印摘要
 python -m Agent.tests.acceptance.audit_tests --json out.json
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path

__all__ = ["audit", "render_summary"]

REPO_ROOT = Path(__file__).resolve().parents[3]
AGENT_ROOT = REPO_ROOT / "Agent"
TEST_ROOT = AGENT_ROOT / "tests"
PROD_ROOTS = ("runtime", "core", "api_v1", "tools", "orchestration", "domain",
              "bootstrap", "infrastructure", "context", "prompts", "threads",
              # 运维/工具脚本同样是生产可达面（图谱同步管线经 scripts/ 驱动）
              "scripts", "knowledge", "personalization")

#: 已知"仅作为兼容/迁移保留"的模块（零生产引用是预期，不算过期）。
#: 当前无此类模块（旧图及其迁移读取器已删除，无存量兼容面）。
COMPAT_MODULES: set[str] = set()

_FAKE_PATTERNS = (
    "object.__new__", "SimpleNamespace(", "class Fake", "class _Fake",
    "class _Stub", "class _Inner", "lambda *a", "_make_loop(",
)


def _module_name(path: Path) -> str:
    """文件 → 点分模块名（Agent 包内）。"""
    rel = path.relative_to(REPO_ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _imports_of(path: Path) -> set[str]:
    """从测试文件提取 `Agent.*` 导入的模块名。"""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return set()
    modules: set[str] = set()

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module.startswith("Agent."):
                modules.add(node.module)
                for alias in node.names:
                    modules.add(f"{node.module}.{alias.name}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("Agent."):
                    modules.add(alias.name)
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    return modules


def _module_on_disk(name: str) -> Path | None:
    """解析模块名到文件（.py 或包 __init__.py）。"""
    base = REPO_ROOT / Path(*name.split("."))
    if base.with_suffix(".py").exists():
        return base.with_suffix(".py")
    if (base / "__init__.py").exists():
        return base / "__init__.py"
    return None


_PROD_TEXT_CACHE: list[str] | None = None


def _production_corpus() -> list[str]:
    """一次性载入生产代码全文（索引复用；避免逐模块遍历文件）。

    env 模板与本地 .env 一并纳入：工厂类能力经环境变量按 ``module:attr``
    字符串装配，其引用只出现在 env，不在 .py 文本里。.env 只读入内存做
    文本匹配，不输出、不落盘。
    """
    global _PROD_TEXT_CACHE
    if _PROD_TEXT_CACHE is None:
        texts: list[str] = []
        for root in PROD_ROOTS:
            directory = AGENT_ROOT / root
            if not directory.exists():
                continue
            for path in directory.rglob("*.py"):
                try:
                    texts.append(path.read_text(encoding="utf-8"))
                except OSError:
                    continue
        for template in (
            ".env.example", ".env.maintenance.example", ".env", ".env.maintenance",
        ):
            path = AGENT_ROOT / template
            if path.exists():
                try:
                    texts.append(path.read_text(encoding="utf-8"))
                except OSError:
                    continue
        _PROD_TEXT_CACHE = texts
    return _PROD_TEXT_CACHE


def _production_references(module_name: str) -> int:
    """生产代码（非 tests）中引用模块末段名的**文件计数**。"""
    short = module_name.split(".")[-1]
    if not short or short.startswith("_"):
        return 1  # 私有辅助名不作为可达性判据（保守视为可达）
    pattern = re.compile(rf"\b{re.escape(short)}\b")
    return sum(1 for text in _production_corpus() if pattern.search(text))


def _test_case_count(path: Path) -> int:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return 0
    return sum(1 for node in ast.walk(tree)
               if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
               and node.name.startswith("test_"))


def _fake_markers(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    return [marker for marker in _FAKE_PATTERNS if marker in text]


def audit() -> list[dict]:
    """逐测试文件产出盘点记录。"""
    records: list[dict] = []
    for path in sorted(TEST_ROOT.rglob("test_*.py")):
        modules = _imports_of(path)
        # 只统计**生产根目录**下的模块（排除测试间互相 import 的 helpers）
        prod_modules = {
            name for name in modules
            if name.split(".")[0] == "Agent"
            and len(name.split(".")) > 1
            and name.split(".")[1] in PROD_ROOTS
        }
        unreachable: list[str] = []
        compat: list[str] = []
        for module in sorted(prod_modules):
            if module in COMPAT_MODULES or module.rsplit(".", 1)[0] in COMPAT_MODULES:
                compat.append(module)
                continue
            references = _production_references(module)
            if references == 0:
                unreachable.append(module)
        records.append({
            "test_file": str(path.relative_to(REPO_ROOT)).replace("\\", "/"),
            "cases": _test_case_count(path),
            "prod_modules": sorted(prod_modules),
            "unreferenced_modules": unreachable,
            "compat_modules": compat,
            "fake_markers": _fake_markers(path),
            "suspicion": ("unreachable" if unreachable
                          else ("fake_heavy" if len(_fake_markers(path)) >= 2
                                else "")),
        })
    return records


def render_summary(records: list[dict]) -> str:
    total_cases = sum(item["cases"] for item in records)
    flagged = [item for item in records
               if item["suspicion"] in {"unreachable", "fake_heavy"}]
    unreachable = [item for item in records if item["unreferenced_modules"]]
    fake_heavy = [item for item in records
                  if item["suspicion"] == "fake_heavy"]
    lines = [
        "# 测试资产盘点（只读，未删任何文件）",
        "",
        f"- 测试文件：**{len(records)}**",
        f"- 用例（静态计数）：**{total_cases}**",
        f"- **被测模块生产零引用**：{len(unreachable)} 个文件",
        f"- **替身密度高（需人工判断是否改写）**：{len(fake_heavy)} 个文件",
        f"- 合计需人工复核：**{len(flagged)}** 个文件",
        "",
        "> 判定口径：\"生产零引用\"= 该测试 import 的生产模块在 "
        f"{'/'.join(PROD_ROOTS)} 中没有任何文本引用（已知兼容模块已"
        "排除）。\"替身密度高\"= 文件内命中 ≥2 个替身写法标记"
        "（`object.__new__`/`SimpleNamespace(`/`class Fake`/…）——这类是"
        "审核反复抓出\"测试绿但生产不可达\"的高发区，**应改写为经生产装配的"
        "用例，而非删除**。",
        "",
        "## 被测模块生产零引用（候选：过期 or 需补生产接线）",
        "",
    ]
    for item in unreachable:
        lines.append(f"### `{item['test_file']}`（{item['cases']} 用例）")
        for module in item["unreferenced_modules"]:
            lines.append(f"- 零引用模块：`{module}`")
        lines.append("- 处置：确认模块是否已停产；若仍应生效则**补生产接线**，"
                     "确已停产才删测试")
        lines.append("")
    if not unreachable:
        lines.append("（无）")
        lines.append("")
    lines.extend(["## 替身密度高（候选：改写为生产装配用例）", ""])
    for item in fake_heavy:
        lines.append(f"- `{item['test_file']}`（{item['cases']} 用例）"
                     f" —— {', '.join(item['fake_markers'])}")
    if not fake_heavy:
        lines.append("（无）")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="测试资产盘点（只读）")
    parser.add_argument("--json", metavar="PATH", help="把明细写成 JSON")
    args = parser.parse_args(argv)
    records = audit()
    summary = render_summary(records)
    print(summary)
    if args.json:
        Path(args.json).write_text(
            json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"明细已写入 {args.json}", file=sys.stderr)
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI
    raise SystemExit(main())
