# -*- coding: utf-8 -*-
"""T2-2 内核挂载契约：结算期 spill 替换 + read_spill 读回 + 清理接线。

锁定：
1. 挂载点语义：结算后 ``model_history`` 的超阈值工具结果变为预览
   （capture 只读工具引用 record_id 不落盘；其余经 SpillStore 落盘且
   locator 嵌入预览）；``pending_tool_results`` 与工具回执保持全量；
2. 失败结果（含结构化修复信息）/ 未装配 spill_store / 阈值 0 → 原样；
3. ``read_spill``：owner 注入（thread/run/actor 来自执行上下文）、locator
   形态 fail-closed、合法但缺失 → 结构化 not-found；
4. 清理接线见 ``test_thread_deletion_coordinator.py`` /
   ``test_run_retirement.py`` 的 spill 用例。

全部使用确定性 fake model/tool，绝不调用真实模型或外部服务。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from Agent.core.contracts import ErrorCode, InMemoryRuntimeEventStore, for_testing
from Agent.runtime import ModelResponse, RuntimeEventProjector, ToolExecutor
from Agent.runtime.errors import HarnessRuntimeError
from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
from Agent.runtime.loop.agent_kernel.spill import apply_tool_spill
from Agent.runtime.loop.agent_state import initial_agent_state
from Agent.runtime.loop.graph_loop import LoopRuntimeContext
from Agent.runtime.spill_store import SpillStore
from Agent.tools.spill_read import build_read_spill_descriptor, build_read_spill_tool
from Agent.runtime.tools import ToolResult

from _runtime_fakes import FakeModel, make_tool, tool_call


def _store(tmp_path, **kwargs):
    return SpillStore(tmp_path / "spill", **kwargs)


def _stub_rt(store=None, threshold=12000):
    return SimpleNamespace(
        spill_store=store,
        limits=SimpleNamespace(tool_spill_threshold_chars=threshold),
    )


def _stub_ctx(thread_id="t1", run_id="r1"):
    return SimpleNamespace(thread_id=thread_id, run_id=run_id)


class TestApplyToolSpill:
    def test_small_and_failed_results_pass_through(self, tmp_path):
        store = _store(tmp_path)
        small = ToolResult(tool_call_id="c1", name="t", ok=True, content={"a": 1})
        failed = ToolResult(tool_call_id="c2", name="t", ok=False,
                            error_message="x" * 20000,
                            details={"next_step": "y" * 5000})
        outgoing = apply_tool_spill(_stub_rt(store), _stub_ctx(), [small, failed])
        assert outgoing[0] is small
        assert outgoing[1] is failed  # 失败结果永不替换（修复信息契约）

    def test_large_success_result_is_spilled_with_locator(self, tmp_path):
        store = _store(tmp_path)
        big = ToolResult(tool_call_id="c1", name="t", ok=True,
                         content={"blob": "X" * 20000})
        outgoing = apply_tool_spill(_stub_rt(store), _stub_ctx(), [big])
        preview = outgoing[0].content
        assert isinstance(preview, str) and preview != big.content
        files = list((store.root / "t1" / "r1").glob("*.txt"))
        assert len(files) == 1
        assert files[0].stem in preview  # locator 嵌入预览正文
        assert store.read(thread_id="t1", run_id="r1",
                          locator=files[0].stem) is not None

    def test_capture_result_references_record_id_without_file(self, tmp_path):
        store = _store(tmp_path)
        captured = ToolResult(
            tool_call_id="c1", name="query_heritage", ok=True,
            content={"research_record_status": {"status": "persisted",
                                                "record_id": "rec-9f"},
                     "blob": "Y" * 20000})
        outgoing = apply_tool_spill(_stub_rt(store), _stub_ctx(), [captured])
        preview = outgoing[0].content
        assert isinstance(preview, str)
        assert "rec-9f" in preview and "read_thread_research" in preview
        assert not (store.root / "t1").exists()  # 不重复落盘

    def test_disabled_threshold_or_missing_store_keeps_inline(self, tmp_path):
        big = ToolResult(tool_call_id="c1", name="t", ok=True,
                         content={"blob": "X" * 20000})
        store = _store(tmp_path)
        assert apply_tool_spill(_stub_rt(store, threshold=0), _stub_ctx(),
                                [big])[0] is big
        assert apply_tool_spill(_stub_rt(None), _stub_ctx(), [big])[0] is big


class TestReadSpillTool:
    def test_descriptor_contract(self):
        descriptor = build_read_spill_descriptor()
        assert descriptor.name == "read_spill"
        assert descriptor.idempotent and descriptor.recovery_safe
        assert descriptor.finalization  # 收尾预留阶段仍可读回
        assert descriptor.input_schema["required"] == ["locator"]

    def test_reads_back_full_content_owner_scoped(self, tmp_path):
        store = _store(tmp_path)
        spilled = store.spill(thread_id="t1", run_id="r1", content="Z" * 20000)
        tool = build_read_spill_tool(lambda: store)
        result = asyncio.run(tool.func(
            spilled.locator, actor_user_id="u1", thread_id="t1", run_id="r1"))
        assert result["found"] is True and result["content"] == "Z" * 20000

    def test_other_run_content_is_invisible(self, tmp_path):
        store = _store(tmp_path)
        spilled = store.spill(thread_id="t1", run_id="r1", content="Z" * 20000)
        tool = build_read_spill_tool(lambda: store)
        result = asyncio.run(tool.func(
            spilled.locator, actor_user_id="u1", thread_id="t1", run_id="r2"))
        assert result["found"] is False  # owner 封闭：只读本 Run

    def test_invalid_locator_fails_closed(self, tmp_path):
        tool = build_read_spill_tool(lambda: _store(tmp_path))
        for bad in ("short", "Z" * 64, "../../etc/passwd" + "0" * 46):
            with pytest.raises(HarnessRuntimeError) as exc:
                asyncio.run(tool.func(bad, actor_user_id="u1",
                                      thread_id="t1", run_id="r1"))
            assert exc.value.error.code is ErrorCode.VALIDATION_ERROR

    def test_missing_context_fails_closed(self, tmp_path):
        tool = build_read_spill_tool(lambda: _store(tmp_path))
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(tool.func("a" * 64))
        assert exc.value.error.code is ErrorCode.VALIDATION_ERROR

    def test_unwired_store_fails_closed(self, tmp_path):
        tool = build_read_spill_tool(lambda: None)
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(tool.func("a" * 64, actor_user_id="u1",
                                  thread_id="t1", run_id="r1"))
        assert exc.value.error.code is ErrorCode.VALIDATION_ERROR


class TestKernelSettlementMount:
    def _run_with_tool(self, tmp_path, tool_func, *, threshold=12000):
        store = _store(tmp_path)
        model = FakeModel([
            ModelResponse(content="", tool_calls=[tool_call("c1", "probe")],
                          token_usage=2),
            ModelResponse(content="完成", done=True, token_usage=3),
        ])
        projector = RuntimeEventProjector(InMemoryRuntimeEventStore())
        limits = for_testing().model_copy(
            update={"tool_spill_threshold_chars": threshold})
        rt = LoopRuntimeContext(
            model=model, executor=ToolExecutor(
                [make_tool("probe", tool_func)], default_timeout_seconds=10),
            projector=projector, limits=limits,
            is_cancelled=lambda: False, spill_store=store)
        ctx = KernelContext(rt=rt, run_id="r1", thread_id="t1")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        final = asyncio.run(graph.ainvoke(
            initial_agent_state(user_input="查", deadline_seconds=600),
            {"configurable": {"thread_id": "ckpt:r1"}},
            context=ctx, durability="sync"))
        return final, store

    def test_history_holds_preview_and_pending_keeps_full(self, tmp_path):
        async def big(**kwargs):
            return {"blob": "X" * 20000}
        final, store = self._run_with_tool(tmp_path, big)
        exchange = [entry for entry in final["model_history"]
                    if entry["kind"] == "tool_exchange"][0]
        preview = exchange["results"][0]["content"]
        assert isinstance(preview, str) and "read_spill" in preview
        files = list((store.root / "t1" / "r1").glob("*.txt"))
        assert len(files) == 1 and files[0].stem in preview
        # legacy 平价键保持全量（模型视图替换不改变回执/结算语义）
        assert final["pending_tool_results"][0]["content"] == {
            "blob": "X" * 20000}

    def test_capture_tool_preview_references_record_id(self, tmp_path):
        async def captured(**kwargs):
            return {"research_record_status": {"status": "persisted",
                                               "record_id": "rec-1"},
                    "blob": "Y" * 20000}
        final, store = self._run_with_tool(tmp_path, captured)
        exchange = [entry for entry in final["model_history"]
                    if entry["kind"] == "tool_exchange"][0]
        preview = exchange["results"][0]["content"]
        assert "rec-1" in preview and "read_thread_research" in preview
        assert not (store.root / "t1").exists()

    def test_threshold_disabled_keeps_full_content(self, tmp_path):
        async def big(**kwargs):
            return {"blob": "X" * 20000}
        final, store = self._run_with_tool(tmp_path, big, threshold=0)
        exchange = [entry for entry in final["model_history"]
                    if entry["kind"] == "tool_exchange"][0]
        assert exchange["results"][0]["content"] == {"blob": "X" * 20000}
        assert not (store.root / "t1").exists()
