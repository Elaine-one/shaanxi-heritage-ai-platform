# -*- coding: utf-8 -*-
"""e2e 层最小 conftest：为所在层测试自动打 `e2e_browser` 标记。

不新增业务 fixture；仅通过收集钩子按目录为测试打层标记。
标记注册于根 pytest.ini；本目录测试显式 opt-in（HERITAGE_E2E_BROWSER=1），
默认快速回归门（unit + component + api + contract）不收集本目录，
全量收集时测试自身因 opt-in 未满足而整体 skip（见 browser_e2e_support）。
"""

from pathlib import Path

import pytest

_LAYER_DIR = Path(__file__).resolve().parent
_LAYER = "e2e_browser"


def pytest_collection_modifyitems(config, items):
    marker = getattr(pytest.mark, _LAYER)
    for item in items:
        try:
            path = Path(item.path).resolve()
        except Exception:
            continue
        if _LAYER_DIR in path.parents:
            item.add_marker(marker)
