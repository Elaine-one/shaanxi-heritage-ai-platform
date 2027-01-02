"""请求级收藏快照：认证后的公开投影，不保留 Request 或凭据。

本模块是传输层职责（需要 FastAPI Request 与注入的 favorites provider）；
从执行上下文读取收藏的工具侧入口见 ``Agent.tools.planning_context.execution_favorites``。
"""
from Agent.api_v1.favorites import load_user_favorites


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
    context = {"planning_favorites": snapshot}
    # 请求级用户名快照（require_actor 暂存在 request.state）：报告归档键的
    # 用户名段；缺省（旧验证端点/测试装配）时归档退化为仅用户ID。
    display_name = getattr(getattr(request, "state", None), "actor_display_name", "")
    if isinstance(display_name, str) and display_name.strip():
        context["_actor_display_name"] = display_name.strip()
    return context
