# -*- coding: utf-8 -*-
"""Run 执行上下文中的规划收藏读取（自 api_v1/planning_execution.py 拆出）。

写入方是传输层（``api_v1.planning_execution.planning_execution_context``：
认证请求 → 公开收藏投影，不保留 Request 或凭据），读取方是工具实装。
本模块只做**形状校验与领域对象还原**，不接触 HTTP、不持有 Request。

归属说明（B07 结构批次）：读取方只有工具实装，而编排层依赖工具层
（``orchestration → tools``），故本 helper 置于工具包内——放在编排层会
形成 ``tools → orchestration → tools`` 环。
"""

from __future__ import annotations

from collections.abc import Mapping

from Agent.core.contracts import ErrorCode, HarnessRuntimeError
from Agent.domain.planning_draft.planning import UserFavoriteEntry

__all__ = ["execution_favorites"]

_FAVORITES_UNAVAILABLE_MESSAGE = "收藏读取失败，请稍后重试"


def execution_favorites(context, actor: str) -> tuple[UserFavoriteEntry, ...]:
    """从 Run 执行上下文取回公开收藏快照（owner 与状态双校验，fail-closed）。"""
    snapshot = context.get("planning_favorites") if isinstance(context, Mapping) else None
    if (not isinstance(snapshot, Mapping)
            or snapshot.get("actor_user_id") != actor
            or snapshot.get("status") != "available"):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.AUTH_PROVIDER_UNAVAILABLE,
            message=_FAVORITES_UNAVAILABLE_MESSAGE, retryable=True,
        )
    try:
        items = snapshot["items"]
        if not isinstance(items, (tuple, list)):
            raise ValueError("invalid snapshot")
        rows = tuple(UserFavoriteEntry(**dict(item)) for item in items)
        if any(not row.is_public for row in rows):
            raise ValueError("non-public snapshot")
        return rows
    except Exception:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.AUTH_PROVIDER_UNAVAILABLE,
            message=_FAVORITES_UNAVAILABLE_MESSAGE, retryable=True,
        ) from None
