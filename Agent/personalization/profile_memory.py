# -*- coding: utf-8 -*-
"""跨行程偏好记忆的字段范围与事实写入。

长期记忆只沉淀语义上跨行程稳定的用户偏好。事实按用户+字段确定性派生
``fact_id``，同字段复答覆盖现行事实；正文使用字段标签与用户原话；
provenance 保留来源 Thread 与产生该回答的交互，供 Thread 删除时回收。
写入失败属于增强能力降级，不阻断主流程。
"""
from __future__ import annotations

import hashlib
import logging
from datetime import datetime

from Agent.core.contracts import utc_now

from .protocols import UserMemory, UserMemoryFact

__all__ = ["PROFILE_MEMORY_FIELDS", "profile_fact_id", "put_profile_fact"]

_LOGGER = logging.getLogger(__name__)

#: 有资格沉淀为长期记忆的稳定偏好字段。
PROFILE_MEMORY_FIELDS: frozenset[str] = frozenset({
    "pace", "interests", "special_requests",
})


def profile_fact_id(user_id: str, field: str) -> str:
    """用户+字段的稳定事实标识（同字段覆盖更新，不累积矛盾旧值）。"""
    return "field-" + hashlib.sha256(
        f"{user_id}|{field}".encode("utf-8")
    ).hexdigest()[:32]


async def put_profile_fact(
    user_memory: UserMemory | None,
    *,
    user_id: str,
    field: str,
    label: str,
    display: str,
    thread_id: str,
    source_interaction_id: str | None = None,
    answered_at: str | None = None,
) -> None:
    """写入一条带来源的跨行程偏好事实；仅允许受控 profile 字段。

    ``display`` 为已核实的偏好原话。延后处理的命题沿用服务端接收答案的
    时间，避免等待模型或恢复后的旧答案覆盖另一个会话中较新的偏好。
    记忆是增强项：存储失败记录告警并降级，不向调用方抛错。
    """
    if (user_memory is None or not user_id or field not in PROFILE_MEMORY_FIELDS
            or not thread_id or not source_interaction_id):
        return
    fact_id = profile_fact_id(user_id, field)
    try:
        timestamp = datetime.fromisoformat(answered_at) if answered_at is not None else utc_now()
        if timestamp.tzinfo is None:
            raise ValueError("回答时间缺少时区")
        fact = UserMemoryFact(
            fact_id=fact_id,
            user_id=user_id,
            content=f"{label}：{display}",
            confidence=1.0,
            source_interaction_id=source_interaction_id,
            source_thread_id=thread_id,
            created_at=timestamp,
        )
        await user_memory.put_fact(fact)
    except Exception as exc:  # noqa: BLE001 — 记忆增强失败不影响主流程
        _LOGGER.warning(
            "长期记忆写入失败（已降级）：user=%s field=%s fact=%s thread=%s err=%s",
            user_id, field, fact_id, thread_id, type(exc).__name__,
        )
