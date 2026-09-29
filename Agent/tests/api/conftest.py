# -*- coding: utf-8 -*-
"""
api 层 conftest：为所在层测试自动打 `api` 标记，并提供 canonical app 测试夹具。

不引入真实服务/端口；使用 FastAPI TestClient（ASGI）。外部服务一律内存替身。
"""

from pathlib import Path

import pytest

_LAYER_DIR = Path(__file__).resolve().parent
_LAYER = "api"


def pytest_collection_modifyitems(config, items):
    marker = getattr(pytest.mark, _LAYER)
    for item in items:
        try:
            path = Path(item.path).resolve()
        except Exception:
            continue
        if _LAYER_DIR in path.parents:
            item.add_marker(marker)
