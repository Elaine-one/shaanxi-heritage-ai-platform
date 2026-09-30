# -*- coding: utf-8 -*-
"""Heritage Agent v1.0 领域层。

按主题分为四个子包（B07 结构批次分族，文件名保持原样不改名）：

- ``plan_artifacts``：Plan 聚合、不可变 Revision 历史与 Artifact（B05）；
- ``planning_draft``：规划草稿受控字段 schema、就绪判定与确认建议；
- ``itinerary``：行程契约值对象、确定性生成引擎、质量门与局部规则；
- ``candidates``：候选裁决门与审计记录。

依赖方向：``domain → core.contracts (+ threads)``；不依赖 runtime /
infrastructure / api_v1（错误通道统一用 ``core.contracts.HarnessRuntimeError``）。

本门面保持既有 B05 导出面（``Plan``/``Artifact`` 族）不变，历史调用方
``from Agent.domain import X`` 零改动。
"""

from .plan_artifacts.artifact import (
    Artifact,
    ArtifactService,
    ArtifactStateMachine,
    InMemoryArtifactService,
)
from .plan_artifacts.plan import (
    InMemoryPlanRepository,
    Plan,
    PlanRepository,
    PlanRevision,
    RevisionStateMachine,
)

__all__ = [
    "Plan",
    "PlanRevision",
    "RevisionStateMachine",
    "PlanRepository",
    "InMemoryPlanRepository",
    "Artifact",
    "ArtifactStateMachine",
    "ArtifactService",
    "InMemoryArtifactService",
]
