# -*- coding: utf-8 -*-
"""Report assessment labels live in domain; public projection keeps labels."""
from __future__ import annotations

import ast
from pathlib import Path

from Agent.domain.plan_artifacts.report_operation import (
    _ASSESSMENT_LABELS,
    assessment_label,
    public_operation,
)

REPO_ROOT = Path(__file__).resolve().parents[4]


def test_domain_does_not_import_orchestration():
    violations = []
    for path in sorted((REPO_ROOT / "Agent" / "domain").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("Agent.orchestration"):
                violations.append((path.relative_to(REPO_ROOT).as_posix(), node.lineno, node.module))
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("Agent.orchestration"):
                        violations.append((path.relative_to(REPO_ROOT).as_posix(), node.lineno, alias.name))
    assert violations == []


def test_public_operation_projects_purpose_aware_labels():
    base = {
        "operation_id": "op-1", "thread_id": "thread-1", "plan_id": "plan-1",
        "source_revision_id": "rev-1", "requirements_version": 1,
        "status": "completed", "assessment": "complete",
        "result_artifact_id": "art-1", "reason_code": None,
        "run_id": "run-1", "created_at": "2026-12-23T00:00:00Z",
        "updated_at": "2026-12-23T00:00:00Z",
    }
    draft = public_operation({**base, "goal": {"purpose": "draft", "style": "professional-handbook"}})
    executable = public_operation({**base, "goal": {"purpose": "executable", "style": "travel-magazine"}})
    partial = public_operation({**base, "assessment": "partial",
                                "goal": {"purpose": "executable"}})
    assert draft["assessment_label"] == "意向预览 · 内容已保存"
    assert executable["assessment_label"] == "最终攻略 · 内容已保存"
    assert partial["assessment_label"] == "出行攻略 · 部分安排待补齐"
    assert _ASSESSMENT_LABELS["complete"] == "行程攻略 · 内容已保存"
    assert assessment_label("unknown") == "unknown"
