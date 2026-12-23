from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import NotFound
from rest_framework.permissions import IsAdminUser, AllowAny
from rest_framework.response import Response
from rest_framework.utils.urls import remove_query_param, replace_query_param
from django.contrib.auth import authenticate, login
from django.contrib.auth.models import User
from django.db.models import Q
from rest_framework.pagination import PageNumberPagination
from django.utils import timezone
import logging

from ..models import AdminOperationLog
from ..forum_models import (
    ForumPost, ForumTag, ForumReport,
    ForumAnnouncement, ForumRule
)
from ..creation_models import UserCreation
from ..utils import get_client_ip
from ..redis_utils import redis_client

logger = logging.getLogger(__name__)


class AdminUserPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 100


def log_admin_operation(request, action, resource_type, resource_id=None, resource_name='', detail=None):
    AdminOperationLog.objects.create(
        user=request.user if request.user.is_authenticated else None,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        resource_name=resource_name,
        detail=detail or {},
        ip_address=get_client_ip(request),
    )


# ==================== 认证 API ====================

@api_view(['POST'])
@permission_classes([AllowAny])
def admin_login(request):
    username = request.data.get('username')
    password = request.data.get('password')
    remember_me = request.data.get('remember_me', False)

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


# ==================== 统计 API ====================

@api_view(['GET'])
@permission_classes([IsAdminUser])
def admin_stats(request):
    from ..models import Heritage, News

    today = timezone.now().date()
    week_ago = today - timezone.timedelta(days=7)

    return Response({
        'heritage_count': Heritage.objects.count(),
        'news_count': News.objects.count(),
        'user_count': User.objects.count(),
        'post_count': ForumPost.objects.count(),
        'creation_count': UserCreation.objects.count(),
        'today_user_count': User.objects.filter(date_joined__date=today).count(),
        'week_post_count': ForumPost.objects.filter(created_at__date__gte=week_ago).count(),
        'pending_report_count': ForumReport.objects.filter(status='pending').count(),
    })


# ==================== 操作记录 API ====================

@api_view(['GET'])
@permission_classes([IsAdminUser])
def admin_operation_log_list(request):
    """合并两类管理日志并分页；按页有界读取，避免全表载入内存。"""
    from django.contrib.admin.models import LogEntry

    action_map = {1: 'create', 2: 'update', 3: 'delete'}
    action_flag = next((flag for flag, name in action_map.items() if name == request.query_params.get('action')), None)

    custom_logs = AdminOperationLog.objects.select_related('user').all()
    django_logs = LogEntry.objects.select_related('user', 'content_type').all()

    resource_type = request.query_params.get('resource_type')
    action_filter = request.query_params.get('action')

    if resource_type:
        custom_logs = custom_logs.filter(resource_type=resource_type)
        django_logs = django_logs.filter(content_type__model__icontains=resource_type)
    if action_filter:
        custom_logs = custom_logs.filter(action=action_filter)
        django_logs = django_logs.filter(action_flag=action_flag) if action_flag is not None else django_logs.none()

    paginator = AdminUserPagination()
    page_size = paginator.get_page_size(request) or paginator.page_size
    total_count = custom_logs.count() + django_logs.count()
    total_pages = max(1, (total_count + page_size - 1) // page_size)
    raw_page = request.query_params.get(paginator.page_query_param, 1)
    if raw_page in paginator.last_page_strings:
        page_number = total_pages
    else:
        try:
            page_number = int(raw_page)
        except (TypeError, ValueError):
            raise NotFound()
        if page_number < 1 or page_number > total_pages:
            raise NotFound()

    # 合并排序的前 offset+page_size 条必然落在各来源各自前 offset+page_size 条内。
    window = page_number * page_size
    combined = []
    for log in custom_logs.order_by('-created_at')[:window]:
        combined.append({
            'id': f'custom_{log.id}',
            'source': 'vue_admin',
            'user': log.user.username if log.user else '未知',
            'action': log.action,
            'action_display': log.get_action_display(),
            'resource_type': log.resource_type,
            'resource_id': log.resource_id,
            'resource_name': log.resource_name,
            'detail': log.detail,
            'ip_address': log.ip_address,
            'created_at': log.created_at.isoformat(),
        })
    for log in django_logs.order_by('-action_time')[:window]:
        combined.append({
            'id': f'django_{log.id}',
            'source': 'django_admin',
            'user': log.user.username if log.user else '未知',
            'action': action_map.get(log.action_flag, 'update'),
            'action_display': log.get_action_flag_display(),
            'resource_type': log.content_type.model if log.content_type else '',
            'resource_id': log.object_id,
            'resource_name': log.object_repr,
            'detail': {'change_message': log.change_message},
            'ip_address': None,
            'created_at': log.action_time.isoformat(),
        })

    combined.sort(key=lambda x: x['created_at'], reverse=True)
    offset = (page_number - 1) * page_size
    results = combined[offset:offset + page_size]

    url = request.build_absolute_uri()
    next_link = (replace_query_param(url, paginator.page_query_param, page_number + 1)
                 if page_number < total_pages else None)
    if page_number > 1:
        previous_number = page_number - 1
        previous_link = (remove_query_param(url, paginator.page_query_param)
                         if previous_number == 1 else
                         replace_query_param(url, paginator.page_query_param, previous_number))
    else:
        previous_link = None

    return Response({
        'count': total_count,
        'next': next_link,
        'previous': previous_link,
        'results': results,
    })


# ==================== 用户管理 API ====================

@api_view(['GET'])
@permission_classes([IsAdminUser])
def admin_user_list(request):
    users = User.objects.select_related('profile').all().order_by('-date_joined')

    search = request.query_params.get('search')
    if search:
        users = users.filter(
            Q(username__icontains=search) |
            Q(email__icontains=search)
        )

    is_active = request.query_params.get('is_active')
    if is_active is not None:
        users = users.filter(is_active=is_active.lower() == 'true')

    is_staff = request.query_params.get('is_staff')
    if is_staff is not None:
        users = users.filter(is_staff=is_staff.lower() == 'true')

    paginator = AdminUserPagination()
    page = paginator.paginate_queryset(users, request)

    data = []
    for u in page:
        data.append({
            'id': u.id,
            'username': u.username,
            'email': u.email,
            'is_active': u.is_active,
            'is_staff': u.is_staff,
            'is_superuser': u.is_superuser,
            'date_joined': u.date_joined.isoformat() if u.date_joined else None,
            'last_login': u.last_login.isoformat() if u.last_login else None,
        })

    return paginator.get_paginated_response(data)


@api_view(['POST'])
@permission_classes([IsAdminUser])
def admin_user_create(request):
    username = request.data.get('username')
    password = request.data.get('password')
    email = request.data.get('email', '')

    if not username or not password:
        return Response({'message': '用户名和密码不能为空'}, status=status.HTTP_400_BAD_REQUEST)

    if User.objects.filter(username=username).exists():
        return Response({'message': '用户名已存在'}, status=status.HTTP_400_BAD_REQUEST)

    if email and User.objects.filter(email=email).exists():
        return Response({'message': '邮箱已存在'}, status=status.HTTP_400_BAD_REQUEST)

    if len(password) < 6:
        return Response({'message': '密码长度不能少于6位'}, status=status.HTTP_400_BAD_REQUEST)
    if request.data.get('is_staff', False) and not request.user.is_superuser:
        return Response({'message': '仅超级管理员可创建管理员账号'}, status=status.HTTP_403_FORBIDDEN)

    user = User.objects.create_user(
        username=username,
        password=password,
        email=email,
        is_active=request.data.get('is_active', True),
        is_staff=request.data.get('is_staff', False),
    )

    log_admin_operation(request, 'create', 'user', user.id, username)

    return Response({
        'id': user.id,
        'username': user.username,
        'email': user.email,
        'is_active': user.is_active,
        'is_staff': user.is_staff,
        'message': '创建成功'
    }, status=status.HTTP_201_CREATED)


@api_view(['GET', 'PATCH'])
@permission_classes([IsAdminUser])
def admin_user_detail(request, pk):
    try:
        user = User.objects.get(pk=pk)
    except User.DoesNotExist:
        return Response({'message': '用户不存在'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        return Response({
            'id': user.id,
            'username': user.username,
            'email': user.email,
            'first_name': user.first_name,
            'last_name': user.last_name,
            'is_active': user.is_active,
            'is_staff': user.is_staff,
            'is_superuser': user.is_superuser,
            'date_joined': user.date_joined.isoformat() if user.date_joined else None,
            'last_login': user.last_login.isoformat() if user.last_login else None,
        })

    if request.method == 'PATCH':
        if user.pk == request.user.pk and request.data.get('is_active') is False:
            return Response({'message': '不能禁用当前登录账号'}, status=status.HTTP_400_BAD_REQUEST)
        if user.is_staff and user.pk != request.user.pk and not request.user.is_superuser:
            return Response({'message': '仅超级管理员可管理其他管理员账号'}, status=status.HTTP_403_FORBIDDEN)
        allowed_fields = ['is_active', 'is_staff']
        if not request.user.is_superuser and 'is_staff' in request.data:
            return Response({'message': '仅超级管理员可修改员工状态'}, status=status.HTTP_403_FORBIDDEN)

        changed_fields = {}
        for field in allowed_fields:
            if field in request.data:
                old_val = getattr(user, field)
                new_val = request.data[field]
                if old_val != new_val:
                    changed_fields[field] = {'old': old_val, 'new': new_val}
                setattr(user, field, new_val)
        user.save()

        if changed_fields:
            log_admin_operation(
                request, 'update', 'user', user.id, user.username,
                detail={'changed_fields': changed_fields}
            )

        return Response({'message': '更新成功'})


@api_view(['POST'])
@permission_classes([IsAdminUser])
def admin_user_reset_password(request, pk):
    try:
        user = User.objects.get(pk=pk)
    except User.DoesNotExist:
        return Response({'message': '用户不存在'}, status=status.HTTP_404_NOT_FOUND)

    if user.is_staff and user.pk != request.user.pk and not request.user.is_superuser:
        return Response({'message': '仅超级管理员可重置其他管理员密码'}, status=status.HTTP_403_FORBIDDEN)

    new_password = request.data.get('new_password')
    if not new_password:
        return Response({'message': '新密码不能为空'}, status=status.HTTP_400_BAD_REQUEST)

    if len(new_password) < 6:
        return Response({'message': '密码长度不能少于6位'}, status=status.HTTP_400_BAD_REQUEST)

    user.set_password(new_password)
    user.save()

    log_admin_operation(
        request, 'update', 'user', user.id, user.username,
        detail={'action': 'reset_password'}
    )

    return Response({'message': '密码重置成功'})


# ==================== 论坛标签管理 API ====================

@api_view(['GET', 'POST'])
@permission_classes([IsAdminUser])
def admin_forum_tag_list(request):
    if request.method == 'GET':
        tags = ForumTag.objects.all().order_by('id')
        search = request.query_params.get('search')
        if search:
            tags = tags.filter(name__icontains=search)
        data = []
        for t in tags:
            data.append({
                'id': t.id,
                'name': t.name,
                'color': t.color,
                'description': t.description,
                'post_count': t.post_count,
                'created_at': t.created_at.isoformat() if t.created_at else None,
            })
        return Response(data)

    if request.method == 'POST':
        name = request.data.get('name')
        if not name:
            return Response({'message': '标签名称不能为空'}, status=status.HTTP_400_BAD_REQUEST)
        if ForumTag.objects.filter(name=name).exists():
            return Response({'message': '标签名称已存在'}, status=status.HTTP_400_BAD_REQUEST)
        tag = ForumTag.objects.create(
            name=name,
            color=request.data.get('color', '#409EFF'),
            description=request.data.get('description', ''),
        )
        log_admin_operation(request, 'create', 'tag', tag.id, name)
        return Response({
            'id': tag.id,
            'name': tag.name,
            'color': tag.color,
            'description': tag.description,
            'message': '创建成功'
        }, status=status.HTTP_201_CREATED)


@api_view(['GET', 'PUT', 'PATCH', 'DELETE'])
@permission_classes([IsAdminUser])
def admin_forum_tag_detail(request, pk):
    try:
        tag = ForumTag.objects.get(pk=pk)
    except ForumTag.DoesNotExist:
        return Response({'message': '标签不存在'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        return Response({
            'id': tag.id,
            'name': tag.name,
            'color': tag.color,
            'description': tag.description,
        })

    if request.method in ('PUT', 'PATCH'):
        for field in ['name', 'color', 'description']:
            if field in request.data:
                setattr(tag, field, request.data[field])
        tag.save()
        log_admin_operation(request, 'update', 'tag', tag.id, tag.name)
        return Response({'message': '更新成功'})

    if request.method == 'DELETE':
        name = tag.name
        tag.delete()
        log_admin_operation(request, 'delete', 'tag', pk, name)
        return Response({'message': '删除成功'})


# ==================== 论坛公告管理 API ====================

@api_view(['GET', 'POST'])
@permission_classes([IsAdminUser])
def admin_forum_announcement_list(request):
    if request.method == 'GET':
        announcements = ForumAnnouncement.objects.all().order_by('-is_pinned', '-publish_date')
        data = []
        for a in announcements:
            data.append({
                'id': a.id,
                'title': a.title,
                'content': a.content,
                'is_active': a.is_active,
                'is_pinned': a.is_pinned,
                'order': a.order,
                'publish_date': a.publish_date.isoformat() if a.publish_date else None,
            })
        return Response(data)

    if request.method == 'POST':
        announcement = ForumAnnouncement.objects.create(
            title=request.data.get('title', ''),
            content=request.data.get('content', ''),
            is_active=request.data.get('is_active', True),
            is_pinned=request.data.get('is_pinned', False),
            order=request.data.get('order', 0),
        )
        log_admin_operation(request, 'create', 'announcement', announcement.id, announcement.title)
        return Response({
            'id': announcement.id,
            'title': announcement.title,
            'message': '创建成功'
        }, status=status.HTTP_201_CREATED)


@api_view(['GET', 'PUT', 'PATCH', 'DELETE'])
@permission_classes([IsAdminUser])
def admin_forum_announcement_detail(request, pk):
    try:
        announcement = ForumAnnouncement.objects.get(pk=pk)
    except ForumAnnouncement.DoesNotExist:
        return Response({'message': '公告不存在'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        return Response({
            'id': announcement.id,
            'title': announcement.title,
            'content': announcement.content,
            'is_active': announcement.is_active,
            'is_pinned': announcement.is_pinned,
            'order': announcement.order,
        })

    if request.method in ('PUT', 'PATCH'):
        for field in ['title', 'content', 'is_active', 'is_pinned', 'order']:
            if field in request.data:
                setattr(announcement, field, request.data[field])
        announcement.save()
        log_admin_operation(request, 'update', 'announcement', announcement.id, announcement.title)
        return Response({'message': '更新成功'})

    if request.method == 'DELETE':
        title = announcement.title
        announcement.delete()
        log_admin_operation(request, 'delete', 'announcement', pk, title)
        return Response({'message': '删除成功'})


# ==================== 论坛版规管理 API ====================

@api_view(['GET', 'POST'])
@permission_classes([IsAdminUser])
def admin_forum_rule_list(request):
    if request.method == 'GET':
        rules = ForumRule.objects.all().order_by('order', 'id')
        data = []
        for r in rules:
            data.append({
                'id': r.id,
                'content': r.content,
                'is_active': r.is_active,
                'order': r.order,
            })
        return Response(data)

    if request.method == 'POST':
        rule = ForumRule.objects.create(
            content=request.data.get('content', ''),
            is_active=request.data.get('is_active', True),
            order=request.data.get('order', 0),
        )
        log_admin_operation(request, 'create', 'rule', rule.id, rule.content[:50])
        return Response({
            'id': rule.id,
            'content': rule.content,
            'message': '创建成功'
        }, status=status.HTTP_201_CREATED)


@api_view(['GET', 'PUT', 'PATCH', 'DELETE'])
@permission_classes([IsAdminUser])
def admin_forum_rule_detail(request, pk):
    try:
        rule = ForumRule.objects.get(pk=pk)
    except ForumRule.DoesNotExist:
        return Response({'message': '版规不存在'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        return Response({
            'id': rule.id,
            'content': rule.content,
            'is_active': rule.is_active,
            'order': rule.order,
        })

    if request.method in ('PUT', 'PATCH'):
        for field in ['content', 'is_active', 'order']:
            if field in request.data:
                setattr(rule, field, request.data[field])
        rule.save()
        log_admin_operation(request, 'update', 'rule', rule.id, rule.content[:50])
        return Response({'message': '更新成功'})

    if request.method == 'DELETE':
        content = rule.content[:50]
        rule.delete()
        log_admin_operation(request, 'delete', 'rule', pk, content)
        return Response({'message': '删除成功'})


# ==================== 举报管理 API ====================

def serialize_admin_report(report, *, detail=False):
    comment = report.comment if report.comment_id else None
    post = report.post if report.post_id else (comment.post if comment else None)
    data = {
        'id': report.id, 'reason': report.reason, 'reason_display': report.get_reason_display(),
        'description': report.description, 'status': report.status,
        'status_display': report.get_status_display(), 'handler_note': report.handler_note,
        'reporter_id': report.reporter_id, 'reporter_name': report.reporter.username,
        'post_id': post.id if post else None, 'post_title': post.title if post else None,
        'target_type': 'comment' if comment else ('post' if post else None),
        'comment_id': report.comment_id, 'comment_preview': comment.content[:120] if comment else None,
        'handler_name': report.handler.username if report.handler_id else None,
        'created_at': report.created_at.isoformat(),
        'handled_at': report.handled_at.isoformat() if report.handled_at else None,
    }
    if detail:
        data.update({
            'target_content': comment.content if comment else (post.content if post else None),
            'target_author': comment.author.username if comment else (post.author.username if post else None),
            'target_deleted': comment.is_deleted if comment else (post.status == 'deleted' if post else False),
        })
    return data


def admin_reports_queryset():
    return ForumReport.objects.select_related('reporter', 'handler', 'post__author', 'comment__author', 'comment__post').order_by('-created_at')


@api_view(['GET'])
@permission_classes([IsAdminUser])
def admin_forum_report_list(request):
    reports = admin_reports_queryset()
    status_filter = request.query_params.get('status')
    if status_filter:
        reports = reports.filter(status=status_filter)
    return Response([serialize_admin_report(report) for report in reports])


@api_view(['GET', 'PATCH'])
@permission_classes([IsAdminUser])
def admin_forum_report_detail(request, pk):
    try:
        report = admin_reports_queryset().get(pk=pk)
    except ForumReport.DoesNotExist:
        return Response({'message': '举报不存在'}, status=status.HTTP_404_NOT_FOUND)
    if request.method == 'GET':
        return Response(serialize_admin_report(report, detail=True))
    new_status = request.data.get('status')
    if new_status not in dict(ForumReport.STATUS_CHOICES):
        return Response({'message': '请选择有效的处理状态'}, status=status.HTTP_400_BAD_REQUEST)
    report.status = new_status
    if 'handler_note' in request.data:
        report.handler_note = request.data['handler_note']
    report.handler = request.user
    report.handled_at = timezone.now() if new_status in ('resolved', 'rejected') else None
    report.save()
    log_admin_operation(request, 'update', 'report', report.id,
        detail={'status': new_status, 'handler_note': report.handler_note})
    return Response({'message': '处理成功'})


# ==================== 帖子管理 API ====================

@api_view(['GET'])
@permission_classes([IsAdminUser])
def admin_forum_post_list(request):
    posts = ForumPost.objects.select_related('author').prefetch_related('tags').all().order_by('-created_at')

    status_filter = request.query_params.get('status')
    if status_filter:
        posts = posts.filter(status=status_filter)

    search = request.query_params.get('search')
    if search:
        posts = posts.filter(Q(title__icontains=search) | Q(author__username__icontains=search))

    is_pinned = request.query_params.get('is_pinned')
    if is_pinned is not None:
        posts = posts.filter(is_pinned=is_pinned.lower() == 'true')

    is_featured = request.query_params.get('is_featured')
    if is_featured is not None:
        posts = posts.filter(is_featured=is_featured.lower() == 'true')

    paginator = AdminUserPagination()
    page = paginator.paginate_queryset(posts, request)

    data = []
    for p in page:
        data.append({
            'id': p.id,
            'title': p.title,
            'author': p.author.username,
            'status': p.status,
            'is_pinned': p.is_pinned,
            'is_featured': p.is_featured,
            'is_locked': p.is_locked,
            'view_count': p.view_count,
            'like_count': p.like_count,
            'comment_count': p.comment_count,
            'tags': [t.name for t in p.tags.all()],
            'created_at': p.created_at.isoformat(),
            'updated_at': p.updated_at.isoformat(),
        })

    return paginator.get_paginated_response(data)


@api_view(['GET', 'PATCH', 'DELETE'])
@permission_classes([IsAdminUser])
def admin_forum_post_detail(request, pk):
    try:
        post = ForumPost.objects.select_related('author').prefetch_related('tags').get(pk=pk)
    except ForumPost.DoesNotExist:
        return Response({'message': '帖子不存在'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        return Response({
            'id': post.id,
            'title': post.title,
            'content': post.content,
            'author': post.author.username,
            'author_id': post.author.id,
            'status': post.status,
            'is_pinned': post.is_pinned,
            'is_featured': post.is_featured,
            'is_locked': post.is_locked,
            'view_count': post.view_count,
            'like_count': post.like_count,
            'comment_count': post.comment_count,
            'favorite_count': post.favorite_count,
            'tags': [t.name for t in post.tags.all()],
            'created_at': post.created_at.isoformat(),
            'updated_at': post.updated_at.isoformat(),
            'last_reply_at': post.last_reply_at.isoformat() if post.last_reply_at else None,
        })

    if request.method == 'PATCH':
        allowed_fields = ['status', 'is_pinned', 'is_featured', 'is_locked']
        changed = {}
        for field in allowed_fields:
            if field in request.data:
                old_val = getattr(post, field)
                new_val = request.data[field]
                if old_val != new_val:
                    changed[field] = {'old': old_val, 'new': new_val}
                setattr(post, field, new_val)
        post.save()
        if changed:
            log_admin_operation(
                request, 'update', 'post', post.id, post.title,
                detail={'changed_fields': changed}
            )
        return Response({'message': '更新成功'})

    if request.method == 'DELETE':
        title = post.title
        post.status = 'deleted'
        post.save()
        log_admin_operation(request, 'delete', 'post', post.id, title)
        return Response({'message': '删除成功'})


# ==================== 创作管理 API ====================

@api_view(['GET'])
@permission_classes([IsAdminUser])
def admin_creation_list(request):
    creations = UserCreation.objects.select_related('author').all().order_by('-created_at')

    status_filter = request.query_params.get('status')
    if status_filter:
        creations = creations.filter(status=status_filter)

    creation_type = request.query_params.get('type')
    if creation_type:
        creations = creations.filter(type=creation_type)

    search = request.query_params.get('search')
    if search:
        creations = creations.filter(Q(title__icontains=search) | Q(author__username__icontains=search))

    is_featured = request.query_params.get('is_featured')
    if is_featured is not None:
        creations = creations.filter(is_featured=is_featured.lower() == 'true')

    paginator = AdminUserPagination()
    page = paginator.paginate_queryset(creations, request)

    data = []
    for c in page:
        data.append({
            'id': c.id,
            'title': c.title,
            'author': c.author.username,
            'type': c.type,
            'status': c.status,
            'is_featured': c.is_featured,
            'is_public': c.is_public,
            'view_count': c.view_count,
            'like_count': c.like_count,
            'comment_count': c.comment_count,
            'created_at': c.created_at.isoformat(),
        })

    return paginator.get_paginated_response(data)


@api_view(['GET', 'PATCH', 'DELETE'])
@permission_classes([IsAdminUser])
def admin_creation_detail(request, pk):
    try:
        creation = UserCreation.objects.select_related('author', 'heritage').get(pk=pk)
    except UserCreation.DoesNotExist:
        return Response({'message': '创作不存在'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        return Response({
            'id': creation.id,
            'title': creation.title,
            'description': creation.description,
            'media_url': request.build_absolute_uri(creation.media_file.url) if creation.media_file else None,
            'thumbnail_url': request.build_absolute_uri(creation.thumbnail.url) if creation.thumbnail else None,
            'type': creation.type,
            'status': creation.status,
            'author': creation.author.username,
            'author_id': creation.author.id,
            'heritage_id': creation.heritage_id,
            'heritage_name': creation.heritage.name if creation.heritage else None,
            'is_featured': creation.is_featured,
            'is_public': creation.is_public,
            'view_count': creation.view_count,
            'like_count': creation.like_count,
            'comment_count': creation.comment_count,
            'share_count': creation.share_count,
            'tags': creation.tags,
            'created_at': creation.created_at.isoformat(),
            'updated_at': creation.updated_at.isoformat(),
            'published_at': creation.published_at.isoformat() if creation.published_at else None,
        })

    if request.method == 'PATCH':
        allowed_fields = ['status', 'is_featured', 'is_public']
        changed = {}
        for field in allowed_fields:
            if field in request.data:
                old_val = getattr(creation, field)
                new_val = request.data[field]
                if old_val != new_val:
                    changed[field] = {'old': old_val, 'new': new_val}
                setattr(creation, field, new_val)
        creation.save()
        if changed:
            log_admin_operation(
                request, 'update', 'creation', creation.id, creation.title,
                detail={'changed_fields': changed}
            )
        return Response({'message': '更新成功'})

    if request.method == 'DELETE':
        title = creation.title
        creation.delete()
        log_admin_operation(request, 'delete', 'creation', creation.id, title)
        return Response({'message': '删除成功'})
