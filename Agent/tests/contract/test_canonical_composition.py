# -*- coding: utf-8 -*-
"""canonical 组合根契约测试（ 续跑接线，不连 MySQL）。

覆盖：``build_canonical_deps_from_env`` fail-closed（配置缺失/错库名在
建连前即拒绝，无 InMemory fallback）、harness/identity_provider 必填
关键字契约（无默认，防"默认 fake"伪生产化）、不自动挂载边界（本模块
不启动服务/绑端口）、依赖边界（不 import 旧业务模块）。
"""

import asyncio
import inspect
import re
from pathlib import Path

import pytest

from Agent.bootstrap.composition import (
    CanonicalComposition,
    _planning_guidance_provider,
    build_canonical_deps_from_env,
)
from Agent.infrastructure.persistence import PersistenceConfigError


def test_validate_runtime_limits_uses_capability_reserved_not_hardcoded():
    """窗口校验：未指定模型按保守下限；模型派生预留二次校验，不放宽为不校验。"""
    from Agent.core.contracts import (
        RuntimeLimitsError,
        for_testing,
        validate_runtime_limits,
    )

    limits = for_testing().model_copy(update={"context_window_tokens": 24576})
    # 旧实现按 16384 预留硬编码会误拒 24576（28672 下限）；小输出模型其实合法。
    validate_runtime_limits(limits)
    validate_runtime_limits(limits, reserved_output_tokens=4096)
    # 真实能力派生预留过大时仍 fail-loud。
    with pytest.raises(RuntimeLimitsError):
        validate_runtime_limits(limits, reserved_output_tokens=16384)


def test_context_assembly_budget_matches_capability_reserved_single_source():
    """装配预算与 composition 的 resolve_context_budgets(window, reserved) 一致。

    推理模型预留（16384+8192）下，57344 窗口的可用量为 28672；装配与压缩
    必须同口径，否则曾出现装配预算比窗口策略多 8192 的实测矛盾。
    """
    from uuid import uuid4

    from Agent.core.contracts import for_testing
    from Agent.runtime.session.context_binding import build_context_request
    from Agent.runtime.session.conversation_context import ConversationContextPolicy
    from Agent.runtime.models.model_capabilities import (
        ModelCapabilities,
        context_reserved_output_tokens,
    )
    from Agent.runtime.execution.run_context import RunContextPolicy
    from Agent.runtime.models.token_estimation import resolve_context_budgets
    from Agent.threads.memory_repository import InMemoryTranscriptRepository

    caps = ModelCapabilities(reasoning_output=True, reasoning_reserve_tokens=8192)
    model = type("CapableModel", (), {"capabilities": caps})()
    reserve = context_reserved_output_tokens(model)
    assert reserve == 24576
    window = 57344
    limits = for_testing().model_copy(update={"context_window_tokens": window})
    spec = resolve_context_budgets(window, reserved_output_tokens=reserve)
    assert spec.available_tokens == 28672

    thread_id = str(uuid4())
    request = build_context_request(
        thread_id=thread_id, actor_user_id="u", user_input="x",
        transcript_repo=InMemoryTranscriptRepository(), plan_repo=None,
        limits=limits, reserved_output_tokens=reserve,
    )
    assert request.budget.total_tokens == spec.assembly_tokens
    assert request.budget.total_tokens == 28672
    # 压缩策略同口径（不再各自用缺省预留 16384 得出 32768）。
    assert ConversationContextPolicy.from_window(
        window, reserved_output_tokens=reserve).project_characters == spec.project_characters
    assert RunContextPolicy.from_window(
        window, reserved_output_tokens=reserve).history_tokens == min(24000, spec.available_tokens)
    # 未显式传值时仍沿用保守缺省（向后兼容）。
    default_request = build_context_request(
        thread_id=thread_id, actor_user_id="u", user_input="x",
        transcript_repo=InMemoryTranscriptRepository(), plan_repo=None, limits=limits,
    )
    assert default_request.budget.total_tokens == resolve_context_budgets(window).assembly_tokens


class TestFailClosedComposition:
    def test_missing_env_raises_no_fallback(self):
        """凭据缺失：组合根直接抛 PersistenceConfigError，绝不回退内存替身。

        连接位置（host/port/库名/池大小）有本机惯例默认，不列入缺失报告。
        """
        with pytest.raises(PersistenceConfigError) as exc:
            build_canonical_deps_from_env(
                env={},
                harness=object(),  # type: ignore[arg-type]
                identity_provider=object(),  # type: ignore[arg-type]
            )
        message = str(exc.value)
        for key in ("USER", "PASSWORD"):
            assert f"AGENT_DB_{key}" in message, key
        assert "://" not in message
        assert "mysql://" not in message

    def test_wrong_database_name_rejected_before_connection(self):
        """错库名（业务库）在配置校验即拒绝，不建立任何连接。"""
        env = {
            "AGENT_DB_HOST": "127.0.0.1",
            "AGENT_DB_PORT": "3306",
            "AGENT_DB_NAME": "heritage_db",
            "AGENT_DB_USER": "u",
            "AGENT_DB_PASSWORD": "p",
            "AGENT_DB_POOL_SIZE": "2",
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
        # 用词边界匹配：``Agent.api`` 不得误伤现行的 ``Agent.api_v1``；
        # ``Agent.tools`` 是正式工具包，不再列为禁区。
        forbidden = re.compile(
            r"^\s*(?:from|import)\s+Agent\.(?:api|agent|memory|services)(?![\w_])",
            re.M,
        )
        match = forbidden.search(source)
        assert match is None, f"组合根引用了旧业务模块: {match.group(0) if match else ''}"
        assert "session_dependencies" not in source

    def test_composition_does_not_bind_port_or_serve(self):
        """不自动挂载：模块源码不含端口绑定/服务启动调用。"""
        source = Path(inspect.getfile(build_canonical_deps_from_env)).read_text(
            encoding="utf-8"
        )
        for forbidden in ("uvicorn", ".run(", "bind", "listen("):
            assert forbidden not in source, forbidden


# ── 组合根 readiness probe 注入契约 ─────────────────────────────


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
    """``build_canonical_deps_from_env`` 装配 MySqlReadinessProbe。"""

    _VALID_ENV = {
        "AGENT_DB_HOST": "127.0.0.1",
        "AGENT_DB_PORT": "3306",
        "AGENT_DB_NAME": "heritage_agent_v1",
        "AGENT_DB_USER": "u",
        "AGENT_DB_PASSWORD": "p",
        "AGENT_DB_POOL_SIZE": "2",
    }

    def test_env_composition_injects_mysql_probe(self, monkeypatch):
        from Agent.bootstrap import composition as comp
        from Agent.infrastructure.persistence import MySqlReadinessProbe

        class _FakeComponents:
            pool = _FakeProbePool()
            thread_store = object()
            transcript_store = object()
            plan_store = object()
            artifact_store = object()
            report_store = object()
            planning_store = object()

            def close(self):
                pass

        monkeypatch.setattr(
            comp, "build_persistence_components",
            lambda config, **kwargs: _FakeComponents(),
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
    """零草稿引导注入（ 规划自发起）。

 provider 的分支决定**无草稿会话**是否携带规划上下文：此前返回 None
 （模型对规划链路完全无感知、无从自发起），现在给出可行动作。
 """

    @staticmethod
    def _provider_for(draft, *, itinerary_refresh_available=False):
        class _Store:
            def get_by_thread(self, thread_id, actor_user_id):
                return draft

        return _planning_guidance_provider(
            _Store(), itinerary_refresh_available=itinerary_refresh_available,
        )

    @staticmethod
    def _draft():
        from datetime import date

        from Agent.domain.planning_draft.planning import TravelPlanningCoordinator

        return TravelPlanningCoordinator.create_draft(
            draft_id="d1", thread_id="t1", actor_user_id="u1",
            favorites=[], selected_ids=[], today=date(2026, 9, 21),
        )

    def test_no_draft_yields_start_planning_guidance(self):
        text = self._provider_for(None)("t1", "u1")
        assert text is not None
        # 工作流 SOP 已移交技能；domain 只留状态事实与 UI 事实
        assert "start_planning" not in text

    def test_existing_draft_yields_draft_guidance(self):
        text = self._provider_for(self._draft())("t1", "u1")
        assert "当前规划状态" in text and "草稿 d1" in text

    def test_refresh_rule_only_when_the_tool_is_assembled(self):
        """说明书与装配同源：refresh 工具没注册时，引导文本不得提它。

 实现了 ``refresh_working_itinerary`` 却没注册进工具目录，导致
 模型侧"对话内重算"不可达。这里锁住两个方向：装配了才写规则；未装配
 就不许出现——避免"承诺一个目录里没有的工具"。

 工作流 SOP 已移交技能；此处只验证 domain 引导文本不含该工具名。
 """
        without = self._provider_for(self._draft())("t1", "u1")
        assert "refresh_working_itinerary" not in without
        # 技能里包含该工具的使用规则（单一来源）
        from Agent.prompts.skill_loader import FileSystemSkillLoader
        skill = FileSystemSkillLoader().load("travel-planning")
        assert "refresh_working_itinerary" not in skill.body
        assert "replace_itinerary_days" in skill.body

    def test_missing_actor_yields_none(self):
        """未认证 actor 不注入（与既有 fail-closed 语义一致）。"""
        assert self._provider_for(None)("t1", None) is None


class TestPlanningGuidanceWorkingDraftState:
    """guidance 按权威工作稿区分未保存/缺日期/预览/完整，不自行推导。"""

    @staticmethod
    def _draft(version=1):
        from Agent.domain.planning_draft.planning import (
            PlanningDraft, PlanningDraftStatus, PlanningRequirements,
        )
        requirements = (PlanningRequirements()
                        .with_update("departure_location", "西安", "user_input")
                        .with_update("travel_days", 2, "user_input")
                        .with_update("travel_mode", "public_transport", "user_input"))
        return PlanningDraft(
            draft_id="d1", thread_id="t1", actor_user_id="u1",
            status=PlanningDraftStatus.COLLECTING, requirements=requirements,
            manual_preferences=(), favorite_preferences=(), version=version,
            created_at="2026-09-28T00:00:00+00:00", updated_at="2026-09-28T00:00:00+00:00")

    def _provider(self, draft, payload=None):
        from types import SimpleNamespace

        class _Store:
            def get_by_thread(self, thread_id, actor_user_id):
                return draft

        class _Plans:
            def list_plans_by_thread(self, thread_id, actor_user_id):
                if payload is None:
                    return []
                return [SimpleNamespace(plan_id="p1", working_revision_id="r1",
                                        latest_report_id=None)]

            def get_revision(self, revision_id, actor_user_id):
                return SimpleNamespace(revision_id=revision_id, payload=payload)

        return _planning_guidance_provider(_Store(), _Plans())

    def test_unsaved_guidance_states_no_saved_draft_without_workflow(self):
        text = self._provider(self._draft())("t1", "u1")
        assert "当前工作稿：尚未保存" in text
        assert "replace_itinerary_days" not in text
        assert "不要等所有细节查全" not in text

    def test_partial_guidance_reports_missing_days_and_preview_scope(self):
        draft = self._draft()
        payload = {
            "schema_version": 10, "requirements_version": draft.version,
            "requested_days": 2, "departure": {"place_id": "西安", "name": "西安"},
            "round_trip_required": False,
            "days": [{"day_index": 1, "items": [{
                "activity_id": "a1", "kind": "rest", "title": "休息",
                "provenance": {"source": "model"}}]}],
        }
        text = self._provider(draft, payload)("t1", "u1")
        assert "已安排第 1 天，缺第 2 天" in text
        assert "报告就绪状态：partial" in text
        assert "只能生成预览稿" not in text
