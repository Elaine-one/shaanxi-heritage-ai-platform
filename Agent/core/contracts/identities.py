# -*- coding: utf-8 -*-
"""v1.0 Canonical Identity — 核心领域标识。

依据《正式规格》§2：
- 客户端必须将所有 ID 视为不透明值；
- ``thread_id`` 是 LangGraph checkpointer 的唯一定位键，稳定且不透明；
- ``run_id`` 标识一次执行尝试，永不复用；
- 旧 ``session_id``/``plan_id``/edit-session ID/PDF task ID 仅作兼容标识，
  须经有期限 adapter 映射，不得成为新的 state owner（映射 adapter 属 B06/B07）。

本模块只提供 ID 的生成工厂与校验，不承载任何业务状态。
"""

from __future__ import annotations

import re
import uuid
from typing import Final

__all__ = [
    "ID_PATTERN",
    "validate_id",
    "new_thread_id",
    "new_run_id",
    "new_interaction_id",
    "new_plan_id",
    "new_revision_id",
    "new_artifact_id",
    "new_message_id",
    "new_draft_id",
    "new_report_operation_id",
]

# 不透明 ID 的统一形态：小写 UUID（带连字符）。
ID_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)

_ID_KIND_DOC: Final[dict[str, str]] = {
    "thread_id": "一个持久 Thread（checkpointer 唯一定位键）",
    "run_id": "一个 Thread 下的一次执行尝试，永不复用",
    "interaction_id": "一个 Run 下的一次待处理交互",
    "plan_id": "一个 Thread 下的稳定领域 Plan 标识，绝不是后台 task ID",
    "revision_id": "一个不可变 Plan Revision（candidate 或 committed）",
    "artifact_id": "一个 Revision 所属 Artifact",
    "message_id": "一条 Transcript Message（稳定、有序、可被 provenance 引用）",
    "draft_id": "一份交互式规划草稿（每 Thread 至多一份；B07-C10）",
    "report_operation_id": "一次持久化攻略生成/更新请求（C71）",
}


def validate_id(kind: str, value: str) -> str:
    """校验一个 canonical ID 的形态。

    Args:
        kind: ID 种类（``thread_id``/``run_id``/...），仅用于错误信息。
        value: 待校验的 ID 字符串。

    Returns:
        原样返回通过校验的值（便于链式使用）。

    Raises:
        ValueError: ``kind`` 未知或 ``value`` 不是合法的不透明 ID 形态。
    """
    if kind not in _ID_KIND_DOC:
        raise ValueError(f"未知 ID 种类: {kind!r}，合法种类: {sorted(_ID_KIND_DOC)}")
    if not isinstance(value, str) or not ID_PATTERN.match(value):
        raise ValueError(
            f"{kind} 必须是小写 UUID 形态的不透明标识，收到: {value!r}"
        )
    return value


def _new_id(kind: str) -> str:
    """生成一个新的 UUID4 形态 ID 并立即按统一规则校验。"""
    return validate_id(kind, str(uuid.uuid4()))


def new_thread_id() -> str:
    """生成新的 ``thread_id``（§2：稳定、不透明的持久 Thread 标识）。"""
    return _new_id("thread_id")


def new_run_id() -> str:
    """生成新的 ``run_id``（§2：一次执行尝试，永不复用）。"""
    return _new_id("run_id")


def new_interaction_id() -> str:
    """生成新的 ``interaction_id``（§2：一个 Run 下的一次待处理交互）。"""
    return _new_id("interaction_id")


def new_plan_id() -> str:
    """生成新的 ``plan_id``（§2：稳定领域标识，绝不是后台 task ID）。"""
    return _new_id("plan_id")


def new_revision_id() -> str:
    """生成新的 ``revision_id``（§2：不可变、标识 candidate 或 committed revision）。"""
    return _new_id("revision_id")


def new_artifact_id() -> str:
    """生成新的 ``artifact_id``（§2：一个 Revision 所属 Artifact）。"""
    return _new_id("artifact_id")


def new_message_id() -> str:
    """生成新的 ``message_id``（§2：稳定、有序、可被 provenance 引用）。"""
    return _new_id("message_id")


def new_draft_id() -> str:
    """生成新的 ``draft_id``（§7.5：规划草稿，每 Thread 至多一份）。"""
    return _new_id("draft_id")


def new_report_operation_id() -> str:
    return _new_id("report_operation_id")
