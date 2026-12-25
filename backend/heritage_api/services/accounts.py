# -*- coding: utf-8 -*-
"""账号状态辅助：禁用时撤销既有登录态（不删除业务数据/媒体/Agent 数据）。"""
from __future__ import annotations

from django.contrib.sessions.models import Session
from django.utils import timezone


def revoke_user_sessions(user_id: int) -> int:
    """删除数据库会话中该用户的全部有效会话，返回删除数量。

    仅处理默认数据库会话引擎；认证后端仍会拒绝非活跃用户，二者构成双层
    保障。禁用账号不改写任何内容审核/发布状态，重新启用后按原状态恢复。
    """
    target = str(user_id)
    removed = 0
    sessions = Session.objects.filter(expire_date__gt=timezone.now())
    for session in sessions.iterator():
        try:
            data = session.get_decoded()
        except Exception:  # noqa: BLE001 — 损坏会话直接跳过（过期清理自行处理）
            continue
        if str(data.get('_auth_user_id', '')) == target:
            session.delete()
            removed += 1
    return removed
