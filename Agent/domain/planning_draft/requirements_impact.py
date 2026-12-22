# -*- coding: utf-8 -*-
"""需求条件变更对既有行程的影响判定。

需求增量更新后不一律重排行程，也不默认“软条件不影响”：
- 仅来源/依据或等值表达变化 → 不改变行程约束，可直接同步需求版本；
- 任意实质值变化（包括预算、节奏、同行人数等软条件）→ 都需要先核对
  既有行程是否仍符合最新条件；是否无需调整由 Agent 读取核对后显式确认，
  或按影响范围局部调整并保存。

本模块只做确定性字段分类，不替代任何行程校验（重新核对仍由
``working_view`` / 报告门禁执行）。
"""
from __future__ import annotations

from typing import Any

from Agent.domain.planning_draft.explicit_input import budget_values_equivalent

__all__ = [
    "SOFT_REQUIREMENT_FIELDS",
    "requirement_changes",
]

#: 软偏好字段：仍可能影响行程（消费能力、节奏、容量等），值变化需核对，
#: 但不要求重排整份行程。保留分组用于给模型更准确的核对提示。
SOFT_REQUIREMENT_FIELDS = frozenset({
    "budget_range",
    "budget_tier",
    "companion_count",
    "companion_group",
    "pace",
    "interests",
})


def _preference_ids(draft, name: str) -> tuple[str, ...]:
    return tuple(
        str(getattr(item, "heritage_id", ""))
        for item in (getattr(draft, name, None) or ())
        if getattr(item, "heritage_id", None)
    )


def _equivalent_values(field: str, old: Any, new: Any) -> bool:
    if old == new:
        return True
    if field == "budget_range":
        return budget_values_equivalent(old, new)
    return False


def requirement_changes(previous, current) -> dict[str, Any]:
    """比较前后草稿需求，返回变更字段与影响分组。

    只有来源/依据变化和等值表达变化可以自动同步；任何实质值变化都
    返回 ``requires_itinerary_review=True``（未知字段同样 fail-closed）。
    """
    before = getattr(getattr(previous, "requirements", None), "entries", None) or {}
    after = getattr(getattr(current, "requirements", None), "entries", None) or {}
    changed_values: list[str] = []
    source_only: list[str] = []
    for field in sorted(set(before) | set(after)):
        old = before.get(field) or {}
        new = after.get(field) or {}
        if not _equivalent_values(field, old.get("value"), new.get("value")):
            changed_values.append(field)
        elif old != new or old.get("value") != new.get("value"):
            # 来源/依据变化，或预算等值表达变化：行程约束本身没有改变。
            source_only.append(field)
    if (_preference_ids(previous, "manual_preferences") != _preference_ids(current, "manual_preferences")
            or _preference_ids(previous, "favorite_preferences") != _preference_ids(current, "favorite_preferences")):
        if "selected_heritage_ids" not in changed_values:
            changed_values.append("selected_heritage_ids")
        changed_values.sort()
    soft_review = [field for field in changed_values
                   if field in SOFT_REQUIREMENT_FIELDS]
    structural_review = [field for field in changed_values
                         if field not in SOFT_REQUIREMENT_FIELDS]
    return {
        "changed_fields": changed_values,
        "source_only_fields": source_only,
        "auto_synced_fields": list(source_only),
        "review_fields": list(changed_values),
        "soft_review_fields": soft_review,
        "structural_review_fields": structural_review,
        "requires_itinerary_review": bool(changed_values),
    }
