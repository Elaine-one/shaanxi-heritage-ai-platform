# -*- coding: utf-8 -*-
"""创作媒体文件清理：先核对共享引用，避免误删仍被引用的文件。"""
from __future__ import annotations

from django.db.models import Q

from ..models.creation import UserCreation


def delete_creation_media_if_unreferenced(creation: UserCreation) -> int:
    """删除该创作独占的 media_file/thumbnail，返回删除文件数。

    先查询其他 UserCreation 行是否仍引用同一存储名；共享文件保留。缺失/
    删除失败不抛出（数据库删除不因文件清理失败回滚），返回已删除数量。
    """
    deleted = 0
    for field in ("media_file", "thumbnail"):
        file_field = getattr(creation, field, None)
        if not file_field:
            continue
        name = getattr(file_field, "name", "")
        if not name:
            continue
        shared = UserCreation.objects.exclude(pk=creation.pk).filter(
            Q(media_file=name) | Q(thumbnail=name)
        ).exists()
        if shared:
            continue
        try:
            file_field.delete(save=False)
            deleted += 1
        except Exception:  # noqa: BLE001 — 文件清理失败不阻断数据库删除
            pass
    return deleted
