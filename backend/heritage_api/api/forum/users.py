# -*- coding: utf-8 -*-
"""论坛用户域视图：关注/用户搜索/活跃用户/我的列表/通知。"""
import logging

from django.contrib.auth.models import User
from django.db.models import Count, F, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from ...models.forum import ForumComment, ForumPost, ForumPostFavorite, ForumUserFollow
from ...serializers.forum import ForumPostListSerializer
from ...services import counters
from .posts import ForumPagination

logger = logging.getLogger(__name__)


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def check_user_follow_status(request, user_id):
    """检查用户关注状态"""
    target_user = get_object_or_404(User, id=user_id, is_active=True)

    if target_user == request.user:
        return Response({
            'is_following': False,
            'message': '不能关注自己'
        })

    is_following = ForumUserFollow.objects.filter(
        follower=request.user,
        following=target_user
    ).exists()

    return Response({
        'is_following': is_following
    })


@api_view(['POST', 'DELETE'])
@permission_classes([permissions.IsAuthenticated])
def toggle_user_follow(request, user_id):
    """关注/取关：POST 幂等建立关注（不切换），DELETE 幂等取关。

    此前 POST 是无参 toggle——重复提交会反转结果，调用方无法安全表达
    "建立关注"。切换语义保留在 POST /follow/toggle/。
    """
    target_user = get_object_or_404(User, id=user_id, is_active=True)

    if target_user == request.user:
        return Response(
            {'error': '不能关注自己'},
            status=status.HTTP_400_BAD_REQUEST
        )

    # 关注关系与双方统计由计数服务在事务内原子维护
    if request.method == 'POST':
        is_followed, follower_count = counters.follow_user(request.user, target_user)
    else:
        is_followed, follower_count = counters.toggle_user_follow(
            request.user, target_user, unfollow_only=True,
        )

    return Response({
        'is_following': is_followed,
        'is_followed': is_followed,
        'follower_count': follower_count
    })


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def toggle_follow_command(request, user_id):
    """显式切换命令端点：保留旧 toggle 语义（按当前状态反转）。"""
    target_user = get_object_or_404(User, id=user_id, is_active=True)
    if target_user == request.user:
        return Response({'error': '不能关注自己'}, status=status.HTTP_400_BAD_REQUEST)
    is_followed, follower_count = counters.toggle_user_follow(request.user, target_user)
    return Response({
        'is_following': is_followed,
        'is_followed': is_followed,
        'follower_count': follower_count
    })


@api_view(['GET'])
def search_users(request):
    """搜索用户（用于@功能）"""
    query = request.GET.get('q', '').strip()
    if not query or len(query) < 2:
        return Response([])

    users = User.objects.filter(
        username__icontains=query,
        is_active=True,
    ).select_related('profile')[:10]

    results = []
    for user in users:
        avatar_url = None
        if hasattr(user, 'profile') and user.profile.avatar:
            avatar_url = request.build_absolute_uri(user.profile.avatar.url)

        results.append({
            'id': user.id,
            'username': user.username,
            'avatar': avatar_url
        })

    return Response(results)


@api_view(['GET'])
def active_users(request):
    """获取活跃用户列表"""
    period = request.query_params.get('period', 'week')  # week, month, all

    # 根据时间段筛选
    if period == 'week':
        time_filter = timezone.now() - timezone.timedelta(days=7)
    elif period == 'month':
        time_filter = timezone.now() - timezone.timedelta(days=30)
    else:
        time_filter = None

    # 构建查询
    queryset = User.objects.filter(is_active=True).select_related('profile')

    if time_filter:
        # 按发帖和评论活跃度排序
        queryset = queryset.annotate(
            recent_posts=Count('forum_posts', filter=Q(forum_posts__created_at__gte=time_filter)),
            recent_comments=Count('forum_comments', filter=Q(forum_comments__created_at__gte=time_filter)),
            activity_score=F('recent_posts') * 2 + F('recent_comments')
        ).filter(activity_score__gt=0).order_by('-activity_score')
    else:
        # 按总发帖和评论数排序
        queryset = queryset.annotate(
            total_posts=Count('forum_posts'),
            total_comments=Count('forum_comments'),
            activity_score=F('total_posts') * 2 + F('total_comments')
        ).filter(activity_score__gt=0).order_by('-activity_score')

    # 限制返回数量
    users = queryset[:10]

    user_data = []
    for user in users:
        try:
            profile = user.profile
            avatar_url = profile.avatar.url if profile.avatar else None
        except Exception as e:
            # UserProfile 由 post_save 信号自动创建（models/user.py），常态下
            # profile 必存在，无头像走上面的条件分支不进这里；此 except 属
            # 异常防御（如信号未生效/资料行被外力删除），记 warning 避免静默吞掉
            logger.warning("获取用户头像失败: user_id=%s, %s: %s", user.id, type(e).__name__, e)
            avatar_url = None

        user_data.append({
            'id': user.id,
            'username': user.username,
            'first_name': user.first_name or user.username,
            'avatar': avatar_url,
            'activity_score': getattr(user, 'activity_score', 0)
        })

    return Response(user_data)


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def user_posts(request, user_id):
    """获取用户的帖子列表"""
    user = get_object_or_404(User, id=user_id, is_active=True)

    posts = ForumPost.objects.filter(
        author=user,
        status='published'
    ).order_by('-created_at')

    paginator = ForumPagination()
    page = paginator.paginate_queryset(posts, request)

    serializer = ForumPostListSerializer(
        page,
        many=True,
        context={'request': request}
    )

    return paginator.get_paginated_response(serializer.data)


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def user_favorites(request):
    """获取用户收藏的帖子列表"""
    favorites = ForumPostFavorite.objects.filter(
        user=request.user,
        post__status='published',
        post__author__is_active=True,
    ).select_related('post', 'post__author').order_by('-created_at')

    paginator = ForumPagination()
    page = paginator.paginate_queryset(favorites, request)

    posts = [favorite.post for favorite in page]
    serializer = ForumPostListSerializer(
        posts,
        many=True,
        context={'request': request}
    )

    return paginator.get_paginated_response(serializer.data)


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def user_notifications(request):
    """获取用户通知。

    通知源目前仅包含用户帖子的新评论（不含点赞、关注等其他事件）；
    返回最近至多 20 条的裸列表，无分页元信息。
    """
    user_posts = ForumPost.objects.filter(author=request.user)

    recent_comments = ForumComment.objects.filter(
        post__in=user_posts,
        is_deleted=False,
        author__is_active=True,
    ).exclude(
        author=request.user
    ).select_related(
        'author', 'post'
    ).order_by('-created_at')[:20]

    notifications = []
    for comment in recent_comments:
        notifications.append({
            'id': comment.id,
            'type': 'comment',
            'message': f"{comment.author.username} 评论了您的帖子 \"{comment.post.title}\"",
            'created_at': comment.created_at,
            'post_id': comment.post.id
        })

    return Response(notifications)


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def user_following_list(request):
    """获取用户关注列表"""
    following = ForumUserFollow.objects.filter(
        follower=request.user,
        following__is_active=True,
    ).select_related('following', 'following__profile').order_by('-created_at')

    paginator = ForumPagination()
    page = paginator.paginate_queryset(following, request)

    following_data = []
    for follow in page:
        user = follow.following
        avatar_url = None
        if hasattr(user, 'profile') and user.profile.avatar:
            avatar_url = request.build_absolute_uri(user.profile.avatar.url)

        # 获取用户统计信息
        stats = getattr(user, 'forum_stats', None)

        following_data.append({
            'user': {
                'id': user.id,
                'username': user.username,
                'avatar': avatar_url,
                'display_name': getattr(user.profile, 'display_name', '') if hasattr(user, 'profile') else '',
                'bio': getattr(user.profile, 'bio', '') if hasattr(user, 'profile') else '',
                'post_count': stats.post_count if stats else 0,
                'followers_count': stats.follower_count if stats else 0,
                'following_count': stats.following_count if stats else 0
            },
            'created_at': follow.created_at
        })

    return paginator.get_paginated_response(following_data)


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def user_followers_list(request):
    """获取用户粉丝列表"""
    followers = ForumUserFollow.objects.filter(
        following=request.user,
        follower__is_active=True,
    ).select_related('follower', 'follower__profile').order_by('-created_at')

    paginator = ForumPagination()
    page = paginator.paginate_queryset(followers, request)

    followers_data = []
    for follow in page:
        user = follow.follower
        avatar_url = None
        if hasattr(user, 'profile') and user.profile.avatar:
            avatar_url = request.build_absolute_uri(user.profile.avatar.url)

        # 获取用户统计信息
        stats = getattr(user, 'forum_stats', None)

        # 检查是否互相关注
        is_mutual = ForumUserFollow.objects.filter(
            follower=request.user,
            following=user
        ).exists()

        followers_data.append({
            'user': {
                'id': user.id,
                'username': user.username,
                'avatar': avatar_url,
                'display_name': getattr(user.profile, 'display_name', '') if hasattr(user, 'profile') else '',
                'bio': getattr(user.profile, 'bio', '') if hasattr(user, 'profile') else '',
                'post_count': stats.post_count if stats else 0,
                'followers_count': stats.follower_count if stats else 0,
                'following_count': stats.following_count if stats else 0
            },
            'created_at': follow.created_at,
            'is_mutual': is_mutual
        })

    return paginator.get_paginated_response(followers_data)
