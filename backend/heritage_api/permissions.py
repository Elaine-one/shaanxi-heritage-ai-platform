"""公共内容接口权限：公共入口仅允许只读，管理写操作统一走 /api/admin/。"""

from rest_framework.permissions import SAFE_METHODS, BasePermission

__all__ = ["IsPublicReadOnly"]


class IsPublicReadOnly(BasePermission):
    """公共内容接口只读；写入口关闭（管理操作由独立 Admin ViewSet 承担）。"""

    def has_permission(self, request, view) -> bool:
        return request.method in SAFE_METHODS
