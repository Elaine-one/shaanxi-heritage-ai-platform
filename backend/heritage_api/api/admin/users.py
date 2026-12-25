# -*- coding: utf-8 -*-
"""管理端用户管理 API：列表/创建/详情/重置密码。"""
from django.contrib.auth.models import User
from django.db.models import Q
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response

from .common import AdminUserPagination, log_admin_operation
from ...services.accounts import revoke_user_sessions
from ...utils import parse_strict_bool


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

    # 布尔严格化（与 PATCH 同口径）：multipart 的 "false" 字符串此前为真值，
    # 会静默创建启用账号。
    is_active = parse_strict_bool(request.data.get('is_active', True))
    is_staff = parse_strict_bool(request.data.get('is_staff', False))
    if is_active is None or is_staff is None:
        return Response({'message': 'is_active/is_staff 必须为布尔值'},
                        status=status.HTTP_400_BAD_REQUEST)

    user = User.objects.create_user(
        username=username,
        password=password,
        email=email,
        is_active=is_active,
        is_staff=is_staff,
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
        for field in ('is_active', 'is_staff'):
            if field in request.data and not isinstance(request.data[field], bool):
                return Response({'message': f'{field} 必须为布尔值'},
                                status=status.HTTP_400_BAD_REQUEST)
        if user.pk == request.user.pk and request.data.get('is_active') is False:
            return Response({'message': '不能禁用当前登录账号'}, status=status.HTTP_400_BAD_REQUEST)
        if user.is_staff and user.pk != request.user.pk and not request.user.is_superuser:
            return Response({'message': '仅超级管理员可管理其他管理员账号'}, status=status.HTTP_403_FORBIDDEN)
        allowed_fields = ['is_active', 'is_staff']
        if not request.user.is_superuser and 'is_staff' in request.data:
            return Response({'message': '仅超级管理员可修改员工状态'}, status=status.HTTP_403_FORBIDDEN)

        changed_fields = {}
        became_inactive = False
        for field in allowed_fields:
            if field in request.data:
                old_val = getattr(user, field)
                new_val = request.data[field]
                if old_val != new_val:
                    changed_fields[field] = {'old': old_val, 'new': new_val}
                if field == 'is_active' and old_val is True and new_val is False:
                    became_inactive = True
                setattr(user, field, new_val)
        user.save()
        revoked_sessions = revoke_user_sessions(user.pk) if became_inactive else 0

        if changed_fields:
            log_admin_operation(
                request, 'update', 'user', user.id, user.username,
                detail={'changed_fields': changed_fields,
                        'revoked_sessions': revoked_sessions}
            )

        return Response({
            'message': '更新成功',
            'id': user.id,
            'is_active': user.is_active,
            'is_staff': user.is_staff,
            'revoked_sessions': revoked_sessions,
        })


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
