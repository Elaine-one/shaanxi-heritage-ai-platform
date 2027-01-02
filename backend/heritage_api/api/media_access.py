# -*- coding: utf-8 -*-
"""媒体访问闸门：Nginx auth_request 子请求使用。

对外静态媒体不再无条件可读：头像/创作媒体要求作者仍为活跃账号且作品
对当前访问者可见；被禁用账号的论坛图片（出现在其内容中）也拒绝。只做
访问判定，不读取/传输文件字节（文件仍由 Nginx alias 提供）。
"""
from __future__ import annotations

from urllib.parse import unquote

from django.db.models import Q
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from ..models.forum import ForumComment, ForumPost
from ..models.user import UserProfile
from ..services.visibility import visible_creations


@api_view(['GET', 'HEAD'])
@permission_classes([AllowAny])
def media_access(request):
    uri = request.headers.get('X-Original-URI', '')
    if not uri.startswith('/media/'):
        return Response(status=403)
    path = unquote(uri.partition('?')[0])
    return Response(status=200 if can_read_media(request.user, path[len('/media/'):]) else 403)


def can_read_media(user, rel):
    """开发静态文件入口和 Nginx 子请求执行相同的目录与业务授权。"""
    segments = rel.split('/')
    if (not rel or "\\" in rel
            or any(seg in ('', '.', '..') for seg in segments)):
        return False
    if segments[0] in ('heritage_images', 'news_images', 'policy_attachments'):
        from ..services.catalog import public_asset
        preview = user.is_authenticated and user.is_active and user.is_staff
        return public_asset(rel, include_inactive=preview)
    if rel.startswith('user_avatars/'):
        profile = UserProfile.objects.select_related('user').filter(avatar=rel).first()
        if profile is None or not profile.user.is_active:
            return False
        return True
    if rel.startswith('user_creations/') or rel.startswith('creation_thumbnails/'):
        allowed = visible_creations(user).filter(
            Q(media_file=rel) | Q(thumbnail=rel)
        ).exists()
        return allowed
    if rel.startswith('forum_images/'):
        # 上传前预览尚无内容引用时允许；一旦出现在被禁用账号的内容中即拒绝。
        hidden = (
            ForumPost.objects.filter(author__is_active=False, content__contains=rel).exists()
            or ForumComment.objects.filter(author__is_active=False, content__contains=rel).exists()
        )
        return not hidden
    # 未登记的目录可能包含旧部署遗留文件。
    return False
