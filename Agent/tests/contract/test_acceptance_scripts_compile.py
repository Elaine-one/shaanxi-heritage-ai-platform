# -*- coding: utf-8 -*-
"""验收脚本编译守护（2026-11-08）。

``Agent/tests/acceptance`` 是 CLI/可复用脚本目录，pytest 不收集其中的
``*.py``（文件名不是 ``test_*``）。措辞批量改动曾留下未闭合字符串/括号，
默认门完全无感、直到手工运行才 SyntaxError——这里用 py_compile 把语法
损坏挡在门禁内。
"""
import py_compile
from pathlib import Path

ACCEPTANCE_DIR = Path(__file__).resolve().parents[2] / "tests" / "acceptance"


def test_acceptance_scripts_compile():
    files = sorted(ACCEPTANCE_DIR.glob("*.py"))
    assert files, "验收脚本目录不应为空"
    for path in files:
        py_compile.compile(str(path), doraise=True)
