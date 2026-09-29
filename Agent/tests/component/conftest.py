# -*- coding: utf-8 -*-
"""
component 层最小 conftest：为所在层测试自动打 `component` 标记。

不新增业务 fixture；仅通过收集钩子按目录为测试打层级标记。
标记注册于根 pytest.ini；默认快速回归门为 unit + component + api（见 Agent/tests/README.md）。
"""

from pathlib import Path

import pytest

_LAYER_DIR = Path(__file__).resolve().parent
_LAYER = "component"


def pytest_collection_modifyitems(config, items):
    marker = getattr(pytest.mark, _LAYER)
    for item in items:
        try:
            path = Path(item.path).resolve()
        except Exception:
            continue
        if _LAYER_DIR in path.parents:
            item.add_marker(marker)