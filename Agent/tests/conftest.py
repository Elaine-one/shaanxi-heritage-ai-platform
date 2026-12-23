"""Shared fixtures for retained canonical-runtime and safety tests."""

import os
import sys
from pathlib import Path

import pytest

project_root = Path(__file__).resolve().parent.parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))
# 子进程（首导入探针、恢复 worker、dev_server 生命周期）同样需要仓库根在
# 导入路径上：pytest 以 Agent/ 为 rootdir 运行时，子进程 cwd 不再保证是
# 仓库根，故经环境变量透传（子进程默认继承）。
_pythonpath = os.environ.get("PYTHONPATH", "")
if str(project_root) not in _pythonpath.split(os.pathsep):
    os.environ["PYTHONPATH"] = os.pathsep.join(
        [str(project_root)] + ([_pythonpath] if _pythonpath else [])
    )


_TESTS_ROOT = Path(__file__).resolve().parent
_LAYER_MARKERS = {
    "unit": "unit",
    "component": "component",
    "api": "api",
    "contract": "contract",
    "e2e": "e2e_browser",
    "evaluation": "evaluation",
}


def pytest_collection_modifyitems(config, items):
    """按测试所在层目录自动添加层级 marker。"""
    for item in items:
        try:
            layer = Path(item.path).resolve().relative_to(_TESTS_ROOT).parts[0]
        except (ValueError, IndexError, OSError):
            continue
        marker_name = _LAYER_MARKERS.get(layer)
        if marker_name:
            item.add_marker(getattr(pytest.mark, marker_name))


@pytest.fixture(autouse=True)
def mock_env(monkeypatch):
    """Give tests deterministic non-secret defaults without placeholder keys."""
    monkeypatch.setenv("LLM_MODEL", "gpt-4o-mini")
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("AGENT_CORS_ALLOWED_ORIGINS", "http://localhost:5173")
    monkeypatch.setenv("BACKEND_API_URL", "http://django-test:8000")
    monkeypatch.setenv("REDIS_SESSION_TTL", "86400")
