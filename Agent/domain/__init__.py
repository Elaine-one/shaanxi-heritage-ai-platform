# -*- coding: utf-8 -*-
"""Heritage Agent v1.0 领域层。

按主题分为五个子包：

- ``plan_artifacts``：Plan 聚合、不可变 Revision 历史与 Artifact；
- ``planning_draft``：规划草稿受控字段 schema、就绪判定与确认建议；
- ``itinerary``：行程契约值对象、确定性生成引擎、质量门与局部规则；
- ``candidates``：候选裁决门与审计记录；
- ``research``：来源观察与检索契约，不拥有网络访问。

依赖方向：领域模块使用 ``core.contracts`` 的契约类型与统一错误通道，不依赖
``api_v1`` 或 ``infrastructure`` 实现；存储、模型与运行时能力由调用方注入。

本门面统一导出 Plan/Artifact 族（``Plan``/``Artifact`` 及其仓储/服务接口），
``from Agent.domain import X`` 的既有调用方无需改动。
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
