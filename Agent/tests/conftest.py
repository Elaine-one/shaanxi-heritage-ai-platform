"""Shared fixtures for retained canonical-runtime and safety tests."""

import sys
from pathlib import Path

import pytest

project_root = Path(__file__).resolve().parent.parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))


@pytest.fixture(autouse=True)
def mock_env(monkeypatch):
    """Give tests deterministic non-secret defaults without placeholder keys."""
    monkeypatch.setenv("LLM_MODEL", "gpt-4o-mini")
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("AGENT_CORS_ALLOWED_ORIGINS", "http://localhost:5173")
    monkeypatch.setenv("BACKEND_API_URL", "http://django-test:8000")
    monkeypatch.setenv("REDIS_SESSION_TTL", "86400")
