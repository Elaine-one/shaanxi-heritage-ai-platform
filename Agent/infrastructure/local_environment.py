"""Read-only local CLI environment snapshot shared by development commands."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import dotenv_values

_AGENT_DIRECTORY = Path(__file__).resolve().parents[1]


def load_local_dev_environment(env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a snapshot without mutating ``os.environ``.

    A supplied mapping is authoritative and prevents reading local secrets.
    For CLI use, process environment wins over literal values in ``Agent/.env``;
    dotenv interpolation is disabled to avoid accidental cross-key expansion.
    """
    if env is not None:
        return dict(env)
    source = dict(os.environ)
    dotenv_path = _AGENT_DIRECTORY / ".env"
    if dotenv_path.is_file():
        for key, value in dotenv_values(dotenv_path, interpolate=False).items():
            if value is not None and key not in source:
                source[key] = value
    return source
