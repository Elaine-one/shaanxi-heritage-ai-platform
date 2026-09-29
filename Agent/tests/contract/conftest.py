# -*- coding: utf-8 -*-
"""
contract 层最小 conftest：为所在层测试自动打 `contract` 标记。

不新增业务 fixture；仅通过收集钩子按目录为测试打层级标记。
contract 层验证跨模块必须稳定的 schema、事件与 owner 约束（测试结构规范）。
"""

from pathlib import Path

import pytest

_LAYER_DIR = Path(__file__).resolve().parent
_LAYER = "contract"


def pytest_collection_modifyitems(config, items):
    marker = getattr(pytest.mark, _LAYER)
    for item in items:
        try:
            path = Path(item.path).resolve()
        except Exception:
            continue
        if _LAYER_DIR in path.parents:
            item.add_marker(marker)
