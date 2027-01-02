# -*- coding: utf-8 -*-
"""管理端创作管理 API：列表/详情/审核/删除。"""
from django.db.models import Q
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response

from ...models.creation import UserCreation
from ...utils import parse_strict_bool
from .common import AdminUserPagination, log_admin_operation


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
        for field in ('is_featured', 'is_public'):
            if field in request.data:
                parsed = parse_strict_bool(request.data[field])
                if parsed is None:
                    return Response({'message': f'{field} 必须为布尔值'},
                                    status=status.HTTP_400_BAD_REQUEST)
                request.data[field] = parsed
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
        from ...services.media_cleanup import delete_creation_media_if_unreferenced
        title = creation.title
        creation_id = creation.id
        delete_creation_media_if_unreferenced(creation)
        creation.delete()
        log_admin_operation(request, 'delete', 'creation', creation_id, title)
        return Response({'message': '删除成功'})
