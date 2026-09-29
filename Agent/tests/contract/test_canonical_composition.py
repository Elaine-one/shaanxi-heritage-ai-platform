# -*- coding: utf-8 -*-
"""canonical 组合根契约测试（B07-C2 续跑接线，不连 MySQL）。

覆盖：``build_canonical_deps_from_env`` fail-closed（配置缺失/错库名在
建连前即拒绝，无 InMemory fallback）、harness/identity_provider 必填
关键字契约（无默认，防"默认 fake"伪生产化）、不自动挂载边界（本模块
不启动服务/绑端口）、依赖边界（不 import 旧业务模块）。
"""

import asyncio
import inspect
from pathlib import Path

import pytest

from Agent.api_v1.composition import (
    CanonicalComposition,
    _planning_guidance_provider,
    build_canonical_deps_from_env,
)
from Agent.infrastructure.persistence import PersistenceConfigError


class TestFailClosedComposition:
    def test_missing_env_raises_no_fallback(self):
        """环境变量缺失：组合根直接抛 PersistenceConfigError，绝不回退内存替身。"""
        with pytest.raises(PersistenceConfigError) as exc:
            build_canonical_deps_from_env(
                env={},
                harness=object(),  # type: ignore[arg-type]
                identity_provider=object(),  # type: ignore[arg-type]
            )
        message = str(exc.value)
        for key in ("HOST", "PORT", "NAME", "USER", "PASSWORD", "POOL_SIZE"):
            assert f"HERITAGE_AGENT_V1_DB_{key}" in message, key
        assert "://" not in message
        assert "mysql://" not in message

    def test_wrong_database_name_rejected_before_connection(self):
        """错库名（业务库）在配置校验即拒绝，不建立任何连接。"""
        env = {
            "HERITAGE_AGENT_V1_DB_HOST": "127.0.0.1",
            "HERITAGE_AGENT_V1_DB_PORT": "3306",
            "HERITAGE_AGENT_V1_DB_NAME": "heritage_db",
            "HERITAGE_AGENT_V1_DB_USER": "u",
            "HERITAGE_AGENT_V1_DB_PASSWORD": "p",
            "HERITAGE_AGENT_V1_DB_POOL_SIZE": "2",
        }
        with pytest.raises(PersistenceConfigError):
            build_canonical_deps_from_env(
                env=env,
                harness=object(),  # type: ignore[arg-type]
                identity_provider=object(),  # type: ignore[arg-type]
            )


class TestExplicitDependencyContract:
    """harness 与 identity_provider 必填且无默认（构造期 fail-closed）。"""

    def test_harness_is_required_keyword_only(self):
        param = inspect.signature(
            build_canonical_deps_from_env
        ).parameters["harness"]
        assert param.kind is inspect.Parameter.KEYWORD_ONLY
        assert param.default is inspect.Parameter.empty

    def test_identity_provider_is_required_keyword_only(self):
        param = inspect.signature(
            build_canonical_deps_from_env
        ).parameters["identity_provider"]
        assert param.kind is inspect.Parameter.KEYWORD_ONLY
        assert param.default is inspect.Parameter.empty

    def test_apply_migrations_defaults_true(self):
        param = inspect.signature(
            build_canonical_deps_from_env
        ).parameters["apply_migrations"]
        assert param.default is True


class TestCompositionShape:
    def test_canonical_composition_has_close(self):
        """装配结果含 deps/persistence/config 与显式 close() 生命周期。"""
        fields = {f.name for f in CanonicalComposition.__dataclass_fields__.values()}
        assert {"deps", "persistence", "config"} <= fields
        assert callable(getattr(CanonicalComposition, "close", None))
        # frozen：装配结果本身不可变
        assert CanonicalComposition.__dataclass_params__.frozen is True

    def test_close_releases_auxiliary_resources_before_persistence(self):
        """C8：BGE 等组合根附属资源先释放，连接池始终随后释放。"""
        calls: list[str] = []
        composition = CanonicalComposition(
            deps=object(),  # type: ignore[arg-type]
            persistence=type(
                "_Persistence",
                (), {"close": lambda self: calls.append("persistence")},
            )(),
            config=object(),  # type: ignore[arg-type]
            closeables=(lambda: calls.append("knowledge"),),
        )
        composition.close()
        assert calls == ["knowledge", "persistence"]

    def test_close_releases_persistence_when_auxiliary_close_fails(self):
        """附属关闭失败不可泄漏连接池，原始失败仍可被调用方观察。"""
        calls: list[str] = []

        def _broken_close() -> None:
            calls.append("knowledge")
            raise RuntimeError("auxiliary close failed")

        composition = CanonicalComposition(
            deps=object(),  # type: ignore[arg-type]
            persistence=type(
                "_Persistence",
                (), {"close": lambda self: calls.append("persistence")},
            )(),
            config=object(),  # type: ignore[arg-type]
            closeables=(_broken_close,),
        )
        with pytest.raises(RuntimeError, match="auxiliary close failed"):
            composition.close()
        assert calls == ["knowledge", "persistence"]

    def test_async_resource_requires_aclose_then_releases_all_owners(self):
        """真实 provider client 不可由同步 close 假装关闭。"""
        calls: list[str] = []

        async def _close_model() -> None:
            calls.append("model")

        composition = CanonicalComposition(
            deps=object(),  # type: ignore[arg-type]
            persistence=type(
                "_Persistence",
                (), {"close": lambda self: calls.append("persistence")},
            )(),
            config=object(),  # type: ignore[arg-type]
            closeables=(lambda: calls.append("knowledge"),),
            async_closeables=(_close_model,),
        )
        with pytest.raises(RuntimeError, match="aclose"):
            composition.close()
        assert calls == []
        asyncio.run(composition.aclose())
        assert calls == ["model", "knowledge", "persistence"]


class TestDependencyBoundary:
    def test_composition_does_not_import_legacy_modules(self):
        """组合根不 import 旧业务模块（Agent.api / Agent.agent / Agent.memory /
        旧 tools / 旧 services / 旧 router）。"""
        source = Path(inspect.getfile(build_canonical_deps_from_env)).read_text(
            encoding="utf-8"
        )
        for forbidden in (
            "from Agent.api",
            "import Agent.api",
            "from Agent.agent",
            "import Agent.agent",
            "from Agent.memory",
            "import Agent.memory",
            "from Agent.tools",
            "import Agent.tools",
            "from Agent.services",
            "import Agent.services",
            "session_dependencies",
        ):
            assert forbidden not in source, forbidden

    def test_composition_does_not_bind_port_or_serve(self):
        """不自动挂载：模块源码不含端口绑定/服务启动调用。"""
        source = Path(inspect.getfile(build_canonical_deps_from_env)).read_text(
            encoding="utf-8"
        )
        for forbidden in ("uvicorn", ".run(", "bind", "listen("):
            assert forbidden not in source, forbidden


# ── B07-C3：组合根 readiness probe 注入契约 ─────────────────────────────


class _FakeProbeCursor:
    def __init__(self):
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
            from Agent.infrastructure.persistence.schema import MIGRATIONS

            return [(v,) for v, _ in MIGRATIONS]
        return []


class _FakeProbePool:
    def connection(self):
        import contextlib

        class _Conn:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def cursor(self):
                return contextlib.nullcontext(_FakeProbeCursor())

        return _Conn()


class TestReadinessProbeInjection:
    """``build_canonical_deps_from_env`` 装配 MySqlReadinessProbe（B07-C3）。"""

    _VALID_ENV = {
        "HERITAGE_AGENT_V1_DB_HOST": "127.0.0.1",
        "HERITAGE_AGENT_V1_DB_PORT": "3306",
        "HERITAGE_AGENT_V1_DB_NAME": "heritage_agent_v1",
        "HERITAGE_AGENT_V1_DB_USER": "u",
        "HERITAGE_AGENT_V1_DB_PASSWORD": "p",
        "HERITAGE_AGENT_V1_DB_POOL_SIZE": "2",
    }

    def test_env_composition_injects_mysql_probe(self, monkeypatch):
        from Agent.api_v1 import composition as comp
        from Agent.infrastructure.persistence import MySqlReadinessProbe

        class _FakeComponents:
            pool = _FakeProbePool()
            thread_store = object()
            transcript_store = object()
            plan_store = object()
            artifact_store = object()
            planning_store = object()

            def close(self):
                pass

        monkeypatch.setattr(
            comp, "build_persistence_components",
            lambda config, *, apply_migrations=True: _FakeComponents(),
        )
        result = build_canonical_deps_from_env(
            env=self._VALID_ENV,
            harness=object(),  # type: ignore[arg-type]
            identity_provider=object(),  # type: ignore[arg-type]
        )
        try:
            probes = result.deps.readiness_probes
            assert isinstance(probes, tuple) and len(probes) == 1
            probe = probes[0]
            assert isinstance(probe, MySqlReadinessProbe)
            assert probe.name == "mysql_persistence"
            # probe 与 fake pool 真正接通：检查执行并返回 healthy
            assert probe.check().healthy is True
        finally:
            result.close()


class TestPlanningGuidanceProvider:
    """零草稿引导注入（C24 规划自发起）。

    provider 的分支决定**无草稿会话**是否携带规划上下文：此前返回 None
    （模型对规划链路完全无感知、无从自发起），现在给出可行动作。
    """

    @staticmethod
    def _provider_for(draft):
        class _Store:
            def get_by_thread(self, thread_id, actor_user_id):
                return draft

        return _planning_guidance_provider(_Store())

    def test_no_draft_yields_start_planning_guidance(self):
        text = self._provider_for(None)("t1", "u1")
        assert text is not None
        assert "start_planning" in text

    def test_existing_draft_yields_draft_guidance(self):
        from datetime import date

        from Agent.domain.planning import TravelPlanningCoordinator

        draft = TravelPlanningCoordinator.create_draft(
            draft_id="d1", thread_id="t1", actor_user_id="u1",
            favorites=[], selected_ids=[], today=date(2026, 9, 21),
        )
        text = self._provider_for(draft)("t1", "u1")
        assert "当前草稿编号" in text

    def test_missing_actor_yields_none(self):
        """未认证 actor 不注入（与既有 fail-closed 语义一致）。"""
        assert self._provider_for(None)("t1", None) is None
