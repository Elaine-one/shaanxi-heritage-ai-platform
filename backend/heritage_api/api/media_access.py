# -*- coding: utf-8 -*-
"""媒体访问闸门：Nginx auth_request 子请求使用。

对外静态媒体不再无条件可读：头像/创作媒体要求作者仍为活跃账号且作品
对当前访问者可见；被禁用账号的论坛图片（出现在其内容中）也拒绝。只做
访问判定，不读取/传输文件字节（文件仍由 Nginx alias 提供）。
"""
from __future__ import annotations

from urllib.parse import unquote, urlsplit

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
    path = unquote(urlsplit(uri).path or '')
    if not path.startswith('/media/'):
        return Response(status=403)
    rel = path[len('/media/'):]
    segments = rel.split('/')
    if (not rel or "\\" in rel
            or any(seg in ('', '.', '..') for seg in segments)):
        return Response(status=403)
    if rel.startswith('user_avatars/'):
        profile = UserProfile.objects.select_related('user').filter(avatar=rel).first()
        if profile is None or not profile.user.is_active:
            return Response(status=403)
        return Response(status=200)
    if rel.startswith('user_creations/') or rel.startswith('creation_thumbnails/'):
        allowed = visible_creations(request.user).filter(
            Q(media_file=rel) | Q(thumbnail=rel)
        ).exists()
        return Response(status=200 if allowed else 403)
    if rel.startswith('forum_images/'):
        # 上传前预览尚无内容引用时允许；一旦出现在被禁用账号的内容中即拒绝。
        hidden = (
            ForumPost.objects.filter(author__is_active=False, content__contains=rel).exists()
            or ForumComment.objects.filter(author__is_active=False, content__contains=rel).exists()
        )
        return Response(status=403 if hidden else 200)
    # 非遗项目图片等公共静态媒体允许（文件存在性由 Nginx alias 判定）。
    return Response(status=200)
