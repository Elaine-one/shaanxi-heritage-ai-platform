# -*- coding: utf-8 -*-
"""持久化生产组合根。

唯一的 MySQL 持久化装配点：
- ``build_persistence_components(config)``：用已校验配置创建连接池、执行
  版本化迁移（幂等）、返回各类 owner store 集合；
- ``build_persistence_from_env(env=None)``：从环境变量读配置后装配；
- **不自动挂载**：不修改 ``create_app``/``CanonicalDeps`` 默认行为、不接入
  生产流量；调用方显式持有返回组件并负责 ``pool.close()``；
- **无 InMemory fallback**：配置缺失/非法/建连失败一律 fail-closed 抛错，
  绝不静默降级为内存替身（禁止伪生产化）；
- 生命周期：``PersistenceComponents.close()`` 显式释放连接池。
"""

from __future__ import annotations

from Agent.threads.recovery import MemoryRecoveryStore

from .artifact_store import MySqlArtifactStore
from .user_memory import MySqlUserMemory
from .checkpoint_store import MySqlCheckpointProvider
from .retirement_store import MySqlRunRetirementStore
from .thread_deletion_store import MySqlThreadDeletionStore
from .config import PersistenceConfig, load_persistence_config
from .connection import PersistenceConnectionPool
from .event_store import MySqlRuntimeEventStore
from .plan_store import MySqlPlanStore
from .planning_store import MySqlPlanningDraftStore
from .run_store import MySqlRunStore
from .research_store import MySqlThreadResearchStore
from .report_store import MySqlReportStore
from .schema import SchemaMigrator
from .thread_store import MySqlThreadStore
from .transcript_store import MySqlTranscriptStore
from .conversation_summary_store import MySqlConversationSummaryStore
from .execution_archive_store import MySqlExecutionArchive

__all__ = [
    "PersistenceComponents",
    "build_persistence_components",
    "build_persistence_from_env",
]


class PersistenceComponents:
    """持久化 owner 组件集合（含连接池生命周期及独立原生执行归档）。

    Recovery 读写边界：``recovery_store`` 是带 thread ownership 校验的
    Recovery State 读写入口（``save``/``load`` 拒绝 thread_id 不一致）；
    ``checkpoint_provider``（raw ``CheckpointProvider``）仅供 Harness
    checkpointer 显式装配使用，任何 Recovery 数据读写一律走
    ``recovery_store``，不得绕过所有权校验直用 raw provider。

    ``run_store`` 是 Run 生命周期（状态机、pending interaction 与同 Thread
    单占用 Run 守卫：非终态或仍持执行租约）的持久化 owner，供
    ``PersistentHeritageHarness`` 装配；本集合不暴露全表清空方法。
    """

    def __init__(
        self,
        pool: PersistenceConnectionPool,
        thread_store: MySqlThreadStore,
        transcript_store: MySqlTranscriptStore,
        checkpoint_provider: MySqlCheckpointProvider,
        event_store: MySqlRuntimeEventStore,
        plan_store: MySqlPlanStore,
        artifact_store: MySqlArtifactStore,
        run_store: MySqlRunStore | None = None,
        recovery_store: MemoryRecoveryStore | None = None,
        planning_store: "MySqlPlanningDraftStore | None" = None,
        research_store: "MySqlThreadResearchStore | None" = None,
        report_objects=None,
    ) -> None:
        self.pool = pool
        self.thread_store = thread_store
        self.user_memory = MySqlUserMemory(pool)
        self.transcript_store = transcript_store
        self.checkpoint_provider = checkpoint_provider
        self.event_store = event_store
        self.plan_store = plan_store
        self.artifact_store = artifact_store
        # Run 生命周期 owner（持久化 Harness 装配面）。
        self.run_store = run_store if run_store is not None else MySqlRunStore(pool)
        # 默认以 raw provider 为后端构造带所有权校验的 Recovery 入口；
        # 兼容既有显式构造调用（不传时按此默认装配）。
        self.recovery_store = (
            recovery_store
            if recovery_store is not None
            else MemoryRecoveryStore(provider=checkpoint_provider)
        )
        # 规划草稿 owner（planning_drafts 表）。
        self.planning_store = (
            planning_store
            if planning_store is not None
            else MySqlPlanningDraftStore(pool)
        )
        self.research_store = research_store if research_store is not None else MySqlThreadResearchStore(pool)
        # 报告正文存入 MinIO；未配置时拒绝发布新报告。
        self.report_objects = report_objects
        self.report_store = MySqlReportStore(pool, objects=report_objects)
        self.conversation_summary_store = MySqlConversationSummaryStore(pool)
        self.execution_archive = MySqlExecutionArchive(pool)
        # 执行现场退休台账（run_retirements）：只记有界证明与阶段。
        self.retirement_store = MySqlRunRetirementStore(pool)
        self.thread_deletion_store = MySqlThreadDeletionStore(pool)

    def close(self) -> None:
        """显式关闭连接池（调用方负责调用；不依赖进程退出）。"""
        self.pool.close()


def build_persistence_components(
    config: PersistenceConfig,
    *,
    apply_migrations: bool = True,
    report_objects=None,
) -> PersistenceComponents:
    """按已校验配置装配持久化组件。

    ``apply_migrations=True``（默认）时执行版本化迁移（幂等：已应用即跳过）。
    迁移器只执行前向安全 DDL，不 drop/truncate/重建表；受控的索引替换
    例外由 schema 迁移器单独限定。``report_objects`` 为报告正文的对象
    存储实现（MinIO）；未配置时不能发布新报告。
    """
    pool = PersistenceConnectionPool(config)
    try:
        if apply_migrations:
            SchemaMigrator(pool).apply_pending()
    except Exception:
        pool.close()
        raise
    plan_store = MySqlPlanStore(pool)
    return PersistenceComponents(
        pool=pool,
        thread_store=MySqlThreadStore(pool),
        transcript_store=MySqlTranscriptStore(pool),
        checkpoint_provider=MySqlCheckpointProvider(pool),
        event_store=MySqlRuntimeEventStore(pool),
        plan_store=plan_store,
        artifact_store=MySqlArtifactStore(pool, plan_store, objects=report_objects),
        report_objects=report_objects,
    )


def build_persistence_from_env(
    env: dict[str, str] | None = None,
) -> PersistenceComponents:
    """从环境变量（``AGENT_DB_*``）装配；缺失 fail-closed。"""
    return build_persistence_components(load_persistence_config(env))
