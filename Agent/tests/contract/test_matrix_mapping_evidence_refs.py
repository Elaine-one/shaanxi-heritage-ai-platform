# -*- coding: utf-8 -*-
"""matrix_mapping_check 的 evidence 引用存在性校验回归。

源文档不随公开仓库提供：本测试仅在本地有源文档时执行（与
``test_matrix_map_entries.py`` 的 ``_requires_matrix_doc`` 同源语义）。
用临时复制的 mapping 目录注入三类失效引用（不存在的 .py、不存在的测试符号、
存在文件但不属于该文件的符号），确认新校验能报出且不修改仓库文件。
"""

from __future__ import annotations

import shutil

import pytest

from Agent.tests.acceptance import build_matrix_map as bmm
from Agent.tests.acceptance import matrix_mapping_check as mmc

pytestmark = pytest.mark.skipif(
    not bmm.MATRIX_DOC.exists(),
    reason="历史测试矩阵源文档不随公开仓库提供（见 Agent/tests/acceptance/README.md）",
)


def _mutate_evidence(mapping_dir, entry_id: str, mutate) -> None:
    for path in sorted(mapping_dir.glob("*.yaml")):
        lines = path.read_text(encoding="utf-8").splitlines()
        start = next(
            (i for i, line in enumerate(lines)
             if line.strip() == f"- id: {entry_id}"), None)
        if start is None:
            continue
        end = next(
            (i for i in range(start + 1, len(lines))
             if lines[i].startswith("  - id: ")), len(lines))
        index = next(
            i for i in range(start, end)
            if lines[i].startswith("    evidence: "))
        old = lines[index]
        lines[index] = mutate(old)
        assert lines[index] != old, entry_id
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return
    raise AssertionError(f"entry not found: {entry_id}")


def test_evidence_broken_file_and_symbol_refs_are_reported(tmp_path, monkeypatch):
    mapping_dir = tmp_path / "matrix_mapping"
    shutil.copytree(mmc.MAPPING_DIR, mapping_dir)
    _mutate_evidence(
        mapping_dir, "API-03",
        lambda line: line.replace(
            "Agent/tests/contract/report/test_report_settlement.py",
            "Agent/tests/contract/test_report_review.py"))
    _mutate_evidence(
        mapping_dir, "API-04",
        lambda line: line + "；test_ghost_symbol_never_exists")
    _mutate_evidence(
        mapping_dir, "BUD-04",
        lambda line: line.replace(
            "test_retry_keeps_unknown_receipt_but_success_reports_actual_usage",
            "test_done_follows_transcript_and_run_commit"))
    monkeypatch.setattr(mmc, "MAPPING_DIR", mapping_dir)

    problems = mmc.check()["problems"]
    assert ("API-03: evidence 引用文件不存在 "
            "Agent/tests/contract/test_report_review.py") in problems
    assert "API-04: evidence 引用符号不存在 test_ghost_symbol_never_exists" in problems
    assert ("BUD-04: evidence 引用符号不存在 "
            "test_done_follows_transcript_and_run_commit") in problems
