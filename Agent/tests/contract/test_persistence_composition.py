# -*- coding: utf-8 -*-
"""持久化组合根契约测试（B07-C2；B07-C3.6 故障边界扩展，不连 MySQL）。

覆盖：``build_persistence_from_env`` 在配置缺失时 fail-closed（无 InMemory
fallback 伪生产化）、错误信息不含凭据、``PersistenceComponents.close()``
显式生命周期委托、``recovery_store`` 所有权边界（B02 语义）与生产 store
不暴露全表清空方法（无差别数据删除面）。

B07-C3.6 扩展：连接池关闭幂等/关闭后 acquire fail-closed、建连失败文本
无凭据（monkeypatch pymysql，零网络）、迁移失败关池再抛、readiness probe
迁移账本完整性（账本缺版本不得 ready）。
"""

from types import SimpleNamespace

import pytest

from Agent.infrastructure.persistence import (
    MySqlCheckpointProvider,
    MySqlReadinessProbe,
    MySqlTranscriptStore,
    PersistenceComponents,
    PersistenceConfigError,
    build_persistence_from_env,
)
from Agent.threads.recovery import (
    MemoryRecoveryStore,
    RecoveryState,
    RecoveryStoreOwnershipError,
)


class TestFailClosedComposition:
    def test_missing_env_raises_no_fallback(self):
        """环境变量缺失：必须抛 PersistenceConfigError，绝不静默降级内存替身。

        错误消息可列出缺失键名（键名不是秘密），但不含连接串形态内容。
        """
        with pytest.raises(PersistenceConfigError) as exc:
            build_persistence_from_env(env={})
        message = str(exc.value)
        # fail-closed：六键全部列入缺失报告
        for key in ("HOST", "PORT", "NAME", "USER", "PASSWORD", "POOL_SIZE"):
            assert f"HERITAGE_AGENT_V1_DB_{key}" in message, key
        # 不含连接串/凭据值形态
        assert "://" not in message
        assert "mysql://" not in message
        assert "password=" not in message.lower()

    def test_wrong_database_name_rejected_at_composition(self):
        """错库名在组合根入口即被拒（防误连业务库）。"""
        env = {
            "HERITAGE_AGENT_V1_DB_HOST": "127.0.0.1",
            "HERITAGE_AGENT_V1_DB_PORT": "3306",
            "HERITAGE_AGENT_V1_DB_NAME": "heritage_db",
            "HERITAGE_AGENT_V1_DB_USER": "u",
            "HERITAGE_AGENT_V1_DB_PASSWORD": "p",
            "HERITAGE_AGENT_V1_DB_POOL_SIZE": "2",
        }
        with pytest.raises(PersistenceConfigError):
            build_persistence_from_env(env=env)

    def test_config_error_does_not_build_pool(self):
        """装配前配置即失败：不产生任何连接行为（无可关闭残留）。"""
        # build_persistence_from_env 先 load 后建连；配置异常时绝不触网。
        with pytest.raises(PersistenceConfigError):
            build_persistence_from_env(env={})


class _FakePool:
    def __init__(self):
        self.closed = False
        self.close_calls = 0

    def close(self):
        self.closed = True
        self.close_calls += 1


class TestComponentsLifecycle:
    def test_close_delegates_to_pool(self):
        pool = _FakePool()
        components = PersistenceComponents(
            pool=pool,  # type: ignore[arg-type]
            thread_store=object(),  # type: ignore[arg-type]
            transcript_store=object(),  # type: ignore[arg-type]
            checkpoint_provider=object(),  # type: ignore[arg-type]
            event_store=object(),  # type: ignore[arg-type]
            plan_store=object(),  # type: ignore[arg-type]
            artifact_store=object(),  # type: ignore[arg-type]
        )
        components.close()
        assert pool.closed is True

    def test_components_expose_all_members(self):
        pool = _FakePool()
        components = PersistenceComponents(
            pool=pool,  # type: ignore[arg-type]
            thread_store=object(),  # type: ignore[arg-type]
            transcript_store=object(),  # type: ignore[arg-type]
            checkpoint_provider=object(),  # type: ignore[arg-type]
            event_store=object(),  # type: ignore[arg-type]
            plan_store=object(),  # type: ignore[arg-type]
            artifact_store=object(),  # type: ignore[arg-type]
        )
        for attr in ("pool", "thread_store", "transcript_store",
                     "checkpoint_provider", "event_store", "plan_store",
                     "artifact_store", "recovery_store"):
            assert getattr(components, attr) is not None, attr


class TestRecoveryOwnershipBoundary:
    """组合根 Recovery 读写边界：调用方有带所有权校验的正当入口。"""

    def _components_with_memory_recovery(self) -> PersistenceComponents:
        pool = _FakePool()
        return PersistenceComponents(
            pool=pool,  # type: ignore[arg-type]
            thread_store=object(),  # type: ignore[arg-type]
            transcript_store=object(),  # type: ignore[arg-type]
            checkpoint_provider=object(),  # type: ignore[arg-type]
            event_store=object(),  # type: ignore[arg-type]
            plan_store=object(),  # type: ignore[arg-type]
            artifact_store=object(),  # type: ignore[arg-type]
            recovery_store=MemoryRecoveryStore(),
        )

    def test_recovery_store_rejects_foreign_thread_id(self):
        """recovery_store.save 拒绝 thread_id 不一致（B02 所有权语义）。"""
        components = self._components_with_memory_recovery()
        with pytest.raises(RecoveryStoreOwnershipError):
            components.recovery_store.save(
                "thread-a", RecoveryState(thread_id="thread-b")
            )

    def test_recovery_store_roundtrip_same_thread(self):
        components = self._components_with_memory_recovery()
        components.recovery_store.save(
            "thread-a", RecoveryState(thread_id="thread-a")
        )
        loaded = components.recovery_store.load("thread-a")
        assert loaded is not None and loaded.thread_id == "thread-a"


class TestNoWholesaleClear:
    """生产 store 不得暴露全表清空方法（无差别数据删除面）。"""

    def test_mysql_transcript_store_has_no_clear(self):
        assert not hasattr(MySqlTranscriptStore, "clear")

    def test_mysql_checkpoint_provider_has_no_clear(self):
        assert not hasattr(MySqlCheckpointProvider, "clear")

    def test_deletion_is_thread_scoped_only(self):
        """允许的删除面仅限按 Thread 定向（删除协调语义）。"""
        # Transcript：clear_thread(thread_id)；Checkpoint：delete(thread_id)
        assert hasattr(MySqlTranscriptStore, "clear_thread")
        assert hasattr(MySqlCheckpointProvider, "delete")


# ── B07-C3：MySqlReadinessProbe（不连 MySQL，fake pool 三态）────────────


class _FakeProbeCursor:
    def __init__(self, versions):
        self._versions = versions
        self.last_sql = ""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql):
        self.last_sql = sql

    def fetchone(self):
        return (1,)

    def fetchall(self):
        if "schema_migrations" in self.last_sql:
            return [(v,) for v in self._versions]
        return []


class _FakeProbeConn:
    def __init__(self, versions):
        self._versions = versions

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        import contextlib
        return contextlib.nullcontext(_FakeProbeCursor(self._versions))


class _ProbePool:
    """readiness probe 专用 pool 替身（connection() 上下文契约）。"""

    def __init__(self, versions, error=None):
        self._versions = versions
        self._error = error

    def connection(self):
        if self._error is not None:
            raise self._error
        return _FakeProbeConn(self._versions)


class TestMySqlReadinessProbe:
    """``MySqlReadinessProbe``：连接可用 + 迁移账本可读（B07-C3）。"""

    def test_healthy_when_connected_and_ledger_applied(self):
        from Agent.core.contracts import ProbeOutcome
        from Agent.infrastructure.persistence.schema import MIGRATIONS

        all_versions = tuple(v for v, _ in MIGRATIONS)
        outcome = MySqlReadinessProbe(_ProbePool(versions=all_versions)).check()
        assert isinstance(outcome, ProbeOutcome)
        assert outcome.name == "mysql_persistence"
        assert outcome.healthy is True
        assert str(len(all_versions)) in outcome.detail

    def test_not_ready_when_migration_ledger_empty(self):
        """迁移账本为空：schema 状态未知，不得声明 ready。"""
        outcome = MySqlReadinessProbe(_ProbePool(versions=())).check()
        assert outcome.healthy is False
        assert "迁移" in outcome.detail

    def test_connection_failure_reports_fixed_safe_detail(self):
        """连接异常：healthy=False + 固定 safe 文本（异常内容不透传）。"""
        pool = _ProbePool(
            versions=(1,),
            error=RuntimeError("host=db.internal:3306 password=leaked"),
        )
        outcome = MySqlReadinessProbe(pool).check()
        assert outcome.healthy is False
        assert outcome.detail == "mysql: 连接或查询失败"
        assert "db.internal" not in outcome.detail
        assert "leaked" not in outcome.detail

    def test_detail_never_contains_connection_shapes(self):
        """detail 全程为固定描述性文本：无连接串/host/凭据形态。"""
        probes = (
            MySqlReadinessProbe(_ProbePool(versions=(1, 2))),
            MySqlReadinessProbe(_ProbePool(versions=())),
            MySqlReadinessProbe(
                _ProbePool(versions=(1,), error=OSError("conn refused"))
            ),
        )
        for probe in probes:
            detail = probe.check().detail
            assert "://" not in detail
            assert "password" not in detail.lower()
            assert "@" not in detail

    def test_not_ready_when_ledger_missing_versions(self):
        """B07-C3.6：账本缺代码迁移全集中的版本 → schema 落后，不得 ready。"""
        from Agent.infrastructure.persistence.schema import MIGRATIONS

        outcome = MySqlReadinessProbe(_ProbePool(versions=(1, 2))).check()
        assert outcome.healthy is False
        # detail 为固定句式（只含缺失数量，不含版本号明细/连接形态）
        missing = len(MIGRATIONS) - 2
        assert outcome.detail == f"mysql: 迁移账本不完整（缺少 {missing} 个版本）"

    def test_extra_ledger_versions_still_healthy(self):
        """账本含代码全集之外的历史版本不判定为故障（前向兼容）。"""
        from Agent.infrastructure.persistence.schema import MIGRATIONS

        versions = tuple(sorted({v for v, _ in MIGRATIONS} | {99}))
        outcome = MySqlReadinessProbe(_ProbePool(versions=versions)).check()
        assert outcome.healthy is True


class TestPoolLifecycleFailClosed:
    """B07-C3.6：连接池生命周期契约（懒建连，本组测试零网络）。"""

    @staticmethod
    def _config(**overrides):
        from Agent.infrastructure.persistence.config import PersistenceConfig

        values = dict(
            host="db.invalid", port=3306, database="heritage_agent_v1",
            user="probe_user", password="secret-password", pool_size=1,
        )
        values.update(overrides)
        return PersistenceConfig(**values)

    def test_close_is_idempotent_without_connections(self):
        from Agent.infrastructure.persistence.connection import (
            PersistenceConnectionPool,
        )

        pool = PersistenceConnectionPool(self._config())
        pool.close()
        pool.close()  # 幂等：二次关闭不抛
        assert pool.closed is True

    def test_acquire_after_close_fails_closed(self):
        from Agent.infrastructure.persistence.connection import (
            PersistenceConnectionError,
            PersistenceConnectionPool,
        )

        pool = PersistenceConnectionPool(self._config())
        pool.close()
        with pytest.raises(PersistenceConnectionError, match="连接池已关闭"):
            with pool.connection():
                pass  # pragma: no cover — 进入上下文前即抛

    def test_connect_failure_message_has_no_credentials(self, monkeypatch):
        """建连失败：错误文本含 host/port/库名与异常类型名，绝不含凭据值
        或原始异常文本（monkeypatch pymysql，零网络）。"""
        from Agent.infrastructure.persistence import connection as conn_mod
        from Agent.infrastructure.persistence.connection import (
            PersistenceConnectionError,
            PersistenceConnectionPool,
        )

        def _boom(**kwargs):
            raise OSError("network unreachable")

        monkeypatch.setattr(
            conn_mod, "pymysql",
            SimpleNamespace(connect=_boom,
                            cursors=SimpleNamespace(Cursor=object)),
        )
        pool = PersistenceConnectionPool(
            self._config(host="db.internal", port=3307))
        with pytest.raises(PersistenceConnectionError) as excinfo:
            with pool.connection():
                pass  # pragma: no cover — 进入上下文前即抛
        message = str(excinfo.value)
        assert "db.internal" in message
        assert "3307" in message
        assert "heritage_agent_v1" in message
        assert "OSError" in message
        assert "secret-password" not in message
        assert "probe_user" not in message
        assert "network unreachable" not in message


class TestMigrationFailureClosesPool:
    def test_migrator_failure_closes_pool_and_reraises(self, monkeypatch):
        """迁移失败：build_persistence_components 必须先关连接池再抛。"""
        from Agent.infrastructure.persistence import (
            composition as persistence_composition,
        )
        from Agent.infrastructure.persistence.composition import (
            build_persistence_components,
        )

        class _BrokenMigrator:
            def __init__(self, pool):
                pass

            def apply_pending(self):
                raise RuntimeError("迁移执行失败")

        created = []
        real_pool_cls = persistence_composition.PersistenceConnectionPool

        class _RecordingPool(real_pool_cls):
            def __init__(self, config):
                super().__init__(config)
                created.append(self)

        monkeypatch.setattr(persistence_composition,
                            "PersistenceConnectionPool", _RecordingPool)
        monkeypatch.setattr(persistence_composition,
                            "SchemaMigrator", _BrokenMigrator)
        config = TestPoolLifecycleFailClosed._config()
        with pytest.raises(RuntimeError, match="迁移执行失败"):
            build_persistence_components(config)
        assert len(created) == 1
        assert created[0].closed is True
