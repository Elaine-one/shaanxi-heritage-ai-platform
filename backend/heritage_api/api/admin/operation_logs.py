# -*- coding: utf-8 -*-
"""管理端操作记录 API：合并两类管理日志并分页。"""
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import NotFound
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response
from rest_framework.utils.urls import remove_query_param, replace_query_param

from ...models import AdminOperationLog
from .common import AdminUserPagination


@api_view(['GET'])
@permission_classes([IsAdminUser])
def admin_operation_log_list(request):
    """合并两类管理日志并分页；按页号前缀读取（窗口=页号×页大小），
避免固定全表加载；深页的读取窗口随页号增长。"""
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
