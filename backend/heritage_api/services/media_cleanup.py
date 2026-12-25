# -*- coding: utf-8 -*-
"""创作媒体文件清理：先核对共享引用，避免误删仍被引用的文件。"""
from __future__ import annotations

from django.core.files.storage import default_storage
from django.db.models import Q

from ..models.creation import UserCreation


def delete_media_names_if_unreferenced(names, *, exclude_pk=None) -> int:
    """按存储名删除媒体文件，返回删除文件数。

    先查询是否仍有 UserCreation 行引用同一存储名（可选排除某行）；
    共享文件保留。缺失/删除失败不抛出（数据库删除不因文件清理失败回滚）。
    供创作删除与「更新时替换媒体」两条路径共用。
    """
    deleted = 0
    for name in dict.fromkeys(n for n in names if n):
        queryset = UserCreation.objects.all()
        if exclude_pk is not None:
            queryset = queryset.exclude(pk=exclude_pk)
        if queryset.filter(Q(media_file=name) | Q(thumbnail=name)).exists():
            continue
        try:
            default_storage.delete(name)
            deleted += 1
        except Exception:  # noqa: BLE001 — 文件清理失败不阻断业务操作
            pass
    return deleted


def delete_creation_media_if_unreferenced(creation: UserCreation) -> int:
    """删除该创作独占的 media_file/thumbnail，返回删除文件数。

    先查询其他 UserCreation 行是否仍引用同一存储名；共享文件保留。
    """
    names = []
    for field in ("media_file", "thumbnail"):
        file_field = getattr(creation, field, None)
        if not file_field:
            continue
        name = getattr(file_field, "name", "")
        if name:
            names.append(name)
    return delete_media_names_if_unreferenced(names, exclude_pk=creation.pk)
