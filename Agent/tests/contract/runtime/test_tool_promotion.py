# -*- coding: utf-8 -*-
""" 工具目录晋升契约。

锁定：
1. catalog_hash 对目录快照稳定（名字+schema），目录变化即变；
2. 晋升状态归一：hash 不符/形态非法/版本不符 → 整体作废（空集）；
3. merge：本步可信发现并入且去重排序；目录变化时整体重置为当前发现；
4. 未晋升的**延迟披露**工具调用 → 拒绝结果（VALIDATION_ERROR 文案可执行），
 常驻/非延迟工具不受影响，catalog 未装配时短路；
5. 内核端到端：search_tools 发现前直接调 → 拒绝；发现后调 → 执行。
"""

from __future__ import annotations

import asyncio

import pytest

from Agent.core.contracts import InMemoryRuntimeEventStore, ToolDescriptor, for_testing
from Agent.runtime.middlewares.tool_promotion import (
    PROMOTION_VERSION,
    catalog_hash,
    deferred_tool_names,
    merge_promotions,
    promoted_names,
    promotion_state,
    unproven_calls,
)
from Agent.runtime.tooling.tool_catalog import StaticToolCatalog


def _descriptor(name, schema=None):
    return ToolDescriptor(
        name=name, description=f"工具 {name}",
        input_schema=schema or {"type": "object", "properties": {}},
        timeout_seconds=10)


def _catalog(*, deferred=("query_heritage", "internet_search")):
    return StaticToolCatalog([
        _descriptor("read_working_draft"),
        *[_descriptor(name) for name in deferred],
    ], deferred=deferred)


class TestCatalogHash:
    def test_stable_for_same_catalog(self):
        assert catalog_hash(_catalog()) == catalog_hash(_catalog())

    def test_changes_when_tool_added(self):
        before = catalog_hash(_catalog())
        after = catalog_hash(StaticToolCatalog([
            _descriptor("read_working_draft"), _descriptor("query_heritage"),
            _descriptor("internet_search"), _descriptor("new_tool"),
        ], deferred=("query_heritage", "internet_search")))
        assert before != after

    def test_changes_when_schema_changes(self):
        before = catalog_hash(StaticToolCatalog([_descriptor("t")]))
        after = catalog_hash(StaticToolCatalog([
            _descriptor("t", {"type": "object", "properties": {"q": {"type": "string"}}})]))
        assert before != after

    def test_none_catalog_is_empty_hash(self):
        assert catalog_hash(None) == ""


class TestDeferredNames:
    def test_reads_deferred_declaration(self):
        assert deferred_tool_names(_catalog()) == frozenset(
            {"query_heritage", "internet_search"})
        assert deferred_tool_names(None) == frozenset()


class TestPromotionState:
    def test_hash_mismatch_invalidates(self):
        value = {"version": PROMOTION_VERSION, "catalog_hash": "old",
                 "tools": ["query_heritage"]}
        assert promoted_names(value, current_hash="new") == frozenset()

    def test_matching_hash_keeps_tools(self):
        value = {"version": PROMOTION_VERSION, "catalog_hash": "h",
                 "tools": ["query_heritage"]}
        assert promoted_names(value, current_hash="h") == frozenset(
            {"query_heritage"})

    def test_malformed_state_invalidates(self):
        for bad in (None, "not-a-mapping", {"tools": "x"},
                    {"version": 99, "catalog_hash": "h", "tools": ["a"]}):
            assert promoted_names(bad, current_hash="h") == frozenset()

    def test_merge_accumulates_and_dedupes(self):
        merged = merge_promotions({"catalog_hash": "h", "tools": ["a"]},
                                  ["b", "a"], current_hash="h")
        assert merged["tools"] == ["a", "b"]
        assert merged["catalog_hash"] == "h"

    def test_merge_resets_on_catalog_change(self):
        merged = merge_promotions(
            {"catalog_hash": "old", "tools": ["a", "b"]}, ["c"],
            current_hash="new")
        assert merged["tools"] == ["c"]  # 旧晋升整体作废


class TestUnprovenCalls:
    def test_only_deferred_and_unpromoted_flagged(self):
        calls = [{"name": "query_heritage"}, {"name": "read_working_draft"},
                 {"name": "internet_search"}]
        offenders = unproven_calls(calls, promoted=frozenset({"internet_search"}),
                                   deferred=frozenset({"query_heritage",
                                                       "internet_search"}))
        assert offenders == ("query_heritage",)

    def test_duplicates_collapsed(self):
        calls = [{"name": "query_heritage"}, {"name": "query_heritage"}]
        assert unproven_calls(calls, promoted=frozenset(),
                              deferred=frozenset({"query_heritage"})) == (
            "query_heritage",)


class TestKernelPromotion:
    def _runtime(self, tools, catalog, model):
        from Agent.runtime import RuntimeEventProjector, ToolExecutor
        from Agent.runtime.loop.support import LoopRuntimeContext

        return LoopRuntimeContext(
            model=model,
            executor=ToolExecutor(tools, default_timeout_seconds=10),
            projector=RuntimeEventProjector(InMemoryRuntimeEventStore()),
            limits=for_testing(), is_cancelled=lambda: False,
            tool_catalog=catalog)

    def _run(self, model, tools, catalog, run_id="r-promo"):
        from langgraph.checkpoint.memory import InMemorySaver

        from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
        from Agent.runtime.loop.agent_state import initial_agent_state

        rt = self._runtime(tools, catalog, model)
        ctx = KernelContext(rt=rt, run_id=run_id, thread_id="t-promo")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        return asyncio.run(graph.ainvoke(
            initial_agent_state(user_input="查", deadline_seconds=600),
            {"configurable": {"thread_id": f"ckpt:{run_id}"}},
            context=ctx, durability="sync"))

    def test_unpromoted_deferred_call_rejected_without_execution(self):
        from Agent.runtime import ModelResponse
        from Agent.tests.contract._runtime_fakes import FakeModel, make_tool, tool_call

        executed = []
        async def query_heritage(**kwargs):
            executed.append(kwargs)
            return {"items": []}

        model = FakeModel([
            ModelResponse(content="", tool_calls=[
                tool_call("c1", "query_heritage", name_="皮影")], token_usage=1),
            ModelResponse(content="完成", done=True, token_usage=2),
        ])
        final = self._run(model, [make_tool("query_heritage", query_heritage)],
                          _catalog())
        assert executed == []  # 未晋升 → 零执行
        exchange = [e for e in final["model_history"]
                    if e["kind"] == "tool_exchange"][0]
        result = exchange["results"][0]
        assert result["ok"] is False
        assert result["error_code"] == "VALIDATION_ERROR"
        assert "search_tools" in result["error_message"]

    def test_promoted_after_search_tools_runs(self):
        from Agent.runtime import ModelResponse
        from Agent.tests.contract._runtime_fakes import FakeModel, make_tool, tool_call

        executed = []
        async def search_tools(**kwargs):
            return {"matches": [{"name": "query_heritage"}]}
        async def query_heritage(**kwargs):
            executed.append(kwargs)
            return {"items": []}

        model = FakeModel([
            ModelResponse(content="", tool_calls=[
                tool_call("s1", "search_tools", query="非遗")], token_usage=1),
            ModelResponse(content="", tool_calls=[
                tool_call("c1", "query_heritage", name_="皮影")], token_usage=1),
            ModelResponse(content="完成", done=True, token_usage=2),
        ])
        final = self._run(
            model,
            [make_tool("search_tools", search_tools),
             make_tool("query_heritage", query_heritage)],
            StaticToolCatalog([
                _descriptor("search_tools"), _descriptor("query_heritage")],
                deferred=("query_heritage",)))
        assert len(executed) == 1  # 发现后放行
        promotion = final["promoted_tools"]
        assert "query_heritage" in promotion["tools"]
        assert promotion["catalog_hash"] == catalog_hash(
            StaticToolCatalog([_descriptor("search_tools"),
                               _descriptor("query_heritage")],
                              deferred=("query_heritage",)))

    def test_catalog_change_invalidates_previous_promotion(self):
        from Agent.runtime import ModelResponse
        from Agent.tests.contract._runtime_fakes import FakeModel, make_tool, tool_call

        executed = []
        async def query_heritage(**kwargs):
            executed.append(kwargs)
            return {"items": []}

        catalog = _catalog(deferred=("query_heritage",))
        model = FakeModel([
            ModelResponse(content="", tool_calls=[
                tool_call("c1", "query_heritage", name_="皮影")], token_usage=1),
            ModelResponse(content="完成", done=True, token_usage=2),
        ])
        # 伪造旧晋升（hash 与当前目录不符）
        from Agent.runtime.loop.agent_state import initial_agent_state
        from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
        from langgraph.checkpoint.memory import InMemorySaver

        rt = self._runtime([make_tool("query_heritage", query_heritage)],
                           catalog, model)
        ctx = KernelContext(rt=rt, run_id="r-inv", thread_id="t-inv")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        state = initial_agent_state(user_input="查", deadline_seconds=600)
        state["promoted_tools"] = {"catalog_hash": "stale-hash",
                                   "tools": ["query_heritage"]}
        asyncio.run(graph.ainvoke(state,
            {"configurable": {"thread_id": "ckpt:r-inv"}},
            context=ctx, durability="sync"))
        assert executed == []  # 旧晋升已作废 → 拒绝

    def test_missing_catalog_short_circuits(self):
        from Agent.runtime import ModelResponse
        from Agent.tests.contract._runtime_fakes import FakeModel, make_tool, tool_call

        executed = []
        async def query_heritage(**kwargs):
            executed.append(kwargs)
            return {"items": []}

        model = FakeModel([
            ModelResponse(content="", tool_calls=[
                tool_call("c1", "query_heritage", name_="皮影")], token_usage=1),
            ModelResponse(content="完成", done=True, token_usage=2),
        ])
        self._run(model, [make_tool("query_heritage", query_heritage)], None,
                  run_id="r-nocat")
        assert len(executed) == 1  # 未装配目录 = 不启用晋升校验
