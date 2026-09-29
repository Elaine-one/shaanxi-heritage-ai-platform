# -*- coding: utf-8 -*-
"""
evaluation 层最小 conftest：为所在层测试自动打 `evaluation` 标记。

不新增业务 fixture；仅通过收集钩子按目录为测试打层级标记。
evaluation 是显式回归门（`pytest -m evaluation`），不计入默认快速回归；
运行前须单独完成副作用审查并记录。见 Agent/tests/README.md。
内容与 unit/component/api 的 conftest 结构一致，仅层名不同。
"""

from pathlib import Path

import pytest

_LAYER_DIR = Path(__file__).resolve().parent
_LAYER = "evaluation"


def pytest_collection_modifyitems(config, items):
    marker = getattr(pytest.mark, _LAYER)
    for item in items:
        try:
            path = Path(item.path).resolve()
        except Exception:
            continue
        if _LAYER_DIR in path.parents:
            item.add_marker(marker)