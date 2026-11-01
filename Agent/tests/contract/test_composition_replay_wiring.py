# -*- coding: utf-8 -*-
"""组合根装配契约：回放接线三态 + 退役模块守卫（默认门禁可跑，无需 MySQL）。

**为什么需要**（对抗审核 P0/P1 教训）：T5-1 把 replay 包装误注入到
``build_canonical_deps_from_env``（该函数没有 ``model`` 形参）却在持久化
函数里使用 ``replay_mode`` —— 持久化组合根**完全无法构造**（生产启动必崩），
而默认四目录全绿（unit/component/api/contract 都不构造持久化组合根），
只有 MySQL 集成门抓到。本文件用 monkeypatch 把持久化组件替换为 fake，
在默认门禁内锁定：

1. ``build_canonical_persistent_composition`` 三态可构造：
   - off：零包装 + ``recordings_root is None``；
   - record：模型链第三层是 ``RecordingModel``（最内层包装）；
   - replay：第三层是 ``ReplayModel``；外层 ``PlanningStateModel`` /
     ``ConversationContextModel`` 恒在（8.1 声明的"包装最内层、投影层
     不被绕过"契约）；
2. ``build_canonical_deps_from_env`` 在 record/replay 下**明确 fail-closed**
   （不是 ``UnboundLocalError``）——该路径不构造模型；
3. C71 退役模块（model_day_planner / route_focus_selector）不得重新引入
   （源码级守卫，从集成门复制到默认门禁）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from Agent.bootstrap import composition as comp

REQUIRED_ENV = {
    "AGENT_RUN_MAX_MODEL_STEPS": "35",
    "AGENT_RUN_MAX_TOOL_ROUNDS": "15",
    "AGENT_RUN_MAX_PLANNING_TOOL_ROUNDS": "30",
    "AGENT_RUN_WALL_CLOCK_SECONDS": "300",
    "AGENT_RUN_TOKEN_BUDGET": "128000",
    "AGENT_RUN_TOOL_TIMEOUT_SECONDS": "30",
    "AGENT_RUN_TOOL_RETRY_LIMIT": "2",
    "AGENT_RUN_TOOL_RETRY_BACKOFF_SECONDS": "1",
    "AGENT_RUN_EVENT_RETENTION_SECONDS": "3600",
}


class _Store:
    """owner store 最小替身（组合根只读属性/闭包引用，不发起调用）。"""

    def __init__(self) -> None:
        self._attributes = ("list_for_run", "has_open_for_run", "list_plans_by_thread",
                            "get_by_thread", "record", "list_for_thread", "head",
                            "list_messages", "create", "get", "update", "transition",
                            "list_inflight_runs", "list_retireable_runs",
                            "thread_counters")

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        if name in self._attributes:
            return lambda *a, **k: None
        raise AttributeError(name)

    def close(self) -> None:
        return None


class _Pool:
    database = "fake"

    def transaction(self):
        raise AssertionError("装配契约不得真正开启事务")

    def close(self) -> None:
        return None


class _Persistence:
    """PersistenceComponents 最小替身（覆盖组合根装配读取的字段）。"""

    def __init__(self) -> None:
        for name in ("thread_store", "transcript_store", "planning_store",
                     "plan_store", "event_store", "recovery_store",
                     "conversation_summary_store", "execution_archive",
                     "retirement_store", "thread_deletion_store", "report_store",
                     "artifact_store", "research_store", "run_store",
                     # 组合根读取的其余 owner（HarnassDependencies 注入面）
                     "checkpoint_provider", "kb_store", "candidate_store"):
            setattr(self, name, _Store())
        self.pool = _Pool()

    def close(self) -> None:
        return None


def _fake_model():
    class _Model:
        async def step(self, request):  # pragma: no cover - 契约不调用
            raise AssertionError("装配契约不得发起模型调用")

        def measure_input(self, request):  # pragma: no cover
            raise AssertionError("装配契约不得测量输入")
    return _Model()


def _build_persistent(monkeypatch, *, env: dict, tmp_path: Path):
    import Agent.runtime.persistent_harness as ph

    monkeypatch.setattr(comp, "load_persistence_config",
                        lambda env=None: {"fake": True})
    monkeypatch.setattr(comp, "build_persistence_components",
                        lambda config, apply_migrations=True: _Persistence())
    monkeypatch.setattr(comp, "PersistentHeritageHarness",
                        lambda **kwargs: _ForbiddenHarness(**kwargs))
    return comp.build_canonical_persistent_composition(
        env={**REQUIRED_ENV, **env},
        model=_fake_model(), executor=object(), identity_provider=object())


class _ForbiddenHarness:
    """记录构造参数即可；契约只验证模型链包装，不启动 harness。"""

    def __init__(self, **kwargs) -> None:
        self.model = kwargs.get("model")
        self.executor = kwargs.get("executor")
        self.recordings_root = kwargs.get("recordings_root")
        self.generation_runner = kwargs.get("generation_runner")

    async def aclose(self) -> None:  # pragma: no cover
        return None


def _model_chain(harness) -> list[str]:
    """展开模型包装链：外层 → 最内层。"""
    chain: list[str] = []
    node = getattr(harness, "model", None)
    while node is not None:
        chain.append(type(node).__name__)
        node = getattr(node, "_inner", None)
        if len(chain) > 8:  # 防御环
            break
    return chain


class TestPersistentCompositionReplayWiring:
    def test_off_mode_has_no_wrapper_and_no_recordings_root(self, monkeypatch, tmp_path):
        composition = _build_persistent(monkeypatch, env={}, tmp_path=tmp_path)
        harness = composition.deps.harness
        chain = _model_chain(harness)
        assert "RecordingModel" not in chain and "ReplayModel" not in chain
        assert harness.recordings_root is None
        assert type(harness.executor).__name__ not in {
            "RecordingToolExecutor", "ReplayToolExecutor"}
        # 投影层恒在（8.1：包装最内层、不被绕过）
        assert chain[:2] == ["PlanningStateModel", "ConversationContextModel"]

    def test_record_mode_wraps_innermost(self, monkeypatch, tmp_path):
        path = tmp_path / "rec.jsonl"
        composition = _build_persistent(
            monkeypatch, env={"AGENT_REPLAY_MODE": "record",
                              "AGENT_REPLAY_PATH": str(path)},
            tmp_path=tmp_path)
        harness = composition.deps.harness
        chain = _model_chain(harness)
        assert chain[0] == "PlanningStateModel"
        assert chain[1] == "ConversationContextModel"
        assert chain[2] == "RecordingModel"  # 第三层 = 最内层包装
        assert harness.recordings_root is not None
        # 工具边界同点录制（此前无注入点、生产不可达）
        assert type(harness.executor).__name__ == "RecordingToolExecutor"

    def test_replay_mode_wraps_innermost(self, monkeypatch, tmp_path):
        path = tmp_path / "rec.jsonl"
        path.write_text("", encoding="utf-8")
        composition = _build_persistent(
            monkeypatch, env={"AGENT_REPLAY_MODE": "replay",
                              "AGENT_REPLAY_PATH": str(path)},
            tmp_path=tmp_path)
        chain = _model_chain(composition.deps.harness)
        assert chain[2] == "ReplayModel"
        assert type(composition.deps.harness.executor).__name__ == "ReplayToolExecutor"

    def test_invalid_replay_mode_fails_closed(self, monkeypatch, tmp_path):
        with pytest.raises(ValueError):
            _build_persistent(monkeypatch,
                              env={"AGENT_REPLAY_MODE": "bogus"},
                              tmp_path=tmp_path)


class TestDepsCompositionRejectsReplay:
    """deps 路径不构造模型 → record/replay 必须明确拒绝（不得 UnboundLocalError）。"""

    def test_record_and_replay_fail_closed_with_clear_message(self, monkeypatch):
        for mode in ("record", "replay"):
            with pytest.raises(ValueError) as exc:
                comp.build_canonical_deps_from_env(
                    env={**REQUIRED_ENV, "AGENT_REPLAY_MODE": mode,
                         "AGENT_REPLAY_PATH": "x.jsonl"},
                    harness=object(), identity_provider=object())
            assert "不支持 AGENT_REPLAY_MODE" in str(exc.value), mode


class TestRetiredModulesGuard:
    """C71 退役的生成链路模块不得重新引入（默认门禁也设防）。"""

    @pytest.mark.parametrize("relative", [
        "orchestration/model_day_planner.py",
        "orchestration/route_focus_selector.py",
    ])
    def test_retired_module_absent(self, relative):
        agent_root = Path(comp.__file__).resolve().parents[1]
        assert not (agent_root / relative).exists(), (
            f"退役模块被重新引入：{relative}")


class TestGenerationRunnerRetirement:
    """C71 决策锁：独立生成链路退役，组合根必须显式传 None。

    该链路（TravelGenerationRunner/GuideBuilder/planning 启动端点）已零生产
    引用，对应 49+7 个测试此前全绿在不可达代码上（独立审核 2026-11-01）。
    这里用装配断言把"退役"钉住：半恢复（有人接回 runner 或 guide_builder）
    会立刻被这条断言拦住。
    """

    def test_persistent_composition_passes_no_generation_runner(self, monkeypatch, tmp_path):
        composition = _build_persistent(monkeypatch, env={}, tmp_path=tmp_path)
        assert composition.deps.harness.generation_runner is None
