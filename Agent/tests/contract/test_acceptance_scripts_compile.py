# -*- coding: utf-8 -*-
"""检查独立验收脚本的 Python 语法。

pytest 不自动收集这些命令行入口，使用 py_compile 可在执行脚本前发现语法错误。
"""
import py_compile
from pathlib import Path

ACCEPTANCE_DIR = Path(__file__).resolve().parents[2] / "tests" / "acceptance"


def test_acceptance_scripts_compile():
    files = sorted(ACCEPTANCE_DIR.glob("*.py"))
    assert files, "验收脚本目录不应为空"
    for path in files:
        py_compile.compile(str(path), doraise=True)
