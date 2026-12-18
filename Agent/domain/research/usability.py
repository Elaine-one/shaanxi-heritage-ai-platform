# -*- coding: utf-8 -*-
"""研究记录可用性判据（领域层；自动绑定、显式校验与摘要共用一个实现）。

路线记录只有 capability.state ∈ {available, degraded} 才算事实有效；
缺失（如 needs_clarification 的歧义查询）或不可用都视为"查询未成功"，
不得被自动绑定，也不得在研究摘要里冒充可用测量。
"""
from __future__ import annotations

from typing import Mapping

__all__ = ["route_observation_usable", "route_capability_state", "route_query_endpoints"]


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


def _endpoint_name(payload: Mapping, side: str, query: Mapping) -> str | None:
    endpoints = payload.get("endpoints")
    if isinstance(endpoints, Mapping):
        endpoint = endpoints.get(side)
        if isinstance(endpoint, Mapping):
            name = endpoint.get("name")
            if isinstance(name, str) and name.strip():
                return name.strip()
    value = query.get(side)
    return value if isinstance(value, str) and value.strip() else None


def route_query_endpoints(row) -> dict:
    """路线记录的有效起终点名：provider 实际解析结果优先，退回模型查询原文。

    查询原文可能与实际测量的地点不同（「陇县社火广场」被解析成
    「湖南省长沙市宁乡市社火广场」）；绑定与校验必须以真正测量到的端点为准，
    否则同名地点会被静默错绑。
    """
    query = row.get("query") if isinstance(row.get("query"), Mapping) else {}
    payload = _route_payload(row)
    return {"origin": _endpoint_name(payload, "origin", query),
            "destination": _endpoint_name(payload, "destination", query)}
