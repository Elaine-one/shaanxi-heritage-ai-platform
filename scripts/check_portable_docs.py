# -*- coding: utf-8 -*-
"""CI 可移植文档检查：相对链接存在、公开文档无本机绝对路径/私有依赖。"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LINK = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
LOCAL_PATH = re.compile(r"(?:[A-Za-z]:\|/Users/|/home/[^/\s]+/|D:/Code|C:/Users)", re.IGNORECASE)
SKIP_DIRS = {"Agent/docs/v1.0", "docs/v1.0", "node_modules", ".venv", "venv"}


def tracked_markdown() -> list[Path]:
    try:
        output = subprocess.run(
            ["git", "ls-files", "*.md"], cwd=ROOT, check=True,
            capture_output=True, text=True,
        ).stdout.splitlines()
    except Exception:
        output = [str(p.relative_to(ROOT)) for p in ROOT.rglob("*.md")]
    result = []
    for name in output:
        if any(name == skip or name.startswith(skip + "/") for skip in SKIP_DIRS):
            continue
        path = ROOT / name
        if path.is_file():
            result.append(path)
    return sorted(result)


def check_file(path: Path) -> list[str]:
    problems = []
    text = path.read_text(encoding="utf-8", errors="replace")
    rel = path.relative_to(ROOT).as_posix()
    for match in LOCAL_PATH.finditer(text):
        problems.append(f"{rel}: local path pattern {match.group(0)!r}")
    # Ignore fenced code blocks when checking links (they are illustrative).
    lines = text.splitlines()
    in_fence = False
    for line_no, line in enumerate(lines, 1):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for match in LINK.finditer(line):
            target = match.group(1).strip()
            if not target or target.startswith(("#", "http://", "https://", "mailto:", "tel:")):
                continue
            target = target.split("#", 1)[0].strip("<>")
            if not target or "{" in target or "*" in target or target.startswith("data:"):
                continue
            if target.startswith("/"):
                # Site-root /api and auth links are runtime URLs, not file links.
                if target.startswith("/api/") or target.startswith("/admin"):
                    continue
                candidate = ROOT / target.lstrip("/")
            else:
                candidate = (path.parent / target).resolve()
            try:
                candidate.relative_to(ROOT.resolve())
            except ValueError:
                problems.append(f"{rel}:{line_no}: link escapes repo: {target}")
                continue
            if not candidate.exists():
                problems.append(f"{rel}:{line_no}: missing link target: {target}")
    return problems


def main() -> int:
    problems = []
    for path in tracked_markdown():
        problems.extend(check_file(path))
    if problems:
        print("\n".join(problems))
        return 1
    print(f"portable docs check passed ({len(tracked_markdown())} markdown files)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
