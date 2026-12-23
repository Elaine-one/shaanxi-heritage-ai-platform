# -*- coding: utf-8 -*-
"""管理端共享能力：分页器与操作日志记录。"""
from rest_framework.pagination import PageNumberPagination

from ...models import AdminOperationLog
from ...utils import get_client_ip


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
