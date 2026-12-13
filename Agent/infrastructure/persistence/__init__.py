# -*- coding: utf-8 -*-
"""持久化层的 MySQL 实现。

owner 集合：
- Thread metadata（``MySqlThreadStore``）
- Full Transcript（``MySqlTranscriptStore``，append-only 对话原文）
- Recovery State checkpoint（``MySqlCheckpointProvider``，可注入
  ``MemoryRecoveryStore(provider=...)``）
- Runtime Event（``MySqlRuntimeEventStore``）
- Plan/Revision（``MySqlPlanStore``）
- Artifact（``MySqlArtifactStore``）
- Run 生命周期（``MySqlRunStore``；状态机、占用守卫与 pending
  interaction 的持久化 owner，供 ``PersistentHeritageHarness`` 装配）

组合根（``composition.py``）是唯一装配点：不自动挂载、无 InMemory fallback、
配置缺失 fail-closed；生产组件集合不暴露全表清空方法，Recovery 读写经
``PersistenceComponents.recovery_store``（带 thread ownership 校验），
raw ``checkpoint_provider`` 仅供 Harness checkpointer 装配。
数据库限定 ``heritage_agent_v1``。
"""

from .artifact_store import MySqlArtifactStore
from .candidate_transitions import MySqlCandidateTransitions
from .checkpoint_store import MySqlCheckpointProvider
from .mysql_candidate_audit_store import MySqlCandidateAuditStore
from .composition import (
    PersistenceComponents,
    build_persistence_components,
    build_persistence_from_env,
)
from .config import (
    MYSQL_CHARSET,
    PERSISTENCE_DB_ENV_KEYS,
    REQUIRED_DATABASE_NAME,
    PersistenceConfig,
    PersistenceConfigError,
    load_persistence_config,
)
from .connection import (
    PersistenceConnectionError,
    PersistenceConnectionPool,
)
from .event_store import MySqlRuntimeEventStore
from .health_probe import MySqlReadinessProbe
from .plan_store import MySqlPlanStore
from .run_store import MySqlRunStore
from .schema import MIGRATIONS, SchemaMigrationError, SchemaMigrator
from .thread_store import MySqlThreadStore
from .transcript_store import MySqlTranscriptStore

__all__ = [
    # 配置
    "PERSISTENCE_DB_ENV_KEYS",
    "REQUIRED_DATABASE_NAME",
    "MYSQL_CHARSET",
    "PersistenceConfig",
    "PersistenceConfigError",
    "load_persistence_config",
    # 连接
    "PersistenceConnectionPool",
    "PersistenceConnectionError",
    # schema
    "MIGRATIONS",
    "SchemaMigrator",
    "SchemaMigrationError",
    # 六类 owner store + Run 生命周期 owner
    "MySqlThreadStore",
    "MySqlTranscriptStore",
    "MySqlCheckpointProvider",
    "MySqlRuntimeEventStore",
    "MySqlPlanStore",
    "MySqlArtifactStore",
    "MySqlRunStore",
    # 跨仓储候选事务协调器
    "MySqlCandidateTransitions",
    # 候选裁决审计（append-only）
    "MySqlCandidateAuditStore",
    # health probe
    "MySqlReadinessProbe",
    # 组合根
    "PersistenceComponents",
    "build_persistence_components",
    "build_persistence_from_env",
]
