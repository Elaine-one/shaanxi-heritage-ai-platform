# -*- coding: utf-8 -*-
"""研究记录可用性判据（领域层；自动绑定、显式校验与摘要共用一个实现）。

路线记录只有 capability.state ∈ {available, degraded} 才算事实有效；
缺失（如 needs_clarification 的歧义查询）或不可用都视为"查询未成功"，
不得被自动绑定，也不得在研究摘要里冒充可用测量。
"""
from __future__ import annotations

from typing import Mapping

__all__ = ["route_observation_usable", "route_capability_state"]


def _route_payload(row) -> Mapping:
    result = row.get("result") if isinstance(row.get("result"), Mapping) else {}
    payload = result.get("result", result) if isinstance(result, Mapping) else {}
    return payload if isinstance(payload, Mapping) else {}


def route_capability_state(row):
    """路线记录的 capability.state；缺失/形状异常返回 None（按不可用处理）。"""
    payload = _route_payload(row)
    capability = payload.get("capability")
    if not isinstance(capability, Mapping):
        return None
    state = capability.get("state")
    return state if isinstance(state, str) else None


def route_observation_usable(row) -> bool:
    """路线记录可用于绑定/校验的唯一判据（与显式校验同源，防漂移）。"""
    return route_capability_state(row) in {"available", "degraded"}
