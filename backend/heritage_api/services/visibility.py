# -*- coding: utf-8 -*-
"""共享的可见性规则：创作读取与互动写入必须使用同一口径。

公开可见：``status='published'`` 且 ``is_public=True``；作者能看到自己的
全部作品（含草稿/私密）；staff/superuser 可见全部。任何依据 creation_id
定位作品的入口都不得绕过本模块。
"""
from django.db.models import Q

from ..models.creation import UserCreation


def visible_creations(user):
    """返回 ``user`` 可见的创作 queryset（匿名用户仅公开作品）。"""
    queryset = UserCreation.objects.all()
    authenticated = bool(getattr(user, "is_authenticated", False))
    if authenticated and (getattr(user, "is_staff", False) or getattr(user, "is_superuser", False)):
        return queryset
    if authenticated:
        return queryset.filter(Q(status="published", is_public=True) | Q(author=user))
    return queryset.filter(status="published", is_public=True)
