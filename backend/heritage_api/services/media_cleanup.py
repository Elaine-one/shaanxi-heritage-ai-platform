# -*- coding: utf-8 -*-
"""媒体文件清理原语：先核对数据库引用，失败留痕不阻断业务。

一致性约定（L4 收口）：数据库行/引用先行提交，文件删除随后（通常经
``transaction.on_commit``）。失败模式统一为"遗留孤儿文件"而非"悬空
引用"——用户原创媒体不可重建，宁可浪费磁盘也不产生指向已删文件的行。
删除失败记 warning 供人工/巡检处理，不抛出、不回滚业务操作。
"""
from __future__ import annotations

import logging

from django.core.files.storage import default_storage
from django.db.models import Q

from ..models.creation import UserCreation

logger = logging.getLogger(__name__)


def delete_storage_files(names) -> int:
    """按存储名删除文件（不检查引用），返回删除数。

    供"引用已解除/即将解除"的调用方使用（头像替换/清除、创作删除的
    on_commit 收尾）。缺失/删除失败记 warning 并继续，不抛出。
    """
    deleted = 0
    for name in dict.fromkeys(n for n in names if n):
        try:
            default_storage.delete(name)
            deleted += 1
        except Exception as exc:  # noqa: BLE001 — 文件清理失败不阻断业务操作
            logger.warning(
                "存储文件删除失败（已忽略，遗留孤儿文件）: %s err=%s",
                name, type(exc).__name__)
    return deleted


def delete_media_names_if_unreferenced(names, *, exclude_pk=None) -> int:
    """按存储名删除创作媒体文件，返回删除文件数。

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
        except Exception as exc:  # noqa: BLE001 — 文件清理失败不阻断业务操作
            logger.warning(
                "创作媒体删除失败（已忽略，遗留孤儿文件）: %s err=%s",
                name, type(exc).__name__)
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
