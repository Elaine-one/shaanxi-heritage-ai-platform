# -*- coding: utf-8 -*-
"""旧图 checkpoint → create_agent 图状态的迁移器契约（P0 报告条件 2）。

锁定：
1. waiting 现场迁移：交互载荷/计数/挂起标记 1:1 保留；旧 interrupt 不跨图
   存活（单向性，如实登记）；新图状态可读且带迁移标记；
2. settled / mid_run 现场迁移：类别判定正确、执行键原样搬运；
3. fail-closed：未知键 / 缺归属 / 归属不匹配 / 协议版本不符 / 历史格式非法 /
   waiting 无交互载荷 / 交互载荷非法 → 一律 CHECKPOINT_FAILURE，不猜测；
4. 幂等：重复迁移短路返回，不重复写入；
5. 真实样本门：temp/spike/checkpoint-samples 存在时逐个迁移（P0-3 同源
   样本；目录不存在则跳过——样本不进 git，门禁不依赖 temp/）。

全部使用确定性 fake model/tool，不调用真实模型，不触碰任何业务存储。
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import pytest
from langchain.agents import create_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver

from Agent.core.contracts import (
    ErrorCode,
    InMemoryRuntimeEventStore,
    for_testing,
)
from Agent.runtime import (
    ControlledLoop,
    ModelResponse,
    RuntimeEventProjector,
    ToolExecutor,
)
from Agent.runtime.checkpoint import checkpoint_thread_id, execution_scope
from Agent.runtime.errors import HarnessRuntimeError
from Agent.runtime.loop.agent_state import (
    MIGRATION_VERSION,
    AgentLoopState,
)
from Agent.runtime.loop.checkpoint_migration import (
    MigrationOutcome,
    migrate_legacy_checkpoint,
    transform_legacy_values,
)
from Agent.runtime.loop.graph_loop import build_loop_graph

from _runtime_fakes import FakeModel

REPO = Path(__file__).resolve().parents[3]
SAMPLES = REPO / "temp" / "spike" / "checkpoint-samples"


class _PassthroughModel(BaseChatModel):
    @property
    def _llm_type(self) -> str:
        return "passthrough"

    def bind_tools(self, tools, **kwargs):
        return self.bind(tools=tools, **kwargs)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        raise NotImplementedError

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(
            message=AIMessage(content="ok"))])


def _make_loop(model, *, checkpointer=None):
    from Agent.core.contracts import InMemoryRuntimeEventStore

    store = InMemoryRuntimeEventStore()
    projector = RuntimeEventProjector(store)
    loop = ControlledLoop(
        model=model,
        executor=ToolExecutor([], default_timeout_seconds=10),
        projector=projector,
        limits=for_testing(),
        is_cancelled=lambda: False,
        checkpointer=checkpointer or InMemorySaver(),
    )
    return loop


def _new_graph(saver):
    return create_agent(
        model=_PassthroughModel(), tools=[], system_prompt=None,
        state_schema=AgentLoopState, checkpointer=saver,
    )


def _config(run_id: str) -> dict:
    return {"configurable": {"thread_id": checkpoint_thread_id(run_id)}}


def _scope(run_id: str, thread_id: str) -> dict:
    return dict(execution_scope(run_id=run_id, thread_id=thread_id,
                                actor_user_id=None, journal=None))


def _make_legacy_site(model, *, run_id="r1", thread_id="t1",
                      user_input="帮我规划", saver=None):
    """直接驱动**旧图**生成旧格式现场（T2A 起门面已是新图，旧现场只能经
    build_loop_graph 生成——与 P0-3 样本生成器同法）。"""
    from Agent.runtime.loop.graph_loop import LoopRuntimeContext, initial_state

    store = InMemoryRuntimeEventStore()
    projector = RuntimeEventProjector(store)
    rt = LoopRuntimeContext(model=model, executor=ToolExecutor([], default_timeout_seconds=10),
        projector=projector, limits=for_testing(), is_cancelled=lambda: False)
    saver = saver or InMemorySaver()
    legacy = build_loop_graph(checkpointer=saver)
    initial = initial_state(user_input=user_input, deadline_seconds=600)
    initial["execution_scope"] = _scope(run_id, thread_id)
    config = _config(run_id)
    config["configurable"] = {
        **config["configurable"],
        "heritage_runtime": rt,
        "heritage_run_id": run_id,
        "heritage_thread_id": thread_id,
    }
    final = asyncio.run(legacy.ainvoke(initial, config, durability="sync"))
    return legacy, final, saver


def _migrate_legacy(saver, *, run_id="r1", thread_id="t1", expected_scope=None):
    return asyncio.run(migrate_legacy_checkpoint(
        legacy_graph=build_loop_graph(checkpointer=saver),
        new_graph=_new_graph(saver),
        run_id=run_id,
        thread_id=thread_id,
        expected_scope=expected_scope if expected_scope is not None else _scope(run_id, thread_id),
        config=_config(run_id),
    ))


class TestWaitingMigration:
    def test_waiting_site_migrates_with_interaction_payload(self):
        model = FakeModel([
            ModelResponse(request_interaction=True,
                          interaction_prompt="玩几天？",
                          interaction_options=["3", "5"],
                          interaction_allow_free_text=True,
                          token_usage=3),
        ])
        _legacy, final, saver = _make_legacy_site(model)
        assert final.get("__interrupt__")

        outcome = _migrate_legacy(saver)
        assert isinstance(outcome, MigrationOutcome)
        assert outcome.waiting is True
        assert outcome.kind == "waiting"
        assert outcome.interaction["prompt"] == "玩几天？"
        assert outcome.interaction["options"] == ["3", "5"]
        assert outcome.interaction["interaction_id"]

        snap = asyncio.run(_new_graph(saver).aget_state(_config("r1")))
        values = snap.values
        # 执行键 1:1 保留（挂起前恰好一个模型步）
        assert values["model_steps"] == 1
        assert values["total_tokens"] == 3
        assert values["interaction_count"] == 1
        assert values["suspended_at"] is not None
        assert values["user_input"] == "帮我规划"
        assert values["initial_user_input"] == "帮我规划"
        assert values["interaction"]["prompt"] == "玩几天？"
        assert values["pending_interaction_content"] == ""
        # 迁移标记
        assert values["migration_version"] == MIGRATION_VERSION
        assert values["migration_kind"] == "waiting"
        # 归属保留
        assert values["execution_scope"] == _scope("r1", "t1")

    def test_old_interrupt_does_not_survive_across_graphs(self):
        """单向性（如实边界）：旧 interrupt 任务不迁移；新图视角下该现场
        没有 live interrupt——答案消费由新门面的模型前钩子直读 runtime
        context 完成（见模块 docstring），绝无静默 no-op resume 路径。"""
        model = FakeModel([
            ModelResponse(request_interaction=True,
                          interaction_prompt="确认？", token_usage=2),
        ])
        _legacy, final, saver = _make_legacy_site(model)
        assert final.get("__interrupt__")
        _migrate_legacy(saver)

        snap = asyncio.run(_new_graph(saver).aget_state(_config("r1")))
        # 迁移后现场在新图的循环入口待执行（裸 create_agent 无中间件 →
        # 循环入口就是 model；生产内核则为 agent_steps.before_model）；
        # 核心语义：没有残留 interrupt 任务——旧 interrupt 不跨图存活。
        assert snap.next == ("model",)
        assert not any(getattr(t, "interrupts", None) for t in (snap.tasks or ()))

    def test_migration_is_idempotent(self):
        model = FakeModel([
            ModelResponse(request_interaction=True,
                          interaction_prompt="确认？", token_usage=2),
        ])
        _legacy, final, saver = _make_legacy_site(model)
        first = _migrate_legacy(saver)
        second = _migrate_legacy(saver)
        assert second.waiting is True
        assert second.kind == "waiting"
        assert second.interaction == first.interaction
        assert second.values["migration_version"] == first.values["migration_version"]


class TestSettledAndMidRunMigration:
    def test_completed_site_migrates_as_settled(self):
        model = FakeModel([ModelResponse(content="完成", done=True, token_usage=5)])
        _legacy, final, saver = _make_legacy_site(model)
        assert not final.get("__interrupt__")

        outcome = _migrate_legacy(saver)
        assert outcome.waiting is False
        assert outcome.kind == "settled"
        snap = asyncio.run(_new_graph(saver).aget_state(_config("r1")))
        values = snap.values
        assert values["content_parts"] == ["完成"]
        assert values["model_steps"] == 1
        assert values["total_tokens"] == 5
        assert values["terminal_payload"] == {}
        assert values["migration_kind"] == "carried"
        # done 分支把 assistant 正文追加进语义历史（旧图既有行为）；结构
        # 视图与之同源投影为一条 AIMessage。
        assert values["model_history"] == [{"kind": "assistant", "content": "完成"}]
        assert [type(m).__name__ for m in values["messages"]] == ["AIMessage"]

    def test_mid_run_site_detected_with_legacy_next_node(self):
        """节点间中断现场（aupdate_state 构造，与既有耦合测试同手法）。"""
        model = FakeModel([ModelResponse(content="完成", done=True)])
        _legacy, final, saver = _make_legacy_site(model)
        asyncio.run(_legacy.aupdate_state(
            _config("r1"),
            {"pending_calls": [{"tool_call_id": "c1", "name": "weather",
                                "arguments": {"city": "西安"}}],
             "tool_rounds": 1,
             "execution_scope": _scope("r1", "t1")},
            as_node="tool_step",
        ))
        outcome = _migrate_legacy(saver)
        assert outcome.waiting is False
        assert outcome.kind == "mid_run"
        assert outcome.legacy_next_node == "context_step"
        snap = asyncio.run(_new_graph(saver).aget_state(_config("r1")))
        # 旧 pending_calls 映射为新内核批计划（工具轮恢复点，见迁移器）
        plan = snap.values["batch_plan"]
        assert plan["c1"]["kind"] == "scheduled"
        assert plan["c1"]["call"]["name"] == "weather"
        assert snap.values["tool_rounds"] == 1


class TestTransformFailClosed:
    """transform_legacy_values 纯函数层的 fail-closed 契约。"""

    BASE: dict = {
        "user_input": "hi",
        "initial_user_input": "hi",
        "model_steps": 1,
        "model_history": [{"kind": "assistant", "content": "ok"}],
        "execution_scope": {"run_id": "r1", "thread_id": "t1"},
    }

    def _expect_failure(self, values, *, waiting=False, expected_scope=None, match):
        with pytest.raises(HarnessRuntimeError) as exc_info:
            transform_legacy_values(values, waiting=waiting,
                                    expected_scope=expected_scope)
        assert exc_info.value.code is ErrorCode.CHECKPOINT_FAILURE
        assert match in exc_info.value.error.message

    def test_unknown_key_rejected(self):
        self._expect_failure(
            {**self.BASE, "bogus_future_key": 1},
            match="未知状态键",
        )

    def test_empty_and_missing_scope_rejected(self):
        self._expect_failure({}, match="执行现场")
        no_scope = {k: v for k, v in self.BASE.items() if k != "execution_scope"}
        self._expect_failure(no_scope, match="归属标记")

    def test_scope_mismatch_rejected(self):
        self._expect_failure(
            dict(self.BASE), expected_scope={"run_id": "other", "thread_id": "t1"},
            match="归属不匹配",
        )

    def test_stage_version_mismatch_rejected(self):
        self._expect_failure(
            {**self.BASE, "stage_journal_version": 999},
            match="阶段协议版本",
        )

    def test_archive_version_mismatch_rejected(self):
        self._expect_failure(
            {**self.BASE, "execution_archive_version": 999},
            match="归档协议版本",
        )

    def test_malformed_history_rejected(self):
        self._expect_failure(
            {**self.BASE, "model_history": "not-a-list"},
            match="模型历史",
        )
        self._expect_failure(
            {**self.BASE, "model_history": [{"kind": "bogus", "content": "x"}]},
            match="模型历史",
        )

    def test_waiting_without_interaction_rejected(self):
        self._expect_failure(dict(self.BASE), waiting=True, match="交互载荷")

    def test_waiting_with_malformed_interaction_rejected(self):
        self._expect_failure(
            {**self.BASE, "interaction": {"prompt": "缺 id"}},
            waiting=True, match="交互",
        )

    def test_legacy_tail_materialized_without_fabrication(self):
        """极旧现场（无 model_history 键）：按旧运行时同一 legacy 投影物化，
        不推断更早消息。显式 None 与旧运行时同判：非法（键存在即校验）。"""
        with pytest.raises(HarnessRuntimeError):
            transform_legacy_values(
                {**self.BASE, "model_history": None}, waiting=False, expected_scope=None)
        values = transform_legacy_values(
            {k: v for k, v in self.BASE.items() if k != "model_history"}
            | {"interaction_history": [{"prompt": "玩几天？", "answer": "3 天"}]},
            waiting=False, expected_scope=None,
        )
        kinds = [entry["kind"] for entry in values["model_history"]]
        assert kinds == ["interaction"]
        assert values["messages"][0].content == "玩几天？"
        assert values["messages"][1].content == "3 天"


class TestRealSamples:
    """真实样本门：P0-3 生成的 10 个旧版现场逐个迁移（样本不进 git）。"""

    @unittest.skipUnless(SAMPLES.exists(), "checkpoint samples 未生成（temp/ 不进 git）")
    def test_all_samples_migrate(self):
        manifest = json.loads((SAMPLES / "sample-manifest.json").read_text(encoding="utf-8"))
        assert manifest, "样本清单为空"
        results = []
        for entry in manifest:
            workdir = Path(tempfile.mkdtemp(prefix="migrate-sample-"))
            db = workdir / entry["sample"]
            shutil.copy2(SAMPLES / entry["sample"], db)
            try:
                outcome, values = asyncio.run(self._migrate_sample(db, entry))
                results.append((entry["kind"], outcome.kind, outcome.waiting))
                if entry["kind"] == "waiting":
                    assert outcome.waiting is True
                    assert outcome.interaction is not None
                else:
                    assert outcome.waiting is False
                assert values["execution_scope"], "归属必须保留"
                assert values["migration_version"] == MIGRATION_VERSION
                assert type(values["model_steps"]) is int
            finally:
                shutil.rmtree(workdir, ignore_errors=True)
        kinds = {kind for kind, _, _ in results}
        assert {"waiting", "completed", "interrupted"} <= kinds, results

    async def _migrate_sample(self, db: Path, entry: dict):
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        cm = AsyncSqliteSaver.from_conn_string(str(db))
        saver = await cm.__aenter__()
        try:
            legacy_graph = build_loop_graph(checkpointer=saver)
            outcome = await migrate_legacy_checkpoint(
                legacy_graph=legacy_graph,
                new_graph=_new_graph(saver),
                run_id=entry["run_id"],
                thread_id=entry.get("thread_id") or "t1",
                expected_scope=None,  # 样本清单未带 actor/journal 信息，校验交由键集与版本门
                config=_config(entry["run_id"]),
            )
            snap = await _new_graph(saver).aget_state(_config(entry["run_id"]))
            return outcome, dict(snap.values)
        finally:
            await cm.__aexit__(None, None, None)


class TestMidRunEndToEndRecovery:
    """旧 mid-run 现场迁移 → 生产内核恢复的端到端契约（审核 P1-5 补强）。

    锁定：迁移写入后 next 落在工具消费路径；委托按批计划执行恰好一次；
    结算（计数/历史/批计划清空）成立。
    """

    def test_mid_run_site_recovers_through_kernel(self):
        from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
        from Agent.runtime.loop.agent_state import AgentLoopState
        from _runtime_fakes import make_tool

        executed = []

        async def weather(**kwargs):
            executed.append(kwargs)
            return {"temp": 20}

        model = FakeModel([ModelResponse(content="完成", done=True, token_usage=4)])
        saver = InMemorySaver()
        _legacy, _final, saver = _make_legacy_site(
            FakeModel([ModelResponse(content="完成", done=True)]), saver=saver)
        legacy_graph = build_loop_graph(checkpointer=saver)
        asyncio.run(legacy_graph.aupdate_state(
            _config("r1"),
            {"pending_calls": [{"tool_call_id": "c1", "name": "weather",
                                "arguments": {"city": "西安"}}],
             "pending_tool_content": "查一下天气",
             "tool_rounds": 0,
             "execution_scope": _scope("r1", "t1")},
            as_node="tool_step",
        ))
        # 迁移：生产内核图 + 真实中间件组
        kernel_graph, adapter = build_agent_loop_graph(checkpointer=saver)
        outcome = asyncio.run(migrate_legacy_checkpoint(
            legacy_graph=build_loop_graph(checkpointer=saver),
            new_graph=kernel_graph,
            run_id="r1", thread_id="t1",
            expected_scope=_scope("r1", "t1"),
            config=_config("r1"),
        ))
        assert outcome.kind == "mid_run"

        from Agent.runtime.loop.graph_loop import LoopRuntimeContext
        from Agent.core.contracts import InMemoryRuntimeEventStore

        rt = LoopRuntimeContext(model=model,
            executor=ToolExecutor([make_tool("weather", weather)], default_timeout_seconds=10),
            projector=RuntimeEventProjector(InMemoryRuntimeEventStore()),
            limits=for_testing(), is_cancelled=lambda: False)
        ctx = KernelContext(rt=rt, run_id="r1", thread_id="t1")
        adapter.kernel = ctx
        final = asyncio.run(kernel_graph.ainvoke(None, _config("r1"), context=ctx))
        assert executed == [{"city": "西安"}]  # 恰好一次
        assert final["tool_rounds"] == 1
        assert final["batch_plan"] == {}
        kinds = [entry["kind"] for entry in final["model_history"]]
        # 前导 assistant 来自播种前的完成轮（真实历史保留）；恢复轮追加
        # 工具交换与最终收尾。
        assert kinds[0] == "assistant"
        assert kinds[-2:] == ["tool_exchange", "assistant"]
