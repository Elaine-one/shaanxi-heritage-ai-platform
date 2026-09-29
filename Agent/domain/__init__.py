# -*- coding: utf-8 -*-
"""Heritage Agent v1.0 Plan / Revision / Artifact 领域边界（B05）。

- ``Plan`` 是聚合入口，``PlanRevision`` 是不可变历史（D-03/D-19 draft-commit）；
- ``Artifact`` 绑定不可变 Revision，不生成于可变 Plan 当前内容（§3.3）；
- 依赖方向：``domain → core.contracts + threads + runtime`` 稳定接口，
  不 import 旧业务模块；全部嵌套值递归不可变（复用 core 冻结规则）。

B05 仅实现领域模型 + repository + 内存替身；真实存储、渲染、旧编辑路由
迁移与 API/SSE 属后续批次（B07/B06）。PlanRepository/ArtifactService 注入
Harness 亦属后续。
"""

from .artifact import (
    Artifact,
    ArtifactService,
    ArtifactStateMachine,
    InMemoryArtifactService,
)
from .plan import (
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
