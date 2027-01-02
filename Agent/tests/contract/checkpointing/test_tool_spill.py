# -*- coding: utf-8 -*-
""" 内核挂载契约：结算期 spill 替换 + read_spill 读回 + 清理接线。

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
import json
from types import SimpleNamespace

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from Agent.core.contracts import ErrorCode, InMemoryRuntimeEventStore, for_testing
from Agent.runtime import ModelResponse, RuntimeEventProjector, ToolExecutor
from Agent.runtime.execution.errors import HarnessRuntimeError
from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
from Agent.runtime.loop.agent_kernel.spill import apply_tool_spill
from Agent.runtime.loop.agent_state import initial_agent_state
from Agent.runtime.loop.support import LoopRuntimeContext
from Agent.runtime.checkpointing.spill_store import SpillStore
from Agent.tools.spill_read import build_read_spill_descriptor, build_read_spill_tool
from Agent.runtime.tooling.tools import ToolResult

from Agent.tests.contract._runtime_fakes import FakeModel, make_tool, tool_call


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
    def test_bound_first_page_does_not_change_spill_threshold_or_preview(self, tmp_path):
        status = {"status": "persisted", "record_id": "record-1"}
        raw = {"data": "原始正文" * 500, "research_record_status": status}
        size = len(json.dumps(raw, ensure_ascii=False))
        captured = {**raw, "research_record_status": {**status, "first_page": {"excerpt": "副本"}}}
        result = ToolResult("call", "search", True, captured)
        store = _store(tmp_path)
        assert apply_tool_spill(_stub_rt(store, size), _stub_ctx(), [result]) == [result]
        page, = apply_tool_spill(_stub_rt(store, size - 1), _stub_ctx(), [result])
        assert page.content["spilled"] and "副本" not in page.content["preview"]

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
        assert isinstance(preview, dict)
        # record_id 保留在结构化字段，后续结算的
        # research_record_id 链不断（省略注仍能引用回读凭据）
        assert preview["record_id"] == "rec-9f"
        assert "read_thread_research" in preview["preview"]
        from Agent.runtime.loop.model_history import research_record_id
        assert research_record_id({"content": preview}) == "rec-9f"
        assert not (store.root / "t1").exists()  # 不重复落盘

    def test_search_tools_spill_keeps_names_for_promotion(self, tmp_path):
        """search_tools 超阈值落盘后，matches 的名字仍可供工具晋升。

        历史缺陷：spill 把整个发现结果换成预览，结算期再扫描已替换历史，
        discovered_tools 找不到 matches[].name —— 模型看得到名字却永远
        调不了（搜到但不可用）。schema 正文可以落盘，名字必须有界保留。
        """
        store = _store(tmp_path, threshold_chars=2000)
        matches = [{
            "name": f"tool_{index}",
            "description": "D" * 600,
            "input_schema": {"type": "object", "properties": {
                "payload": {"type": "string", "description": "P" * 600}}},
        } for index in range(8)]
        found = ToolResult(tool_call_id="c1", name="search_tools", ok=True,
                           content={"query": "编辑行程", "matches": matches})
        content = apply_tool_spill(_stub_rt(store, threshold=2000),
                                   _stub_ctx(), [found])[0].content
        assert isinstance(content, dict) and content["spilled"] is True
        assert [row["name"] for row in content["matches"]] == [
            f"tool_{index}" for index in range(8)]
        assert all("input_schema" not in row for row in content["matches"])
        assert content["preview"]  # 完整 schema 仍可经 read_spill 读回
        files = list((store.root / "t1" / "r1").glob("*.txt"))
        assert len(files) == 1 and files[0].stem in content["preview"]

        from Agent.runtime.tooling.tool_catalog import discovered_tools

        history = [{"kind": "tool_exchange", "results": [{
            "name": "search_tools", "ok": True, "content": content}]}]
        assert discovered_tools(history) == tuple(
            f"tool_{index}" for index in range(8))

    def test_read_tools_are_exempt(self, tmp_path):
        """读取类工具豁免——读回通道本身不得被二次 spill。"""
        store = _store(tmp_path)
        from Agent.runtime.loop.agent_kernel.spill import SPILL_EXEMPT_TOOLS

        assert {"read_spill", "read_thread_research", "load_skill",
                "read_working_draft"} <= SPILL_EXEMPT_TOOLS
        for name in ("read_spill", "load_skill"):
            big = ToolResult(tool_call_id="c1", name=name, ok=True,
                             content={"content": "X" * 20000})
            assert apply_tool_spill(_stub_rt(store), _stub_ctx(), [big])[0] is big
        assert not (store.root / "t1").exists()

    def test_capture_preview_mid_window_no_tail_duplication(self, tmp_path):
        """capture 预览中窗（原文 ≤ head+tail）给全文 +
 指引，不切尾窗（与 SpillStore 预览口径同型）。"""
        from Agent.runtime.checkpointing.spill_store import PREVIEW_HEAD_CHARS, PREVIEW_TAIL_CHARS

        store = _store(tmp_path)
        body = "R" * (PREVIEW_HEAD_CHARS + 500)  # 2500 字符（中窗）
        captured = ToolResult(
            tool_call_id="c1", name="query_heritage", ok=True,
            content={"research_record_status": {"status": "persisted",
                                                "record_id": "rec-mw"},
                     "blob": body})
        preview = apply_tool_spill(_stub_rt(store, threshold=2000),
                                   _stub_ctx(), [captured])[0].content
        assert isinstance(preview, dict)
        assert preview["preview"].count(body) == 1  # 全文恰一次
        assert "中间 0 字符" not in preview["preview"]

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
        assert preview["record_id"] == "rec-1"
        assert "read_thread_research" in preview["preview"]
        assert not (store.root / "t1").exists()

    def test_threshold_disabled_keeps_full_content(self, tmp_path):
        async def big(**kwargs):
            return {"blob": "X" * 20000}
        final, store = self._run_with_tool(tmp_path, big, threshold=0)
        exchange = [entry for entry in final["model_history"]
                    if entry["kind"] == "tool_exchange"][0]
        assert exchange["results"][0]["content"] == {"blob": "X" * 20000}
        assert not (store.root / "t1").exists()


class TestReadBackChain:
    """端到端：spill → read_spill 读回 → 全文进模型视图、
 文件数不增长（读回结果不再被二次 spill）。"""

    def test_spill_then_read_back_returns_full_content_once(self, tmp_path):
        store = _store(tmp_path)

        async def probe(**kwargs):
            return {"blob": "X" * 20000}

        async def read_spill_tool(locator, **kwargs):
            return await build_read_spill_tool(lambda: store).func(
                locator, actor_user_id="u1", thread_id="t1", run_id="r1")

        import re

        class SpillAwareModel(FakeModel):
            async def step(self, request):
                exchange = [e for e in (request.model_history or ())
                            if e.get("kind") == "tool_exchange"]
                if not exchange:
                    return ModelResponse(content="", tool_calls=[
                        tool_call("c1", "probe")], token_usage=2)
                if not any(r["name"] == "read_spill"
                           for e in exchange for r in e["results"]):
                    # 从记录预览里取真实 locator（模型的真实视角）
                    text = json.dumps(exchange[-1]["results"][0]["content"],
                                      ensure_ascii=False)
                    match = re.search(r'locator=.{0,2}([0-9a-f]{64})', text)
                    return ModelResponse(content="", tool_calls=[
                        tool_call("c2", "read_spill", locator=match.group(1))],
                        token_usage=2)
                return ModelResponse(content="已读回", done=True, token_usage=3)

        projector = RuntimeEventProjector(InMemoryRuntimeEventStore())
        limits = for_testing()
        rt = LoopRuntimeContext(
            model=SpillAwareModel([]),
            executor=ToolExecutor(
                [make_tool("probe", probe), make_tool("read_spill", read_spill_tool)],
                default_timeout_seconds=10),
            projector=projector, limits=limits,
            is_cancelled=lambda: False, spill_store=store)
        ctx = KernelContext(rt=rt, run_id="r1", thread_id="t1")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        final = asyncio.run(graph.ainvoke(
            initial_agent_state(user_input="查", deadline_seconds=600),
            {"configurable": {"thread_id": "ckpt:r1"}},
            context=ctx, durability="sync"))
        # 读回结果在模型视图里保留全文（read_spill 豁免，不再二次 spill）
        exchange = [e for e in final["model_history"]
                    if e["kind"] == "tool_exchange"]
        read_back = [r for e in exchange for r in e["results"]
                     if r["name"] == "read_spill"][0]
        assert "X" * 20000 in json.dumps(read_back["content"], ensure_ascii=False)
        # 落盘文件恰一个（读回不新增）
        files = list((store.root / "t1" / "r1").glob("*.txt"))
        assert len(files) == 1


class TestStoreFactory:
    """threshold=0 = 关闭 → 组合根不构造 store。"""

    def test_zero_threshold_builds_none(self):
        from Agent.core.contracts import for_testing as _ft
        from Agent.runtime.checkpointing.spill_store import build_spill_store

        limits = _ft().model_copy(update={"tool_spill_threshold_chars": 0})
        assert build_spill_store("data/runtime/spill", limits) is None
        limits_on = _ft()
        store = build_spill_store("data/runtime/spill", limits_on)
        assert store is not None and store._threshold == 12000


class TestLoadSkillRescue:
    """大技能正文经内核后仍被 _skills 资产区救援。"""

    def test_large_skill_body_reaches_assets_not_spill(self, tmp_path):
        store = _store(tmp_path)
        body = "技能正文" * 1500  # 6k 字符（skill_tokens=8000 预算内）

        async def load_skill_tool(**kwargs):
            return {"body": body, "tools": ["weather"]}

        from Agent.runtime import ToolCallRequest as _TCR

        model = FakeModel([
            ModelResponse(content="", tool_calls=[
                _TCR(tool_call_id="c1", name="load_skill",
                     arguments={"name": "export-preview"})], token_usage=2),
            ModelResponse(content="完成", done=True, token_usage=3),
        ])
        projector = RuntimeEventProjector(InMemoryRuntimeEventStore())
        rt = LoopRuntimeContext(
            model=model, executor=ToolExecutor(
                [make_tool("load_skill", load_skill_tool)],
                default_timeout_seconds=10),
            projector=projector, limits=for_testing(),
            is_cancelled=lambda: False, spill_store=store)
        ctx = KernelContext(rt=rt, run_id="r1", thread_id="t1")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        final = asyncio.run(graph.ainvoke(
            initial_agent_state(user_input="做攻略", deadline_seconds=600),
            {"configurable": {"thread_id": "ckpt:r1"}},
            context=ctx, durability="sync"))
        assert not (store.root / "t1").exists()  # 技能正文不落盘
        # 经 RunContextManager 投影：资产区一份、历史零份重复
        from Agent.runtime.models.model import ModelRequest
        from Agent.core.contracts import ContextOutput
        from Agent.runtime.execution.run_context import RunContextManager

        request = ModelRequest(thread_id="t1", run_id="r1", actor_user_id="u1",
            context=ContextOutput(thread_id="t1", sections=[], total_tokens=0),
            model_history=tuple(final["model_history"]),
            raw_history_length=len(final["model_history"]),
            context_checkpoint={}, allowed_tools=(),
            auxiliary_usage=None, budget=None)
        projection = RunContextManager(FakeModel([])).project(request)
        assert body in projection.context.ordered_text
        assert body not in str(projection.model_history)

    def test_oversized_skill_body_stays_readable_in_history(self, tmp_path):
        """收尾：预算外技能正文不落盘、不谎报 manifest、
 保留在历史可读（无条件 stub 会让它在两处同时消失）。"""
        store = _store(tmp_path)
        body = "技能正文" * 4000  # 16k 字符（超出 skill_tokens=8000）

        async def load_skill_tool(**kwargs):
            return {"body": body, "tools": ["weather"]}

        from Agent.runtime import ToolCallRequest as _TCR

        model = FakeModel([
            ModelResponse(content="", tool_calls=[
                _TCR(tool_call_id="c1", name="load_skill",
                     arguments={"name": "export-preview"})], token_usage=2),
            ModelResponse(content="完成", done=True, token_usage=3),
        ])
        projector = RuntimeEventProjector(InMemoryRuntimeEventStore())
        rt = LoopRuntimeContext(
            model=model, executor=ToolExecutor(
                [make_tool("load_skill", load_skill_tool)],
                default_timeout_seconds=10),
            projector=projector, limits=for_testing(),
            is_cancelled=lambda: False, spill_store=store)
        ctx = KernelContext(rt=rt, run_id="r1", thread_id="t1")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        final = asyncio.run(graph.ainvoke(
            initial_agent_state(user_input="做攻略", deadline_seconds=600),
            {"configurable": {"thread_id": "ckpt:r1"}},
            context=ctx, durability="sync"))
        assert not (store.root / "t1").exists()
        assert body in str(final["model_history"])  # 历史可读
        from Agent.runtime.models.model import ModelRequest
        from Agent.core.contracts import ContextOutput
        from Agent.runtime.execution.run_context import RunContextManager

        request = ModelRequest(thread_id="t1", run_id="r1", actor_user_id="u1",
            context=ContextOutput(thread_id="t1", sections=[], total_tokens=0),
            model_history=tuple(final["model_history"]),
            raw_history_length=len(final["model_history"]),
            context_checkpoint={}, allowed_tools=(),
            auxiliary_usage=None, budget=None)
        projection = RunContextManager(FakeModel([])).project(request)
        assert "asset_in_context_manifest" not in str(projection.model_history)
