# -*- coding: utf-8 -*-
"""管理后台登录与统计 API。"""
import logging

from django.contrib.auth import authenticate, login
from django.contrib.auth.models import User
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAdminUser
from rest_framework.response import Response

from ...models.creation import UserCreation
from ...models.forum import ForumPost, ForumReport
from ...redis_utils import redis_client
from ...utils import get_client_ip
from .common import log_admin_operation

logger = logging.getLogger(__name__)


# 认证 API

@api_view(['POST'])
@permission_classes([AllowAny])
def admin_login(request):
    username = request.data.get('username')
    password = request.data.get('password')
    # 与公共登录同一口径：JSON 真布尔，multipart 接受 "true"/"false"
    # 字符串；非法值与 "false" 一样按短会话处理（parse_strict_bool
    # 对非法值返回 None）。
    from ...utils import parse_strict_bool
    remember_me = parse_strict_bool(
        request.data.get('remember_me'), accept_string=True) or False

    if not username or not password:
        return Response(
            {'message': '请提供用户名和密码'},
            status=status.HTTP_400_BAD_REQUEST
        )

    ip = get_client_ip(request) or 'unknown'
    from django.conf import settings
    # 管理登录限流走共享 Redis(跨 worker 计数);Redis 不可用时失败关闭,
    # 不再用进程内 LocMem——伪造转发头与多 worker 都会让它形同虚设。
    # 本地调试开关 DISABLE_LOGIN_RATE_LIMIT=True 可临时关闭（生产默认 False）。
    if not getattr(settings, 'DISABLE_LOGIN_RATE_LIMIT', False):
        if not redis_client.is_available():
            logger.error('管理后台登录失败: 限流依赖 Redis 不可用')
            return Response(
                {'message': '登录服务暂时不可用，请稍后再试'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE
            )
        rate = redis_client.check_rate_limit('admin_login', ip, 5, 60)
        if not rate['allowed']:
            if rate.get('unavailable'):
                return Response(
                    {'message': '登录服务暂时不可用，请稍后再试'},
                    status=status.HTTP_503_SERVICE_UNAVAILABLE
                )
            return Response(
                {'message': '登录尝试次数过多，请1分钟后再试'},
                status=status.HTTP_429_TOO_MANY_REQUESTS
            )

    user = authenticate(username=username, password=password)

    if user is None:
        logger.warning(f'管理后台登录失败: {username}')
        return Response(
            {'message': '用户名或密码错误'},
            status=status.HTTP_401_UNAUTHORIZED
        )

    if not user.is_active:
        return Response(
            {'message': '账户已被禁用'},
            status=status.HTTP_403_FORBIDDEN
        )

    if not user.is_staff and not user.is_superuser:
        return Response(
            {'message': '您没有管理后台的访问权限'},
            status=status.HTTP_403_FORBIDDEN
        )

    # 登录成功清零限流计数(与旧进程内计数的成功重置语义一致)
    try:
        if redis_client.is_available():
            redis_client.delete_rate_limit('admin_login', ip)
    except Exception:  # noqa: BLE001 - 清零失败不阻断已通过认证的登录
        logger.warning('管理后台登录限流计数清零失败', exc_info=True)
    login(request, user)

    if remember_me:
        request.session.set_expiry(30 * 24 * 60 * 60)
    else:
        request.session.set_expiry(0)

    log_admin_operation(request, 'login', 'auth', resource_name=username)

    logger.info(f'管理后台登录成功: {username}')

    return Response({
        'id': user.id,
        'username': user.username,
        'email': user.email,
        'is_staff': user.is_staff,
        'is_superuser': user.is_superuser,
        'message': '登录成功'
    })


# 统计 API

@api_view(['GET'])
@permission_classes([IsAdminUser])
def admin_stats(request):
    from ...models import Heritage, News

    # created_at__date 查找按当前时区（Asia/Shanghai）截断；today 若取 UTC 日期，
    # 每日 16:00 前后两窗口相差一天。统一用本地时区的"今天"。
    today = timezone.localtime().date()
    week_ago = today - timezone.timedelta(days=7)

    return Response({
        'heritage_count': Heritage.objects.filter(is_active=True).count(),
        'news_count': News.objects.filter(is_active=True).count(),
        'user_count': User.objects.count(),
        'post_count': ForumPost.objects.count(),
        'creation_count': UserCreation.objects.count(),
        'today_user_count': User.objects.filter(date_joined__date=today).count(),
        'week_post_count': ForumPost.objects.filter(created_at__date__gte=week_ago).count(),
        'pending_report_count': ForumReport.objects.filter(status='pending').count(),
    })
