# -*- coding: utf-8 -*-
"""候选裁决审计。

accept/finalize/discard 三个裁决动作的 append-only 审计记录：仅成功
动作产生记录（失败动作零记录——审计不伪造未发生的事实）；裁决的权威
事实仍是 plan/revision 行，本表是"谁在何时对哪个候选做了什么裁决"的
历史索引，不是第二真相源。持久化实现位于
``Agent/infrastructure/persistence/mysql_candidate_audit_store.py``。

边界：不含用户敏感字段（用户名/邮箱/Cookie）；不含异常正文；时间戳
为 aware UTC ISO 字符串（与各 owner store 惯例一致）。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field

from Agent.core.contracts import utc_now

__all__ = [
    "CANDIDATE_AUDIT_ACTIONS",
    "CandidateAuditRecord",
    "InMemoryCandidateAuditStore",
]

# 审计动作词表：与候选三动作端点一一对应（不新增事件词表/消息角色）。
CANDIDATE_AUDIT_ACTIONS = ("accept", "finalize", "discard")


@dataclass(frozen=True)
class CandidateAuditRecord:
    """一条裁决审计记录（append-only；字段在写入时定型）。"""

    action: str
    actor_user_id: str
    draft_id: str
    revision_id: str
    plan_id: str
    # 动作生效时刻的草稿版本（乐观并发凭据，裁决时序的可核对锚点）。
    draft_version: int
    # 固定 "ok"（当前只有成功动作产生记录；词表保留扩展位）。
    result: str = "ok"
    created_at: str = field(default_factory=lambda: utc_now().isoformat())

    def as_dict(self) -> dict:
        return {
            "action": self.action,
            "actor_user_id": self.actor_user_id,
            "draft_id": self.draft_id,
            "revision_id": self.revision_id,
            "plan_id": self.plan_id,
            "draft_version": self.draft_version,
            "result": self.result,
            "created_at": self.created_at,
        }


class InMemoryCandidateAuditStore:
    """内存审计 store（测试组合与未装配 MySQL 时的默认实现）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._records: list[CandidateAuditRecord] = []

    def append(self, record: CandidateAuditRecord) -> None:
        with self._lock:
            self._records.append(record)

    def records(self) -> list[dict]:
        """按写入序返回审计记录的只读投影（list[dict]，与响应/落库同形）。"""
        with self._lock:
            return [r.as_dict() for r in self._records]
