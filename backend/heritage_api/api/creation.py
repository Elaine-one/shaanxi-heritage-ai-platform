# -*- coding: utf-8 -*-
"""用户创作与互动（作品/点赞/评论/浏览历史/收藏）API。"""
from datetime import timedelta
import logging

from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q, Count, F
from django.utils import timezone

from ..models.creation import (
    UserCreation, CreationLike, CreationComment,
    CreationViewHistory, CreationFavorite,
)
from ..serializers.creation import (
    UserCreationSerializer, CreationLikeSerializer, CreationCommentSerializer,
    CreationViewHistorySerializer, CreationFavoriteSerializer,
)
from ..utils import handle_view_count_increase, parse_positive_int_id

logger = logging.getLogger(__name__)


from ..services.visibility import visible_creations

# 保持既有内部命名从单点规则导入，避免各调用点各写一套可见性条件。
_visible_creations = visible_creations


class UserCreationViewSet(viewsets.ModelViewSet):
    """
    用户创作视图集

    管理用户的非遗创作内容，包括：
    - 创作列表查询（支持分页、筛选）
    - 创作详情查看（自动增加浏览量）
    - 创建、编辑、删除创作
    - 发布/取消发布创作
    - 精选/推荐管理（管理员）

    权限说明：
    - 列表、详情查看：公开访问
    - 创建、编辑、删除：需要登录

    筛选参数：
    - user_id: 按用户ID筛选
    - category/creation_type: 按创作类型筛选
    - status: 按状态筛选（draft/published）
    - tag: 按标签筛选
    - search: 搜索关键词（标题、描述）
    - is_featured: 是否精选（true/false）
    - is_public: 是否公开（true/false）
    """
    queryset = UserCreation.objects.all().order_by('-created_at')
    serializer_class = UserCreationSerializer

    def get_permissions(self):
        """根据请求方法设置不同的权限"""
        if self.action in ['list', 'retrieve', 'view', 'trending_tags', 'statistics', 'creation_types', 'status_options']:
            # 列表、详情查看、热门标签、统计数据等不需要认证
            permission_classes = [AllowAny]
        else:
            # 创建、修改、删除等操作需要认证
            permission_classes = [IsAuthenticated]
        return [permission() for permission in permission_classes]

    def get_queryset(self):
        queryset = _visible_creations(self.request.user).select_related('heritage')

        # 用户筛选（对外参数 user_id；非法值返回空集）
        user_filter = self.request.query_params.get('user_id')
        if user_filter:
            author_id = parse_positive_int_id(user_filter)
            if author_id is None:
                return queryset.none()
            queryset = queryset.filter(author_id=author_id)

        # 创作类型筛选 - 支持两种参数名：creation_type（旧）和category（新）
        creation_type = self.request.query_params.get('creation_type')
        category = self.request.query_params.get('category')

        # 优先使用category参数，如果没有则使用creation_type参数
        type_param = category if category and category != 'all' else creation_type
        if type_param:
            queryset = queryset.filter(type=type_param)

        # 状态筛选
        status = self.request.query_params.get('status')
        if status:
            queryset = queryset.filter(status=status)

        # 标签筛选（tags 为 JSON 数组字段；SQLite 不支持 contains lookup，
        # 在 Python 侧按数组精确匹配后回填主键，MySQL/SQLite 行为一致）
        tag = self.request.query_params.get('tag')
        if tag:
            matched_ids = [
                obj.pk for obj in queryset.select_related(None).only('id', 'tags')
                if isinstance(obj.tags, list) and tag in obj.tags
            ]
            queryset = queryset.filter(pk__in=matched_ids)

        # 搜索功能
        search = self.request.query_params.get('search')
        if search:
            queryset = queryset.filter(
                Q(title__icontains=search) |
                Q(description__icontains=search)
            )

        # 是否精选/公开（严格布尔：非法值 400，不再把乱码一律当 False）
        from rest_framework.exceptions import ValidationError as DRFValidationError
        from ..utils import QueryParamError, parse_query_bool
        for param in ('is_featured', 'is_public'):
            raw = self.request.query_params.get(param)
            if raw is not None:
                try:
                    parsed = parse_query_bool(raw, param=param)
                except QueryParamError as exc:
                    raise DRFValidationError(str(exc)) from None
                if parsed is not None:
                    queryset = queryset.filter(**{param: parsed})

        # 列表排序：热门/精选推荐/最新发布（前端传 sort=latest|hot|featured）
        sort = self.request.query_params.get('sort')
        if sort == 'hot':
            return queryset.order_by('-like_count', '-view_count', '-created_at')
        if sort == 'featured':
            return queryset.order_by('-is_featured', '-is_recommended', '-created_at')
        return queryset.order_by('-created_at')

    def retrieve(self, request, *args, **kwargs):
        """创作详情（纯读：浏览计数改由 POST view/ 显式记录）。"""
        instance = self.get_object()
        serializer = self.get_serializer(instance)
        return Response(serializer.data)

    @action(detail=True, methods=['post'])
    def view(self, request, pk=None):
        """记录一次创作浏览，返回最新浏览量。"""
        instance = self.get_object()
        count = handle_view_count_increase(instance, 'creation')
        return Response({'view_count': count})

    def perform_create(self, serializer):
        serializer.save(author=self.request.user)

    def _authorize_owner_or_staff(self, instance):
        if instance.author != self.request.user and not self.request.user.is_staff:
            raise PermissionDenied('没有权限操作此创作')

    def perform_update(self, serializer):
        self._authorize_owner_or_staff(serializer.instance)
        serializer.save()

    def perform_destroy(self, instance):
        self._authorize_owner_or_staff(instance)
        from ..services.media_cleanup import delete_media_names_if_unreferenced
        pk = instance.pk
        media_names = [name for name in (
            getattr(instance.media_file, "name", ""),
            getattr(instance.thumbnail, "name", ""),
        ) if name]
        # 行删除先行提交，文件清理挂到提交后执行：清理失败仅遗留孤儿文件，
        # 不产生指向已删文件的悬空引用（媒体为用户原创内容，不可重建）。
        with transaction.atomic():
            instance.delete()
        if media_names:
            transaction.on_commit(
                lambda: delete_media_names_if_unreferenced(media_names))
            logger.info("创作删除并挂起媒体清理 id=%s files=%s", pk, media_names)

    @action(detail=True, methods=['post'])
    def publish(self, request, pk=None):
        """发布创作"""
        creation = self.get_object()
        if creation.author != request.user:
            return Response({'error': '没有权限操作此创作'}, status=status.HTTP_403_FORBIDDEN)

        creation.status = 'published'
        creation.save()
        serializer = self.get_serializer(creation)
        return Response(serializer.data)

    @action(detail=True, methods=['post'])
    def unpublish(self, request, pk=None):
        """取消发布创作"""
        creation = self.get_object()
        if creation.author != request.user:
            return Response({'error': '没有权限操作此创作'}, status=status.HTTP_403_FORBIDDEN)

        creation.status = 'draft'
        creation.save()
        serializer = self.get_serializer(creation)
        return Response(serializer.data)

    def _set_creation_flag(self, request, pk, *, field, value, denied_message):
        if not request.user.is_staff:
            return Response({'error': denied_message}, status=status.HTTP_403_FORBIDDEN)
        creation = self.get_object()
        setattr(creation, field, value)
        creation.save()
        return Response(self.get_serializer(creation).data)

    @action(detail=True, methods=['post'])
    def feature(self, request, pk=None):
        """设为精选"""
        return self._set_creation_flag(
            request, pk, field='is_featured', value=True,
            denied_message='只有管理员可以设置精选')

    @action(detail=True, methods=['post'])
    def unfeature(self, request, pk=None):
        """取消精选"""
        return self._set_creation_flag(
            request, pk, field='is_featured', value=False,
            denied_message='只有管理员可以取消精选')

    @action(detail=True, methods=['post'])
    def recommend(self, request, pk=None):
        """设为推荐"""
        return self._set_creation_flag(
            request, pk, field='is_recommended', value=True,
            denied_message='只有管理员可以设置推荐')

    @action(detail=True, methods=['post'])
    def unrecommend(self, request, pk=None):
        """取消推荐"""
        return self._set_creation_flag(
            request, pk, field='is_recommended', value=False,
            denied_message='只有管理员可以取消推荐')

    @action(detail=False, methods=['get'])
    def my_creations(self, request):
        """获取当前用户的创作"""
        queryset = UserCreation.objects.filter(author=request.user).select_related('heritage')

        # 状态筛选
        status = request.query_params.get('status')
        if status:
            queryset = queryset.filter(status=status)

        page = self.paginate_queryset(queryset.order_by('-created_at'))
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def my_favorites(self, request):
        """获取当前用户收藏的创作"""
        # 获取用户收藏的创作ID
        favorite_creation_ids = CreationFavorite.objects.filter(
            user=request.user
        ).values_list('creation_id', flat=True)

        queryset = _visible_creations(request.user).filter(id__in=favorite_creation_ids)

        page = self.paginate_queryset(queryset.order_by('-created_at'))
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def creation_types(self, request):
        """获取所有创作类型"""
        type_choices = dict(UserCreation._meta.get_field('type').choices)
        result = [{'value': value, 'label': label} for value, label in type_choices.items()]
        return Response(result)

    @action(detail=False, methods=['get'])
    def status_options(self, request):
        """获取所有状态选项"""
        status_choices = dict(UserCreation._meta.get_field('status').choices)
        result = [{'value': value, 'label': label} for value, label in status_choices.items()]
        return Response(result)

    @action(detail=False, methods=['get'])
    def statistics(self, request):
        """获取创作统计数据"""
        try:
            # 总创作数量
            total_creations = UserCreation.objects.filter(status='published', is_public=True, author__is_active=True).count()

            # 今日创作数量
            # created_at__date 查找按当前时区（Asia/Shanghai）截断；today 若取 UTC 日期，
            # 每日 16:00 前后两窗口相差一天。统一用本地时区的"今天"。
            today = timezone.localtime().date()
            today_creations = UserCreation.objects.filter(
                status='published',
                is_public=True,
                author__is_active=True,
                created_at__date=today
            ).count()

            # 本周创作数量
            week_start = today - timedelta(days=today.weekday())
            week_creations = UserCreation.objects.filter(
                status='published',
                is_public=True,
                author__is_active=True,
                created_at__date__gte=week_start
            ).count()

            # 本月创作数量
            month_start = today.replace(day=1)
            month_creations = UserCreation.objects.filter(
                status='published',
                is_public=True,
                author__is_active=True,
                created_at__date__gte=month_start
            ).count()

            # 各类型创作数量
            type_stats = UserCreation.objects.filter(status='published', is_public=True, author__is_active=True).values('type').annotate(
                count=Count('id')
            ).order_by('-count')

            statistics = {
                'total': total_creations,
                'today': today_creations,
                'week': week_creations,
                'month': month_creations,
                'by_type': list(type_stats)
            }

            return Response(statistics)
        except Exception as e:
            logger.error(f"获取创作统计数据失败: {e}")
            return Response({'error': '获取统计数据失败'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=['get'])
    def trending_tags(self, request):
        """获取热门标签"""
        try:
            thirty_days_ago = timezone.now() - timedelta(days=30)

            creations = UserCreation.objects.filter(
                created_at__gte=thirty_days_ago,
                status='published',
                is_public=True,
                author__is_active=True,
            ).values_list('tags', flat=True)

            tag_counts = {}
            for tags_list in creations:
                if tags_list:
                    for tag in tags_list:
                        if tag:
                            tag_counts[tag] = tag_counts.get(tag, 0) + 1

            sorted_tags = sorted(tag_counts.items(), key=lambda x: x[1], reverse=True)[:20]

            result = [
                {
                    'name': tag_name,
                    'count': count
                }
                for tag_name, count in sorted_tags
            ]

            return Response(result)
        except Exception as e:
            logger.error(f"获取热门标签失败: {e}")
            return Response({'error': '获取热门标签失败'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=['get'])
    def view_history(self, request):
        """获取用户创作浏览历史"""
        try:
            user = request.user

            # 获取用户的创作浏览历史
            view_history = CreationViewHistory.objects.filter(
                user=user,
                creation__in=_visible_creations(user),
            ).select_related('creation').order_by('-viewed_at')

            # 序列化数据
            history_data = []
            for record in view_history:
                creation_data = self.get_serializer(record.creation).data
                creation_data['viewed_at'] = record.viewed_at.isoformat()
                history_data.append(creation_data)

            return Response(history_data)

        except Exception as e:
            logger.error(f"获取创作浏览历史失败: {e}")
            return Response({'error': '获取创作浏览历史失败'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class CreationLikeViewSet(viewsets.ModelViewSet):
    """
    创作点赞视图集

    管理用户对创作的点赞，包括：
    - 查看点赞列表
    - 切换点赞状态（点赞/取消点赞）
    - 检查点赞状态

    需要用户登录才能操作。
    """
    queryset = CreationLike.objects.all().order_by('-created_at')
    serializer_class = CreationLikeSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        # 只返回当前登录用户的点赞；隐藏被禁用作者的创作
        return CreationLike.objects.filter(
            user=self.request.user,
            creation__in=_visible_creations(self.request.user),
        ).order_by('-created_at')

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    @action(detail=False, methods=['post'], url_path='toggle')
    def toggle_like(self, request):
        """切换点赞状态"""
        user = request.user
        creation_id = parse_positive_int_id(request.data.get('creation_id'))
        if creation_id is None:
            return Response({'error': '缺少creation_id参数'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            creation = _visible_creations(request.user).get(id=creation_id)
        except UserCreation.DoesNotExist:
            return Response({'error': '创作不存在'}, status=status.HTTP_404_NOT_FOUND)

        with transaction.atomic():
            # 锁作品行串行化同一作品的互动切换，避免 MySQL 并发 check-then-act 死锁/计数漂移。
            locked = UserCreation.objects.select_for_update().get(pk=creation.pk)
            deleted, _ = CreationLike.objects.filter(user=user, creation=locked).delete()
            if deleted:
                UserCreation.objects.filter(pk=locked.pk, like_count__gt=0).update(
                    like_count=F('like_count') - 1)
                liked = False
            else:
                CreationLike.objects.create(user=user, creation=locked)
                UserCreation.objects.filter(pk=locked.pk).update(
                    like_count=F('like_count') + 1)
                liked = True
            creation.refresh_from_db(fields=['like_count'])
        return Response({
            'message': '点赞成功' if liked else '取消点赞成功',
            'liked': liked,
            'like_count': creation.like_count,
        })

    @action(detail=False, methods=['post'], url_path='set')
    def set_like(self, request):
        """幂等设置点赞状态：重复请求不会反转。"""
        user = request.user
        creation_id = parse_positive_int_id(request.data.get('creation_id'))
        if creation_id is None:
            return Response({'error': '缺少creation_id参数'}, status=status.HTTP_400_BAD_REQUEST)
        liked = request.data.get('liked')
        if not isinstance(liked, bool):
            return Response({'error': 'liked 必须为布尔值'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            creation = _visible_creations(user).get(id=creation_id)
        except UserCreation.DoesNotExist:
            return Response({'error': '创作不存在'}, status=status.HTTP_404_NOT_FOUND)
        with transaction.atomic():
            locked = UserCreation.objects.select_for_update().get(pk=creation.pk)
            if liked:
                _like, created = CreationLike.objects.get_or_create(user=user, creation=locked)
                if created:
                    UserCreation.objects.filter(pk=locked.pk).update(
                        like_count=F('like_count') + 1)
            else:
                deleted, _ = CreationLike.objects.filter(user=user, creation=locked).delete()
                if deleted:
                    UserCreation.objects.filter(pk=locked.pk, like_count__gt=0).update(
                        like_count=F('like_count') - 1)
            locked.refresh_from_db(fields=['like_count'])
        return Response({
            'message': '点赞成功' if liked else '取消点赞成功',
            'liked': liked,
            'like_count': locked.like_count,
        })

    @action(detail=False, methods=['get'], url_path='check')
    def check_like(self, request):
        """检查是否已点赞"""
        creation_id = parse_positive_int_id(request.query_params.get('creation_id'))
        if creation_id is None:
            return Response({'error': '缺少creation_id参数'}, status=status.HTTP_400_BAD_REQUEST)
        is_liked = (
            _visible_creations(request.user).filter(id=creation_id).exists()
            and CreationLike.objects.filter(user=request.user, creation_id=creation_id).exists()
        )
        return Response({'liked': is_liked})


class CreationCommentViewSet(viewsets.ModelViewSet):
    """
    创作评论视图集

    管理用户对创作的评论，包括：
    - 查看评论列表（支持按创作、用户筛选）
    - 发表评论
    - 点赞评论
    - 删除评论（评论者、创作作者、管理员可删除）

    需要用户登录才能发表评论。

    筛选参数：
    - creation_id: 按创作ID筛选评论
    - user_id: 按用户ID筛选评论
    """
    queryset = CreationComment.objects.all().order_by('-created_at')
    serializer_class = CreationCommentSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        queryset = CreationComment.objects.select_related(
            'user', 'parent__user', 'creation__author')

        # 创作/用户筛选
        creation_filter = self.request.query_params.get('creation_id')
        if creation_filter:
            creation_id = parse_positive_int_id(creation_filter)
            if creation_id is None:
                return queryset.none()
            queryset = queryset.filter(creation_id=creation_id)
        user_filter = self.request.query_params.get('user_id')
        if user_filter:
            user_id = parse_positive_int_id(user_filter)
            if user_id is None:
                return queryset.none()
            queryset = queryset.filter(user_id=user_id)

        # 只显示活跃评论；评论作者被禁用或作品不可见时均不对外返回
        queryset = queryset.filter(
            is_active=True,
            user__is_active=True,
            creation__in=_visible_creations(self.request.user),
        )

        return queryset.order_by('-created_at')

    def create(self, request, *args, **kwargs):
        """创建评论；评论数原子递增，父评论须属于同一创作。"""
        creation_id = parse_positive_int_id(request.data.get('creation_id'))
        if creation_id is None:
            return Response({'error': '缺少creation_id参数'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            creation = _visible_creations(request.user).get(id=creation_id)
        except UserCreation.DoesNotExist:
            return Response({'error': '创作不存在'}, status=status.HTTP_404_NOT_FOUND)

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        parent = serializer.validated_data.get('parent')
        if parent is not None and parent.creation_id != creation.pk:
            return Response({'error': '父评论不属于该创作'}, status=status.HTTP_400_BAD_REQUEST)
        with transaction.atomic():
            # 先锁作品行：避免并发插入评论外键持有父行共享锁后升级更新引发 MySQL 死锁。
            locked_creation = UserCreation.objects.select_for_update().get(pk=creation.pk)
            serializer.save(user=request.user, creation=locked_creation)
            UserCreation.objects.filter(pk=locked_creation.pk).update(
                comment_count=F('comment_count') + 1)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    # 历史上的 POST .../comments/{id}/like/（每次调用无条件 like_count+1、
    # 无点赞关系表去重）已退役：全仓无调用方，允许破坏性收窄，请求自然 404。

    def update(self, request, *args, **kwargs):
        """仅评论作者可编辑，且父评论校验遵循同一可见创作口径。"""
        comment = self.get_object()
        if comment.user_id != request.user.id:
            return Response({'error': '没有权限修改此评论'}, status=status.HTTP_403_FORBIDDEN)
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        comment = self.get_object()
        if comment.user_id != request.user.id:
            return Response({'error': '没有权限修改此评论'}, status=status.HTTP_403_FORBIDDEN)
        return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        """删除评论 - 重写删除逻辑，添加权限控制"""
        comment = self.get_object()

        # 权限检查：评论者本人、创作作者、管理员可删除
        if not (comment.user == request.user or
                comment.creation.author == request.user or
                request.user.is_staff):
            return Response(
                {'error': '您没有权限删除此评论'},
                status=status.HTTP_403_FORBIDDEN
            )

        with transaction.atomic():
            UserCreation.objects.select_for_update().filter(pk=comment.creation_id).first()
            comment.is_active = False
            comment.save(update_fields=['is_active'])
            UserCreation.objects.filter(
                pk=comment.creation_id, comment_count__gt=0
            ).update(comment_count=F('comment_count') - 1)
        return Response(
            {'message': '评论已删除'},
            status=status.HTTP_200_OK
        )


class CreationViewHistoryViewSet(viewsets.ModelViewSet):
    """
    创作浏览历史视图集

    管理用户的创作浏览历史，包括：
    - 查看浏览历史列表
    - 记录浏览行为
    - 清除浏览历史

    需要用户登录才能操作。
    """
    queryset = CreationViewHistory.objects.all().order_by('-viewed_at')
    serializer_class = CreationViewHistorySerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        # 只返回当前登录用户且作者仍活跃的可见作品浏览历史
        return CreationViewHistory.objects.filter(
            user=self.request.user,
            creation__in=_visible_creations(self.request.user),
        )

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    @action(detail=False, methods=['delete'])
    def clear(self, request):
        """清除用户所有创作浏览历史"""
        try:
            user = request.user
            deleted_count = CreationViewHistory.objects.filter(user=user).delete()[0]
            return Response({
                'message': f'已清除 {deleted_count} 条创作浏览历史记录'
            })
        except Exception as e:
            logger.error(f"清除创作浏览历史失败: {e}")
            return Response({'error': '清除创作浏览历史失败'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=['post'])
    def record_view(self, request):
        """记录创作浏览（更新已有记录的最后浏览时间）"""
        creation_id = parse_positive_int_id(request.data.get('creation_id'))
        if creation_id is None:
            return Response({'error': '缺少creation_id参数'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            creation = _visible_creations(request.user).get(id=creation_id)
        except UserCreation.DoesNotExist:
            return Response({'error': '创作不存在'}, status=status.HTTP_404_NOT_FOUND)

        view_history, created = CreationViewHistory.objects.get_or_create(
            user=request.user, creation=creation)
        if not created:
            CreationViewHistory.objects.filter(pk=view_history.pk).update(viewed_at=timezone.now())
            view_history.refresh_from_db(fields=['viewed_at'])
        serializer = self.get_serializer(view_history)
        return Response(serializer.data)


class CreationFavoriteViewSet(viewsets.ModelViewSet):
    """
    创作收藏视图集

    管理用户对创作的收藏，包括：
    - 查看收藏列表
    - 切换收藏状态（收藏/取消收藏）
    - 检查收藏状态

    需要用户登录才能操作。
    """
    queryset = CreationFavorite.objects.all().order_by('-created_at')
    serializer_class = CreationFavoriteSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        # 只返回当前登录用户的收藏，并按创建时间降序排序
        # 使用select_related优化查询，避免N+1问题
        return CreationFavorite.objects.filter(
            user=self.request.user,
            creation__in=_visible_creations(self.request.user),
        ).select_related(
            'creation',
            'creation__author'
        ).order_by('-created_at')

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    @action(detail=False, methods=['post'], url_path='toggle')
    def toggle_favorite(self, request):
        """切换收藏状态"""
        creation_id = parse_positive_int_id(request.data.get('creation_id'))
        if creation_id is None:
            return Response({'error': '缺少creation_id参数'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            creation = _visible_creations(request.user).get(id=creation_id)
        except UserCreation.DoesNotExist:
            return Response({'error': '创作不存在'}, status=status.HTTP_404_NOT_FOUND)

        with transaction.atomic():
            locked = UserCreation.objects.select_for_update().get(pk=creation.pk)
            deleted, _ = CreationFavorite.objects.filter(
                user=request.user, creation=locked).delete()
            if deleted:
                favorited = False
            else:
                CreationFavorite.objects.create(user=request.user, creation=locked)
                favorited = True
        if favorited:
            return Response({'message': '收藏成功', 'favorited': True})
        return Response({'message': '取消收藏成功', 'favorited': False})

    @action(detail=False, methods=['post'], url_path='set')
    def set_favorite(self, request):
        """幂等设置收藏状态：重复请求不会反转。"""
        creation_id = parse_positive_int_id(request.data.get('creation_id'))
        if creation_id is None:
            return Response({'error': '缺少creation_id参数'}, status=status.HTTP_400_BAD_REQUEST)
        favorited = request.data.get('favorited')
        if not isinstance(favorited, bool):
            return Response({'error': 'favorited 必须为布尔值'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            creation = _visible_creations(request.user).get(id=creation_id)
        except UserCreation.DoesNotExist:
            return Response({'error': '创作不存在'}, status=status.HTTP_404_NOT_FOUND)
        with transaction.atomic():
            locked = UserCreation.objects.select_for_update().get(pk=creation.pk)
            if favorited:
                CreationFavorite.objects.get_or_create(
                    user=request.user, creation=locked)
            else:
                CreationFavorite.objects.filter(
                    user=request.user, creation=locked).delete()
        return Response({
            'message': '收藏成功' if favorited else '取消收藏成功',
            'favorited': favorited,
        })

    @action(detail=False, methods=['get'], url_path='check')
    def check_favorite(self, request):
        """检查是否已收藏"""
        creation_id = parse_positive_int_id(request.query_params.get('creation_id'))
        if creation_id is None:
            return Response({'error': '缺少creation_id参数'}, status=status.HTTP_400_BAD_REQUEST)
        is_favorited = (
            _visible_creations(request.user).filter(id=creation_id).exists()
            and CreationFavorite.objects.filter(
                user=request.user, creation_id=creation_id).exists()
        )
        return Response({'favorited': is_favorited})
