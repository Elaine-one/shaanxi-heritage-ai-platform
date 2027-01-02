# -*- coding: utf-8 -*-
"""论坛互动视图：点赞/收藏/举报/浏览/评论删除/置顶精华。

点赞、收藏、浏览等计数写入统一经由 ``services.counters`` 原子完成。
"""
from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import permissions, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from ...models.forum import ForumComment, ForumPost
from ...serializers.forum import ForumReportSerializer
from ...services import counters


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def toggle_post_like(request, post_id):
    """切换帖子点赞状态"""
    post = get_object_or_404(ForumPost, id=post_id, status='published', author__is_active=True)
    is_liked, like_count = counters.toggle_post_like(request.user, post)
    return Response({
        'is_liked': is_liked,
        'like_count': like_count
    })


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def toggle_comment_like(request, comment_id):
    """切换评论点赞状态"""
    comment = get_object_or_404(ForumComment, id=comment_id, is_deleted=False, author__is_active=True, post__status='published', post__author__is_active=True)
    is_liked, like_count = counters.toggle_comment_like(request.user, comment)
    return Response({
        'is_liked': is_liked,
        'like_count': like_count
    })


@api_view(['DELETE'])
@permission_classes([permissions.IsAuthenticated])
def delete_comment(request, comment_id):
    """删除评论"""
    comment = get_object_or_404(ForumComment, id=comment_id, is_deleted=False, author__is_active=True, post__status='published', post__author__is_active=True)

    # 权限检查：评论者本人、帖子作者、管理员可删除
    if not (comment.author == request.user or
            comment.post.author == request.user or
            request.user.is_staff):
        return Response(
            {'error': '您没有权限删除此评论'},
            status=status.HTTP_403_FORBIDDEN
        )

    with transaction.atomic():
        # 软删除：标记为已删除而不是真正删除
        comment.is_deleted = True
        comment.save(update_fields=['is_deleted'])
        # 帖子评论数与作者统计由计数服务在事务内扣减
        counters.on_forum_comment_deleted(comment)

    return Response(
        {'message': '评论已删除'},
        status=status.HTTP_200_OK
    )


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def toggle_post_favorite(request, post_id):
    """切换帖子收藏状态"""
    post = get_object_or_404(ForumPost, id=post_id, status='published', author__is_active=True)
    is_favorited, favorite_count = counters.toggle_post_favorite(request.user, post)
    return Response({
        'is_favorited': is_favorited,
        'favorite_count': favorite_count
    })


@api_view(['POST'])
@permission_classes([permissions.AllowAny])  # 允许匿名用户增加浏览量
def increment_post_view(request, post_id):
    """增加帖子浏览量"""
    post = get_object_or_404(ForumPost, id=post_id, status='published', author__is_active=True)

    # 每次访问都增加浏览量（与帖子详情 GET 共用同一计数实现）
    view_count = counters.increment_post_view(post)

    return Response({
        'view_count': view_count,
        'success': True
    })


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def report_post(request, post_id):
    """举报帖子"""
    post = get_object_or_404(ForumPost, id=post_id, status='published', author__is_active=True)

    serializer = ForumReportSerializer(data=request.data, context={'request': request})
    if serializer.is_valid():
        serializer.save(post=post)
        return Response(
            {'message': '举报已提交，我们会尽快处理'},
            status=status.HTTP_201_CREATED
        )
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def report_comment(request, comment_id):
    """举报评论"""
    comment = get_object_or_404(ForumComment, id=comment_id, is_deleted=False, author__is_active=True, post__status='published', post__author__is_active=True)

    serializer = ForumReportSerializer(data=request.data, context={'request': request})
    if serializer.is_valid():
        serializer.save(comment=comment)
        return Response(
            {'message': '举报已提交，我们会尽快处理'},
            status=status.HTTP_201_CREATED
        )
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
@permission_classes([permissions.IsAdminUser])
def toggle_post_pin(request, post_id):
    """设置/切换帖子置顶（管理员功能）。

    请求体携带合法布尔 ``pinned`` 时为幂等设置（调用方表达目标状态，
    传 false 不会被反向切换）；否则保持既有 toggle 语义。
    """
    post = get_object_or_404(ForumPost, id=post_id)

    from ...utils import QueryParamError, parse_strict_bool
    if isinstance(request.data, dict) and 'pinned' in request.data:
        # 键存在但值非法（如字符串 "false"）必须 400，不得静默反向 toggle。
        try:
            requested = parse_strict_bool(request.data['pinned'])
        except QueryParamError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    else:
        requested = None
    post.is_pinned = requested if requested is not None else (not post.is_pinned)
    post.save(update_fields=['is_pinned'])

    return Response({
        'is_pinned': post.is_pinned,
        'message': '置顶成功' if post.is_pinned else '取消置顶成功'
    })


@api_view(['POST'])
@permission_classes([permissions.IsAdminUser])
def toggle_post_feature(request, post_id):
    """设置/切换帖子精华（管理员功能）。

    请求体携带合法布尔 ``featured`` 时为幂等设置；否则保持 toggle 语义。
    """
    post = get_object_or_404(ForumPost, id=post_id)

    from ...utils import QueryParamError, parse_strict_bool
    if isinstance(request.data, dict) and 'featured' in request.data:
        try:
            requested = parse_strict_bool(request.data['featured'])
        except QueryParamError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    else:
        requested = None
    post.is_featured = requested if requested is not None else (not post.is_featured)
    post.save(update_fields=['is_featured'])

    return Response({
        'is_featured': post.is_featured,
        'message': '设为精华成功' if post.is_featured else '取消精华成功'
    })
