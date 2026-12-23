# -*- coding: utf-8 -*-
"""第三阶段架构边界守卫：禁止已确认的反向/跨层 import 回归。"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parents[2]


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module)
            for alias in node.names:
                found.add(f"{node.module}.{alias.name}")
    return found


def _modules(*relative: str):
    result = []
    for part in relative:
        root = AGENT / part
        if root.is_dir():
            result.extend(p for p in root.rglob("*.py"))
        elif root.is_file():
            result.append(root)
    return [p for p in result if "__pycache__" not in p.parts]


CASES = [
    ("core", ("core",), (
        "Agent.knowledge", "Agent.personalization", "Agent.runtime",
        "Agent.orchestration", "Agent.infrastructure", "Agent.api_v1", "Agent.tools",
    )),
    ("domain", ("domain",), (
        "Agent.runtime", "Agent.orchestration", "Agent.api_v1",
        "Agent.tools", "Agent.infrastructure",
    )),
    ("orchestration", ("orchestration",), ("Agent.scripts", "Agent.tools")),
    ("api_v1", ("api_v1",), ("Agent.infrastructure",)),
    ("personalization", ("personalization",), ("Agent.runtime",)),
]


@pytest.mark.parametrize("name,roots,forbidden", CASES)
def test_layer_imports_follow_target_boundaries(name, roots, forbidden):
    violations = []
    for path in _modules(*roots):
        for imported in _imports(path):
            if any(imported == bad or imported.startswith(bad + ".") for bad in forbidden):
                violations.append(f"{path.relative_to(AGENT)} -> {imported}")
    assert not violations, f"{name} 边界违例: {violations}"
