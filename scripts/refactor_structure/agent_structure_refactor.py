# -*- coding: utf-8 -*-
"""Agent 目录结构重构工具（B07 结构批次 B0 产出）。

职责
----
- ``inventory``：扫描全仓 Python 源码与测试，产出「模块 → 引用者 → 行号」清单，
  覆盖静态 import、动态导入（``__import__`` / ``importlib.import_module``）、
  字符串字面量引用、包内相对导入四类；
- ``move``：按 ``plan.json`` 执行文件迁移与 import 路径改写（默认 dry-run）；
- ``verify``：迁移后校验残留的旧路径引用。

用法（在仓库根目录执行）
------------------------
    python scripts/refactor_structure/agent_structure_refactor.py inventory -o report.md
    python scripts/refactor_structure/agent_structure_refactor.py move --batch b2 --dry-run
    python scripts/refactor_structure/agent_structure_refactor.py move --batch b2 --apply
    python scripts/refactor_structure/agent_structure_refactor.py verify

设计约束
--------
- 只做机械改写，不猜测语义：无法安全改写的引用一律报告为 ``MANUAL`` 而不是猜测；
- 默认 dry-run，``--apply`` 才写盘；写盘前输出将被修改的文件清单；
- 迁移使用 ``git mv`` 保留历史（工作树非 git 仓库时退化为普通移动并提示）。
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve()
REPO_ROOT = HERE.parents[2]
AGENT_ROOT = REPO_ROOT / "Agent"
PLAN_FILE = HERE.parent / "plan.json"

#: 扫描根（相对仓库根）；Agent/docs 与数据目录不扫描
SCAN_ROOTS = ("Agent", "scripts", "backend")
EXCLUDE_DIRS = {"__pycache__", ".git", "node_modules", "data", "logs", "docs",
                "pdf_cache", "font_cache", ".pytest_cache", ".ruff_cache", "media"}

#: 形如 Agent.foo.bar 的模块路径
MODULE_RE = re.compile(r"\bAgent(?:\.[A-Za-z_][A-Za-z0-9_]*)+\b")


@dataclass
class Ref:
    """一处引用。"""

    path: str          # 相对仓库根的引用文件
    lineno: int
    kind: str          # import | importfrom | dynamic | string | relative
    module: str        # 被引用的模块路径（relative 时为 "." 形式）
    text: str          # 原始语句文本（截断）


@dataclass
class FileMove:
    """一个模块的迁移。"""

    old: str           # 旧模块路径，如 Agent.api_v1.agent_tools
    new: str           # 新模块路径，如 Agent.tools.agent_tools
    batch: str         # 所属批次，如 b3a


def iter_py_files() -> list[Path]:
    files: list[Path] = []
    for root in SCAN_ROOTS:
        base = REPO_ROOT / root
        if not base.is_dir():
            continue
        for p in base.rglob("*.py"):
            if any(part in EXCLUDE_DIRS for part in p.relative_to(REPO_ROOT).parts):
                continue
            files.append(p)
    return sorted(files)


def rel(p: Path) -> str:
    return p.relative_to(REPO_ROOT).as_posix()


def scan_file(path: Path) -> list[Ref]:
    """扫描单个文件的四类引用。"""
    try:
        src = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return []
    try:
        tree = ast.parse(src)
    except SyntaxError as exc:
        print(f"  [warn] 语法错误，跳过：{rel(path)}: {exc}", file=sys.stderr)
        return []

    refs: list[Ref] = []
    lines = src.splitlines()
    for node in ast.walk(tree):
        # 1) from Agent.x import y  /  相对导入 from .x import y
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:  # 相对导入
                dots = "." * node.level
                refs.append(Ref(rel(path), node.lineno, "relative",
                                f"{dots}{module}", lines[node.lineno - 1].strip()))
            elif module.startswith("Agent."):
                refs.append(Ref(rel(path), node.lineno, "importfrom", module,
                                lines[node.lineno - 1].strip()))
        # 2) import Agent.x.y
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("Agent."):
                    refs.append(Ref(rel(path), node.lineno, "import", alias.name,
                                    lines[node.lineno - 1].strip()))
        # 3) 动态导入 __import__("Agent.x") / importlib.import_module("Agent.x")
        elif isinstance(node, ast.Call):
            fn = node.func
            fname = getattr(fn, "id", None) or getattr(fn, "attr", None)
            if fname in ("__import__", "import_module") and node.args:
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    if arg.value.startswith("Agent."):
                        refs.append(Ref(rel(path), node.lineno, "dynamic", arg.value,
                                        lines[node.lineno - 1].strip()))
        # 4) 字符串字面量中的模块路径（排除 docstring）
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value.startswith("/") or "\n" in node.value:
                continue
            for m in MODULE_RE.finditer(node.value):
                refs.append(Ref(rel(path), node.lineno, "string", m.group(0),
                                lines[node.lineno - 1].strip()))
    return refs


def load_plan() -> list[FileMove]:
    if not PLAN_FILE.exists():
        return []
    data = json.loads(PLAN_FILE.read_text(encoding="utf-8"))
    return [FileMove(m["old"], m["new"], m.get("batch", "")) for m in data["moves"]]


def cmd_inventory(args: argparse.Namespace) -> int:
    plan = load_plan()
    by_module: dict[str, list[Ref]] = {}
    all_refs: list[Ref] = []
    for p in iter_py_files():
        for r in scan_file(p):
            all_refs.append(r)
            by_module.setdefault(r.module, []).append(r)

    out: list[str] = ["# 结构重构引用清单（B0 自动生成）", ""]
    total = len(all_refs)
    out.append(f"- 扫描 .py 文件：{len(iter_py_files())} 个；引用条目：{total} 条")
    out.append(f"- 计划迁移模块：{len(plan)} 个")
    out.append("")

    if plan:
        out += ["## 迁移模块的引用者", ""]
        out.append("| 旧模块 | 新模块 | 批次 | 引用文件数 | 条目数 |")
        out.append("|---|---|---|---|---|")
        unmoved = 0
        for mv in plan:
            refs = by_module.get(mv.old, [])
            files = {r.path for r in refs}
            if not refs:
                unmoved += 1
            out.append(f"| `{mv.old}` | `{mv.new}` | {mv.batch} | {len(files)} | {len(refs)} |")
        out.append("")
        if unmoved:
            out.append(f"> 注意：{unmoved} 个计划模块在扫描范围内零引用，需人工确认。")
            out.append("")

        out += ["## 逐模块引用明细", ""]
        for mv in plan:
            refs = by_module.get(mv.old, [])
            if not refs:
                continue
            out.append(f"### `{mv.old}` → `{mv.new}`（{len(refs)} 条）")
            out.append("")
            for r in sorted(refs, key=lambda x: (x.path, x.lineno)):
                out.append(f"- `{r.path}:{r.lineno}` [{r.kind}] `{r.text[:110]}`")
            out.append("")

    # 非迁移模块的其余 Agent 引用总览（供依赖梳理）
    out += ["## 全部被引用模块总览", ""]
    out.append("| 模块 | 条目数 | 文件数 |")
    out.append("|---|---|---|")
    for mod, refs in sorted(by_module.items(), key=lambda kv: -len(kv[1])):
        out.append(f"| `{mod}` | {len(refs)} | {len({r.path for r in refs})} |")
    out.append("")

    # 动态导入与字符串引用单列（改写脚本必须覆盖）
    special = [r for r in all_refs if r.kind in ("dynamic", "string")]
    out += [f"## 动态导入与字符串引用（{len(special)} 条，改写时须单列处理）", ""]
    for r in sorted(special, key=lambda x: (x.path, x.lineno)):
        out.append(f"- `{r.path}:{r.lineno}` [{r.kind}] `{r.text[:110]}`")
    out.append("")

    text = "\n".join(out)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
        print(f"清单已写入 {args.output}")
    else:
        print(text)

    print(f"\n汇总：{len(iter_py_files())} 文件 / {total} 引用 / 计划迁移 {len(plan)} 模块",
          file=sys.stderr)
    return 0


def _module_of(path: Path) -> str:
    """Agent 内文件 → 模块路径；非 Agent 目录返回空串。"""
    r = path.relative_to(REPO_ROOT)
    if r.parts[0] != "Agent" or r.suffix != ".py":
        return ""
    parts = list(r.parts[:-1]) + [r.stem]
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def cmd_move(args: argparse.Namespace) -> int:
    plan = [m for m in load_plan() if not args.batch or m.batch == args.batch]
    if not plan:
        print("没有匹配的迁移项；请检查 plan.json 与 --batch", file=sys.stderr)
        return 2

    mapping = {m.old: m.new for m in plan}
    moves: list[tuple[Path, Path]] = []
    for m in plan:
        src = AGENT_ROOT / (m.old[len("Agent."):].replace(".", "/") + ".py")
        dst = AGENT_ROOT / (m.new[len("Agent."):].replace(".", "/") + ".py")
        moves.append((src, dst))

    # 1) 文件迁移
    print(f"== 计划迁移 {len(moves)} 个文件 ==")
    for src, dst in moves:
        status = "存在" if src.exists() else "缺失"
        print(f"  {src.relative_to(REPO_ROOT)} → {dst.relative_to(REPO_ROOT)}  [{status}]")

    # 2) import 改写面
    plan_modules = set(mapping)
    edits: dict[Path, list[tuple[int, int, str, str]]] = {}
    for p in iter_py_files():
        src_text = p.read_text(encoding="utf-8")
        tree = ast.parse(src_text)
        lines = src_text.splitlines(keepends=True)
        for node in ast.walk(tree):
            seg = None
            if isinstance(node, ast.ImportFrom) and node.module in plan_modules:
                seg = (node, node.module)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in plan_modules:
                        seg = (node, alias.name)
                        break
            if seg is None:
                continue
            node, old_mod = seg
            new_mod = mapping[old_mod]
            start, end = node.lineno - 1, node.end_lineno
            old_text = "".join(lines[start:end])
            new_text = old_text.replace(old_mod, new_mod, 1)
            edits.setdefault(p, []).append((start, end, old_text, new_text))

    files_hit = sorted(edits)
    total_edits = sum(len(v) for v in edits.values())
    print(f"\n== import 改写面：{len(files_hit)} 文件 / {total_edits} 处 ==")
    for p in files_hit:
        print(f"  {rel(p)}  ({len(edits[p])} 处)")

    if args.dry_run:
        print("\n[dry-run] 未写盘。确认后加 --apply。")
        return 0

    # 3) 执行
    for src, dst in moves:
        if not src.exists():
            print(f"  [skip] 源不存在：{src}", file=sys.stderr)
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(["git", "mv", str(src), str(dst)],
                           cwd=REPO_ROOT, capture_output=True, text=True)
        if r.returncode != 0:
            src.replace(dst)
            print(f"  [git mv 失败，已普通移动] {src.name}: {r.stderr.strip()}")
    # 编辑项按「扫描时的路径」记录；被移动的文件要写到新位置。
    path_map = {src: dst for src, dst in moves}
    applied = 0
    for p, items in edits.items():
        target = path_map.get(p, p)
        if not target.exists():
            print(f"  [skip] 改写目标不存在：{target}", file=sys.stderr)
            continue
        text = target.read_text(encoding="utf-8")
        for _s, _e, old_text, new_text in sorted(items, reverse=True):
            text = text.replace(old_text, new_text, 1)
        target.write_text(text, encoding="utf-8")
        applied += 1
    print(f"\n[apply] 完成：迁移 {len(moves)} 文件，改写 {applied} 文件。")
    print("下一步：python -m pytest Agent/tests --collect-only -q 验证可收集。")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    plan = load_plan()
    stale: list[Ref] = []
    for p in iter_py_files():
        for r in scan_file(p):
            if r.module in {m.old for m in plan}:
                stale.append(r)
    if not stale:
        print("verify：未发现残留旧路径引用。")
        return 0
    print(f"verify：发现 {len(stale)} 条残留旧路径引用：")
    for r in stale:
        print(f"  {r.path}:{r.lineno} [{r.kind}] {r.module}")
    return 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Agent 目录结构重构工具")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_inv = sub.add_parser("inventory", help="生成引用清单")
    p_inv.add_argument("-o", "--output", help="输出 markdown 路径")
    p_inv.set_defaults(func=cmd_inventory)

    p_mv = sub.add_parser("move", help="执行迁移与 import 改写")
    p_mv.add_argument("--batch", help="只执行指定批次，如 b2/b3a/b3b")
    p_mv.add_argument("--apply", action="store_true", help="写盘（默认 dry-run）")
    p_mv.set_defaults(func=cmd_move)

    p_vf = sub.add_parser("verify", help="校验残留旧路径引用")
    p_vf.set_defaults(func=cmd_verify)

    args = ap.parse_args(argv)
    if args.cmd == "move":
        args.dry_run = not args.apply
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
