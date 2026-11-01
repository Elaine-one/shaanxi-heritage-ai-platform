# -*- coding: utf-8 -*-
"""T5-0 / 8.0.1：248 业务矩阵的 ID 映射与缺口清单生成器。

**用途**（方案 §8.0.1 第一步）：从《攻略交付与工具可靠性-测试矩阵.md》解析
条目（编号/对象/断言/现有测试起点），与仓库现有测试文件对照，产出

- ``Agent/tests/acceptance/matrix_map.yaml``：ID → 对象/断言/测试起点/状态
  （``covered`` = 起点文件存在；``gap`` = 无对应测试文件；``no_scenario`` =
  源文档显式声明无场景）；
- ``Agent/tests/acceptance/MATRIX_GAPS.md``：缺口清单（供人工确认按缺口
  规模另估 248 YAML 编写工期，不凑数）。

**边界**：只做**映射与缺口统计**，不生成 248 个场景正文（那一步工期另估、
须用户评审冻结）。脱敏：断言文本按 §8.0 规则泛化（邮箱/手机/UUID）。

用法（CWD=仓库根）::

    python -m Agent.tests.acceptance.build_matrix_map [--check]

``--check`` 模式不写文件，只校验已生成文件是否与源文档同步（CI 用）。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

__all__ = ["MatrixEntry", "parse_matrix", "build_map", "render_yaml", "render_gaps"]

REPO_ROOT = Path(__file__).resolve().parents[3]
MATRIX_DOC = (REPO_ROOT / "Agent" / "docs" / "v1.0" / "06-实施执行"
              / "攻略交付与工具可靠性-测试矩阵.md")
OUT_DIR = REPO_ROOT / "Agent" / "tests" / "acceptance"
OUT_YAML = OUT_DIR / "matrix_map.yaml"
OUT_GAPS = OUT_DIR / "MATRIX_GAPS.md"
AGENT_ROOT = REPO_ROOT / "Agent"

#: 矩阵条目编号前缀（= 源文档 **规格章节 §1–§10** 的 21 个分组）。
#:
#: 口径（2026-11-01 核对）：这 21 组条目数之和恰为方案所称的 **248**：
#: QUALITY 8 + ARCH 16 + CORE 12 + TOOL 29 + SEARCH 12 + FETCH 8 + EVID 8
#: + ERR 8 + CONS 16 + REPORT 10 + BUD 10 + STAGE 8 + OUT 8 + OBS 8
#: + SAVE 18 + EDIT 8 + API 12 + UI 20 + FLOW 12 + LIVE 10 + REG 7 = 248。
#:
#: §11 之后是"命令入口 / 执行记录与签收 / 各次会话纵切"，其中的编号
#: （RG/CTX/RUNCTX/THINK/REPAIR/RECOVER/COMPLETE/ARCHIVE/RETIRE 等）是
#: **历史执行记录**，不是待编场景；历史小节还复用过 ``STAGE-01..04`` 这类
#: 规格编号，不按章节过滤会重复计数。
PREFIXES = ("QUALITY", "ARCH", "CORE", "TOOL", "SEARCH", "FETCH", "EVID",
            "ERR", "CONS", "REPORT", "BUD", "STAGE", "OUT", "OBS", "SAVE",
            "EDIT", "API", "UI", "FLOW", "LIVE", "REG")

#: 规格章节边界（§1 起、§11 止）。
_SPEC_START = re.compile(r"^##\s*1\.\s")
_SPEC_END = re.compile(r"^##\s*11\.\s")

#: 表格行：编号 + 2 列（操作/预期，无测试列）或 3 列（+ 现有测试起点）。
_ROW = re.compile(
    r"^\|\s*((?:" + "|".join(PREFIXES) + r")-\d+)\s*\|(.+?)\|(.+?)"
    r"(?:\|(.+?))?\|?\s*$")
_TEST_REF = re.compile(
    r"`?((?:contract|unit|api|component|integration|e2e)/[A-Za-z0-9_./-]+\.py)`?")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                   r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")


def _sanitize(text: str) -> str:
    text = _EMAIL.sub("<email>", text)
    text = _PHONE.sub("<phone>", text)
    return _UUID.sub("<id>", text)


@dataclass
class MatrixEntry:
    entry_id: str
    #: 对象/工具列（TOOL 行是工具名，其它行是测试对象）
    subject: str
    #: 断言/专属输入列（判定口径）
    assertion: str
    #: 现有测试起点（源文档列；可为空）
    test_hint: str
    #: 从 test_hint 解析出的仓库相对测试文件（去重保序）
    test_files: tuple[str, ...] = ()
    #: covered / gap / no_scenario
    status: str = "gap"

    def to_mapping(self) -> dict:
        return {
            "id": self.entry_id,
            "subject": self.subject,
            "assertion": self.assertion,
            "test_hint": self.test_hint,
            "test_files": list(self.test_files),
            "status": self.status,
        }


def parse_matrix(path: Path = MATRIX_DOC) -> list[MatrixEntry]:
    """解析源矩阵**规格章节**（§1–§10）的表格行（编号/对象/断言/测试起点）。"""
    entries, _ = _parse_with_stats(path)
    return entries


def _parse_with_stats(path: Path = MATRIX_DOC) -> tuple[list[MatrixEntry], dict]:
    """解析并返回 ``(entries, stats)``；stats 记录被排除的历史记录行数。

    规格章节之外的编号行（§11 之后的执行记录/会话纵切）不进入矩阵：它们是
    历史记录而非待编场景，且复用过规格编号。
    """
    entries: list[MatrixEntry] = []
    seen: dict[str, int] = {}
    duplicates: list[str] = []
    in_spec = False
    history_rows = 0
    for lineno, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = line.strip()
        if _SPEC_START.match(stripped):
            in_spec = True
            continue
        if _SPEC_END.match(stripped):
            in_spec = False
            continue
        match = _ROW.match(stripped)
        if not match:
            continue
        if not in_spec:
            history_rows += 1
            continue
        entry_id, subject, assertion, hint = (
            (item or "").strip() for item in match.groups())
        if entry_id in seen:
            # 重复编号会让"映射结果"静默覆盖前一条——fail-closed 报出行号。
            duplicates.append(f"{entry_id}（行 {seen[entry_id]} 与 {lineno}）")
            continue
        seen[entry_id] = lineno
        entries.append(MatrixEntry(
            entry_id=entry_id,
            subject=_sanitize(subject),
            assertion=_sanitize(assertion),
            test_hint=_sanitize(hint),
        ))
    if duplicates:
        raise ValueError("矩阵编号重复，拒绝生成：" + "、".join(duplicates))
    stats = {"history_rows_excluded": history_rows,
             "source_rows": len(entries) + history_rows}
    return entries, stats


def _resolve_status(entry: MatrixEntry) -> MatrixEntry:
    """按测试起点文件存在性判定 covered / gap（显式"无对应场景"识别）。"""
    files: list[str] = []
    for match in _TEST_REF.finditer(entry.test_hint):
        candidate = "Agent/tests/" + match.group(1)
        if candidate not in files:
            files.append(candidate)
    entry.test_files = tuple(files)
    if not files:
        if ("无对应场景" in entry.assertion
                or "无对应测试" in entry.assertion):
            entry.status = "no_scenario"
        elif entry.test_hint:
            entry.status = "gap"          # 有测试起点列但解析不出文件
        else:
            # 源表只有 3 列（无测试起点）：需人工映射到现有测试，
            # **不得**据此假装已覆盖或已缺口。
            entry.status = "needs_review"
    elif all((REPO_ROOT / item).exists() for item in files):
        entry.status = "covered"
    else:
        entry.status = "gap"
    return entry


def build_map(path: Path = MATRIX_DOC) -> list[MatrixEntry]:
    entries, _ = build_map_with_stats(path)
    return entries


def build_map_with_stats(path: Path = MATRIX_DOC) -> tuple[list[MatrixEntry], dict]:
    """解析 + 判定状态，并带上解析口径统计（历史记录排除数）。"""
    entries, stats = _parse_with_stats(path)
    return [_resolve_status(entry) for entry in entries], stats


def _yaml_scalar(value: str) -> str:
    """YAML 双引号标量（安全转义；条目文本含中英文标点与反引号）。"""
    return json.dumps(value, ensure_ascii=False)


def render_yaml(entries: list[MatrixEntry]) -> str:
    lines = [
        "# T5-0 / 8.0.1 生成物：248 业务矩阵 ID 映射（**勿手工编辑**）。",
        "# 重新生成：python -m Agent.tests.acceptance.build_matrix_map",
        "# 来源：《攻略交付与工具可靠性-测试矩阵.md》（只取合成化描述，已脱敏）。",
        "version: 1",
        f"entries: {len(entries)}",
        "items:",
    ]
    for entry in entries:
        lines.append(f"  - id: {_yaml_scalar(entry.entry_id)}")
        lines.append(f"    subject: {_yaml_scalar(entry.subject)}")
        lines.append(f"    assertion: {_yaml_scalar(entry.assertion)}")
        lines.append(f"    test_hint: {_yaml_scalar(entry.test_hint)}")
        if entry.test_files:
            lines.append("    test_files:")
            for item in entry.test_files:
                lines.append(f"      - {_yaml_scalar(item)}")
        else:
            lines.append("    test_files: []")
        lines.append(f"    status: {_yaml_scalar(entry.status)}")
    return "\n".join(lines) + "\n"


def render_gaps(entries: list[MatrixEntry], stats: dict | None = None) -> str:
    groups: dict[str, list[MatrixEntry]] = {}
    for entry in entries:
        prefix = entry.entry_id.split("-")[0]
        groups.setdefault(prefix, []).append(entry)
    total = len(entries)
    covered = sum(1 for e in entries if e.status == "covered")
    gaps = sum(1 for e in entries if e.status == "gap")
    no_scenario = sum(1 for e in entries if e.status == "no_scenario")
    needs_review = sum(1 for e in entries if e.status == "needs_review")
    stats = stats or {}
    lines = [
        "# 248 业务矩阵缺口清单（8.0.1 自动生成）",
        "",
        f"- 规格章节条目（§1–§10，21 组）：**{total}**",
        f"- 已有测试起点（covered）：**{covered}**",
        f"- **缺口（gap）：{gaps}**",
        f"- 待人工映射（needs_review，源表无测试起点列）：{needs_review}",
        f"- 源文档声明无对应场景（no_scenario）：{no_scenario}",
        "",
        "> 口径：只统计源文档**规格章节 §1–§10** 的编号行。§11 之后的执行记录与"
        "会话纵切属历史记录（含复用的规格编号），不计入矩阵"
        + (f"（本次排除 {stats['history_rows_excluded']} 行）"
           if stats else "") + "。",
        "",
        "> 本清单只做**映射与缺口统计**；248 YAML 场景正文的编写与评审"
        "（含逐场景 read/write 标注、oracle 判定）工期按缺口规模另估，"
        "不在此处凑数。",
        "",
        "## 分组统计",
        "",
        "| 前缀 | 条目 | covered | gap | needs_review | no_scenario |",
        "|---|---|---|---|---|---|",
    ]
    for prefix in PREFIXES:
        items = groups.get(prefix, [])
        if not items:
            continue
        lines.append(
            f"| {prefix} | {len(items)} | "
            f"{sum(1 for e in items if e.status == 'covered')} | "
            f"{sum(1 for e in items if e.status == 'gap')} | "
            f"{sum(1 for e in items if e.status == 'needs_review')} | "
            f"{sum(1 for e in items if e.status == 'no_scenario')} |")
    lines.extend(["", "## 缺口明细", ""])
    for entry in entries:
        if entry.status not in {"gap", "needs_review"}:
            continue
        lines.append(f"### {entry.entry_id}（{entry.status}）")
        lines.append(f"- 对象：{entry.subject}")
        lines.append(f"- 判定：{entry.assertion}")
        lines.append(f"- 源文档测试起点：{entry.test_hint or '（源表无此列）'}")
        lines.append("- 处理："
                     + ("确认测试文件是否存在（源列解析不到文件）"
                        if entry.status == "gap"
                        else "人工映射到现有测试文件；确无对应场景则显式登记"))
        lines.append("")
    if not any(e.status in {"gap", "needs_review"} for e in entries):
        lines.append("（无缺口）")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成 248 业务矩阵 ID 映射与缺口清单")
    parser.add_argument("--check", action="store_true",
                        help="只校验已生成文件与源文档同步（不写文件）")
    args = parser.parse_args(argv)
    entries, stats = build_map_with_stats()
    rendered_yaml = render_yaml(entries)
    rendered_gaps = render_gaps(entries, stats)
    if args.check:
        problems = []
        for path, expected in ((OUT_YAML, rendered_yaml), (OUT_GAPS, rendered_gaps)):
            if not path.exists():
                problems.append(f"缺失：{path.relative_to(REPO_ROOT)}")
            elif path.read_text(encoding="utf-8") != expected:
                problems.append(f"过期：{path.relative_to(REPO_ROOT)}")
        if problems:
            print("\n".join(problems), file=sys.stderr)
            return 1
        print("matrix map 同步 OK")
        return 0
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    OUT_YAML.write_text(rendered_yaml, encoding="utf-8")
    OUT_GAPS.write_text(rendered_gaps, encoding="utf-8")
    covered = sum(1 for e in entries if e.status == "covered")
    print(f"条目={len(entries)} covered={covered} "
          f"gap={sum(1 for e in entries if e.status == 'gap')} "
          f"needs_review={sum(1 for e in entries if e.status == 'needs_review')} "
          f"no_scenario={sum(1 for e in entries if e.status == 'no_scenario')}")
    print(f"写出 {OUT_YAML.relative_to(REPO_ROOT)}")
    print(f"写出 {OUT_GAPS.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI
    raise SystemExit(main())
