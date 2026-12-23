"""公共内容接口权限：匿名可读，写操作仅管理员。"""

from rest_framework.permissions import SAFE_METHODS, BasePermission

__all__ = ["IsAdminUserOrReadOnly"]


class IsAdminUserOrReadOnly(BasePermission):
    """只读方法公开；写操作必须有已登录的 staff 用户。"""

    def has_permission(self, request, view) -> bool:
        if request.method in SAFE_METHODS:
            return True
        user = getattr(request, "user", None)
        return bool(user and user.is_authenticated and user.is_staff)
