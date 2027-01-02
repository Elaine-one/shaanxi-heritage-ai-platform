# -*- coding: utf-8 -*-
"""用户资料、统计、数据导出与账号注销 API。"""
from datetime import timedelta
import io
import json
import logging
import zipfile

from django.db import transaction
from django.db.models import Count, F, Sum
from django.db.models.functions import TruncDate
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import UserFavorite, UserHistory
from ..models.creation import (
    CreationComment, CreationLike, CreationViewHistory, UserCreation,
)
from ..models.user import UserProfile
from ..serializers.user import UserAccountSerializer, UserProfileSerializer
from ..validators import validate_avatar_upload

logger = logging.getLogger(__name__)


class UserProfileViewSet(viewsets.GenericViewSet):
    """本人资料视图：仅显式动作，不存在通用增删改入口。

    - GET  /api/profile/me/               读取当前登录用户
    - PATCH /api/profile/update_profile/  更新 display_name/bio（PUT 不再接受）
    - POST /api/profile/upload-avatar/    上传并校验头像
    - POST /api/profile/clear-avatar/     清除头像
    """
    serializer_class = UserAccountSerializer
    permission_classes = [IsAuthenticated]

    def me(self, request):
        """获取当前登录用户的详细信息，包括头像"""
        return Response(UserAccountSerializer(request.user).data)

    def update_profile(self, request):
        """PATCH 更新当前登录用户的 display_name/bio。"""
        serializer = UserAccountSerializer(
            request.user, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def upload_avatar(self, request):
        """上传用户头像：校验真实图片、大小与像素后重编码为服务端命名文件。"""
        upload = request.FILES.get('avatar')
        if upload is None:
            return Response({'error': '没有提供头像文件'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            stored_name = validate_avatar_upload(upload)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        user = request.user
        profile, _ = UserProfile.objects.get_or_create(user=user)
        old_name = profile.avatar.name if profile.avatar else ""
        profile.avatar = stored_name
        profile.save(update_fields=['avatar'])
        # 引用已切换后再清理旧文件；失败仅遗留孤儿文件（记 warning），
        # 不因清理失败把已成功的上传当作错误返回。
        if old_name and old_name != stored_name:
            from ..services.media_cleanup import delete_storage_files
            transaction.on_commit(lambda: delete_storage_files([old_name]))
        return Response(UserProfileSerializer(profile).data)

    def clear_avatar(self, request):
        """清除用户头像（设置为默认头像）。

        先解除数据库引用并提交，再删文件：清理失败仅遗留孤儿文件，
        不产生指向已删文件的悬空引用。
        """
        user = request.user
        profile, _ = UserProfile.objects.get_or_create(user=user)
        old_name = profile.avatar.name if profile.avatar else ""
        if profile.avatar:
            profile.avatar = None
            with transaction.atomic():
                profile.save(update_fields=['avatar'])
            from ..services.media_cleanup import delete_storage_files
            transaction.on_commit(lambda: delete_storage_files([old_name]))
        return Response(UserProfileSerializer(profile).data)


class UserAnalyticsView(APIView):
    """用户创作分析（只读 GET；不导出、不删除账号）。"""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        """获取用户创作分析数据；按日趋势一次聚合，避免按天循环查询。"""
        try:
            user = request.user
            range_param = request.query_params.get('range', '7')
            try:
                days = int(range_param)
            except (TypeError, ValueError):
                days = 7
            days = max(1, min(days, 365))

            # created_at__date 查找按当前时区（Asia/Shanghai）截断；today 若取 UTC 日期，
            # 每日 16:00 前后两窗口相差一天。统一用本地时区的"今天"。
            today = timezone.localtime().date()
            start_date = today - timedelta(days=days)
            user_creations = UserCreation.objects.filter(
                author=user, created_at__date__gte=start_date)

            # 保持原统计口径：某日浏览量 = 该日创建的作品在该日产生的浏览数。
            # 使用聚合查询生成全区间结果，查询数不随 days 增长。
            view_rows = (
                CreationViewHistory.objects.filter(
                    creation__author=user,
                    creation__created_at__date__gte=start_date,
                    creation__created_at__date__lte=today,
                    viewed_at__date__gte=start_date,
                    viewed_at__date__lte=today,
                )
                .annotate(
                    creation_day=TruncDate('creation__created_at'),
                    viewed_day=TruncDate('viewed_at'),
                )
                .filter(creation_day=F('viewed_day'))
                .values('viewed_day')
                .annotate(total=Count('id'))
            )
            views_by_day = {row['viewed_day']: row['total'] for row in view_rows}
            views_labels = []
            views_data = []
            current_date = start_date
            while current_date <= today:
                views_labels.append(current_date.strftime('%m-%d'))
                views_data.append(views_by_day.get(current_date, 0))
                current_date += timedelta(days=1)

            type_stats = user_creations.values('type').annotate(count=Count('id'))
            type_labels = []
            type_data = []
            type_choices = dict(UserCreation._meta.get_field('type').choices)
            for stat in type_stats:
                type_labels.append(type_choices.get(stat['type'], stat['type']))
                type_data.append(stat['count'])

            top_creations = user_creations.annotate(
                views_count=Count('view_history', distinct=True),
                likes_count=Count('likes', distinct=True),
                comments_count=Count('comments', distinct=True),
            ).order_by('-views_count')[:5]
            top_creations_data = [{
                'title': creation.title,
                'views': creation.views_count,
                'likes': creation.likes_count,
                'comments': creation.comments_count,
            } for creation in top_creations]

            total_likes = CreationLike.objects.filter(creation__author=user).count()
            total_comments = CreationComment.objects.filter(creation__author=user).count()
            total_shares = (UserCreation.objects.filter(author=user)
                            .aggregate(total=Sum('share_count'))['total'] or 0)

            return Response({
                'views': {'labels': views_labels, 'data': views_data},
                'types': {'labels': type_labels, 'data': type_data},
                'top_creations': top_creations_data,
                'interactions': {
                    'likes': total_likes,
                    'comments': total_comments,
                    'shares': total_shares,
                },
            })
        except Exception:
            logger.exception("获取分析数据失败")
            return Response({'error': '获取分析数据失败，请稍后重试'},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class UserDataExportView(APIView):
    """导出当前用户的网站账号与内容数据（POST；不含 Agent 对话/规划/报告）。"""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        try:
            user = request.user
            zip_buffer = io.BytesIO()
            with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zip_file:
                user_data = {
                    'username': user.username,
                    'email': user.email,
                    'first_name': user.first_name,
                    'last_name': user.last_name,
                    'date_joined': user.date_joined.isoformat(),
                    'last_login': user.last_login.isoformat() if user.last_login else None,
                }
                creations = list(UserCreation.objects.filter(author=user))
                creations_data = [{
                    'id': creation.id,
                    'title': creation.title,
                    'description': creation.description,
                    'type': creation.type,
                    'status': creation.status,
                    'created_at': creation.created_at.isoformat(),
                    'updated_at': creation.updated_at.isoformat(),
                    'media_file_url': creation.media_file.url if creation.media_file else None,
                    'thumbnail_url': creation.thumbnail.url if creation.thumbnail else None,
                } for creation in creations]

                favorites_data = [{
                    'heritage_id': favorite.heritage.id,
                    'heritage_name': favorite.heritage.name,
                    'created_at': favorite.created_at.isoformat(),
                } for favorite in UserFavorite.objects.filter(user=user, heritage__is_active=True).select_related('heritage')]

                history_data = [{
                    'heritage_id': record.heritage.id,
                    'heritage_name': record.heritage.name,
                    'visit_time': record.visit_time.isoformat(),
                } for record in UserHistory.objects.filter(user=user, heritage__is_active=True).select_related('heritage')]

                likes_data = [{
                    'creation_id': like.creation.id,
                    'created_at': like.created_at.isoformat(),
                } for like in CreationLike.objects.filter(user=user).select_related('creation')]

                comments_data = [{
                    'creation_id': comment.creation.id,
                    'content': comment.content,
                    'created_at': comment.created_at.isoformat(),
                    'like_count': comment.like_count,
                } for comment in CreationComment.objects.filter(user=user).select_related('creation')]

                export_data = {
                    'export_scope': {
                        'included': [
                            'account_profile', 'creations', 'favorites', 'history',
                            'likes', 'comments', 'creation_media_files',
                        ],
                        'excluded': [
                            'AI 对话与转录', '规划草稿与工作稿', '攻略报告',
                            '长期记忆偏好', 'Agent 运行审计数据',
                        ],
                        'note': '本导出仅覆盖网站账号与内容数据；不含 Agent 服务数据。',
                    },
                    'user_info': user_data,
                    'creations': creations_data,
                    'favorites': favorites_data,
                    'history': history_data,
                    'likes': likes_data,
                    'comments': comments_data,
                }
                zip_file.writestr(
                    'user_data.json', json.dumps(export_data, ensure_ascii=False, indent=2))

                for creation in creations:
                    if creation.media_file:
                        try:
                            with creation.media_file.open('rb') as media_file:
                                zip_file.writestr(
                                    f'creations/files/{creation.id}_{creation.media_file.name}',
                                    media_file.read())
                        except Exception as exc:
                            logger.warning("导出创作媒体文件失败 id=%s: %s", creation.id, exc)
                    if creation.thumbnail:
                        try:
                            with creation.thumbnail.open('rb') as thumbnail:
                                zip_file.writestr(
                                    f'creations/images/{creation.id}_{creation.thumbnail.name}',
                                    thumbnail.read())
                        except Exception as exc:
                            logger.warning("导出创作缩略图失败 id=%s: %s", creation.id, exc)

            zip_buffer.seek(0)
            response = HttpResponse(zip_buffer.read(), content_type='application/zip')
            response['Content-Disposition'] = (
                f'attachment; filename="user_data_{user.username}_'
                f'{timezone.localtime().strftime("%Y%m%d")}.zip"')
            return response
        except Exception:
            logger.exception("导出用户数据失败")
            return Response({'error': '导出数据失败，请稍后重试'},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class UserStatsView(APIView):
    """用户统计数据视图。"""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        favorites_count = UserFavorite.objects.filter(user=user).count()
        visits_count = UserHistory.objects.filter(user=user).count()
        comments_count = CreationComment.objects.filter(user=user).count()
        from ..models.forum import ForumUserFollow
        following_count = ForumUserFollow.objects.filter(follower=user).count()
        followers_count = ForumUserFollow.objects.filter(following=user).count()
        return Response({
            'favorites_count': favorites_count,
            'visits_count': visits_count,
            'comments_count': comments_count,
            'following_count': following_count,
            'followers_count': followers_count,
        })
