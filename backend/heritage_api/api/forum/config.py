# -*- coding: utf-8 -*-
"""论坛配置只读接口：公告/版规/热标签。"""
from django.db.models import Count, Q
from rest_framework import permissions
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from ...models.forum import ForumAnnouncement, ForumRule, ForumTag
from ...serializers.forum import ForumAnnouncementSerializer, ForumRuleSerializer, ForumTagSerializer


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def forum_announcements(request):
    """获取论坛公告列表"""
    announcements = ForumAnnouncement.objects.filter(
        is_active=True
    ).order_by('order', '-publish_date')[:5]

    serializer = ForumAnnouncementSerializer(announcements, many=True, context={'request': request})
    return Response(serializer.data)


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def forum_rules(request):
    """获取论坛版规列表"""
    rules = ForumRule.objects.filter(
        is_active=True
    ).order_by('order', 'id')

    serializer = ForumRuleSerializer(rules, many=True)
    return Response(serializer.data)


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def forum_hot_tags(request):
    """获取热门标签列表"""
    tags = ForumTag.objects.annotate(
        post_count_calc=Count(
            'posts',
            filter=Q(posts__status='published', posts__author__is_active=True),
            distinct=True,
        )
    ).filter(
        post_count_calc__gt=0
    ).order_by('-post_count_calc', 'name')[:10]

    serializer = ForumTagSerializer(tags, many=True)
    return Response(serializer.data)
