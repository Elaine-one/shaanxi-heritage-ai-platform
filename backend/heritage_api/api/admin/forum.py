# -*- coding: utf-8 -*-
"""管理端论坛管理 API：标签/公告/版规/举报/帖子。"""
from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response

from ...models.forum import (
    ForumPost, ForumTag, ForumReport,
    ForumAnnouncement, ForumRule
)
from ...services import counters
from ...utils import parse_strict_bool
from .common import AdminUserPagination, log_admin_operation


# 论坛标签管理 API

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


# 论坛公告管理 API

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
        # 布尔严格化（multipart "false" 字符串此前为真值，公告被静默激活/置顶）
        bools = {f: parse_strict_bool(request.data.get(f)) for f in ('is_active', 'is_pinned')}
        if any(v is None for v in bools.values()):
            return Response({'message': '布尔字段必须为 true/false'},
                            status=status.HTTP_400_BAD_REQUEST)
        announcement = ForumAnnouncement.objects.create(
            title=request.data.get('title', ''),
            content=request.data.get('content', ''),
            is_active=bools['is_active'],
            is_pinned=bools['is_pinned'],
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
        for field in ('is_active', 'is_pinned'):
            if field in request.data:
                parsed = parse_strict_bool(request.data[field])
                if parsed is None:
                    return Response({'message': f'{field} 必须为布尔值'},
                                    status=status.HTTP_400_BAD_REQUEST)
                request.data[field] = parsed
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


# 论坛版规管理 API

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
        rule_is_active = parse_strict_bool(request.data.get('is_active', True))
        if rule_is_active is None:
            return Response({'message': 'is_active 必须为布尔值'},
                            status=status.HTTP_400_BAD_REQUEST)
        rule = ForumRule.objects.create(
            content=request.data.get('content', ''),
            is_active=rule_is_active,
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


# 举报管理 API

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


# 帖子管理 API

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
        for field in ('is_pinned', 'is_featured', 'is_locked'):
            if field in request.data:
                parsed = parse_strict_bool(request.data[field])
                if parsed is None:
                    return Response({'message': f'{field} 必须为布尔值'},
                                    status=status.HTTP_400_BAD_REQUEST)
                request.data[field] = parsed
        changed = {}
        old_status = post.status
        for field in allowed_fields:
            if field in request.data:
                old_val = getattr(post, field)
                new_val = request.data[field]
                if old_val != new_val:
                    changed[field] = {'old': old_val, 'new': new_val}
                setattr(post, field, new_val)
        post.save()
        if post.status != old_status:
            counters.on_forum_post_status_changed(post, old_status, post.status)
        if changed:
            log_admin_operation(
                request, 'update', 'post', post.id, post.title,
                detail={'changed_fields': changed}
            )
        return Response({'message': '更新成功'})

    if request.method == 'DELETE':
        title = post.title
        old_status = post.status
        post.status = 'deleted'
        post.save()
        counters.on_forum_post_status_changed(post, old_status, post.status)
        log_admin_operation(request, 'delete', 'post', post.id, title)
        return Response({'message': '删除成功'})
