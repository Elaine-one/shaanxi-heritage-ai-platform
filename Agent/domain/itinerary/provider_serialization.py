# -*- coding: utf-8 -*-
"""旅行 provider 返回值到可持久化结构的领域序列化。"""
from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import date, datetime
from enum import Enum

__all__ = ["serialize_provider_result"]


def _public(value):
    if is_dataclass(value):
        return _public(asdict(value))
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _public(v) for k, v in value.items() if k != "detail"}
    if isinstance(value, (tuple, list)):
        return [_public(v) for v in value]
    return value


def serialize_provider_result(value):
    """provider 返回值 → 可持久化/可复核的普通结构（不含 provider detail）。"""
    return _public(value)
