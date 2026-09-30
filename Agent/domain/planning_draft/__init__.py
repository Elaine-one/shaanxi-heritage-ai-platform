# -*- coding: utf-8 -*-
"""规划草稿领域（受控字段 schema、就绪判定、确认建议与交互选择绑定）。

- ``planning``：受控字段 schema 的唯一 owner、就绪判定与草稿协调器；
- ``planning_proposal``：自然语言 → 受控结构化建议的确定性解析（只读建议）；
- ``heritage_selection``：交互卡点选标签 → 草稿真实 heritage_id 的绑定校验。
"""

from .heritage_selection import selection_entries
from .planning import (
    PlanningChoiceCard,
    PlanningDraft,
    PlanningDraftStatus,
    PlanningReadiness,
    PlanningRequirements,
    TravelPlanningCoordinator,
    UserFavoriteEntry,
    apply_field_updates,
    compute_readiness,
    rebuild_preference_snapshot,
    resolve_field_answer,
    validate_controlled_field_value,
    validate_selection_input,
)
from .planning_proposal import (
    PlanningProposalResult,
    PlanningUpdateProposal,
    parse_update_proposals,
)

__all__ = [
    "PlanningDraft",
    "PlanningDraftStatus",
    "PlanningReadiness",
    "PlanningRequirements",
    "PlanningChoiceCard",
    "TravelPlanningCoordinator",
    "UserFavoriteEntry",
    "apply_field_updates",
    "compute_readiness",
    "rebuild_preference_snapshot",
    "resolve_field_answer",
    "validate_controlled_field_value",
    "validate_selection_input",
    "PlanningProposalResult",
    "PlanningUpdateProposal",
    "parse_update_proposals",
    "selection_entries",
]
