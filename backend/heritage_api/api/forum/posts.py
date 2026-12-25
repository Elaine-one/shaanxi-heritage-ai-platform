# -*- coding: utf-8 -*-
"""论坛帖子/评论/标签/统计与上传视图。"""
import logging

from django.db import transaction
from django.db.models import F, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import generics, permissions, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

from ...models.forum import ForumComment, ForumPost, ForumTag, ForumUserStats
from ...serializers.forum import (
    ForumCommentSerializer, ForumPostCreateSerializer, ForumPostDetailSerializer,
    ForumPostListSerializer, ForumTagSerializer, ForumUserStatsSerializer,
)
from ...services import counters
from ...validators import validate_forum_image_upload

logger = logging.getLogger(__name__)


class ForumPagination(PageNumberPagination):
    """论坛分页器"""
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 100


class ForumPostListView(generics.ListCreateAPIView):
    """论坛帖子列表视图"""
    serializer_class = ForumPostListSerializer
    pagination_class = ForumPagination
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]

    def get_queryset(self):
        queryset = ForumPost.objects.filter(
            status='published', author__is_active=True,
        ).select_related('author', 'author__profile').prefetch_related('tags')

        # 搜索参数
        search_query = self.request.query_params.get('q', '')
        tag_filter = self.request.query_params.get('tag', '')
        author_filter = self.request.query_params.get('author', '')
        sort_by = self.request.query_params.get('sort', 'latest')

        # 搜索过滤
        if search_query:
            queryset = queryset.filter(
                Q(title__icontains=search_query) |
                Q(content__icontains=search_query)
            )

        if tag_filter:
            queryset = queryset.filter(tags__name=tag_filter)

        if author_filter:
            queryset = queryset.filter(author__username=author_filter)

        # 排序
        if sort_by == 'hot':
            # 按热度排序：点赞数 * 2 + 评论数 * 3 + 浏览数 * 0.1
            queryset = queryset.annotate(
                hot_score=(
                    F('like_count') * 2 +
                    F('comment_count') * 3 +
                    F('view_count') * 0.1
                )
            ).order_by('-is_pinned', '-hot_score', '-created_at')
        elif sort_by == 'replies':
            queryset = queryset.order_by('-is_pinned', '-last_reply_at', '-created_at')
        elif sort_by == 'featured':
            queryset = queryset.filter(is_featured=True).order_by('-created_at')
        else:  # latest
            queryset = queryset.order_by('-is_pinned', '-created_at')

        return queryset.distinct()

    def get_serializer_class(self):
        if self.request.method == 'POST':
            return ForumPostCreateSerializer
        return ForumPostListSerializer


class ForumPostDetailView(generics.RetrieveUpdateDestroyAPIView):
    """论坛帖子详情视图"""
    queryset = ForumPost.objects.filter(status='published', author__is_active=True)
    serializer_class = ForumPostDetailSerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]

    def perform_update(self, serializer):
        # 只有作者或管理员可以编辑
        if (serializer.instance.author != self.request.user and
            not self.request.user.is_staff):
            raise permissions.PermissionDenied("您没有权限编辑此帖子")
        serializer.save()

    def perform_destroy(self, instance):
        # 只有作者或管理员可以删除
        if (instance.author != self.request.user and
            not self.request.user.is_staff):
            raise permissions.PermissionDenied("您没有权限删除此帖子")

        with transaction.atomic():
            # 软删除：修改状态而不是真正删除
            instance.status = 'deleted'
            instance.save()
            # 扣减作者发帖统计（计数服务原子扣减，防止下溢）
            counters.on_forum_post_deleted(instance.author)


class ForumCommentListCreateView(generics.ListCreateAPIView):
    """论坛评论列表和创建视图"""
    serializer_class = ForumCommentSerializer
    pagination_class = ForumPagination
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]

    def get_queryset(self):
        post_id = self.kwargs['post_id']
        sort_by = self.request.query_params.get('sort', 'time_asc')

        queryset = ForumComment.objects.filter(
            post_id=post_id,
            parent=None,  # 只返回顶级评论
            is_deleted=False,
            author__is_active=True,
            post__status='published',
            post__author__is_active=True,
        ).select_related('author', 'author__profile')

        if sort_by == 'time_desc':
            queryset = queryset.order_by('-created_at')
        elif sort_by == 'hot':
            queryset = queryset.order_by('-like_count', '-created_at')
        else:  # time_asc
            queryset = queryset.order_by('created_at')

        return queryset

    def perform_create(self, serializer):
        post_id = self.kwargs['post_id']
        post = get_object_or_404(
            ForumPost, id=post_id, status='published', author__is_active=True)

        if post.is_locked and not self.request.user.is_staff:
            raise permissions.PermissionDenied("此帖子已锁定，无法评论")

        serializer.save(post=post)


class ForumTagListView(generics.ListAPIView):
    """论坛标签列表视图"""
    queryset = ForumTag.objects.all()
    serializer_class = ForumTagSerializer
    pagination_class = None  # 不分页

    def get_queryset(self):
        queryset = super().get_queryset()
        search = self.request.query_params.get('search', '')
        if search:
            queryset = queryset.filter(name__icontains=search)
        return queryset[:50]  # 最多返回50个标签


class ForumUserStatsListView(generics.ListAPIView):
    """活跃用户排行榜视图"""
    serializer_class = ForumUserStatsSerializer
    pagination_class = None

    def get_queryset(self):
        # 返回本周最活跃的用户
        week_ago = timezone.now() - timezone.timedelta(days=7)
        return ForumUserStats.objects.filter(
            user__is_active=True,
            last_active_at__gte=week_ago,
        ).order_by('-experience')[:10]


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def upload_image(request):
    """上传图片：校验真实解码格式/像素/大小并重编码，服务端命名。"""
    if 'image' not in request.FILES:
        return Response({'error': '没有上传文件'}, status=status.HTTP_400_BAD_REQUEST)
    image_file = request.FILES['image']
    try:
        stored_path = validate_forum_image_upload(image_file)
    except ValueError as exc:
        return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    except Exception:
        logger.exception("论坛图片上传失败")
        return Response({'error': '文件上传失败'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    from django.core.files.storage import default_storage
    file_url = request.build_absolute_uri(default_storage.url(stored_path))
    return Response({'url': file_url, 'filename': stored_path})
