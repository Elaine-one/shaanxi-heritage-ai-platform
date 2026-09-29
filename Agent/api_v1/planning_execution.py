"""请求级收藏快照：认证后的公开投影，不保留 Request 或凭据。"""
from collections.abc import Mapping
from Agent.core.contracts import ErrorCode
from Agent.domain.planning import UserFavoriteEntry
from Agent.runtime.errors import HarnessRuntimeError
from .planning import load_user_favorites


async def planning_execution_context(deps, request, actor: str) -> dict:
    snapshot = {"actor_user_id": actor, "status": "unavailable", "items": ()}
    if deps.favorites_provider is not None:
        try:
            rows = load_user_favorites(
                await deps.favorites_provider.get_user_favorites(request), actor,
            )
            snapshot["items"] = tuple({
                "heritage_id": row.heritage_id, "name": row.name,
                "category": row.category, "region": row.region,
                "image_ref": row.image_ref, "is_public": True,
            } for row in rows if row.is_public)
            snapshot["status"] = "available"
        except Exception:  # 收藏故障不阻断普通聊天；使用收藏的工具明确失败。
            pass
    return {"planning_favorites": snapshot}


def execution_favorites(context, actor: str):
    snapshot = context.get("planning_favorites") if isinstance(context, Mapping) else None
    if (not isinstance(snapshot, Mapping)
            or snapshot.get("actor_user_id") != actor
            or snapshot.get("status") != "available"):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.AUTH_PROVIDER_UNAVAILABLE,
            message="收藏读取失败，请稍后重试", retryable=True,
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
            message="收藏读取失败，请稍后重试", retryable=True,
        ) from None
